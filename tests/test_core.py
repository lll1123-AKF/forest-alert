# -*- coding: utf-8 -*-
"""空间计算与领域模型的单元测试。

这些测试验证的是「代码逻辑对不对」，
与 docs/03_验证方案.md 里的「有效性验证」（与 GFW 交叉比对）是两个层次。
"""

import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from forest_alert.core import AlertStore, FireEvent, assess_risk, build_plan
from forest_alert.core.store import _assert_transition
from forest_alert.datasources import LoadStats, normalize_row
from forest_alert.geo import (
    cluster_points,
    distance_to_polygon_m,
    haversine_m,
    point_in_geojson,
    point_in_polygon,
)


# --------------------------------------------------------------------------
# 空间计算
# --------------------------------------------------------------------------

SQUARE = [[0, 0], [0, 10], [10, 10], [10, 0]]


def test_point_in_polygon_interior():
    assert point_in_polygon(5, 5, SQUARE) is True


def test_point_in_polygon_vertex():
    """顶点上的点应判定为在内（半开区间规则）。"""
    assert point_in_polygon(0, 0, SQUARE) is True


def test_point_in_polygon_edge_midpoint():
    assert point_in_polygon(0, 5, SQUARE) is True


def test_point_in_polygon_just_outside():
    assert point_in_polygon(5, -0.00001, SQUARE) is False


def test_point_in_polygon_far_outside():
    assert point_in_polygon(5, -0.01, SQUARE) is False


def test_point_in_polygon_concave_hole():
    """凹多边形外侧的"孔洞"内应判定为在外。

    这里用一个 U 形多边形，缺口朝右。
    """
    u_shape = [
        [0, 0], [0, 10], [3, 10], [3, 3],
        [7, 3], [7, 10], [10, 10], [10, 0],
    ]
    # 缺口内 (5, 5) 不在多边形里
    assert point_in_polygon(5, 5, u_shape) is False
    # U 形左臂内 (1.5, 5) 在多边形里
    assert point_in_polygon(5, 1.5, u_shape) is True


def test_point_in_geojson_polygon_with_hole():
    """GeoJSON Polygon 的内环（洞）应被排除。"""
    geojson = {
        "type": "Polygon",
        "coordinates": [
            [[0, 0], [0, 10], [10, 10], [10, 0]],          # 外环
            [[4, 4], [4, 6], [6, 6], [6, 4]],              # 内环（洞）
        ],
    }
    assert point_in_geojson(1, 1, geojson) is True
    assert point_in_geojson(5, 5, geojson) is False


def test_haversine_known_distance():
    """长沙到北京的大圆距离约 1340 km，允许 2% 误差。"""
    d = haversine_m(28.23, 112.94, 39.90, 116.40)
    assert abs(d - 1_340_000) / 1_340_000 < 0.02


def test_haversine_zero_distance():
    assert haversine_m(30.0, 120.0, 30.0, 120.0) == pytest.approx(0.0, abs=0.01)


def test_distance_to_polygon_inside_is_zero():
    assert distance_to_polygon_m(5, 5, SQUARE) == 0.0


def test_distance_to_polygon_outside_positive():
    d = distance_to_polygon_m(-1.0, 5, SQUARE)
    assert d > 0


def test_cluster_points_groups_nearby():
    """两个相近点与一个远离点应聚成两簇。"""
    records = [
        {"lat": 28.0, "lon": 110.0, "acq_bjt": "2026-12-12T10:00:00+08:00"},
        {"lat": 28.001, "lon": 110.001, "acq_bjt": "2026-12-12T12:00:00+08:00"},
        {"lat": 30.0, "lon": 112.0, "acq_bjt": "2026-12-12T10:00:00+08:00"},
    ]
    clusters = cluster_points(records)
    assert len(clusters) == 2
    assert sorted(len(c) for c in clusters) == [1, 2]


# --------------------------------------------------------------------------
# FIRMS 归一化
# --------------------------------------------------------------------------


def _row(**overrides):
    base = {
        "latitude": "28.567", "longitude": "110.412",
        "confidence": "nominal", "acq_date": "2026-12-12", "acq_time": "0707",
        "frp": "23.6", "bright_ti4": "337.81", "bright_ti5": "320.5",
        "daynight": "N", "satellite": "N20", "instrument": "VIIRS",
        "version": "2.0NRT", "scan": "0.4", "track": "1",
    }
    base.update(overrides)
    return base


