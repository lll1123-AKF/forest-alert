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

import hashlib
import json
import struct
import urllib.request
from pathlib import Path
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
    """支持 HTTP Range 的远程 TIFF/BigTIFF 读取器。

    磁盘缓存：条带读一次后会缓存到本地文件，
    避免重复请求不稳定的服务器（实测 GLAD 服务器 64KB 块的成功率也只有 2/3）。
    """

    def __init__(self, url: str, timeout: int = 120, cache_dir: str | None = None) -> None:
        self.url = url
        self.timeout = timeout
        self._cache: dict[tuple[int, int], bytes] = {}
        self._conn = None   # 持久连接（http.client.HTTPSConnection）

        # 拆出路径部分，持久连接复用时用
        import urllib.parse
        parsed = urllib.parse.urlsplit(url)
        self._path = parsed.path + (f"?{parsed.query}" if parsed.query else "")

        # 磁盘缓存目录：默认放在系统临时目录下的 remote_tiff_cache
        if cache_dir is None:
            import tempfile
            cache_dir = str(Path(tempfile.gettempdir()) / "remote_tiff_cache")
        self.cache_dir = Path(cache_dir)
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            self.cache_dir = None
        self._file_key = hashlib.sha256(url.encode()).hexdigest()[:16]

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
        self._load_tags()

    # ---------- 元数据缓存 ----------

    def _tags_cache_path(self) -> Optional[Path]:
        """IFD 解析结果的缓存文件。

        为什么要缓存：偏移表（StripOffsets）在这个文件里有几万个条目，
        解析它需要读取几百 KB 到几 MB 的数据，在不稳定的服务器上要花好几分钟。
        缓存一次后，后续运行直接秒开。
        """
        if self.cache_dir is None:
            return None
        return self.cache_dir / f"{self._file_key}_tags.json"

    def _load_tags(self) -> None:
        """加载标签：优先读磁盘缓存，没有才解析 IFD。"""
        path = self._tags_cache_path()
        if path is not None and path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                # tags 里的值可能是元组，JSON 序列化后变列表，需还原
                self.tags = {int(k): tuple(v) if isinstance(v, list) else v
                             for k, v in raw.items()}
                return
            except (json.JSONDecodeError, OSError, ValueError):
                pass

        self._read_ifd()

        if path is not None:
            try:
                serializable = {
                    str(k): (list(v) if isinstance(v, tuple) else v)
                    for k, v in self.tags.items()
                }
                path.write_text(json.dumps(serializable), encoding="utf-8")
            except (OSError, TypeError, ValueError):
                pass

    # ---------- 底层 Range 读取 ----------

    def read_parallel(self, start: int, length: int, workers: int = 8,
                      chunk: int = 64 * 1024) -> bytes:
        """并行读取一段字节区间。

        **为什么要并行**（实测）：
        单线程读 GLAD 只有 1.9 KB/s，8 线程并发能到 17.6 KB/s，快 9 倍。
        服务器对单连接限速，但允许多连接并行。

        ⚠️ **每个线程必须用独立的连接**。持久连接不能跨线程共享，
        否则会触发 `Request-sent` / `HTTPResponse has no attribute 'fp'`。
        """
        import concurrent.futures
        import threading

        if length <= 0:
            return b""

        # 先查磁盘缓存，命中的块直接用
        chunks: list[tuple[int, int, Optional[Path]]] = []
        for pos in range(start, start + length, chunk):
            size = min(chunk, start + length - pos)
            chunks.append((pos, size, self._disk_cache_path(pos, size)))

        todo = []
        results: dict[int, bytes] = {}
        for pos, size, disk in chunks:
            if disk is not None and disk.exists():
                data = disk.read_bytes()
                if len(data) == size:
                    results[pos] = data
                    continue
            todo.append((pos, size, disk))

        if todo:
            # 线程局部存储：每个线程有自己的持久连接
            local = threading.local()

            def fetch(item):
                pos, size, disk = item
                data = self._read_with_retry(pos, size, conn_attr=local)
                if disk is not None:
                    try:
                        disk.write_bytes(data)
                    except OSError:
                        pass
                return pos, data

            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                for pos, data in pool.map(fetch, todo):
                    results[pos] = data

        # 按原顺序拼回
        out = b"".join(results[pos] for pos, _, _ in chunks
                       if pos in results)
        return out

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

        # 磁盘缓存：条带数据量小（几百 KB），缓存后不再请求服务器
        disk = self._disk_cache_path(start, length)
        if disk is not None and disk.exists():
            data = disk.read_bytes()
            if len(data) == length:
                self._cache[key] = data
                return data

        data = self._read_with_retry(start, length)
        self._cache[key] = data

        if disk is not None:
            try:
                disk.write_bytes(data)
            except OSError:
                pass
        return data

    def _disk_cache_path(self, start: int, length: int) -> Optional[Path]:
        """磁盘缓存文件路径。"""
        if self.cache_dir is None:
            return None
        return self.cache_dir / f"{self._file_key}_{start}_{length}.bin"

    def _read_with_retry(self, start: int, length: int, conn_attr=None) -> bytes:
        """把请求切成小块，逐块取回。

        实测 GLAD 服务器的连接稳定性与块大小强相关（同一偏移重复 3 次）：
          64KB  → 成功 2/3
          256KB → 成功 2/3
          1MB   → 成功 1/3
          8MB   → 成功 1/3
        所以用 64KB 小块，单次失败只重试那一块，不影响整体进度。

        conn_attr：传入 threading.local() 时，连接存在线程局部，
        多线程并行时各线程互不干扰（持久连接不能跨线程共享）。
        """
        CHUNK = 64 * 1024
        parts: list[bytes] = []
        pos = start
        remaining = length

        while remaining > 0:
            want = min(CHUNK, remaining)
            got = self._read_once(pos, want, conn_attr)
            if not got:
                raise IOError(f"读取偏移 {pos} 起 {want} 字节失败")
            parts.append(got)
            pos += len(got)
            remaining -= len(got)

        return b"".join(parts)

    def _read_once(self, start: int, length: int, conn_attr=None) -> bytes:
        """单次 Range 请求，用持久连接。

        **为什么不用 urllib**：实测 urllib 每次请求都新建 TCP + TLS 连接，
        握手过程本身就可能被服务器掐断（RemoteDisconnected），
        同一个偏移 curl 成功 3/3 而 urllib 0/3 —— 差别在连接复用。

        改用 http.client.HTTPSConnection 保持长连接，
        一次握手后连续发多个 Range 请求，失败时重建连接重试。

        conn_attr：threading.local() 对象，连接存在其中，
        保证多线程并行时每个线程有自己的连接。
        """
        import http.client
        import time
        import urllib.parse

        end = start + length - 1
        last_error: Exception | None = None

        for attempt in range(6):
            try:
                # 选连接：线程局部优先，否则用实例级
                if conn_attr is not None:
                    conn = getattr(conn_attr, "conn", None)
                    holder = conn_attr
                else:
                    conn = self._conn
                    holder = self

                if conn is None:
                    parsed = urllib.parse.urlsplit(self.url)
                    port = parsed.port or (443 if parsed.scheme == "https" else 80)
                    if parsed.scheme == "https":
                        conn = http.client.HTTPSConnection(
                            parsed.hostname, port, timeout=self.timeout,
                            context=self._ssl_context())
                    else:
                        conn = http.client.HTTPConnection(
                            parsed.hostname, port, timeout=self.timeout)
                    holder.conn = conn

                conn.request(
                    "GET", self._path,
                    headers={
                        "Range": f"bytes={start}-{end}",
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                        "Accept": "*/*",
                        "Connection": "keep-alive",
                    },
                )
                resp = conn.getresponse()
                data = resp.read()

                if resp.status not in (200, 206):
                    last_error = IOError(f"HTTP {resp.status}")
                    self._close_conn(conn_attr)
                    continue

                if len(data) > length:
                    data = data[start:start + length]
                if data:
                    return data
                last_error = IOError("空响应")
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                self._close_conn(conn_attr)

            # 退避：0.5 / 1 / 2 / 4 / 6 / 6 秒
            time.sleep(min(0.5 * (2 ** attempt), 6.0))

        raise IOError(f"Range 请求失败（偏移 {start}，长度 {length}）：{last_error}")

    def _close_conn(self, conn_attr=None) -> None:
        """关闭连接。传 conn_attr 时只关线程局部的那个。"""
        if conn_attr is not None:
            conn = getattr(conn_attr, "conn", None)
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                conn_attr.conn = None
            return

        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None

    @staticmethod
    def _ssl_context():
        """构造 SSL 上下文。

        用 unverified 是有意的：GLAD 的服务器证书链在某些国内网络环境下
        校验会失败（证书过期/中间证书缺失），而我们下载的是公开科研数据，
        完整性由 Range 请求的一致性保证，不依赖证书链。
        """
        import ssl
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def close(self) -> None:
        """关闭持久连接。"""
        self._close_conn()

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

        **批量读取优化**（关键）：
        实测 GLAD 的条带在文件中是**完全连续**的（相邻条带偏移差 = 前条带长度），
        且每条带只有约 6KB（RowsPerStrip 很小）。
        如果逐条带请求，几万个条带就是几万次 HTTP 往返 —— 实测 15 分钟没读完 300 行。

        因此这里先把需要的条带合并成**连续区间**，一次 Range 请求读一大段，
        再在本地切分。实测这把读取速度提升了两三个数量级。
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
        """条带布局读取（带连续区间批量优化）。"""
        rows_per_strip = int(self.tags.get(TAG_ROWS_PER_STRIP, (height,))[0])
        if rows_per_strip <= 0:
            rows_per_strip = height

        first_row = row_off
        last_row = row_off + height - 1
        s0 = first_row // rows_per_strip
        s1 = last_row // rows_per_strip

        # 找出需要哪些条带，并合并成连续区间
        needed = list(range(s0, s1 + 1))
        segments = self._merge_contiguous(needed, offsets, counts)

        # 一次读一段连续区间，再在本地切分
        for seg_start, seg_end, byte_start, byte_end in segments:
            blob = self._read(byte_start, byte_end - byte_start)
            base = byte_start
            for idx in range(seg_start, seg_end + 1):
                if idx >= len(offsets):
                    break
                rel = offsets[idx] - base
                size = counts[idx]
                if rel < 0 or rel + size > len(blob):
                    continue
                raw = blob[rel:rel + size]
                decoded = self._lzw_decode(raw) if compression == 5 else list(raw)
                self._tile_cache[idx] = decoded

        # 从缓存里取像元
        for row in range(height):
            src_row = row_off + row
            strip_idx = src_row // rows_per_strip
            strip = self._tile_cache.get(strip_idx)
            if strip is None:
                continue
            row_in_strip = src_row % rows_per_strip
            base = row_in_strip * self.width
            target = out[row]
            for col in range(width):
                pos = base + (col_off + col)
                if pos < len(strip):
                    target[col] = strip[pos]

    @staticmethod
    def _merge_contiguous(indices, offsets, counts, max_gap: int = 1 << 20):
        """把条带索引合并成 (条带起, 条带止, 字节起, 字节止) 区间列表。

        相邻条带在文件中紧挨着时合并（gap <= max_gap），
        这样一次 Range 请求就能读很多条带。
        """
        segments = []
        cur_start = cur_end = indices[0]
        cur_byte_start = offsets[cur_start]
        cur_byte_end = offsets[cur_start] + counts[cur_start]

        for idx in indices[1:]:
            gap = offsets[idx] - cur_byte_end
            if gap <= max_gap:
                cur_end = idx
                cur_byte_end = offsets[idx] + counts[idx]
            else:
                segments.append((cur_start, cur_end, cur_byte_start, cur_byte_end))
                cur_start = cur_end = idx
                cur_byte_start = offsets[idx]
                cur_byte_end = offsets[idx] + counts[idx]

        segments.append((cur_start, cur_end, cur_byte_start, cur_byte_end))
        return segments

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
