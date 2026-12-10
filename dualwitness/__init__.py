"""dualwitness - 双校准头历史见证离线核对库。

输入字节流 (CW02 小端容器) 通过 :func:`pack` 增量封装为不可变成品;
外部仅持有成品字节和一个 ``read(offset, n)`` 取字节回调, 即可用
:func:`row` / :func:`summary` 反复独立查询任意历史修订截面。

成品格式见同目录 ``FORMAT.md``。
"""

from __future__ import annotations

import os
import struct
import tempfile
import zlib
from array import array

__all__ = [
    "pack",
    "row",
    "summary",
    "open_artifact",
    "make_read",
    "Artifact",
    "MAGIC",
    "FORMAT_VERSION",
    "HEADER_SIZE",
    "MAX_ROWS",
    "MAX_REVISION",
]

MAGIC = b"CW02"
FORMAT_VERSION = 1
HEADER_SIZE = 64
FRAME_SIZE = 17
ENTRY_SIZE = 9
ROWDIR_SIZE = 16
NODEDIR_SIZE = 16
CHECKPOINT_SIZE = 12
MAX_ROWS = 65536
MAX_REVISION = 0xFFFFFFFF

_U32 = struct.Struct("<I")
_I32 = struct.Struct("<i")
_HEADER = struct.Struct("<4s5I5Q")
_ROWDIR = struct.Struct("<IIQ")
_NODEDIR = struct.Struct("<IIQ")
_ENTRY = struct.Struct("<IiB")
_CHECKPOINT = struct.Struct("<III")

_FLAG_HEAD0 = 0x01
_FLAG_HEAD1 = 0x02
_FLAG_CONFLICT = 0x80


# ---------------------------------------------------------------------------
# 打包
# ---------------------------------------------------------------------------

def _encode_key(row: int, head: int, rev: int, value: int) -> int:
    """把一帧压成按 (row, rev, head, value) 排序的 Python int。

    布局(高->低): row 17b | rev 32b | head 1b | value(u32 解释) 32b。
    """
    return (((((row << 32) | rev) << 1) | head) << 32) | (value & 0xFFFFFFFF)


