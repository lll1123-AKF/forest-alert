# -*- coding: utf-8 -*-
"""提取 GFW 火致林损基准数据（UMD/GLAD GeoTIFF）。

数据源：https://glad.umd.edu/dataset/Fire_GFL/
  - SEA-AUS 分幅覆盖东南亚（含云南）+ 澳洲
  - 像元编码：0=无数据 1=非火灾扰动 2/3/4=火致林损低/中/高置信度

## 为什么需要断点续传

实测 GLAD 服务器对总带宽有限制（约 1.9 KB/s 单线程），
读云南全域（44000~120000 行，约 39MB）需要 **约 38 分钟**。
中途网络抖动会中断，所以已读的行必须落盘，重跑时直接跳过。

## 用法

```bash
# 提取云南全域（首次约 40 分钟，之后秒开）
python scripts/extract_fire_loss.py --bbox 97.5 21.0 106.2 29.0

# 缩小范围快速验证
python scripts/extract_fire_loss.py --bbox 100 24 104 27

# 指定抽样步长（减小读取量）
python scripts/extract_fire_loss.py --bbox 97.5 21.0 106.2 29.0 --step 3
```
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from pathlib import Path

# 境外科研站点直连更快更稳（实测走代理反而慢且频繁失败）
for _k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
    os.environ.pop(_k, None)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from forest_alert.geo.fire_loss import (  # noqa: E402
    FIRE_VALUES,
    TILE_FILES,
    VALUE_MEANING,
    FireLossGrid,
)

ROOT = Path(__file__).resolve().parents[1]
CACHE_DIR = ROOT / "data" / "groundtruth"


def main() -> int:
    parser = argparse.ArgumentParser(description="提取 GFW 火致林损基准像元")
    parser.add_argument("--bbox", nargs=4, type=float, metavar=("W", "S", "E", "N"),
                        default=[97.5, 21.0, 106.2, 29.0], help="区域外接矩形")
    parser.add_argument("--tile", default="SEA-AUS", choices=list(TILE_FILES))
    parser.add_argument("--annual", action="store_true", help="取损失年份而非置信度分级")
    parser.add_argument("--step", type=int, default=1, help="行抽样步长")
    parser.add_argument("--out", help="输出 CSV 路径")
    parser.add_argument("--resume", action="store_true",
                        help="从已有的 .partial 文件续读")
    args = parser.parse_args()

    bbox = tuple(args.bbox)
    print(f"分幅 {args.tile}　区域 {bbox}　步长 {args.step}")
    print()

    t0 = time.time()
    grid = FireLossGrid(args.tile, annual=args.annual, timeout=90)
    print(f"打开耗时 {time.time() - t0:.1f}s")

    rps = grid.rows_per_strip
    n_strips = len(grid.strip_offsets)
    print(f"RowsPerStrip={rps}　条带数={n_strips:,}")
    if rps != 1:
        print("✗ 该文件不是每条带一行，本脚本的快速定位不适用")
        return 1

    # 计算目标行范围
    col0, row0 = grid.tiff.lonlat_to_pixel(bbox[0], bbox[3])
    col1, row1 = grid.tiff.lonlat_to_pixel(bbox[2], bbox[1])
    col0, col1 = sorted((col0, col1))
    row0, row1 = sorted((row0, row1))
    col0 = max(0, col0)
    row0 = max(0, row0)
    col1 = min(grid.tiff.width, col1)
    row1 = min(grid.tiff.height, row1)

    width = col1 - col0
    total_rows = row1 - row0
    print(f"像元窗口：列 {col0}~{col1}（宽 {width:,}）　行 {row0}~{row1}（{total_rows:,}）")

    # 估算读取量
    avg_bytes = sum(grid.strip_counts) / max(len(grid.strip_counts), 1)
    est_mb = total_rows * avg_bytes / 1048576
    print(f"预估读取 {est_mb:.1f} MB（按实测速率约需 {est_mb / 39 * 38:.0f} 分钟）")

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    suffix = "_annual" if args.annual else ""
    out_path = Path(args.out) if args.out else (
        CACHE_DIR / f"glad_fire_loss_{args.tile}{suffix}.csv")
    partial_path = out_path.with_suffix(".partial.csv")

    # 断点续传：已读的行记录在 partial 文件里
    done_rows: set[int] = set()
    fh = None
    writer = None
    if partial_path.exists() and args.resume:
        with partial_path.open("r", encoding="utf-8", newline="") as rf:
            reader = csv.reader(rf)
            header = next(reader, None)
            if header:
                for rec in reader:
                    if len(rec) >= 4:
                        done_rows.add(int(rec[3]))
        print(f"续读：已记录 {len(done_rows):,} 行")

    mode = "a" if (partial_path.exists() and args.resume) else "w"
    fh = partial_path.open(mode, encoding="utf-8", newline="")
    writer = csv.writer(fh)
    if mode == "w":
        writer.writerow(["lat", "lon", "value", "src_row", "source"])

    from collections import Counter
    dist: Counter = Counter()
    nonzero = 0
    fire_count = 0

    scale = grid.tiff.pixel_scale[0]
    file_bbox = grid.tiff.geo_bbox()
    origin_lon = file_bbox[0]
    origin_lat = file_bbox[3]

    print()
    print("开始读取…", flush=True)
    t1 = time.time()
    BATCH = 200
    processed = 0

    try:
        for r0 in range(row0, row1, BATCH * args.step):
            r1 = min(r0 + BATCH * args.step, row1)
            rows = grid.read_rows(r0, r1 - r0)

            for i, row_values in enumerate(rows):
                src_row = r0 + i
                if src_row in done_rows:
                    continue
                for c in range(0, width, args.step):
                    if c >= len(row_values):
                        break
                    value = row_values[c]
                    dist[value] += 1
                    if value == 0:
                        continue
                    nonzero += 1
                    if value in FIRE_VALUES:
                        fire_count += 1
                    lat = origin_lat - src_row * scale
                    lon = origin_lon + (col0 + c) * scale
                    writer.writerow([f"{lat:.6f}", f"{lon:.6f}", value, src_row,
                                     "GLAD_UMD_fire_forest_loss"])

            processed += len(rows)
            if processed % (BATCH * 5) == 0:
                fh.flush()
                elapsed = time.time() - t1
                rate = processed / max(elapsed, 0.001)
                remain = (total_rows - processed) / max(rate, 0.001)
                print(f"  {processed:,}/{total_rows:,} 行　"
                      f"{elapsed:.0f}s 已用　剩余约 {remain / 60:.1f} 分钟",
                      flush=True)
    except KeyboardInterrupt:
        print("\n已中断，已读数据保留在 partial 文件中")
        fh.close()
        print(f"  {partial_path}")
        print("  重跑时加 --resume 继续")
        return 130
    except Exception as exc:  # noqa: BLE001
        print(f"\n读取出错：{type(exc).__name__}: {exc}")
        fh.flush()
        fh.close()
        print(f"  已读数据保留在 {partial_path}")
        print("  重跑时加 --resume 继续")
        return 1

    fh.close()

    elapsed = time.time() - t1
    print()
    print(f"✓ 读取完成：{processed:,} 行，耗时 {elapsed / 60:.1f} 分钟")
    print(f"  像元统计：")
    for value, count in sorted(dist.items()):
        meaning = VALUE_MEANING.get(value, "（未知）")
        print(f"    {value}: {count:>12,}　{meaning}")
    print(f"  非零像元 {nonzero:,}　其中火致林损 {fire_count:,}")

    # 输出汇总
    summary = {
        "tile": args.tile,
        "bbox": list(bbox),
        "annual": args.annual,
        "step": args.step,
        "pixel_window": {"col": [col0, col1], "row": [row0, row1]},
        "rows_processed": processed,
        "value_distribution": {str(k): v for k, v in sorted(dist.items())},
        "nonzero": nonzero,
        "fire_pixels": fire_count,
        "elapsed_sec": round(elapsed, 1),
        "source": "GLAD_UMD_fire_forest_loss_2001-25",
        "citation": ("Tyukavina et al. 2022, Global trends of forest loss due to fire, "
                     "Frontiers in Remote Sensing 3:825190"),
    }
    summary_path = out_path.with_suffix(".summary.json")
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                            encoding="utf-8")

    print()
    print(f"✓ 原始数据 → {out_path}")
    print(f"✓ 汇总信息 → {summary_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
