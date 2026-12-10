# dualwitness — 双校准头历史见证离线核对

试验站离线核对两台校准头 (头 0 / 头 1) 的历史见证。把 CW02 小端字节流
(可乱序、重复、分片到达) 用 `pack` 封装成不可变"成品", 之后外部仅凭一个
`read(offset, n)` 取字节回调, 就能用 `row` / `summary` 反复、独立地查询
任意历史修订截面。坏 CRC、非法头号/行号、非空短尾一律拒入且计入坏帧;
同一字节流无论如何分片, 成品逐字节一致。

## 接口

```python
from dualwitness import pack, row, summary, open_artifact

# 1) 封装: chunks 是同一 CW02 字节流的任意分片; append 逐段接收成品
valid, bad = pack(chunks, append)          # 非法/截断容器头 -> None 且零追加

# 2) 外部持有成品字节, 自建 read 回调后冷查 (无状态、可反复调用)
def read(offset, n): return artifact_bytes[offset:offset+n]
rev, value, bitmap = row(read, i, v)       # 无记录 (-1, None, 0); 分歧 value=None
missing, conflict = summary(read, l, r, v)

art = open_artifact(artifact_bytes)        # 也可直接用句柄
art.row(i, v); art.summary(l, r, v); art.read(offset, n)
```

语义要点:

* 同 (行, 修订) 同值的多帧合并, 位图 bit0/bit1 标记见证头;
* 同 (行, 修订) 出现异值即分歧 (同一个头发两种值也算), 读值返 `None`;
* `row` 返截至修订 v 的**最高**有效修订; 已被较晚修订确认的行, 其旧修订
  截面仍保留当时的分歧;
* 行号越界、修订号超出 u32、区间非法时抛 `ValueError`。

成品二进制格式见 [`FORMAT.md`](FORMAT.md)。

## 目录

| 路径 | 作用 |
|------|------|
| `dualwitness/__init__.py` | 库: `pack` / `row` / `summary` / `open_artifact` |
| `tools/gen_seed602.py` | 种子 602 原卷与 1MiB 分片生成器 (独立于库) |
| `tools/verify_seed602.py` | 端到端核验 (独立 oracle、tracemalloc、冷读计量) |
| `tools/demo_seed602.py` | 演示: 受控拒绝 + 合法解码 + 真实冷查结果 |
| `tests/smoke_test.py` | 手工小用例冒烟测试 |
| `tests/diff_test.py` | 300 组随机差异测试 (独立暴力模型对照) |
| `data/` | 预建原卷、分片、成品、核验报告 (生成物) |

## 运行

```bash
python3 -B tools/verify_seed602.py   # 核验, 失败时非零退出
python3 -B tools/demo_seed602.py     # 演示
python3 -B tests/smoke_test.py       # 需 PYTHONPATH=.
python3 -B tests/diff_test.py
```

核验覆盖的硬指标: 任意单次冷查实际请求读取总量 ≤ 32KiB、成品 ≤ 96MiB、
`pack` 内 tracemalloc 增量峰值 ≤ 48MiB (原卷/分片/成品接收缓冲不计入)、
坏帧与旧修订分歧如实上报。