def pack(chunks, append):
    """封装 CW02 字节流。

    参数:
        chunks: 产出 ``bytes``/``bytearray`` 的可迭代对象, 表示同一字节流的
            任意分片 (分片边界可落在帧内甚至头内)。
        append: 成品字节回调, 每段成品以 ``append(段字节)`` 交付。

    返回:
        ``(有效帧数, 坏帧数)``; 容器头非法 (魔数错/ N 越界) 或被截断时
        返 ``None`` 且不产生任何 ``append`` 调用。
        坏 CRC、非法头号/行号的完整帧以及非空短尾各计 1 个坏帧, 且不进入
        任何修订截面。
    """
    if not callable(append):
        raise TypeError("append 必须是可调用对象")

    it = iter(chunks)
    header_buf = bytearray()
    while len(header_buf) < 8:
        try:
            chunk = next(it)
        except StopIteration:
            return None  # 截断头: 零追加
        header_buf.extend(chunk)

    if bytes(header_buf[:4]) != MAGIC:
        return None
    n_rows = _U32.unpack_from(header_buf, 4)[0]
    if not 1 <= n_rows <= MAX_ROWS:
        return None

    pending = bytearray(header_buf[8:])
    del header_buf

    entries: list[int] = []
    valid = 0
    bad = 0

    while True:
        limit = (len(pending) // FRAME_SIZE) * FRAME_SIZE
        for off in range(0, limit, FRAME_SIZE):
            head = pending[off]
            row = _U32.unpack_from(pending, off + 1)[0]
            rev = _U32.unpack_from(pending, off + 5)[0]
            value = _I32.unpack_from(pending, off + 9)[0]
            crc = _U32.unpack_from(pending, off + 13)[0]
            if (
                head > 1
                or row >= n_rows
                or (zlib.crc32(pending[off:off + 13]) & 0xFFFFFFFF) != crc
            ):
                bad += 1
                continue
            valid += 1
            entries.append(_encode_key(row, head, rev, value))
        if limit:
            del pending[:limit]
        try:
            chunk = next(it)
        except StopIteration:
            break
        pending.extend(chunk)

    if pending:  # 非空短尾: 一帧坏帧
        bad += 1

    return _build_artifact(n_rows, valid, bad, entries, append)


def _build_artifact(n_rows, valid, bad, entries, append):
    """排序、归并分组并序列化成品 (临时盘落盘, 控制内存峰值)。"""
    entries.sort()

    leaves = 1 << (n_rows - 1).bit_length()       # 叶子数 (2 的幂)
    nnodes = 2 * leaves - 1

    nd_count = array("I", [0]) * nnodes           # 节点检查点数
    nd_off = array("Q", [0]) * nnodes             # 检查点段内字节偏移
    span = array("I", [0]) * nnodes               # 节点覆盖的真实行数

    rowdir = bytearray()                          # N * 16B
    cp_blob = array("I")                          # 当前层检查点 (rev,missing,conflict)

    tmpdir = tempfile.mkdtemp(prefix="dualwitness_")
    try:
        entries_path = os.path.join(tmpdir, "entries.bin")
        cp_path = os.path.join(tmpdir, "checkpoints.bin")

        # --- 逐行分组, 直接落条目与叶子检查点 -----------------------------
        i = 0
        total = len(entries)
        entries_len = 0
        flush_buf = bytearray()
        with open(entries_path, "wb") as ef:
            for row in range(n_rows):
                row_rel = entries_len
                first_rev = 0
                cnt = 0
                leaf_id = leaves - 1 + row
                nd_off[leaf_id] = len(cp_blob) * 4
                span[leaf_id] = 1  # 仅真实叶置 1; 补位虚拟叶保持 0

                while i < total and entries[i] >> 65 == row:
                    rev = (entries[i] >> 33) & 0xFFFFFFFF
                    bitmap = 0
                    values: list[int] = []
                    while (
                        i < total
                        and entries[i] >> 65 == row
                        and ((entries[i] >> 33) & 0xFFFFFFFF) == rev
                    ):
                        key = entries[i]
                        head = (key >> 32) & 1
                        low = key & 0xFFFFFFFF
                        value = low - 0x100000000 if low >= 0x80000000 else low
                        bitmap |= 1 << head
                        if value not in values:
                            values.append(value)
                        i += 1

                    conflict = len(values) > 1
                    flags = bitmap | (_FLAG_CONFLICT if conflict else 0)
                    flush_buf += _ENTRY.pack(
                        rev, 0 if conflict else values[0], flags
                    )
                    # 叶子检查点: (rev, missing=0, 当前是否分歧 0/1)
                    cp_blob.extend((rev, 0, 1 if conflict else 0))
                    cnt += 1
                    if cnt == 1:
                        first_rev = rev
                    if len(flush_buf) >= 1 << 20:
                        ef.write(flush_buf)
                        flush_buf.clear()

                if flush_buf:
                    ef.write(flush_buf)
                    flush_buf.clear()
                entries_len += cnt * ENTRY_SIZE
                rowdir += _ROWDIR.pack(cnt, first_rev, row_rel)
                nd_count[leaf_id] = cnt

        del entries  # 尽早释放最大的 Python 对象

        # --- 检查点树自叶子向根两两归并, 每层落临时盘 ---------------------
        section_pos = 0
        with open(cp_path, "wb") as cf:
            cf.write(cp_blob.tobytes())
            section_pos += len(cp_blob) * 4

            cur = cp_blob
            cur_base = 0  # 本层 nd_off(成品绝对偏移) 换算到 cur 下标的基准
            lo, hi = leaves - 1, 2 * leaves - 1
            while lo > 0:
                nxt = array("I")
                parent = (lo - 1) // 2
                pid = parent
                for k in range(lo, hi, 2):
                    ia = nd_off[k] // 4 - cur_base
                    ib = nd_off[k + 1] // 4 - cur_base
                    ea = ia + nd_count[k] * 3
                    eb = ib + nd_count[k + 1] * 3
                    sa = span[k]
                    sb = span[k + 1]
                    start = len(nxt)

                    # 两侧当前状态: 初始 (缺失=真实行宽, 分歧=0)
                    ma, ca = sa, 0
                    mb, cb = sb, 0
                    last_r = None
                    while ia < ea or ib < eb:
                        if ia < ea and (ib >= eb or cur[ia] < cur[ib]):
                            r = cur[ia]
                            ma, ca = cur[ia + 1], cur[ia + 2]
                            ia += 3
                        elif ib < eb and (ia >= ea or cur[ib] < cur[ia]):
                            r = cur[ib]
                            mb, cb = cur[ib + 1], cur[ib + 2]
                            ib += 3
                        else:
                            r = cur[ia]
                            ma, ca = cur[ia + 1], cur[ia + 2]
                            mb, cb = cur[ib + 1], cur[ib + 2]
                            ia += 3
                            ib += 3
                        if r != last_r:  # 同修订只发一个联合检查点
                            nxt.extend((r, ma + mb, ca + cb))
                            last_r = r

                    nd_off[pid] = section_pos + start * 4
                    nd_count[pid] = (len(nxt) - start) // 3
                    span[pid] = sa + sb
                    pid += 1

                cf.write(nxt.tobytes())
                section_pos += len(nxt) * 4
                cur = nxt
                cur_base = section_pos // 4  # 下一层下标基准 = 已落盘上层总长 / 4
                lo, hi = parent, parent + (hi - lo) // 2

        cp_len = section_pos

        # --- 节点目录 (保留到最后一段交付, 体积 ≤ 2MiB) -------------------
        nodedir = bytearray(nnodes * NODEDIR_SIZE)
        for nid in range(nnodes):
            _NODEDIR.pack_into(
                nodedir, nid * NODEDIR_SIZE, nd_count[nid], 0, nd_off[nid]
            )

        # --- 组装成品并经 append 交付 -------------------------------------
        rowdir_off = HEADER_SIZE
        entries_off = rowdir_off + len(rowdir)
        tree_off = entries_off + entries_len
        nodedir_off = tree_off + cp_len
        total_size = nodedir_off + len(nodedir)

        append(
            _HEADER.pack(
                MAGIC,
                FORMAT_VERSION,
                n_rows,
                valid,
                bad,
                0,  # 保留标志位
                rowdir_off,
                entries_off,
                tree_off,
                nodedir_off,
                total_size,
            )
        )
        append(bytes(rowdir))

        for path, size in ((entries_path, entries_len), (cp_path, cp_len)):
            with open(path, "rb") as f:
                remain = size
                while remain:
                    block = f.read(min(remain, 1 << 20))
                    if not block:
                        break
                    append(block)
                    remain -= len(block)

        append(bytes(nodedir))
        return valid, bad
    finally:
        for name in ("entries.bin", "checkpoints.bin"):
            path = os.path.join(tmpdir, name)
            try:
                os.remove(path)
            except OSError:
                pass
        try:
            os.rmdir(tmpdir)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 只读查询端: 仅依赖 read(offset, n) 回调, 不缓存任何条目到 Python 容器
# ---------------------------------------------------------------------------

def _read_header(read):
    h = read(0, HEADER_SIZE)
    if len(h) != HEADER_SIZE:
        raise ValueError("成品头不完整")
    fields = _HEADER.unpack(h)
    if fields[0] != MAGIC:
        raise ValueError("成品魔数不匹配")
    return dict(
        version=fields[1],
        n_rows=fields[2],
        valid=fields[3],
        bad=fields[4],
        rowdir_off=fields[6],
        entries_off=fields[7],
        tree_off=fields[8],
        nodedir_off=fields[9],
        total_size=fields[10],
    )


def _bsearch(read, base, count, size, v):
    """在 base 起的定长记录数组里二分最后一个 u32 首字段 <= v 的序号; 无则 -1。"""
    lo, hi = 0, count
    while lo < hi:
        mid = (lo + hi) >> 1
        rec = read(base + mid * size, size)
        key = _U32.unpack_from(rec, 0)[0]
        if key <= v:
            lo = mid + 1
        else:
            hi = mid
    return lo - 1


def make_read(source):
    """把 bytes/bytearray/mmap/memoryview 或回调统一为 read(offset, n)。"""
    if callable(source):
        return source
    if not (hasattr(source, "__getitem__") and hasattr(source, "__len__")):
        raise TypeError("source 必须是字节序列或 read(offset, n) 回调")

    def _read(offset, n):
        return bytes(source[offset:offset + n])

    return _read


def row(source, i, v):
    """查行 i 截至修订 v 的最高有效修订。

    返回 ``(修订号, 读值, 见证头位图)``:
      * 同修订同值合并; 同修订异值 (含同一头发两种值) 为分歧, 读值为 None;
      * 截至 v 无任何有效记录返 ``(-1, None, 0)``;
      * 位图 bit0/bit1 对应 0/1 号头。
    """
    read = make_read(source)
    meta = _read_header(read)
    n_rows = meta["n_rows"]
    if not isinstance(i, int) or isinstance(i, bool) \
            or not isinstance(v, int) or isinstance(v, bool):
        raise ValueError("行号与修订号必须为整数")
    if not 0 <= i < n_rows:
        raise ValueError("行号越界")
    if not 0 <= v <= MAX_REVISION:
        raise ValueError("修订号超出 u32 范围")

    rec = read(meta["rowdir_off"] + i * ROWDIR_SIZE, ROWDIR_SIZE)
    count, first_rev, rel = _ROWDIR.unpack(rec)
    if count == 0 or first_rev > v:
        return -1, None, 0

    idx = _bsearch(read, meta["entries_off"] + rel, count, ENTRY_SIZE, v)
    if idx < 0:
        return -1, None, 0
    rev, value, flags = _ENTRY.unpack(
        read(meta["entries_off"] + rel + idx * ENTRY_SIZE, ENTRY_SIZE)
    )
    bitmap = flags & (_FLAG_HEAD0 | _FLAG_HEAD1)
    if flags & _FLAG_CONFLICT:
        return rev, None, bitmap
    return rev, value, bitmap


def _node_stats(read, meta, nid, v):
    """节点 nid 截至 v 的 (缺行数, 分歧行数)。

    节点没有检查点或 v 早于其首个修订时返 None, 由调用方按真实行宽计缺失。
    叶子的检查点缺失恒为 0 (该行有值), 分歧位标记冲突版本。
    """
    rec = read(meta["nodedir_off"] + nid * NODEDIR_SIZE, NODEDIR_SIZE)
    count, _zero, off = _NODEDIR.unpack(rec)
    if count == 0:
        return None
    idx = _bsearch(read, meta["tree_off"] + off, count, CHECKPOINT_SIZE, v)
    if idx < 0:
        return None
    rev, missing, conflict = _CHECKPOINT.unpack(
        read(meta["tree_off"] + off + idx * CHECKPOINT_SIZE, CHECKPOINT_SIZE)
    )
    return missing, conflict


def _leaf_status(read, meta, row, v):
    """真实单行截至 v: 0=有值无分歧, 1=缺失, 2=分歧。"""
    rec = read(meta["rowdir_off"] + row * ROWDIR_SIZE, ROWDIR_SIZE)
    count, first_rev, rel = _ROWDIR.unpack(rec)
    if count == 0 or first_rev > v:
        return 1
    idx = _bsearch(read, meta["entries_off"] + rel, count, ENTRY_SIZE, v)
    if idx < 0:
        return 1
    flags = _ENTRY.unpack(
        read(meta["entries_off"] + rel + idx * ENTRY_SIZE, ENTRY_SIZE)
    )[2]
    return 2 if flags & _FLAG_CONFLICT else 0


def summary(source, l, r, v):
    """返回行区间 ``[l, r)`` 截至修订 v 的 ``(缺行数, 分歧行数)``。

    自顶向下分解区间: 被完整覆盖的内部节点直接取聚合检查点 (每次二分仅
    少量定长读), 只有边界上的部分覆盖节点会下钻, 末端至多两行走行目录。
    """
    read = make_read(source)
    meta = _read_header(read)
    n_rows = meta["n_rows"]
    if not all(isinstance(x, int) and not isinstance(x, bool) for x in (l, r, v)):
        raise ValueError("参数必须为整数")
    if not 0 <= l <= r <= n_rows:
        raise ValueError("区间越界或 l > r")
    if not 0 <= v <= MAX_REVISION:
        raise ValueError("修订号超出 u32 范围")
    if l == r:
        return 0, 0

    leaves = 1 << (n_rows - 1).bit_length()
    missing = 0
    conflict = 0
    stack = [(0, 0, leaves)]  # (节点 id, 起始行, 跨度=2 的幂)

    while stack:
        nid, start, size = stack.pop()
        end = start + size
        if end <= l or start >= r:
            continue

        if l <= start and end <= r and start < n_rows:
            # 完整覆盖 (补位虚拟行 start>=n_rows 不会进入此分支)
            real_span = min(end, n_rows) - start
            stats = _node_stats(read, meta, nid, v)
            if stats is None:
                missing += real_span  # 整节点在 v 之前无任何修订
            else:
                missing += stats[0]
                conflict += stats[1]
            continue

        if size == 1:
            if start < n_rows and l <= start < r:
                status = _leaf_status(read, meta, start, v)
                if status == 1:
                    missing += 1
                elif status == 2:
                    conflict += 1
            continue

        half = size >> 1
        stack.append((2 * nid + 2, start + half, half))
        stack.append((2 * nid + 1, start, half))

    return missing, conflict


class Artifact:
    """成品句柄: 持有一个 read 回调, 提供 row/summary/read。"""

    def __init__(self, source):
        self._read = make_read(source)
        self._meta = _read_header(self._read)

    @property
    def n_rows(self):
        return self._meta["n_rows"]

    @property
    def valid_frames(self):
        return self._meta["valid"]

    @property
    def bad_frames(self):
        return self._meta["bad"]

    @property
    def size(self):
        return self._meta["total_size"]

    def read(self, offset, n):
        """按成品取字节; offset/n 越界抛 ValueError。"""
        if not isinstance(offset, int) or not isinstance(n, int) \
                or isinstance(offset, bool) or isinstance(n, bool):
            raise ValueError("offset/n 必须为整数")
        if offset < 0 or n < 0 or offset + n > self._meta["total_size"]:
            raise ValueError("读取区间越界")
        return self._read(offset, n)

    def row(self, i, v):
        return row(self._read, i, v)

    def summary(self, l, r, v):
        return summary(self._read, l, r, v)


def open_artifact(source):
    """打开成品 (字节序列、mmap 或 read 回调), 返回 :class:`Artifact`。"""
    return Artifact(source)
