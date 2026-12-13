# -*- coding: utf-8 -*-
"""远程读取 BigTIFF（通过 HTTP Range），只拉取需要的字节。

为什么不用 GDAL / rasterio：
  - 那两个库在 Windows 上安装容易失败（需编译或找 wheel）
  - 本项目只需要"读几个标签 + 取一个矩形窗口的像元值"
  - 手写 Range 读取约 200 行，零依赖，且能在任何装了 Python 的机器上跑

原理：
  GeoTIFF 的结构是「文件头 → IFD（目录）→ 像元数据 → 偏移表 → 像元数据」。
  BigTIFF 的偏移是 64 位（8 字节），Classic 是 32 位（4 字节）。
  通过两次 Range 请求（读头、读 IFD）就能拿到全部标签，
  之后按需读取对应偏移表的片段即可取到指定窗口的像元值。
"""

from __future__ import annotations

import struct
import urllib.request
from typing import Any, BinaryIO, Optional

# GeoTIFF 标签号
TAG_IMAGE_WIDTH = 256
TAG_IMAGE_LENGTH = 257
TAG_BITS_PER_SAMPLE = 258
TAG_COMPRESSION = 259
TAG_SAMPLE_FORMAT = 339
TAG_STRIP_OFFSETS = 273
TAG_STRIP_BYTE_COUNTS = 279
TAG_ROWS_PER_STRIP = 278
TAG_TILE_WIDTH = 322
TAG_TILE_LENGTH = 323
TAG_TILE_OFFSETS = 324
TAG_TILE_BYTE_COUNTS = 325

# GeoTIFF 里的地理标签
TAG_MODEL_PIXEL_SCALE = 33550
TAG_MODEL_TIEPOINT = 33922
TAG_MODEL_TRANSFORMATION = 34264
TAG_GEO_KEY_DIRECTORY = 34735
TAG_GEO_DOUBLE_PARAMS = 34736
TAG_GEO_ASCII_PARAMS = 34737

# TIFF 字段类型与其字节长度
TYPE_SIZES = {
    1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8,
    11: 4, 12: 8, 16: 8, 17: 8, 18: 8,
}
TYPE_FMT = {
    1: "B", 2: "c", 3: "H", 4: "I", 5: "II", 6: "b", 7: "B", 8: "h",
    9: "i", 10: "ii", 11: "f", 12: "d", 16: "Q", 17: "q", 18: "Q",
}


