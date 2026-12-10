"""快速冒烟测试: 手工构造帧, 验证 pack/row/summary 主路径。"""
import struct
import zlib

from dualwitness import pack, open_artifact, MAGIC, FRAME_SIZE


def frame(head, row, rev, value, bad_crc=False, bad_head=False, bad_row=False):
    h = 99 if bad_head else head
    r = 999999 if bad_row else row
    body = bytes([h]) + struct.pack("<IIi", r, rev, value)
    crc = zlib.crc32(body) & 0xFFFFFFFF
    if bad_crc:
        crc ^= 0xDEADBEEF
    return body + struct.pack("<I", crc)


def build(n_rows, frames, splits=()):
    stream = MAGIC + struct.pack("<I", n_rows) + b"".join(frames)
    parts = []
    last = 0
    for s in splits:
        parts.append(stream[last:s])
        last = s
    parts.append(stream[last:])
    buf = bytearray()
    res = pack(iter(parts), buf.extend)
    return bytes(buf), res


def main():
    frames = [
        frame(0, 0, 1, 100),
        frame(1, 0, 1, 100),          # 同修订同值 -> 合并, 位图 3
        frame(0, 1, 2, -7),
        frame(0, 1, 3, 9),
        frame(1, 1, 3, 9),            # 行1 修订3 一致
        frame(0, 2, 4, 50),
        frame(1, 2, 4, 60),            # 异值分歧 -> 读值 None
        frame(0, 3, 5, 5),
        frame(0, 3, 5, 6, bad_crc=True),   # 坏 CRC 拒绝
        frame(7, 3, 5, 6),                 # 非法头号
        frame(0, 8, 5, 6, bad_row=True),   # 非法行号
    ]
    art_bytes, res = build(6, frames, splits=(3, 10, 33, 100))
    assert res == (8, 3), res
    art = open_artifact(art_bytes)
    assert art.valid_frames == 8 and art.bad_frames == 3

    assert art.row(0, 0) == (-1, None, 0)
    assert art.row(0, 1) == (1, 100, 3)
    assert art.row(1, 1) == (-1, None, 0)       # 早于首修订
    assert art.row(1, 2) == (2, -7, 1)
    assert art.row(1, 10) == (3, 9, 3)
    assert art.row(2, 4) == (4, None, 3)         # 分歧
    assert art.row(3, 5) == (5, 5, 1)            # 坏帧被拒, 好帧保留
    assert art.row(4, 100) == (-1, None, 0)      # 无记录行
    assert art.row(5, 0xFFFFFFFF) == (-1, None, 0)

    # 区间: 行 0..6 (N=6), 截至 rev 10
    # 缺失: 行4,5 = 2; 分歧: 行2 = 1
    assert art.summary(0, 6, 10) == (2, 1), art.summary(0, 6, 10)
    assert art.summary(0, 6, 0) == (6, 0)
    assert art.summary(0, 6, 1) == (5, 0)
    assert art.summary(0, 6, 3) == (4, 0)        # 行0,1 有值; 行2..5 缺
    assert art.summary(0, 6, 4) == (3, 1)        # 行2 进入分歧
    assert art.summary(2, 3, 4) == (0, 1)
    assert art.summary(2, 2, 4) == (0, 0)
    assert art.summary(3, 6, 5) == (2, 0)

    # 旧截面: 分歧行在更早修订本就缺失
    assert art.summary(0, 6, 3) == (4, 0)

    # 同头同修订异值也算分歧
    f2 = [frame(0, 0, 1, 10), frame(0, 0, 1, 11), frame(1, 0, 2, 12)]
    ab2, r2 = build(2, f2)
    art2 = open_artifact(ab2)
    assert r2 == (3, 0)
    assert art2.row(0, 1) == (1, None, 1)
    assert art2.row(0, 2) == (2, 12, 2)          # 较晚有效修订确认
    assert art2.row(0, 1) == (1, None, 1)        # 旧截面仍是分歧
    assert art2.summary(0, 2, 1) == (1, 1)
    assert art2.summary(0, 2, 2) == (1, 0)

    # 非法/截断头: None 且零追加
    out = bytearray()
    assert pack(iter([b"XXXX" + struct.pack("<I", 1)]), out.extend) is None
    assert len(out) == 0
    assert pack(iter([MAGIC + struct.pack("<I", 0)]), out.extend) is None
    assert len(out) == 0
    assert pack(iter([MAGIC[:3]]), out.extend) is None
    assert len(out) == 0
    # 短尾计坏帧
    ab3, r3 = build(1, [frame(0, 0, 1, 1), b"\x00\x01\x02"])
    assert r3 == (1, 1), r3
    assert open_artifact(ab3).row(0, 1) == (1, 1, 1)

    # 重复帧: 同 (head,row,rev,value) 去重合并, 不产生伪分歧
    ab4, r4 = build(1, [frame(0, 0, 1, 1)] * 5 + [frame(1, 0, 1, 1)] * 2)
    art4 = open_artifact(ab4)
    assert r4 == (7, 0)
    assert art4.row(0, 1) == (1, 1, 3)

    # 越界 / 非法修订
    for bad in (lambda: art.row(-1, 0), lambda: art.row(6, 0),
                lambda: art.row(0, -1), lambda: art.row(0, 1 << 32),
                lambda: art.summary(-1, 1, 0), lambda: art.summary(0, 7, 0),
                lambda: art.summary(2, 1, 0), lambda: art.summary(0, 1, 1 << 32)):
        try:
            bad()
        except ValueError:
            pass
        else:
            raise AssertionError("应抛 ValueError")

    # read(offset,n) 边界
    assert art.read(0, 4) == MAGIC
    try:
        art.read(len(art_bytes), 1)
    except ValueError:
        pass
    else:
        raise AssertionError("read 越界应抛 ValueError")

    print("smoke OK:", res, "artifact bytes =", len(art_bytes))


if __name__ == "__main__":
    main()
