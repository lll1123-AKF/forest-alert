# -*- coding: utf-8 -*-
"""GLAD 火致林损 GeoTIFF 的按行直接读取（基于偏移表二分定位）。

## 为什么不用逐条带读

实测 SEA-AUS 分幅：
    尺寸      476000 x 352000 像元
    RowsPerStrip = 1     ← 每条带只有 1 行
    条带数    352,000

如果按条带逐个请求，就是 35 万次 HTTP 往返 —— 实测 15 分钟读不完 300 行。

## 关键观察：条带在文件中严格按行顺序连续排列

偏移表相邻差值实测为 1217~1224 字节（即每行 LZW 压缩后的长度），
**没有空洞**。因此：

    要读第 N 行 → 直接用偏移表第 N 项定位
    要读连续多行 → 取 offset[N] 到 offset[N+M] 的一段连续字节

一次 Range 请求就能拿到任意多行，不需要按条带合并。

## 前提

本模块假设 RowsPerStrip == 1（即每条带一行）。
用 `assert_strip_per_row()` 在使用前检查，不满足就报错退出，
避免静默读出错位的数据。
"""

from __future__ import annotations

import bisect
import struct
from pathlib import Path
from typing import Optional

from .remote_tiff import RemoteTiff

# 官方数据源
BASE_URL = "https://glad.umd.edu/users/Alexandra/Fire_GFL_data/2001-25"

# 分幅文件（实测目录页只有这 5 个，亚洲并入 SEA-AUS）
TILE_FILES = {
    "AFR": "AFR_fire_forest_loss_2001-25.tif",
    "EUR": "EUR_fire_forest_loss_2001-25.tif",
    "LAM": "LAM_fire_forest_loss_2001-25.tif",
    "NAM": "NAM_fire_forest_loss_2001-25.tif",
    "SEA-AUS": "SEA-AUS_fire_forest_loss_2001-25.tif",
}

# 像元编码（非 annual 文件）
VALUE_MEANING = {
    0: "无数据",
    1: "非火灾成因的其他扰动",
    2: "火致林损·低置信度",
    3: "火致林损·中置信度",
    4: "火致林损·高置信度",
    5: "非洲全部火致林损",
}

# 火灾致林损的像元值（用于筛出真正的火情区域）
FIRE_VALUES = (2, 3, 4, 5)


