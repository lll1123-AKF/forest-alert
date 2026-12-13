# -*- coding: utf-8 -*-
"""从 UMD/GLAD 火致林损 GeoTIFF 中提取指定区域的像元，作为验证基准。

数据源：https://glad.umd.edu/dataset/Fire_GFL/
  - SEA-AUS 分幅覆盖东南亚（含云南）+ 澳洲
  - 非 annual 文件的像元编码：0=无数据 1=非火灾扰动 2/3/4=火致林损(低/中/高置信度)

为什么用 Range 远程读取而不是整文件下载：
  - 分幅文件 640MB，全下对课程项目不合理
  - 服务端支持 HTTP Range（206），可以只读需要的条带

用法：
    python scripts/extract_fire_loss.py --bbox 97.5 21.0 106.2 29.0
    python scripts/extract_fire_loss.py --bbox 97.5 21.0 106.2 29.0 --annual
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from forest_alert.geo.remote_tiff import RemoteTiff  # noqa: E402

BASE = "https://glad.umd.edu/users/Alexandra/Fire_GFL_data/2001-25"

# 分幅文件（实测只有这 5 个，亚洲并入 SEA-AUS）
TILES = {
    "AFR": "AFR_fire_forest_loss_2001-25.tif",
    "EUR": "EUR_fire_forest_loss_2001-25.tif",
    "LAM": "LAM_fire_forest_loss_2001-25.tif",
    "NAM": "NAM_fire_forest_loss_2001-25.tif",
    "SEA-AUS": "SEA-AUS_fire_forest_loss_2001-25.tif",
}


def pick_tile(bbox: tuple[float, float, float, float]) -> str:
    """选出与 bbox 有交集的分幅。"""
    lon_min, lat_min, lon_max, lat_max = bbox
    best = None
    best_area = 0.0
    for name in TILES:
        # 各分幅的大致范围（按 GLAD 区域划分）
        approx = {
            "AFR": (-20, -40, 55, 40),
            "EUR": (-25, 30, 60, 75),
            "LAM": (-120, -60, -30, 35),
            "NAM": (-170, 5, -50, 75),
            "SEA-AUS": (60, -50, 185, 45),
        }[name]
        w, s, e, n = approx
        ox = max(0.0, min(lon_max, e) - max(lon_min, w))
        oy = max(0.0, min(lat_max, n) - max(lat_min, s))
        area = ox * oy
        if area > best_area:
            best_area = area
            best = name
    return best or "SEA-AUS"


def main() -> int:
    parser = argparse.ArgumentParser(description="提取 GFW 火致林损基准像元")
    parser.add_argument("--bbox", nargs=4, type=float, metavar=("W", "S", "E", "N"),
                        default=[97.5, 21.0, 106.2, 29.0], help="区域外接矩形")
    parser.add_argument("--annual", action="store_true",
                        help="取损失年份（annual 文件）而非置信度分级")
    parser.add_argument("--tile", help="强制指定分幅")
    parser.add_argument("--out", help="输出 CSV 路径")
    parser.add_argument("--max-pixels", type=int, default=4_000_000,
                        help="最多处理的像元数（超出则等距抽样）")
    args = parser.parse_args()

    bbox = tuple(args.bbox)
    tile = args.tile or pick_tile(bbox)

    suffix = "_annual" if args.annual else ""
    url = f"{BASE}/{TILES[tile]}"
    if args.annual:
        url = url.replace(".tif", "_annual.tif")

    print(f"分幅：{tile}　区域：{bbox}")
    print(f"文件：{url.split('/')[-1]}")
    print()

    t0 = time.time()
    print("打开远程 GeoTIFF（首次读取元数据，服务器较慢需耐心）…", flush=True)
    try:
        tiff = RemoteTiff(url, timeout=90)
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 打开失败：{type(exc).__name__}: {exc}")
        return 1

    file_bbox = tiff.geo_bbox()
    print(f"  耗时 {time.time() - t0:.0f}s")
    print(f"  尺寸 {tiff.width} x {tiff.height}　压缩 {tiff.tags.get(259)}"
          f"　布局 {'tiled' if tiff.is_tiled else 'stripped'}")
    print(f"  文件范围 {file_bbox}")
    print(f"  像元尺度 {tiff.pixel_scale[0]:.6f} 度")

    if file_bbox is None:
        print("✗ 文件没有地理参考信息")
        return 1

    # 计算目标窗口
    col0, row0 = tiff.lonlat_to_pixel(bbox[0], bbox[3])
    col1, row1 = tiff.lonlat_to_pixel(bbox[2], bbox[1])
    col0, col1 = sorted((col0, col1))
    row0, row1 = sorted((row0, row1))
    col0 = max(0, col0)
    row0 = max(0, row0)
    col1 = min(tiff.width, col1)
    row1 = min(tiff.height, row1)

    w = col1 - col0
    h = row1 - row0
    total = w * h
    print()
    print(f"目标窗口：列 {col0}~{col1}　行 {row0}~{row1}　= {w} x {h} 像元"
          f"（{total:,}）")

    # 超出上限则等距抽样，避免读太多数据
    step = 1
    if total > args.max_pixels:
        step = int((total / args.max_pixels) ** 0.5) + 1
        w = w // step
        h = h // step
        print(f"  像元过多，按步长 {step} 抽样 → {w} x {h} = {w * h:,}")

    print()
    print("读取像元…（按条带拉取并 LZW 解码，耗时取决于网络）", flush=True)
    t1 = time.time()
    rows = []
    try:
        for r in range(h):
            data = tiff.read_window(col0 + r * step, row0, w * step, 1)
            # read_window 是按行读的，这里取需要的抽样列
            for c in range(w):
                idx = c * step
                if idx < len(data[0]):
                    value = data[0][idx]
                    if value != 0:
                        rows.append((r, c, value))
            if (r + 1) % 50 == 0:
                print(f"  已读 {r + 1}/{h} 行，命中 {len(rows):,} 个非零像元"
                      f"（{time.time() - t1:.0f}s）", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 读取中断：{type(exc).__name__}: {exc}")
        print(f"  已读到 {len(rows)} 个像元，仍会写出部分结果")

    print()
    print(f"✓ 读取完成，耗时 {time.time() - t1:.0f}s")

    if not rows:
        print("  该区域没有非零像元")
        return 0

    # 统计
    from collections import Counter
    dist = Counter(v for _, _, v in rows)
    print(f"  非零像元 {len(rows):,} 个")
    print(f"  值分布：{dict(sorted(dist.items()))}")

    if args.annual:
        label = {"年份编码": "值为损失年份（2001-2025）"}
    else:
        label = {
            1: "非火灾扰动", 2: "火致林损·低置信", 3: "火致林损·中置信",
            4: "火致林损·高置信", 5: "非洲全部火致",
        }
    for value, count in sorted(dist.items()):
        name = label.get(value, "（未知）")
        print(f"    {value}: {count:>8,}  {name}")

    # 输出 CSV
    out_path = Path(args.out) if args.out else (
        Path(__file__).resolve().parents[1] / "data" / "groundtruth" /
        ("gfw_fire_loss_annual.csv" if args.annual else "gfw_fire_loss.csv")
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)

    scale = tiff.pixel_scale[0]
    origin_lon = file_bbox[0]
    origin_lat = file_bbox[3]

    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["lat", "lon", "value", "source", "tile"])
        for r, c, value in rows:
            lat = origin_lat - (row0 + r * step) * scale
            lon = origin_lon + (col0 + c * step) * scale
            writer.writerow([f"{lat:.6f}", f"{lon:.6f}", value,
                             "GLAD_UMD_fire_forest_loss", tile])

    print()
    print(f"✓ 已保存 {len(rows):,} 个像元 → {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
