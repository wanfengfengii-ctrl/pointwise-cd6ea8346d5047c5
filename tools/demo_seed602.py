"""种子 602 演示入口 (demo): 展示受控拒绝与合法解码的真实结果。

先确保原卷与成品已生成 (verify 跑过即可), 然后:
  A. 用小型受控输入演示坏帧/非法头/截断头被拒绝, 且合法帧照常解码;
  B. 在种子 602 成品上用独立 read 回调演示冷查: 行截面 (含分歧/位图)、
     区间缺行与分歧、旧修订截面保留分歧, 并打印每次查询实际读取字节。
"""
import os
import struct
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dualwitness import (  # noqa: E402
    pack,
    open_artifact,
    row as dw_row,
    summary as dw_summary,
    MAGIC,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARTIFACT_PATH = os.path.join(ROOT, "data", "seed602.artifact")


def frame(head, row, rev, value, corrupt_crc=False, force_head=None):
    h = force_head if force_head is not None else head
    body = bytes([h]) + struct.pack("<IIi", row, rev, value)
    crc = zlib.crc32(body) & 0xFFFFFFFF
    if corrupt_crc:
        crc ^= 0x5A5A5A5A
    return body + struct.pack("<I", crc)


class TracingReader:
    def __init__(self, data):
        self.data = data
        self.bytes = 0

    def __call__(self, offset, n):
        self.bytes += n
        return self.data[offset:offset + n]

    def show(self, label, fn):
        self.bytes = 0
        result = fn()
        print(f"  {label} -> {result}   (本次冷读 {self.bytes}B)")
        return result


def demo_controlled_rejection():
    print("=== A. 受控拒绝 (坏帧不计入任何修订, 合法帧正常工作) ===")
    good = [
        frame(0, 0, 1, 100), frame(1, 0, 1, 100),   # 一致, 位图 3
        frame(0, 1, 2, 55), frame(1, 1, 2, 56),       # 异值 -> 分歧
        frame(0, 1, 3, 70), frame(1, 1, 3, 70),       # 较晚修订确认
        frame(0, 2, 4, -9, corrupt_crc=True),          # 坏 CRC 拒绝
        frame(0, 2, 4, -9, force_head=5),             # 非法头号拒绝
    ]
    stream = MAGIC + struct.pack("<I", 4) + b"".join(good) + b"\x01\x02\x03"  # 短尾
    out = bytearray()
    valid, bad = pack(iter([stream]), out.extend)
    print(f"  pack 返 (有效={valid}, 坏={bad}); 坏帧=坏CRC+非法头+短尾=3")
    art = open_artifact(bytes(out))
    rd = TracingReader(bytes(out))
    rd.show("行0 @v1 一致合并", lambda: dw_row(rd, 0, 1))
    rd.show("行1 @v2 分歧(读值None)", lambda: dw_row(rd, 1, 2))
    rd.show("行1 @v3 较晚修订已确认", lambda: dw_row(rd, 1, 3))
    rd.show("行1 @v2 旧截面仍是分歧", lambda: dw_row(rd, 1, 2))
    rd.show("行2 坏帧被拒->无记录", lambda: dw_row(rd, 2, 0xFFFFFFFF))
    rd.show("区间[0,4)@v3 缺行/分歧", lambda: dw_summary(rd, 0, 4, 3))

    print("\n  非法/截断容器头:")
    sink = bytearray()
    r1 = pack(iter([b"XXXX" + struct.pack("<I", 1)]), sink.extend)
    r2 = pack(iter([MAGIC + struct.pack("<I", 0)]), sink.extend)
    r3 = pack(iter([MAGIC[:2]]), sink.extend)
    print(f"  坏魔数 -> {r1}; N=0 -> {r2}; 截断头 -> {r3}; 追加字节={len(sink)}")

    print("\n  越界/非法修订查询:")
    for args in ((-1, 0), (4, 0), (0, 1 << 32)):
        try:
            dw_row(rd, *args)
        except ValueError as e:
            print(f"  row{args} -> ValueError: {e}")


def demo_seed602():
    print("\n=== B. 种子 602 成品冷查 (20万帧/65536行) ===")
    if not os.path.exists(ARTIFACT_PATH):
        print(f"  成品不存在, 请先运行 verify: {ARTIFACT_PATH}")
        sys.exit(2)
    with open(ARTIFACT_PATH, "rb") as f:
        data = f.read()
    art = open_artifact(data)
    print(f"  成品 {len(data)} 字节 ({len(data)/1048576:.2f}MiB); "
          f"行数={art.n_rows} 有效帧={art.valid_frames} 坏帧={art.bad_frames}")
    rd = TracingReader(data)

    # 找几个有代表性的真实行: 分歧行(有修订但读值None)、正常有值行、无记录行
    conflict_row = none_row = normal_row = None
    for i in range(art.n_rows):
        rev, val, bm = art.row(i, 0xFFFFFFFF)
        if rev < 0:
            if none_row is None:
                none_row = i
        elif val is None:
            if conflict_row is None:
                conflict_row = i
        elif normal_row is None:
            normal_row = i
        if conflict_row is not None and normal_row is not None and none_row is not None:
            break

    if conflict_row is not None:
        r = conflict_row
        rd.show(f"分歧行 {r} @最大修订(当前仍分歧)",
                lambda: dw_row(rd, r, 0xFFFFFFFF))
        # 回溯: 找到该行首个修订 (即分歧点), 验证旧截面同样报分歧
        first = art.row(r, 0xFFFFFFFF)[0]
        # 用二分思路线性扫几个修订截面定位最早分歧
        for v in (1, 50, 200, 1000, 4000):
            got = rd.show(f"分歧行 {r} @v{v} 历史截面",
                          lambda v=v: dw_row(rd, r, v))
            if got[0] >= 0:
                break
        print(f"  (该行最高有效修订={first}, 旧截面与当前截面均保留分歧读值 None)")
    if normal_row is not None:
        r = normal_row
        rd.show(f"正常有值行 {r} @最大修订", lambda: dw_row(rd, r, 0xFFFFFFFF))
        rd.show(f"同行 {r} @v0 早于首修订->无记录", lambda: dw_row(rd, r, 0))
    if none_row is not None:
        rd.show(f"从无记录行 {none_row} @最大修订",
                lambda: dw_row(rd, none_row, 0xFFFFFFFF))

    for v in (0, 100, 1000, 4000, 0xFFFFFFFF):
        rd.show(f"全区间 summary @v{v}",
                lambda v=v: dw_summary(rd, 0, art.n_rows, v))
    rd.show("子区间 [1000,2000) @v2000", lambda: dw_summary(rd, 1000, 2000, 2000))

    print("\n  read(offset,n) 取原始字节演示:")
    print(f"  read(0,4) = {art.read(0, 4)!r} (魔数)")
    try:
        art.read(len(data), 1)
    except ValueError as e:
        print(f"  read 越界 -> ValueError: {e}")


def main():
    demo_controlled_rejection()
    demo_seed602()
    print("\n演示完成")


if __name__ == "__main__":
    main()