class RemoteTiff:
    """支持 HTTP Range 的远程 TIFF/BigTIFF 读取器。"""

    def __init__(self, url: str, timeout: int = 120) -> None:
        self.url = url
        self.timeout = timeout
        self._cache: dict[tuple[int, int], bytes] = {}

        head = self._read(0, 16)
        if head[:2] == b"II":
            self.endian = "<"
        elif head[:2] == b"MM":
            self.endian = ">"
        else:
            raise ValueError("不是有效的 TIFF 文件")

        self.big = head[2:4] == b"+\x00" and self.endian == "<" or head[2:4] == b"\x00+"
        version = struct.unpack(self.endian + "H", head[2:4])[0]
        self.big = version == 43

        if self.big:
            offset_size = 8
            self.ifd_offset = struct.unpack(self.endian + "Q", head[8:16])[0]
        else:
            offset_size = 4
            self.ifd_offset = struct.unpack(self.endian + "I", head[4:8])[0]
        self.offset_size = offset_size

        self.tags: dict[int, Any] = {}
        self._read_ifd()

    # ---------- 底层 Range 读取 ----------

    def _read(self, start: int, length: int) -> bytes:
        """读取指定字节区间，带缓存与重试。

        实测：GLAD 的服务器在大文件 Range 请求时经常中途断开
        （http.client.IncompleteRead）。所以这里要能容忍短读，
        并在失败时用更小的分块重试。
        """
        if length <= 0:
            return b""
        key = (start, length)
        if key in self._cache:
            return self._cache[key]

        data = self._read_with_retry(start, length)
        self._cache[key] = data
        return data

    def _read_with_retry(self, start: int, length: int) -> bytes:
        """把请求切成小块，逐块取回，容忍部分失败。"""
        import http.client
        import time

        chunk_size = min(length, 1 << 20)  # 每块最多 1MB
        parts: list[bytes] = []
        pos = start
        remaining = length

        while remaining > 0:
            want = min(chunk_size, remaining)
            got = self._read_once(pos, want)
            if not got:
                raise IOError(f"读取偏移 {pos} 起 {want} 字节失败")
            parts.append(got)
            pos += len(got)
            remaining -= len(got)

        return b"".join(parts)

    def _read_once(self, start: int, length: int) -> bytes:
        """单次 Range 请求。

        实测 GLAD 服务器的连接非常不稳定：同一个 Range 请求有时 206、
        有时直接断开（curl 显示 HTTP 000 / urllib 报 RemoteDisconnected）。
        推测是并发限流或后端负载问题。

        对策：多次重试 + 指数退避 + 每次只请求小块。
        """
        import http.client
        import time

        end = start + length - 1
        last_error: Exception | None = None

        for attempt in range(5):
            try:
                request = urllib.request.Request(
                    self.url,
                    headers={
                        "Range": f"bytes={start}-{end}",
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                        "Accept": "*/*",
                    },
                )
                with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                    data = resp.read()
                if len(data) > length:
                    data = data[start:start + length]
                if data:
                    return data
            except http.client.IncompleteRead as exc:
                if exc.partial:
                    return exc.partial
                last_error = exc
            except Exception as exc:  # noqa: BLE001
                last_error = exc

            # 退避：0.8s / 1.6s / 3.2s / 5s / 5s
            time.sleep(min(0.8 * (2 ** attempt), 5.0))

        raise IOError(f"Range 请求失败（偏移 {start}，长度 {length}）：{last_error}")

    # ---------- IFD 解析 ----------

    def _read_ifd(self) -> None:
        if self.big:
            head = self._read(self.ifd_offset, 8)
            count = struct.unpack(self.endian + "Q", head[:8])[0]
            entry_size = 20
        else:
            head = self._read(self.ifd_offset, 2)
            count = struct.unpack(self.endian + "H", head[:2])[0]
            entry_size = 12

        entries = self._read(self.ifd_offset + (8 if self.big else 2),
                             count * entry_size)

        for i in range(count):
            base = i * entry_size
            if self.big:
                tag, ftype, n = struct.unpack(
                    self.endian + "HHQ", entries[base:base + 12])
                value_field = entries[base + 12:base + 20]
            else:
                tag, ftype, n = struct.unpack(
                    self.endian + "HHI", entries[base:base + 8])
                value_field = entries[base + 8:base + 12]

            self.tags[tag] = self._decode_value(ftype, n, value_field)

    def _decode_value(self, ftype: int, count: int, raw: bytes) -> Any:
        size = TYPE_SIZES.get(ftype, 1)
        total = size * count

        if total <= len(raw):
            payload = raw[:total]
        else:
            # 值放在别处，raw 里存的是偏移
            if self.big:
                offset = struct.unpack(self.endian + "Q", raw)[0]
            else:
                offset = struct.unpack(self.endian + "I", raw)[0]
            payload = self._read(offset, total)

        fmt = TYPE_FMT.get(ftype)
        if fmt is None:
            return payload
        try:
            return struct.unpack(f"{self.endian}{count}{fmt}", payload)
        except struct.error:
            return payload

    # ---------- 常用属性 ----------

    @property
    def width(self) -> int:
        return int(self.tags.get(TAG_IMAGE_WIDTH, (0,))[0])

    @property
    def height(self) -> int:
        return int(self.tags.get(TAG_IMAGE_LENGTH, (0,))[0])

    @property
    def tile_width(self) -> int:
        return int(self.tags.get(TAG_TILE_WIDTH, (0,))[0])

    @property
    def tile_length(self) -> int:
        return int(self.tags.get(TAG_TILE_LENGTH, (0,))[0])

    @property
    def bits_per_sample(self) -> int:
        return int(self.tags.get(TAG_BITS_PER_SAMPLE, (8,))[0])

    @property
    def sample_format(self) -> int:
        """1=uint, 2=int, 3=float"""
        return int(self.tags.get(TAG_SAMPLE_FORMAT, (1,))[0])

    @property
    def is_tiled(self) -> bool:
        return TAG_TILE_OFFSETS in self.tags

    @property
    def pixel_scale(self) -> tuple[float, float, float]:
        vals = self.tags.get(TAG_MODEL_PIXEL_SCALE, (1.0, 1.0, 0.0))
        return float(vals[0]), float(vals[1]), float(vals[2])

    @property
    def tiepoint(self) -> tuple[float, ...]:
        return tuple(float(v) for v in self.tags.get(TAG_MODEL_TIEPOINT, (0,) * 6))

    @property
    def transformation(self) -> tuple[float, ...]:
        return tuple(float(v) for v in self.tags.get(TAG_MODEL_TRANSFORMATION, ()))

    # ---------- 地理信息 ----------

    def geo_bbox(self) -> Optional[tuple[float, float, float, float]]:
        """返回 (lon_min, lat_min, lon_max, lat_max)。"""
        tr = self.transformation
        if len(tr) >= 16:
            # GeoTIFF 的 ModelTransformation（4x4 矩阵，行优先）
            x0, y0 = tr[3], tr[7]
            x1, y1 = tr[0] + tr[3], tr[4] + tr[7]
            return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))

        scale = self.pixel_scale
        tie = self.tiepoint
        if len(tie) >= 6 and scale[0] and scale[1]:
            lon_min = tie[3]
            lat_max = tie[4]
            lon_max = lon_min + self.width * scale[0]
            lat_min = lat_max - self.height * scale[1]
            return (lon_min, lat_min, lon_max, lat_max)
        return None

    def lonlat_to_pixel(self, lon: float, lat: float) -> tuple[int, int]:
        """经纬度 → 像元行列号。"""
        bbox = self.geo_bbox()
        if bbox is None:
            raise ValueError("该文件没有地理参考信息")
        lon_min, lat_min, lon_max, lat_max = bbox
        scale = self.pixel_scale
        if scale[0] and scale[1]:
            col = int((lon - lon_min) / scale[0])
            row = int((lat_max - lat) / scale[1])
            return col, row
        # 用 transformation 反解
        tr = self.transformation
        det = tr[0] * tr[5] - tr[1] * tr[4]
        dx, dy = lon - tr[3], lat - tr[7]
        col = int((dx * tr[5] - dy * tr[1]) / det)
        row = int((dy * tr[0] - dx * tr[4]) / det)
        return col, row

    # ---------- 像元读取 ----------

    def _tile_offsets(self) -> list[int]:
        if self.is_tiled:
            return [int(v) for v in self.tags[TAG_TILE_OFFSETS]]
        return [int(v) for v in self.tags.get(TAG_STRIP_OFFSETS, ())]

    def _tile_byte_counts(self) -> list[int]:
        if self.is_tiled:
            return [int(v) for v in self.tags[TAG_TILE_BYTE_COUNTS]]
        return [int(v) for v in self.tags.get(TAG_STRIP_BYTE_COUNTS, ())]

    def read_window(self, col_off: int, row_off: int, width: int, height: int) -> list[list[int]]:
        """读取指定像元窗口，返回二维数组。

        同时支持 tiled（瓦片）与 stripped（条带）两种布局，
        压缩方式支持 LZW(5) 与无压缩(1)。

        实现要点：
        - **stripped 布局**（GLAD 的文件就是这种）：每条 strip 覆盖若干连续行，
          strip 内像素按行排列。需要读 RowsPerStrip 才知道每条 strip 有几行。
        - **tiled 布局**：每块 tile 是独立的小方阵。
        """
        bps = self.bits_per_sample
        if bps != 8:
            raise NotImplementedError(f"暂只支持 8 bit（当前 {bps}）")

        compression = int(self.tags.get(TAG_COMPRESSION, (1,))[0])
        if compression not in (1, 5, 32773):
            raise NotImplementedError(f"暂不支持压缩方式 {compression}")

        offsets = self._tile_offsets()
        counts = self._tile_byte_counts()
        if not offsets:
            raise IOError("该文件没有偏移表，无法读取")

        out: list[list[int]] = [[0] * width for _ in range(height)]

        if self.is_tiled:
            self._read_tiled(out, col_off, row_off, width, height,
                             offsets, counts, compression)
        else:
            self._read_stripped(out, col_off, row_off, width, height,
                                offsets, counts, compression)
        return out

    def _read_stripped(self, out, col_off, row_off, width, height,
                       offsets, counts, compression) -> None:
        """条带布局读取。"""
        rows_per_strip = int(self.tags.get(TAG_ROWS_PER_STRIP, (height,))[0])
        if rows_per_strip <= 0:
            rows_per_strip = height

        for row in range(height):
            src_row = row_off + row
            strip_idx = src_row // rows_per_strip
            if strip_idx >= len(offsets):
                continue

            row_in_strip = src_row % rows_per_strip

            if strip_idx not in self._tile_cache:
                raw = self._read(offsets[strip_idx], counts[strip_idx])
                decoded = self._lzw_decode(raw) if compression == 5 else list(raw)
                self._tile_cache[strip_idx] = decoded

            strip = self._tile_cache[strip_idx]
            base = row_in_strip * self.width
            for col in range(width):
                pos = base + (col_off + col)
                if pos < len(strip):
                    out[row][col] = strip[pos]

    def _read_tiled(self, out, col_off, row_off, width, height,
                    offsets, counts, compression) -> None:
        """瓦片布局读取。"""
        tw, th = self.tile_width, self.tile_length
        tiles_across = (self.width + tw - 1) // tw

        for row in range(height):
            src_row = row_off + row
            ty = src_row // th
            for col in range(width):
                src_col = col_off + col
                tx = src_col // tw
                idx = ty * tiles_across + tx
                if idx >= len(offsets):
                    continue

                if idx not in self._tile_cache:
                    raw = self._read(offsets[idx], counts[idx])
                    decoded = self._lzw_decode(raw) if compression == 5 else list(raw)
                    self._tile_cache[idx] = decoded

                tile = self._tile_cache[idx]
                px = src_col % tw
                py = src_row % th
                pos = py * tw + px
                if pos < len(tile):
                    out[row][col] = tile[pos]

    _tile_cache: dict[int, list[int]] = {}

    @staticmethod
    def _lzw_decode(data: bytes) -> list[int]:
        """TIFF LZW 解码。

        TIFF 的 LZW 与 GIF 略有不同：码宽从 9 位开始，
        遇到 511/1023/2047 等特殊码时提前增加位宽，且有"提前变化"（early change）。
        """
        out: list[int] = []
        table: list[list[int]] = [[i] for i in range(256)] + [[], []]
        code_width = 9
        next_code = 258
        prev: Optional[bytes] = None

        bit_buffer = 0
        bit_count = 0
        for byte in data:
            bit_buffer = (bit_buffer << 8) | byte
            bit_count += 8
            while bit_count >= code_width:
                bit_count -= code_width
                code = (bit_buffer >> bit_count) & ((1 << code_width) - 1)

                if code == 256:  # ClearTable
                    table = [[i] for i in range(256)] + [[], []]
                    code_width = 9
                    next_code = 258
                    prev = None
                    continue
                if code == 257:  # EOI
                    return out

                if prev is None:
                    entry = table[code]
                else:
                    if code < len(table):
                        entry = table[code]
                        table.append(prev + entry[:1])
                    elif code == len(table):
                        entry = prev + prev[:1]
                        table.append(entry)
                    else:
                        raise ValueError(f"非法 LZW 码 {code}")

                out.extend(entry)
                prev = entry
                next_code = len(table)

                # TIFF early change：在码表满之前就加宽
                if next_code + 1 >= (1 << code_width) and code_width < 12:
                    code_width += 1

        return out
