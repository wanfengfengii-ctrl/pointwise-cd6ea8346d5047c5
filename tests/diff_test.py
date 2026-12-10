"""差异随机测试: 用独立暴力模型对照 pack/row/summary 全语义。

模型直接在内存保存"有效帧集合", 查询时现场过滤; 库走成品 + read 回调。
覆盖: 乱序/重复帧、坏 CRC、非法头号/行号、短尾、任意分片字节一致、
同头同修订异值分歧、旧截面保留分歧、冷读字节量统计。
"""
import random
import struct
import zlib
from collections import defaultdict

from dualwitness import (
    pack,
    open_artifact,
    make_read,
    row as dw_row,
    summary as dw_summary,
    MAGIC,
    MAX_REVISION,
)


def make_frame(head, r, rev, value, corrupt=0):
    body = bytes([head]) + struct.pack("<IIi", r, rev, value)
    crc = zlib.crc32(body) & 0xFFFFFFFF
    if corrupt == 1:  # 坏 CRC
        crc ^= 0xFFFFFFFF
    return body + struct.pack("<I", crc)


class Model:
    """独立参考实现: 去重的有效帧集合 + 现场查询。"""

    def __init__(self, n_rows):
        self.n_rows = n_rows
        self.frames = set()  # (row, rev, head, value)

    def add(self, head, r, rev, value):
        self.frames.add((r, rev, head, value))

    def row(self, i, v):
        best_rev = -1
        for (r, rev, head, value) in self.frames:
            if r == i and rev <= v and rev > best_rev:
                best_rev = rev
        if best_rev < 0:
            return -1, None, 0
        vals, bitmap = set(), 0
        for (r, rev, head, value) in self.frames:
            if r == i and rev == best_rev:
                vals.add(value)
                bitmap |= 1 << head
        if len(vals) > 1:
            return best_rev, None, bitmap
        return best_rev, next(iter(vals)), bitmap

    def summary(self, l, r, v):
        missing = conflict = 0
        for i in range(l, r):
            rev, val, _bm = self.row(i, v)
            if rev < 0:
                missing += 1
            elif val is None:
                conflict += 1
        return missing, conflict


def gen_case(rng, n_rows, n_frames):
    """造 (帧字节列表, 模型, 预期坏帧数)。帧可乱序重复。"""
    model = Model(n_rows)
    frame_blobs = []
    bad = 0
    seen_valid = set()
    for _ in range(n_frames):
        kind = rng.random()
        head = rng.randrange(2)
        r = rng.randrange(n_rows)
        rev = rng.randrange(1, 1 << 20)
        value = rng.randrange(-1000, 1000)
        if kind < 0.10:  # 坏 CRC
            frame_blobs.append(make_frame(head, r, rev, value, corrupt=1))
            bad += 1
        elif kind < 0.15:  # 非法头号
            body = bytes([rng.randrange(2, 256)]) + struct.pack("<IIi", r, rev, value)
            frame_blobs.append(body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF))
            bad += 1
        elif kind < 0.20:  # 非法行号
            bad_r = n_rows + rng.randrange(0, 100)
            body = bytes([head]) + struct.pack("<IIi", bad_r, rev, value)
            frame_blobs.append(body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF))
            bad += 1
        else:
            blob = make_frame(head, r, rev, value)
            frame_blobs.append(blob)
            key = (r, rev, head, value)
            if key not in seen_valid:
                seen_valid.add(key)
                model.add(head, r, rev, value)
            # 重复帧: 模型集合天然去重, 库里同 (row,rev,head,value) 也合并
    return frame_blobs, model, bad


def split_stream(rng, stream):
    """把字节流切成随机分片 (边界可落在任意字节)。"""
    cuts = sorted(rng.sample(range(1, len(stream)), rng.randrange(0, min(20, len(stream)))))
    parts, last = [], 0
    for c in cuts:
        parts.append(stream[last:c])
        last = c
    parts.append(stream[last:])
    return parts


class CountingReader:
    """统计实际 read 请求的累计字节与调用次数。"""

    def __init__(self, data):
        self.data = data
        self.bytes = 0
        self.calls = 0

    def __call__(self, offset, n):
        self.bytes += n
        self.calls += 1
        return self.data[offset:offset + n]