def test_normalize_confidence_abbreviation():
    stats = LoadStats()
    assert normalize_row(_row(confidence="n"), stats).confidence == "nominal"
    assert normalize_row(_row(confidence="l"), stats).confidence == "low"
    assert normalize_row(_row(confidence="h"), stats).confidence == "high"


def test_normalize_confidence_full_word():
    stats = LoadStats()
    assert normalize_row(_row(confidence="High"), stats).confidence == "high"
    assert normalize_row(_row(confidence="Low"), stats).confidence == "low"


def test_normalize_satellite_alias():
    stats = LoadStats()
    rec = normalize_row(_row(satellite="N20"), stats)
    assert rec.satellite == "VIIRS_NOAA20"
    assert rec.resolution_m == 375
    assert rec.sensor == "VIIRS"


def test_normalize_modis_satellite():
    stats = LoadStats()
    rec = normalize_row(_row(satellite="TERRA"), stats)
    assert rec.satellite == "MODIS_TERRA"
    assert rec.resolution_m == 1000


def test_normalize_time_utc_to_beijing():
    stats = LoadStats()
    rec = normalize_row(_row(acq_time="0707"), stats)
    assert rec.acq_utc == "2026-12-12T07:07:00Z"
    assert rec.acq_bjt.startswith("2026-12-12T15:07:00")


def test_normalize_time_four_digit_padding():
    """acq_time 可能是 3 位（如 037），补零后应得 00:37。"""
    stats = LoadStats()
    rec = normalize_row(_row(acq_time="0037"), stats)
    assert rec.acq_utc == "2026-12-12T00:37:00Z"


def test_normalize_drops_invalid_coordinates():
    stats = LoadStats()
    assert normalize_row(_row(latitude="abc"), stats) is None
    assert stats.dropped == 1
    assert "missing_coordinates" in stats.drop_reasons


def test_normalize_drops_out_of_range_coordinates():
    stats = LoadStats()
    assert normalize_row(_row(latitude="95.0"), stats) is None
    assert "coordinates_out_of_range" in stats.drop_reasons


def test_normalize_keeps_all_valid_rows():
    """归一化不得丢行：3 条有效输入应产出 3 条记录。"""
    stats = LoadStats()
    records = [normalize_row(_row(), stats) for _ in range(3)]
    assert len([r for r in records if r is not None]) == 3
    assert stats.parsed == 3
    assert stats.dropped == 0


def test_normalize_missing_frp_is_none_not_zero():
    """MODIS 早期版本缺 FRP，必须是 None 而不是 0，否则会被当成极弱火。"""
    stats = LoadStats()
    rec = normalize_row(_row(frp=""), stats)
    assert rec.frp is None


# --------------------------------------------------------------------------
# 领域模型
# --------------------------------------------------------------------------


def test_confidence_score_syncs_with_confidence():
    """只传 confidence 时，confidence_score 必须自动同步。"""
    ev = FireEvent(id="e1", confidence="high")
    assert ev.confidence_score == 1.0
    ev2 = FireEvent(id="e2", confidence="low")
    assert ev2.confidence_score == 0.3


def test_risk_level_critical_for_protected_area_high_frp():
    ev = FireEvent(
        id="e1", lat=28.5, lon=110.4,
        acq_bjt="2026-12-12T15:07:00+08:00",
        confidence="high", frp=120.0, in_forest=True,
    )
    result = assess_risk(ev, {"in_protected_area": True})
    assert result["level"] == "critical"
    assert len(result["factors"]) == 4
    assert result["reason"]


def test_risk_weights_sum_to_one():
    from forest_alert.core.analysis import WEIGHTS
    assert abs(sum(WEIGHTS.values()) - 1.0) < 1e-9


def test_task_status_cannot_regress():
    """核查任务状态必须单向推进。"""
    _assert_transition("pending", "dispatched")
    _assert_transition("dispatched", "confirmed")
    with pytest.raises(ValueError):
        _assert_transition("confirmed", "pending")


