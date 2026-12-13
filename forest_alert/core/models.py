"""森林火情领域模型。

与 deadline-bot 的 `models.py` 平行：Agent Runtime 层只依赖这里的
`FireEvent` / `CheckTask` 与 `AlertStore`，不感知具体字段语义。

设计要点：
  - `FireEvent` 描述一个卫星热异常经判别后的火情事件
  - `CheckTask` 描述派给护林员的核查任务，含完整判定依据
  - 两者通过 `event_id` 关联，一个火情事件对应零到多个核查任务
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone, timedelta
from typing import Any, Optional

# 卫星置信度归一化映射
CONFIDENCE_SCORES = {"low": 0.3, "nominal": 0.6, "high": 1.0}

# 风险等级（由高到低）
RISK_LEVELS = ["critical", "major", "large", "general"]
RISK_LEVEL_LABELS = {
    "critical": "特别重大",
    "major": "重大",
    "large": "较大",
    "general": "一般",
}

# 核查结论枚举
CHECK_VERDICTS = {
    "forest_fire": "确认森林火情",
    "farmland_burn": "农田焚烧",
    "stubble_burn": "秸秆焚烧",
    "industrial_heat": "工业热源",
    "false_alarm": "误报",
}

# 核查任务状态机
TASK_STATUSES = ["pending", "dispatched", "confirmed", "archived"]


def now_local() -> datetime:
    """本地时间（东八区）。系统统一用北京时间表达，避免时区歧义。"""
    return datetime.now(timezone(timedelta(hours=8)))


def new_id(prefix: str) -> str:
    """生成带前缀的唯一 ID：evt_20261212_a3f2"""
    import hashlib
    import os

    stamp = now_local().strftime("%Y%m%d")
    salt = hashlib.sha256(os.urandom(16)).hexdigest()[:4]
    return f"{prefix}_{stamp}_{salt}"


@dataclass
class FireEvent:
    """一个经过判别的火情事件（由一个或多个热异常记录聚合而成）。"""

    id: str
    created_at: str = field(default_factory=lambda: now_local().isoformat())

    # ---- 位置 ----
    lat: float = 0.0
    lon: float = 0.0
    region: Optional[str] = None          # 所属县/林区名

    # ---- 观测属性 ----
    satellite: str = ""                    # VIIRS_NOAA20 等
    acq_bjt: str = ""                      # 北京时间 ISO
    confidence: str = "nominal"            # low / nominal / high
    confidence_score: float = 0.6
    frp: Optional[float] = None            # 火辐射功率 MW
    daynight: str = "D"

    def __post_init__(self) -> None:
        """保证 confidence 与 confidence_score 始终一致。

        构造函数允许只传 confidence（如 confidence="high"），
        此时 score 必须自动同步，否则排序与分级会用错值。
        """
        expected = CONFIDENCE_SCORES.get(self.confidence)
        if expected is not None and abs(self.confidence_score - expected) > 1e-9:
            self.confidence_score = expected

    # ---- 判别结果 ----
    cluster_id: Optional[int] = None       # 事件聚类 ID
    is_fixed_source: bool = False          # 是否固定热源（判据 1）
    in_forest: bool = False                # 是否落在林地（判据 3）
    source_count: int = 1                  # 合并了几条原始记录

    # ---- 风险分级 ----
    risk_score: Optional[float] = None
    risk_level: Optional[str] = None
    risk_reasons: list[dict] = field(default_factory=list)   # 判定依据（因子列表）
    risk_reason_text: str = ""             # 人类可读的一句话理由

    # ---- 核查状态 ----
    status: str = "pending"                # pending / dispatched / confirmed / archived
    check_verdict: Optional[str] = None
    check_notes: str = ""
    checked_by: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FireEvent":
        known = set(cls.__dataclass_fields__.keys())
        return cls(**{k: v for k, v in data.items() if k in known})

    @property
    def risk_label(self) -> str:
        return RISK_LEVEL_LABELS.get(self.risk_level or "", "未定级")

    def summary(self) -> str:
        """一行摘要，用于 Agent 回复与清单展示。"""
        frp = f"FRP {self.frp:.1f}MW" if self.frp is not None else "FRP 未知"
        return (
            f"{self.risk_label}火情 · {self.lat:.4f}N {self.lon:.4f}E · "
            f"{frp} · 置信度 {self.confidence} · 来源 {self.satellite}"
        )


@dataclass
class CheckTask:
    """派给护林员的核查任务。"""

    id: str
    event_id: str
    created_at: str = field(default_factory=lambda: now_local().isoformat())

    title: str = ""
    priority: int = 1                      # 1 最高
    risk_level: str = "general"
    risk_score: Optional[float] = None

    lat: float = 0.0
    lon: float = 0.0
    region: Optional[str] = None

    evidence: dict[str, Any] = field(default_factory=dict)   # 完整判定依据
    status: str = "pending"                # pending / dispatched / confirmed / archived

    dispatched_at: Optional[str] = None
    checked_at: Optional[str] = None
    check_result: Optional[dict] = None    # {"verdict": ..., "notes": ..., "checked_by": ...}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CheckTask":
        known = set(cls.__dataclass_fields__.keys())
        return cls(**{k: v for k, v in data.items() if k in known})

    @property
    def is_open(self) -> bool:
        return self.status in ("pending", "dispatched")

    def to_report(self) -> str:
        """生成核查任务单文本（可打印/可推送）。"""
        lines = [
            f"【{RISK_LEVEL_LABELS.get(self.risk_level, '未定级')}火情核查】{self.title}",
            f"坐标：{self.lat:.5f}N, {self.lon:.5f}E" + (f"　区域：{self.region}" if self.region else ""),
            f"判定依据：{self.evidence.get('reason', '（无）')}",
        ]
        for factor in self.evidence.get("factors", []):
            lines.append(
                f"　- {factor.get('name')}：{factor.get('value')}（权重 {factor.get('weight')}，得分 {factor.get('score')}）"
            )
        lines.append(f"状态：{self.status}　任务号：{self.id}")
        return "\n".join(lines)
