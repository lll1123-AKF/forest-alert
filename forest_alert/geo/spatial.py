"""纯 Python 空间计算。

刻意不引入 Shapely / GDAL / PostGIS —— 本项目只需要三个空间谓词：

    1. 点是否落在多边形内
    2. 两点间大圆距离
    3. 一组点的聚类（网格聚合）

这三个用纯 Python 实现总共约 150 行，零依赖、零编译、跨平台，
在任何学生机器上都能直接跑起来。引入 GDAL 会带来：
  - Windows 上装库容易失败（需要编译或找 wheel）
  - 部署体积大
  - 而这里根本用不上它的 99% 功能

设计参考：Ray Casting Algorithm（射线法），配合半开区间规则处理
顶点与水平边，保证"点在边上"这类边界情形判定稳定。
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Optional, Sequence

# WGS84 平均地球半径（米）
EARTH_RADIUS_M = 6371008.8


# --------------------------------------------------------------------------
# 距离
# --------------------------------------------------------------------------


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """两点间大圆距离（米）。"""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def bbox_of(points: Sequence[tuple[float, float]]) -> tuple[float, float, float, float]:
    """一组点的外接矩形：(lon_min, lat_min, lon_max, lat_max)。"""
    if not points:
        return (0.0, 0.0, 0.0, 0.0)
    lons = [p[0] for p in points]
    lats = [p[1] for p in points]
    return (min(lons), min(lats), max(lons), max(lats))


def points_in_bbox(
    lat: float, lon: float, bbox: tuple[float, float, float, float]
) -> bool:
    """点是否在外接矩形内。bbox = (lon_min, lat_min, lon_max, lat_max)。"""
    lon_min, lat_min, lon_max, lat_max = bbox
    return lon_min <= lon <= lon_max and lat_min <= lat <= lat_max


# --------------------------------------------------------------------------
# 点在多边形内
# --------------------------------------------------------------------------


def point_in_polygon(
    lat: float, lon: float, polygon: Sequence[Sequence[float]]
) -> bool:
    """射线法判断点是否在多边形内。

    polygon 形如 [[lon1, lat1], [lon2, lat2], ...]，首尾不必闭合。
    传入的坐标是 (lon, lat) 顺序 —— 与 GeoJSON 一致。

    边界处理规则（半开区间）：
      - 水平边不算穿越
      - 顶点只在 y 跨越时计数一次
    这样"恰好落在边上"的点行为确定，不会随顶点顺序变化而抖动。
    """
    n = len(polygon)
    if n < 3:
        return False

    inside = False
    j = n - 1
    for i in range(n):
        yi, xi = polygon[i][1], polygon[i][0]
        yj, xj = polygon[j][1], polygon[j][0]

        # 水平边直接跳过
        if yi != yj:
            # 半开区间：yi <= y < yj 或反向，保证顶点只被计一次
            if (yi > lat) != (yj > lat):
                # 计算交点横坐标
                x_cross = (xj - xi) * (lat - yi) / (yj - yi) + xi
                if lon < x_cross:
                    inside = not inside
        j = i

    return inside


def point_in_multipolygon(
    lat: float, lon: float, polygons: Iterable[Sequence[Sequence[float]]]
) -> bool:
    """点是否落在任一多边形内。

    注意：GeoJSON 的 MultiPolygon 结构是 [[ring1], [ring2], ...]，
    每个 ring 是一个环。这里同时支持两种形态：
      - 扁平的环列表：[[[lon,lat],...], ...]
      - MultiPolygon：[[[[lon,lat],...]], ...]
    通过判断首个元素的深度自动区分。
    """
    polys = list(polygons)
    if not polys:
        return False

    # 判断嵌套深度
    first = polys[0]
    if first and isinstance(first[0], (list, tuple)) and first[0] and isinstance(first[0][0], (list, tuple)):
        # MultiPolygon: polys -> polygon -> ring -> point
        return any(point_in_polygon(lat, lon, ring) for poly in polys for ring in poly)

    # 扁平环列表: polys -> ring -> point
    return any(point_in_polygon(lat, lon, ring) for ring in polys)


def point_in_geojson(
    lat: float, lon: float, geojson: dict[str, Any]
) -> bool:
    """判断点是否落在 GeoJSON 的 Polygon / MultiPolygon 几何内。

    只处理 Polygon 与 MultiPolygon；其他几何类型（Point/LineString）返回 False。
    """
    geom = geojson.get("geometry") if "geometry" in geojson else geojson
    if not isinstance(geom, dict):
        return False

    gtype = geom.get("type")
    coords = geom.get("coordinates")

    if gtype == "Polygon":
        # coords: [ring1, ring2, ...]，ring1 是外环，其余是洞
        if not coords:
            return False
        if not point_in_polygon(lat, lon, coords[0]):
            return False
        for hole in coords[1:]:
            if point_in_polygon(lat, lon, hole):
                return False
        return True

    if gtype == "MultiPolygon":
        for poly in coords:
            if not poly:
                continue
            if not point_in_polygon(lat, lon, poly[0]):
                continue
            in_hole = any(point_in_polygon(lat, lon, hole) for hole in poly[1:])
            if not in_hole:
                return True
        return False

    return False


def distance_to_polygon_m(
    lat: float, lon: float, polygon: Sequence[Sequence[float]]
) -> float:
    """点到多边形边界的最短距离（米）。

    点在内部时返回 0。用于"距居民点/保护区多远"这类计算。
    """
    if point_in_polygon(lat, lon, polygon):
        return 0.0

    best = float("inf")
    n = len(polygon)
    for i in range(n):
        x1, y1 = polygon[i][0], polygon[i][1]
        x2, y2 = polygon[(i + 1) % n][0], polygon[(i + 1) % n][1]
        d = _point_to_segment_m(lon, lat, x1, y1, x2, y2)
        if d < best:
            best = d
    return best


def _point_to_segment_m(
    px: float, py: float, x1: float, y1: float, x2: float, y2: float
) -> float:
    """点到线段的最短距离（米）。

    经纬度平面上的近似：先把经度按纬度余弦缩放成近似等距平面，
    在该平面上算点到线段的欧氏距离，再乘以每度的实际长度换回米。

    注意参数顺序：px 是**经度**，py 是**纬度**，与本模块其他函数一致。
    """
    mean_lat = math.radians((py + y1 + y2) / 3.0)
    kx = math.cos(mean_lat)

    # 缩放到近似等距平面：X 轴（经度）按纬度余弦压缩，Y 轴（纬度）不变
    ax, ay = x1 * kx, y1
    bx, by = x2 * kx, y2
    pxm, pym = px * kx, py

    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return haversine_m(py, px, y1, x1)

    t = ((pxm - ax) * dx + (pym - ay) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    cx, cy = ax + t * dx, ay + t * dy

    # 平面欧氏距离（度）→ 换算成米
    # 纬度方向 1 度 ≈ 111320 m；经度方向在 kx 缩放下 1 平面单位 ≈ 111320*kx 米
    flat_deg = math.hypot(cx - pxm, cy - pym)
    return flat_deg * 111320.0


# --------------------------------------------------------------------------
# 聚类
# --------------------------------------------------------------------------


def grid_cluster(
    points: Sequence[tuple[float, float]], cell_deg: float = 0.005
) -> dict[str, list[int]]:
    """网格聚类：把坐标相近的点分到同一格。

    FIRMS 的重复检出（同一处火被多颗卫星先后检出）可以用它快速分组。
    cell_deg=0.005 约等于 500m（赤道附近）。

    返回 {cell_key: [点索引, ...]}。
    """
    cells: dict[str, list[int]] = {}
    for idx, (lon, lat) in enumerate(points):
        gx = math.floor(lon / cell_deg)
        gy = math.floor(lat / cell_deg)
        cells.setdefault(f"{gx}:{gy}", []).append(idx)
    return cells


def cluster_points(
    records: Sequence[dict[str, Any]],
    lat_key: str = "lat",
    lon_key: str = "lon",
    cell_deg: float = 0.005,
    time_key: str = "acq_bjt",
    max_hours: float = 6.0,
) -> list[list[int]]:
    """事件聚类：空间邻近 + 时间邻近的记录归为一个事件。

    做法：
      1. 先按网格分桶（粗筛）
      2. 桶内两两比较，若空间距离 <= 750m 且时间差 <= max_hours，则归入同一簇
      3. 用并查集合并相邻簇

    这是判据 2（重复检出合并）的实现。
    """
    parent = list(range(len(records)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    cells = grid_cluster(
        [(r[lon_key], r[lat_key]) for r in records], cell_deg=cell_deg
    )

    from datetime import datetime

    def parse_time(value: str) -> Optional[float]:
        try:
            t = datetime.fromisoformat(value)
        except (ValueError, TypeError):
            return None
        return t.timestamp()

    for indices in cells.values():
        if len(indices) < 2:
            continue
        for i_pos, i in enumerate(indices):
            for j in indices[i_pos + 1:]:
                ri, rj = records[i], records[j]
                dist = haversine_m(ri[lat_key], ri[lon_key], rj[lat_key], rj[lon_key])
                if dist > 750:
                    continue
                ti, tj = parse_time(ri.get(time_key, "")), parse_time(rj.get(time_key, ""))
                if ti is not None and tj is not None:
                    if abs(ti - tj) / 3600.0 > max_hours:
                        continue
                union(i, j)

    groups: dict[int, list[int]] = {}
    for idx in range(len(records)):
        groups.setdefault(find(idx), []).append(idx)
    return list(groups.values())