def test_store_deduplicates_same_event():
    """同一天、同位置的事件不应重复入库。"""
    with tempfile.TemporaryDirectory() as tmp:
        store = AlertStore(Path(tmp) / "alerts.json")
        ev = FireEvent(id="e1", lat=28.5, lon=110.4, acq_bjt="2026-12-12T10:00:00+08:00")
        ok1, _ = store.add_event(ev)
        ok2, msg = store.add_event(ev)
        assert ok1 is True
        assert ok2 is False
        assert "已存在" in msg


def test_store_blocks_duplicate_open_task():
    with tempfile.TemporaryDirectory() as tmp:
        from forest_alert.core import make_task
        store = AlertStore(Path(tmp) / "alerts.json")
        ev = FireEvent(id="e1", lat=28.5, lon=110.4, acq_bjt="2026-12-12T10:00:00+08:00")
        task = make_task(ev)
        ok1, _ = store.add_task(task)
        ok2, msg = store.add_task(task)
        assert ok1 is True
        assert ok2 is False


def test_plan_ordering_distinguishes_risk():
    """排序必须有区分度，不能都挤在同一分数。"""
    events = [
        FireEvent(id="low", lat=28.1, lon=110.0, acq_bjt="2026-12-12T10:00:00+08:00",
                  confidence="low", frp=5.0),
        FireEvent(id="high", lat=28.2, lon=110.1, acq_bjt="2026-12-12T10:00:00+08:00",
                  confidence="high", frp=150.0, in_forest=True),
    ]
    for e in events:
        r = assess_risk(e)
        e.risk_score, e.risk_level = r["score"], r["level"]

    plan = build_plan(events, top=2)
    scores = [item["score"] for item in plan["ranked"]]
    assert len(set(scores)) == len(scores), "排序得分必须互不相同"
    assert plan["ranked"][0]["id"] == "high"


# --------------------------------------------------------------------------
# FIRMS SP 产品专有格式（实测发现）
# --------------------------------------------------------------------------


def test_normalize_modis_sp_numeric_confidence():
    """MODIS_SP 的 confidence 是 0-100 数值，不是字符串。

    实测：2024-07-01 云南 MODIS_SP 数据 confidence = "65"。
    如果当字符串处理会走进"未知置信度"分支，整行被丢弃。
    """
    stats = LoadStats()
    rec = normalize_row(_row(confidence="65", satellite="Aqua"), stats)
    assert rec is not None, "MODIS_SP 数值置信度不应导致丢行"
    assert rec.confidence == "nominal"
    assert stats.dropped == 0


def test_normalize_modis_sp_confidence_thresholds():
    stats = LoadStats()
    assert normalize_row(_row(confidence="30"), stats).confidence == "low"
    assert normalize_row(_row(confidence="50"), stats).confidence == "nominal"
    assert normalize_row(_row(confidence="84"), stats).confidence == "nominal"
    assert normalize_row(_row(confidence="85"), stats).confidence == "high"
    assert normalize_row(_row(confidence="100"), stats).confidence == "high"


def test_normalize_modis_brightness_field_alias():
    """MODIS 用 brightness / bright_t31，VIIRS 用 bright_ti4 / bright_ti5。"""
    stats = LoadStats()
    rec = normalize_row(
        _row(satellite="Aqua", brightness="313.1", bright_t31="298.5",
             bright_ti4="", bright_ti5=""),
        stats,
    )
    assert rec.bright_ti4 == pytest.approx(313.1)
    assert rec.bright_ti5 == pytest.approx(298.5)


def test_normalize_sp_type_field():
    """SP 产品的 type 字段：0=山火, 1=农业用火。"""
    stats = LoadStats()
    rec = normalize_row(_row(type="0"), stats)
    assert rec.fire_type == 0
    assert rec.is_agriculture is False

    rec2 = normalize_row(_row(type="1"), stats)
    assert rec2.is_agriculture is True


def test_normalize_nrt_has_no_type_field():
    """NRT 产品没有 type 字段，应为 None 而不是 0。"""
    stats = LoadStats()
    rec = normalize_row(_row(), stats)
    assert rec.fire_type is None
    assert rec.is_agriculture is None
