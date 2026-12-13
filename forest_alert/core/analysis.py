"""火情排序、每日巡检报告与风险分级模型。

这些是确定性能力（不依赖大模型），保证：
  - 同样的输入永远得到同样的输出（可复现、可验证）
  - 每条结论都能追溯到具体因子取值
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Optional

from .models import (
    CHECK_VERDICTS,
    RISK_LEVEL_LABELS,
    RISK_LEVELS,
    CheckTask,
    FireEvent,
    now_local,
)

# --------------------------------------------------------------------------
# 风险分级：四因子加权
# --------------------------------------------------------------------------

WEIGHTS = {
    "confidence": 0.20,   # 卫星置信度
    "frp": 0.25,         # FRP 强度
    "location": 0.35,    # 位置敏感度
    "timing": 0.20,      # 时段
}

# 风险等级阈值（综合分降序切分）
RISK_THRESHOLDS = [
    (0.75, "critical"),
    (0.55, "major"),
    (0.35, "large"),
    (0.00, "general"),
]


def _score_confidence(event: FireEvent) -> tuple[float, str]:
    """卫星置信度得分。"""
    score = {"low": 0.3, "nominal": 0.6, "high": 1.0}.get(event.confidence, 0.3)
    return score, f"{event.confidence}（{'低' if event.confidence == 'low' else '一般' if event.confidence == 'nominal' else '高'}）"


def _score_frp(event: FireEvent) -> tuple[float, str]:
    """FRP 强度得分：对数归一化，100MW 记满分。"""
    if event.frp is None or event.frp <= 0:
        return 0.3, "未知"
    # log 归一化：1MW → 0.2, 10MW → 0.6, 100MW → 1.0
    score = min(1.0, max(0.0, math.log10(max(event.frp, 0.1)) / 2 + 0.3))
    return round(score, 2), f"{event.frp:.1f} MW"


def _score_location(event: FireEvent, context: Optional[dict] = None) -> tuple[float, str]:
    """位置敏感度得分。

    取最高的那一项：
      落在保护区内      1.0
      距居民点 1km 内   0.9
      落在林区内        0.7
      其他              0.4
    """
    ctx = context or {}
    if ctx.get("in_protected_area"):
        return 1.0, "落在保护区内"
    dist_res = ctx.get("distance_to_residential_m")
    if dist_res is not None and dist_res <= 1000:
        return 0.9, f"距最近居民点 {dist_res:.0f}m（1km 内）"
    if event.in_forest:
        return 0.7, "落在林区内"
    return 0.4, "非林区"


def _score_timing(event: FireEvent) -> tuple[float, str]:
    """时段得分：夜间/黎明时段难发现，需优先核查。"""
    hour = _acq_hour(event.acq_bjt)
    if hour is None:
        return 0.5, "时间未知"
    if hour >= 22 or hour < 6:
        return 0.9, f"夜间（{hour:02d} 时）"
    if hour < 9:
        return 0.7, f"黎明时段（{hour:02d} 时）"
    if hour >= 16:
        return 0.6, f"傍晚时段（{hour:02d} 时）"
    return 0.5, f"白天（{hour:02d} 时）"


def _acq_hour(acq_bjt: str) -> Optional[int]:
    """从 ISO 字符串取小时。acq_bjt 形如 2026-12-12T15:07:00+08:00。"""
    try:
        return datetime.fromisoformat(acq_bjt).hour
    except (ValueError, TypeError):
        return None


def assess_risk(event: FireEvent, context: Optional[dict] = None) -> dict[str, Any]:
    """计算火情风险分与等级。

    返回 {"score": float, "level": str, "factors": [...], "reason": str}
    factors 每项含 name / value / weight / score，便于前端展示与答辩追溯。
    """
    parts = [
        ("confidence", "卫星置信度", _score_confidence(event)),
        ("frp", "FRP 强度", _score_frp(event)),
        ("location", "位置敏感度", _score_location(event, context)),
        ("timing", "时段", _score_timing(event)),
    ]

    factors = []
    total = 0.0
    for key, name, (score, desc) in parts:
        weight = WEIGHTS[key]
        factors.append({"name": name, "value": desc, "weight": weight, "score": score})
        total += score * weight

    score = round(total, 4)
    level = "general"
    for threshold, name in RISK_THRESHOLDS:
        if score >= threshold:
            level = name
            break

    reason = _build_reason(level, factors, event)
    return {"score": score, "level": level, "factors": factors, "reason": reason}


def _build_reason(level: str, factors: list[dict], event: FireEvent) -> str:
    """生成人类可读的一句话判定理由。

    规则：只说"扣分"和"加分"最显著的两项，避免把四个因子平铺一遍。
    """
    label = RISK_LEVEL_LABELS.get(level, level)
    ranked = sorted(factors, key=lambda f: f["score"] * f["weight"], reverse=True)
    strongest = ranked[0]
    weakest = ranked[-1]

    parts = [f"判定为{label}火情"]
    if strongest["score"] >= 0.7:
        parts.append(f"主要依据{strongest['name']}（{strongest['value']}）")
    if weakest["score"] <= 0.5:
        parts.append(f"但{weakest['name']}偏低（{weakest['value']}）")
    if event.source_count > 1:
        parts.append(f"由 {event.source_count} 次卫星检出合并")
    return "，".join(parts) + "。"


# --------------------------------------------------------------------------
# 排序与报告
# --------------------------------------------------------------------------


def work_score(event: FireEvent, now: Optional[datetime] = None) -> tuple[float, str]:
    """核查优先级得分（越高越优先核查）与理由。

    与 deadline-bot 的做法一致：**连续函数而非固定档位**，
    否则多个事件会挤在同一档位上，排序失去区分度。
    """
    now = now or now_local()
    score = 0.0
    reasons = []

    # 风险分是主项
    risk = event.risk_score if event.risk_score is not None else 0.3
    score += risk * 60
    reasons.append(f"风险分 {risk:.2f}×60")

    # 置信度加权：低置信度需要人工确认，优先级略降
    score += event.confidence_score * 20
    reasons.append(f"置信度 {event.confidence_score:.1f}×20")

    # FRP 强度
    if event.frp:
        frp_part = min(15.0, math.log10(max(event.frp, 1)) * 7)
        score += frp_part
        reasons.append(f"FRP {event.frp:.1f}MW×{frp_part:.1f}")

    # 时效：越新越优先（超过 48 小时降权）
    hours = _hours_since(event.acq_bjt, now)
    if hours is not None:
        recency = max(0.0, 15.0 - hours * 0.3)
        score += recency
        reasons.append(f"时效 {hours:.0f}h→{recency:.1f}")

    return round(score, 2), "；".join(reasons)


def _hours_since(acq_bjt: str, now: datetime) -> Optional[float]:
    try:
        t = datetime.fromisoformat(acq_bjt)
    except (ValueError, TypeError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=now.tzinfo)
    return (now - t).total_seconds() / 3600.0


def build_plan(events: list[FireEvent], now: Optional[datetime] = None, top: int = 10) -> dict[str, Any]:
    """生成核查优先级计划：按得分排序并给出每条的排序理由。"""
    now = now or now_local()
    scored = []
    for event in events:
        if event.status == "archived":
            continue
        score, reason = work_score(event, now)
        scored.append({"event": event, "score": score, "reason": reason})

    scored.sort(key=lambda x: x["score"], reverse=True)
    ranked = scored[:top]

    return {
        "total": len(scored),
        "ranked": [
            {
                "id": item["event"].id,
                "title": item["event"].summary(),
                "score": item["score"],
                "reason": item["reason"],
                "risk_level": item["event"].risk_level,
                "lat": item["event"].lat,
                "lon": item["event"].lon,
            }
            for item in ranked
        ],
    }


def build_daily(events: list[FireEvent], tasks: list[CheckTask], now: Optional[datetime] = None) -> dict[str, Any]:
    """生成每日巡检报告。"""
    now = now or now_local()
    active = [e for e in events if e.status != "archived"]

    by_level = {level: 0 for level in RISK_LEVELS}
    for event in active:
        if event.risk_level in by_level:
            by_level[event.risk_level] += 1

    plan = build_plan(active, now=now, top=5)

    return {
        "date": now.strftime("%Y-%m-%d"),
        "total_events": len(active),
        "open_tasks": len([t for t in tasks if t.is_open]),
        "by_risk_level": by_level,
        "risk_labels": RISK_LEVEL_LABELS,
        "top_priority": plan["ranked"],
        "note": "优先核查顺序按 风险分×60 + 置信度×20 + FRP项 + 时效项 排序",
    }


def build_report(events: list[FireEvent], tasks: list[CheckTask], now: Optional[datetime] = None) -> str:
    """生成可打印的巡检专报文本。"""
    now = now or now_local()
    daily = build_daily(events, tasks, now)

    lines = [
        f"森林火情巡检专报 · {daily['date']}",
        "=" * 46,
        f"火情事件总数：{daily['total_events']}　未闭环核查任务：{daily['open_tasks']}",
        "",
        "按风险分级：",
    ]
    for level in RISK_LEVELS:
        count = daily["by_risk_level"].get(level, 0)
        lines.append(f"　{RISK_LEVEL_LABELS[level]}：{count} 条")

    if daily["top_priority"]:
        lines.append("")
        lines.append("建议优先核查（按得分排序）：")
        for i, item in enumerate(daily["top_priority"], 1):
            lines.append(f"　{i}. [{item['risk_level']}] {item['title']}")
            lines.append(f"　　　得分 {item['score']}　理由：{item['reason']}")
    else:
        lines.append("")
        lines.append("当前无待核查火情。")

    return "\n".join(lines)


def make_task(event: FireEvent, rank: int = 1, context: Optional[dict] = None) -> CheckTask:
    """为火情事件生成核查任务。

    把判定依据完整带上，护林员拿到任务单就能知道"为什么这条被判为火情"。
    """
    from .models import new_id

    assessment = assess_risk(event, context)
    return CheckTask(
        id=new_id("chk"),
        event_id=event.id,
        title=f"疑似林区火情 · {event.region}" if event.region else "疑似林区火情",
        priority=rank,
        risk_level=assessment["level"],
        risk_score=assessment["score"],
        lat=event.lat,
        lon=event.lon,
        region=event.region,
        evidence={
            "satellite": event.satellite,
            "acq_bjt": event.acq_bjt,
            "confidence": event.confidence,
            "frp": event.frp,
            "in_forest": event.in_forest,
            "is_fixed_source": event.is_fixed_source,
            "source_count": event.source_count,
            "factors": assessment["factors"],
            "reason": assessment["reason"],
        },
    )
