"""种子 602 的 CW02 原卷生成器: 20 万帧、65536 行, 含乱序/冲突/坏帧。

用法:
    python3 tools/gen_seed602.py <输出原卷路径> [分片目录]

输出单个 CW02 字节流文件; 给定分片目录时, 额外把同一字节流按固定 1MiB
边界切成 part_XXXXX 分片 (外部核验演示用)。生成过程只做流式追加, 不依赖
dualwitness 库, 保证输入独立可复现。
"""
import os
import random
import struct
import sys
import zlib

SEED = 602
N_ROWS = 65536
N_FRAMES = 200_000
MAGIC = b"CW02"


def _frame(head, row, rev, value):
    body = bytes([head]) + struct.pack("<IIi", row, rev, value)
    return body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)


def generate(path, shard_dir=None, shard_size=1 << 20):
    rng = random.Random(SEED)
    # 先决定每一帧的"性质", 再整体洗牌模拟乱序到达
    frames = []
    is_bad = []  # 与 frames 等长的坏帧标记, 供重复帧只复制好帧、准确计数
    n_bad_crc = n_bad_head = n_bad_row = n_conflict = 0
    for idx in range(N_FRAMES):
        kind = rng.random()
        head = rng.randrange(2)
        row = rng.randrange(N_ROWS)
        rev = 1 + rng.randrange(0, 4000)
        value = rng.randrange(-1_000_000, 1_000_000)
        if kind < 0.05:  # 坏 CRC
            f = _frame(head, row, rev, value)
            frames.append(f[:13] + struct.pack("<I", struct.unpack("<I", f[13:])[0] ^ 0x1))
            is_bad.append(True)
            n_bad_crc += 1
        elif kind < 0.075:  # 非法头号
            body = bytes([2 + rng.randrange(254)]) + struct.pack("<IIi", row, rev, value)
            frames.append(body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF))
            is_bad.append(True)
            n_bad_head += 1
        elif kind < 0.10:  # 非法行号
            bad_row = N_ROWS + rng.randrange(0, 1000)
            body = bytes([head]) + struct.pack("<IIi", bad_row, rev, value)
            frames.append(body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF))
            is_bad.append(True)
            n_bad_row += 1
        else:
            frames.append(_frame(head, row, rev, value))
            is_bad.append(False)
            # 约 3% 概率同 (row,rev) 制造异值分歧 (含同头异值)
            if rng.random() < 0.03:
                c_head = rng.randrange(2)
                c_val = value + 1 + rng.randrange(1, 100)
                frames.append(_frame(c_head, row, rev, c_val))
                is_bad.append(False)
                n_conflict += 1

    # 追加重复帧 (约 1%): 仅从好帧复制 (真实重传的也是有效帧), 不改变坏帧计数。
    # 必须在 shuffle 之前做, 否则 is_bad 下标与洗牌后的 frames 不再对应。
    good_idx = [k for k, bad in enumerate(is_bad) if not bad]
    for _ in range(N_FRAMES // 100):
        pick = good_idx[rng.randrange(len(good_idx))]
        frames.append(frames[pick])
        is_bad.append(False)
    rng.shuffle(frames)

    # 非空短尾 (13B, 不足一帧), 必须计 1 坏帧
    tail = bytes(rng.randrange(256) for _ in range(13))

    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    total_bad = n_bad_crc + n_bad_head + n_bad_row + 1
    assert sum(1 for b in is_bad if b) == n_bad_crc + n_bad_head + n_bad_row
    with open(path, "wb") as f:
        f.write(MAGIC)
        f.write(struct.pack("<I", N_ROWS))
        for fr in frames:
            f.write(fr)
        f.write(tail)

    meta = dict(
        seed=SEED,
        n_rows=N_ROWS,
        n_frame_slots=len(frames),
        bad_crc=n_bad_crc,
        bad_head=n_bad_head,
        bad_row=n_bad_row,
        injected_conflicts=n_conflict,
        short_tail=1,
        expected_bad=total_bad,
    )

    if shard_dir:
        os.makedirs(shard_dir, exist_ok=True)
        # 清空旧分片
        for name in os.listdir(shard_dir):
            if name.startswith("part_"):
                os.remove(os.path.join(shard_dir, name))
        with open(path, "rb") as src:
            idx = 0
            while True:
                block = src.read(shard_size)
                if not block:
                    break
                with open(os.path.join(shard_dir, f"part_{idx:05d}"), "wb") as sf:
                    sf.write(block)
                idx += 1
        meta["shards"] = idx
        meta["shard_size"] = shard_size
    return meta


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        raise SystemExit(2)
    out = sys.argv[1]
    sd = sys.argv[2] if len(sys.argv) > 2 else None
    info = generate(out, sd)
    for k, v in info.items():
        print(f"{k}={v}")
    print("output=", os.path.abspath(out), "bytes=", os.path.getsize(out))