class FireLossGrid:
    """火致林损栅格的按行读取器。

    ## 性能约束（实测）

    GLAD 服务器对**单连接**极慢，但**并发有效**：

    | 策略 | 实测 |
    |---|---|
    | 64KB 块 · 单线程 | 1.9 KB/s（324s 读 500 行） |
    | 64KB 块 · 8 线程 | **17.6 KB/s**（512KB 用 29s，全部成功） |
    | 8MB 单块 | 服务器中途掐断，只收到 184 KB |
    | 32MB 单块 | 收到 0 字节 |

    **结论：64KB 小块 + 多线程并发**。按 8 线程 17.6 KB/s 估算，
    读云南全域（44000~76000 行，约 39MB）需要 **约 38 分钟**。

    首次打开文件（读 352K 项的偏移表）需要 **约 570 秒**，
    但元数据已缓存到 `%TEMP%/remote_tiff_cache/`，之后秒开。

    每行的 LZW 解码耗时可忽略（20 行含解码不到 1 秒）。
    """

    def __init__(self, tile: str = "SEA-AUS", annual: bool = False,
                 timeout: int = 120, cache_dir: Optional[str] = None,
                 workers: int = 8) -> None:
        if tile not in TILE_FILES:
            raise ValueError(f"未知分幅 {tile}，可选：{list(TILE_FILES)}")

        self.tile = tile
        self.annual = annual
        self.workers = workers
        filename = TILE_FILES[tile]
        if annual:
            filename = filename.replace(".tif", "_annual.tif")
        self.url = f"{BASE_URL}/{filename}"

        self.tiff = RemoteTiff(self.url, timeout=timeout, cache_dir=cache_dir)
        self._strip_offsets: Optional[list[int]] = None
        self._strip_counts: Optional[list[int]] = None
        self._decoded_cache: dict[int, list[int]] = {}

    # ---------- 偏移表 ----------

    @property
    def strip_offsets(self) -> list[int]:
        if self._strip_offsets is None:
            self._strip_offsets = [int(v) for v in self.tiff.tags.get(273, ())]
        return self._strip_offsets

    @property
    def strip_counts(self) -> list[int]:
        if self._strip_counts is None:
            self._strip_counts = [int(v) for v in self.tiff.tags.get(279, ())]
        return self._strip_counts

    @property
    def rows_per_strip(self) -> int:
        return int(self.tiff.tags.get(278, (1,))[0])

    def assert_strip_per_row(self) -> None:
        """确认 RowsPerStrip == 1。本模块的快速定位依赖这个前提。"""
        rps = self.rows_per_strip
        if rps != 1:
            raise NotImplementedError(
                f"本模块假设 RowsPerStrip == 1，实际为 {rps}。"
                f"请改用 RemoteTiff.read_window 的通用路径。"
            )

    # ---------- 读取 ----------

    def read_rows(self, row_start: int, row_count: int) -> list[list[int]]:
        """读取连续的行，返回每行的像元值列表。

        利用条带连续性：一次 Range 请求读 offset[row_start] 起的一段，
        再按每条带的长度在本地切分。
        """
        self.assert_strip_per_row()

        offsets = self.strip_offsets
        counts = self.strip_counts
        if not offsets:
            raise IOError("偏移表为空")

        row_start = max(0, row_start)
        row_end = min(self.tiff.height, row_start + row_count)
        if row_end <= row_start:
            return []

        # 已经解码过的行直接复用
        result: list[list[int]] = []
        pending: list[int] = []

        for row in range(row_start, row_end):
            if row in self._decoded_cache:
                result.append(self._decoded_cache[row])
            else:
                result.append([])   # 占位，稍后填
                pending.append(row)

        if pending:
            # 合并成连续区间（条带严格按行顺序连续）
            first = pending[0]
            last = pending[-1]
            byte_start = offsets[first]
            byte_end = offsets[last] + counts[last]

            # 并行读取：单线程只有 1.9 KB/s，8 线程能到 17.6 KB/s
            blob = self.tiff.read_parallel(byte_start, byte_end - byte_start,
                                            workers=self.workers)
            base = byte_start

            for row in pending:
                rel = offsets[row] - base
                size = counts[row]
                raw = blob[rel:rel + size]
                if len(raw) < size:
                    raise IOError(f"第 {row} 行数据不完整（{len(raw)}/{size}）")
                decoded = self.tiff._lzw_decode(raw)
                self._decoded_cache[row] = decoded
                result[row - row_start] = decoded

        return result

    def read_region(self, bbox: tuple[float, float, float, float],
                    step: int = 1) -> tuple[list[tuple[float, float, int]], dict]:
        """读取 bbox 范围内的所有非零像元。

        返回 (像元列表, 统计信息)。
        像元元素为 (lat, lon, value)。
        """
        lon_min, lat_min, lon_max, lat_max = bbox

        col0, row0 = self.tiff.lonlat_to_pixel(lon_min, lat_max)
        col1, row1 = self.tiff.lonlat_to_pixel(lon_max, lat_min)
        col0, col1 = sorted((col0, col1))
        row0, row1 = sorted((row0, row1))
        col0 = max(0, col0)
        row0 = max(0, row0)
        col1 = min(self.tiff.width, col1)
        row1 = min(self.tiff.height, row1)

        width = col1 - col0
        height = row1 - row0

        scale = self.tiff.pixel_scale[0]
        file_bbox = self.tiff.geo_bbox()
        origin_lon = file_bbox[0]
        origin_lat = file_bbox[3]

        print(f"  像元窗口：列 {col0}~{col1}  行 {row0}~{row1}"
              f"  = {width} x {height}")
        if step > 1:
            print(f"  抽样步长 {step}")

        pixels: list[tuple[float, float, int]] = []
        from collections import Counter
        dist: Counter = Counter()

        # 每次读一批行，避免一次请求过大
        BATCH = 2000
        for r0 in range(row0, row1, BATCH * step):
            r1 = min(r0 + BATCH * step, row1)
            rows = self.read_rows(r0, r1 - r0)
            for i, row_values in enumerate(rows):
                src_row = r0 + i
                for c in range(0, width, step):
                    if c >= len(row_values):
                        continue
                    value = row_values[c]
                    dist[value] += 1
                    if value == 0:
                        continue
                    lat = origin_lat - src_row * scale
                    lon = origin_lon + (col0 + c) * scale
                    pixels.append((lat, lon, value))
                if len(pixels) > 500_000:
                    print(f"    已收集 {len(pixels):,} 个像元（提前截断）")
                    break

        stats = {
            "width": width, "height": height,
            "value_distribution": dict(sorted(dist.items())),
            "nonzero": sum(v for k, v in dist.items() if k != 0),
            "fire_pixels": sum(v for k, v in dist.items() if k in FIRE_VALUES),
        }
        return pixels, stats

    def close(self) -> None:
        self.tiff.close()
