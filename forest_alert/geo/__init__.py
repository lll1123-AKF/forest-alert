"""forest_alert.geo：纯 Python 空间计算（零依赖）。"""

from .spatial import (
    EARTH_RADIUS_M,
    bbox_of,
    cluster_points,
    distance_to_polygon_m,
    grid_cluster,
    haversine_m,
    point_in_geojson,
    point_in_multipolygon,
    point_in_polygon,
    points_in_bbox,
)

__all__ = [
    "haversine_m", "point_in_polygon", "point_in_multipolygon", "point_in_geojson",
    "distance_to_polygon_m", "bbox_of", "points_in_bbox",
    "grid_cluster", "cluster_points", "EARTH_RADIUS_M",
]