def run_once(seed):
    rng = random.Random(seed)
    n_rows = rng.randrange(1, 40)
    n_frames = rng.randrange(0, 400)
    blobs, model, bad = gen_case(rng, n_rows, n_frames)

    rng.shuffle(blobs)
    # 随机追加一个短尾
    tail = b""
    if blobs and rng.random() < 0.3:
        tail = bytes(rng.randrange(1, 16))
        bad += 1

    stream = MAGIC + struct.pack("<I", n_rows) + b"".join(blobs) + tail

    # 分片 1: 随机切
    parts1 = split_stream(rng, stream)
    out1 = bytearray()
    res1 = pack(iter(parts1), out1.extend)
    # 分片 2: 单字节流
    out2 = bytearray()
    res2 = pack(iter([stream]), out2.extend)
    # 分片 3: 固定 7 字节 (跨头/跨帧)
    out3 = bytearray()
    res3 = pack(iter([stream[i:i + 7] for i in range(0, len(stream), 7)]), out3.extend)

    assert res1 == res2 == res3, (seed, res1, res2, res3)
    assert bytes(out1) == bytes(out2) == bytes(out3), f"分片成品不一致 seed={seed}"
    valid_count, bad_count = res1
    assert bad_count == bad, (seed, bad_count, bad)

    art = open_artifact(bytes(out1))
    assert art.valid_frames == valid_count
    assert art.bad_frames == bad

    reader = CountingReader(bytes(out1))
    worst_single = 0

    def check_single(fn, *args):
        reader.bytes = 0
        reader.calls = 0
        result = fn(*args)
        nonlocal worst_single
        worst_single = max(worst_single, reader.bytes)
        return result

    # 随机 row 查询, 与模型对照
    for _ in range(60):
        i = rng.randrange(n_rows)
        v = rng.choice([0, 1, rng.randrange(0, 1 << 21), MAX_REVISION])
        got = check_single(dw_row, reader, i, v)
        want = model.row(i, v)
        assert got == want, (seed, "row", i, v, got, want)

    # 随机 summary 区间
    for _ in range(60):
        l = rng.randrange(0, n_rows + 1)
        r = rng.randrange(l, n_rows + 1)
        v = rng.choice([0, 1, rng.randrange(0, 1 << 21), MAX_REVISION])
        got = check_single(dw_summary, reader, l, r, v)
        want = model.summary(l, r, v)
        assert got == want, (seed, "summary", l, r, v, got, want)

    # 全量穷举所有行 × 若干修订, 彻底对照 (每次均为独立冷查)
    for v in (0, 1, 5, 1 << 20, MAX_REVISION):
        for i in range(n_rows):
            got = check_single(dw_row, reader, i, v)
            assert got == model.row(i, v), (seed, i, v)
        got = check_single(dw_summary, reader, 0, n_rows, v)
        assert got == model.summary(0, n_rows, v)

    return len(stream), len(out1), worst_single, valid_count, bad_count


def test_conflict_persistence():
    """较晚有效修订确认后, 旧截面仍报原分歧; 同头异值也算分歧。"""
    rng = random.Random(424242)
    n_rows = 8
    model = Model(n_rows)
    blobs = []
    # 行3: rev10 同头 0 发两个值 -> 分歧; rev20 两头一致 -> 确认
    blobs += [make_frame(0, 3, 10, 7), make_frame(0, 3, 10, 8)]
    model.add(0, 3, 10, 7); model.add(0, 3, 10, 8)
    blobs += [make_frame(0, 3, 20, 9), make_frame(1, 3, 20, 9)]
    model.add(0, 3, 20, 9); model.add(1, 3, 20, 9)
    # 行5: rev10 两头异值分歧, 之后不再确认
    blobs += [make_frame(0, 5, 10, 1), make_frame(1, 5, 10, 2)]
    model.add(0, 5, 10, 1); model.add(1, 5, 10, 2)
    rng.shuffle(blobs)
    stream = MAGIC + struct.pack("<I", n_rows) + b"".join(blobs)
    out = bytearray()
    res = pack(iter([stream]), out.extend)
    assert res == (6, 0)
    reader = CountingReader(bytes(out))
    assert dw_row(reader, 3, 10) == (10, None, 1)
    assert dw_row(reader, 3, 15) == (10, None, 1)   # 旧截面保留分歧
    assert dw_row(reader, 3, 20) == (20, 9, 3)      # 新截面已确认
    assert dw_row(reader, 3, 10) == (10, None, 1)   # 反复独立查询仍是旧分歧
    assert dw_summary(reader, 0, n_rows, 10) == (6, 2)
    # [3,6): 行3 分歧、行4 缺失、行5 分歧
    assert dw_summary(reader, 3, 6, 15) == (1, 2)
    assert dw_summary(reader, 0, n_rows, 20) == (6, 1)  # 行5 分歧仍在


def test_invalid_headers():
    out = bytearray()
    # 坏魔数
    assert pack(iter([b"XXXX" + struct.pack("<I", 4)]), out.extend) is None
    assert out == b""
    # N=0 / N 超界
    for n in (0, 65537, 2 ** 32 - 1):
        assert pack(iter([MAGIC + struct.pack("<I", n)]), out.extend) is None
        assert out == b""
    # 截断在头中间
    assert pack(iter([MAGIC[:2]]), out.extend) is None
    assert out == b""
    assert pack(iter([MAGIC, b"\x01"]), out.extend) is None
    assert out == b""
    # 头合法但流立刻结束: 0 有效 0 坏
    res = pack(iter([MAGIC + struct.pack("<I", 1)]), out.extend)
    assert res == (0, 0) and len(out) > 0


def main():
    worst_read = 0
    for seed in range(300):
        size_in, size_out, worst_single, vf, bf = run_once(seed)
        worst_read = max(worst_read, worst_single)
    print(f"300 随机用例通过; 任意单次冷查读取峰值={worst_read}B "
          f"({worst_read/1024:.1f}KiB, 限 32KiB)")
    test_conflict_persistence()
    print("分歧持久化用例通过")
    test_invalid_headers()
    print("非法/截断头用例通过")


if __name__ == "__main__":
    main()
