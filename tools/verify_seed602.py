"""种子 602 端到端核验入口 (verify)。

流程:
  1. 若原卷/分片不存在, 用 tools/gen_seed602.py 预建 (输入与成品缓冲不计峰值);
  2. 独立 oracle 逐字节解析原卷, 得有效帧集合与坏帧计数 (不依赖库的解析);
  3. tracemalloc 包裹 pack(chunks, append), 测库内 Python 增量峰值 ≤ 48MiB;
     分片从临时目录逐块读, 模拟外部把原卷分片传入;
  4. 成品 ≤ 96MiB; 用独立 read 回调做冷查, 逐行/随机区间与 oracle 对照,
     每次查询实际请求读取总量 ≤ 32KiB;
  5. 实报: 坏 CRC/非法头/非法行/短尾计数, 以及旧修订截面分歧保留。

任一检查失败以非零退出码结束。
"""
import json
import os
import struct
import sys
import tempfile
import tracemalloc
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dualwitness import (  # noqa: E402
    pack,
    open_artifact,
    row as dw_row,
    summary as dw_summary,
    MAGIC,
    MAX_REVISION,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
RAW_PATH = os.path.join(DATA_DIR, "seed602.cw02")
SHARD_DIR = os.path.join(DATA_DIR, "shards")
ARTIFACT_PATH = os.path.join(DATA_DIR, "seed602.artifact")
META_PATH = os.path.join(DATA_DIR, "seed602.meta.json")

LIMIT_ARTIFACT = 96 * 1024 * 1024
LIMIT_PEAK = 48 * 1024 * 1024
LIMIT_COLD_READ = 32 * 1024
FRAME_SIZE = 17


def ensure_inputs():
    if not (os.path.exists(RAW_PATH) and os.path.exists(META_PATH)
            and os.path.isdir(SHARD_DIR)
            and any(n.startswith("part_") for n in os.listdir(SHARD_DIR))):
        from tools.gen_seed602 import generate
        meta = generate(RAW_PATH, SHARD_DIR)
        with open(META_PATH, "w") as f:
            json.dump(meta, f, indent=2)
    with open(META_PATH) as f:
        return json.load(f)


class Oracle:
    """独立参考实现: 手工解析原卷并预聚合, 查询仅在单行分组内计算。"""

    def __init__(self, path):
        with open(path, "rb") as f:
            buf = f.read()
        assert buf[:4] == MAGIC, "原卷魔数错误"
        self.n_rows = struct.unpack_from("<I", buf, 4)[0]
        # by_row[row][rev] = set[(head, value)] (去重, 用于查询对照)
        self.by_row = {}
        self.raw_valid = 0   # 通过校验的原始帧数 (含重复帧), 对照 pack 有效帧数
        self.bad_crc = self.bad_head = self.bad_row = 0
        pos = 8
        end = len(buf)
        while pos + FRAME_SIZE <= end:
            head = buf[pos]
            row = struct.unpack_from("<I", buf, pos + 1)[0]
            rev = struct.unpack_from("<I", buf, pos + 5)[0]
            value = struct.unpack_from("<i", buf, pos + 9)[0]
            crc = struct.unpack_from("<I", buf, pos + 13)[0]
            ok_crc = (zlib.crc32(buf[pos:pos + 13]) & 0xFFFFFFFF) == crc
            if head > 1:
                self.bad_head += 1
            elif row >= self.n_rows:
                self.bad_row += 1
            elif not ok_crc:
                self.bad_crc += 1
            else:
                self.raw_valid += 1
                self.by_row.setdefault(row, {}).setdefault(rev, set()).add(
                    (head, value))
            pos += FRAME_SIZE
        self.short_tail = 1 if pos < end else 0
        self.bad_total = self.bad_crc + self.bad_head + self.bad_row + self.short_tail
        self.valid_count = sum(
            len(w) for revmap in self.by_row.values() for w in revmap.values())
    def row(self, i, v):
        revmap = self.by_row.get(i)
        if not revmap:
            return -1, None, 0
        eligible = [rev for rev in revmap if rev <= v]
        if not eligible:
            return -1, None, 0
        best = max(eligible)
        vals, bitmap = set(), 0
        for head, val in revmap[best]:
            vals.add(val)
            bitmap |= 1 << head
        if len(vals) > 1:
            return best, None, bitmap
        return best, next(iter(vals)), bitmap

    def summary(self, l, r, v):
        missing = conflict = 0
        for i in range(l, r):
            rev, val, _ = self.row(i, v)
            if rev < 0:
                missing += 1
            elif val is None:
                conflict += 1
        return missing, conflict


def shard_chunks():
    names = sorted(n for n in os.listdir(SHARD_DIR) if n.startswith("part_"))
    for name in names:
        with open(os.path.join(SHARD_DIR, name), "rb") as f:
            yield f.read()


class CountingReader:
    """模拟外部独立 read(offset,n): 每次新建查询前 reset, 累计实际请求字节。"""

    def __init__(self, data):
        self.data = data
        self.bytes = 0
        self.calls = 0

    def reset(self):
        self.bytes = 0
        self.calls = 0

    def __call__(self, offset, n):
        if offset < 0 or n < 0 or offset + n > len(self.data):
            raise ValueError("read 区间越界")
        self.bytes += n
        self.calls += 1
        return self.data[offset:offset + n]


def main():
    failures = []

    def check(cond, msg):
        print(("  [OK] " if cond else " [FAIL] ") + msg)
        if not cond:
            failures.append(msg)

    meta = ensure_inputs()
    print(f"输入已备: {RAW_PATH} ({os.path.getsize(RAW_PATH)} 字节), "
          f"分片目录 {SHARD_DIR}")

    print("1) 独立 oracle 解析原卷 ...")
    oracle = Oracle(RAW_PATH)
    print(f"   原始有效帧={oracle.raw_valid} (去重后见证元素={oracle.valid_count}) "
          f"坏CRC={oracle.bad_crc} 非法头={oracle.bad_head} "
          f"非法行={oracle.bad_row} 短尾={oracle.short_tail}")
    check(oracle.bad_total == meta["expected_bad"],
          f"坏帧总数 {oracle.bad_total} == 生成器预期 {meta['expected_bad']}")

    print("2) tracemalloc 监测 pack 分片封装 (库内 Python 增量峰) ...")
    # 题面: 事先备好的原卷/分片与成品接收缓冲均不计库内 Python 峰值。
    # 故 append 出口直接写外部文件对象 (不经被测 Python 堆缓冲),
    # 测量区间只包裹 pack 调用本身。
    artifact_tmp = ARTIFACT_PATH + ".part"
    tracemalloc.start()
    base_current, _ = tracemalloc.get_traced_memory()  # 测量基线
    with open(artifact_tmp, "wb") as sink_file:
        result = pack(shard_chunks(), sink_file.write)
    end_current, peak_current = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    # pack 内增量峰 = pack 期间峰值水位 - 进入 pack 前的已跟踪基线
    incremental_peak = peak_current - base_current
    with open(artifact_tmp, "rb") as f:
        artifact = f.read()
    os.replace(artifact_tmp, ARTIFACT_PATH)
    check(result is not None, "pack 正常返回 (容器头合法)")
    valid_cnt, bad_cnt = result
    check(valid_cnt == oracle.raw_valid,
          f"pack 有效帧 {valid_cnt} == oracle 原始有效帧 {oracle.raw_valid}")
    check(bad_cnt == oracle.bad_total,
          f"pack 坏帧 {bad_cnt} == oracle {oracle.bad_total} (实报拒坏帧)")
    check(len(artifact) <= LIMIT_ARTIFACT,
          f"成品 {len(artifact)} 字节 ({len(artifact)/1048576:.2f}MiB) ≤ 96MiB")
    check(incremental_peak <= LIMIT_PEAK,
          f"pack 内 tracemalloc 增量峰 {incremental_peak/1048576:.2f}MiB ≤ 48MiB "
          f"(出口走文件、成品缓冲未计入)")

    art = open_artifact(artifact)
    check(art.n_rows == oracle.n_rows, f"成品行数 {art.n_rows} == {oracle.n_rows}")
    check(art.bad_frames == bad_cnt, "成品头登记坏帧数与 pack 返回一致")
    check(art.valid_frames == valid_cnt, "成品头登记有效帧数与 pack 返回一致")

    print("3) 冷查口径核验 (每次查询独立计数, 限 32KiB) ...")
    reader = CountingReader(artifact)
    import random
    rng = random.Random(602)
    worst = 0

    # 预计算 oracle 在各截面的全行状态: state[v] = bytearray,
    # 0=有值正常, 1=缺失, 2=分歧。之后任意区间求和即可。
    revs = [0, 1, 100, 1000, 4000, MAX_REVISION]
    oracle_state = {}
    for v in revs:
        st = bytearray(oracle.n_rows)
        for i in range(oracle.n_rows):
            _r, val, _b = oracle.row(i, v)
            st[i] = 1 if _r < 0 else (2 if val is None else 0)
        oracle_state[v] = st

    def oracle_summary_fast(l, r, v):
        st = oracle_state[v]
        seg = st[l:r]
        return seg.count(1), seg.count(2)

    def cold(fn, *args):
        nonlocal worst
        reader.reset()
        out = fn(*args)
        worst = max(worst, reader.bytes)
        return out

    # 3a. 全量逐行在多个修订截面对照 oracle (抽样行以控制时长, 但覆盖首尾)
    sample_rows = (
        list(range(0, 100))
        + [rng.randrange(oracle.n_rows) for _ in range(2000)]
        + list(range(oracle.n_rows - 100, oracle.n_rows))
    )
    mismatch_rows = 0
    for i in sample_rows:
        for v in revs:
            got = cold(dw_row, reader, i, v)
            want = oracle.row(i, v)
            if got != want:
                mismatch_rows += 1
                if mismatch_rows <= 5:
                    print(f"    行{i} v{v}: 库={got} oracle={want}")
    check(mismatch_rows == 0, f"抽样 {len(sample_rows)} 行 × {len(revs)} 截面 row 全一致")

    # 3b. 随机区间 summary 对照 (oracle 走预计算状态, 避免重复全表扫描)
    mismatch_sum = 0
    for _ in range(400):
        l = rng.randrange(0, oracle.n_rows + 1)
        r = rng.randrange(l, oracle.n_rows + 1)
        v = rng.choice(revs)
        got = cold(dw_summary, reader, l, r, v)
        want = oracle_summary_fast(l, r, v)
        if got != want:
            mismatch_sum += 1
            if mismatch_sum <= 5:
                print(f"    [{l},{r}) v{v}: 库={got} oracle={want}")
    check(mismatch_sum == 0, "400 个随机区间 summary 与 oracle 全一致")

    # 3c. 全区间 summary 对照
    for v in revs:
        got = cold(dw_summary, reader, 0, oracle.n_rows, v)
        want = oracle_summary_fast(0, oracle.n_rows, v)
        check(got == want, f"全区间 summary @v={v}: 库={got} oracle={want}")

    check(worst <= LIMIT_COLD_READ,
          f"任意单次冷查最坏读取 {worst}B ({worst/1024:.2f}KiB) ≤ 32KiB, "
          f"共 {reader.calls} 次独立查询")

    print("4) 旧修订截面分歧保留 (新版本确认后旧截面不变) ...")
    # 找一个"先分歧后确认"的真实行: 存在 rev 分歧, 且存在更大 rev 无分歧
    persisted_ok = 0
    checked = 0
    by_row = oracle.by_row
    for r, revmap in by_row.items():
        revs_sorted = sorted(revmap)
        for k, rev in enumerate(revs_sorted[:-1]):
            vals = {v for (_h, v) in revmap[rev]}
            if len(vals) > 1:  # rev 处分歧
                later = next((x for x in revs_sorted[k + 1:]
                              if len({v for (_h, v) in revmap[x]}) == 1), None)
                if later is not None:
                    checked += 1
                    old = cold(dw_row, reader, r, rev)
                    new = cold(dw_row, reader, r, later)
                    if old == (rev, None, old[2]) and old[1] is None and new[1] is not None:
                        persisted_ok += 1
                    if checked >= 200:
                        break
        if checked >= 200:
            break
    check(checked > 0 and persisted_ok == checked,
          f"{persisted_ok}/{checked} 个'先分歧后确认'行: 旧截面保留分歧、新截面已确认")

    print("5) 异常入参受控拒绝 ...")
    for fn_args in (
        (dw_row, reader, -1, 0),
        (dw_row, reader, oracle.n_rows, 0),
        (dw_row, reader, 0, 1 << 32),
        (dw_summary, reader, -1, 1, 0),
        (dw_summary, reader, 0, oracle.n_rows + 1, 0),
    ):
        try:
            fn_args[0](*fn_args[1:])
            check(False, f"应抛 ValueError: {fn_args[0].__name__}")
        except ValueError:
            check(True, f"ValueError: {fn_args[0].__name__} 越界/非法修订")

    print(f"\n单次冷查最坏读取量 = {worst}B ({worst/1024:.2f}KiB)")
    print(f"成品落盘: {ARTIFACT_PATH}")

    report = {
        "valid_frames_packed": valid_cnt,
        "bad_frames_packed": bad_cnt,
        "oracle_bad_breakdown": {
            "bad_crc": oracle.bad_crc,
            "bad_head": oracle.bad_head,
            "bad_row": oracle.bad_row,
            "short_tail": oracle.short_tail,
        },
        "artifact_bytes": len(artifact),
        "tracemalloc_incremental_peak_bytes": incremental_peak,
        "worst_cold_read_bytes": worst,
        "failures": failures,
    }
    with open(os.path.join(DATA_DIR, "verify_report.json"), "w") as f:
        json.dump(report, f, indent=2)

    if failures:
        print(f"\n核验失败 {len(failures)} 项")
        sys.exit(1)
    print("\n全部核验通过")


if __name__ == "__main__":
    main()
