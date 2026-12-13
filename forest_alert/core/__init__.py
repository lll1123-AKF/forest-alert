"""forest_alert.core：确定性的领域能力。

分层：
  core    —— models / store / analysis，领域语义与确定性计算
  runtime —— 复用的 Agent 运行时（消息总线 / 工具注册表 / 多轮循环）
  geo     —— 纯 Python 空间计算
  datasources —— 外部数据接入与归一化
"""

__version__ = "0.1.0"

from .models import (
    CHECK_VERDICTS,
    RISK_LEVEL_LABELS,
    RISK_LEVELS,
    TASK_STATUSES,
    CheckTask,
    FireEvent,
    new_id,
    now_local,
)
from .store import AlertStore
from .analysis import (
    assess_risk,
    build_daily,
    build_plan,
    build_report,
    make_task,
    work_score,
)

__all__ = [
    "FireEvent", "CheckTask", "AlertStore",
    "assess_risk", "build_plan", "build_daily", "build_report", "make_task", "work_score",
    "now_local", "new_id",
    "RISK_LEVELS", "RISK_LEVEL_LABELS", "CHECK_VERDICTS", "TASK_STATUSES",
]
