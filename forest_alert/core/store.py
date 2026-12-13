"""火情与核查任务的持久化。

沿用 deadline-bot 的设计取舍：JSON 文件当"agent 的记忆"而非数据库。
理由在这个演示规模下成立，且三个好处是数据库给不了的：
  - 人能直接打开看
  - git 能 diff（groundtruth 目录必须入库，见 .gitignore）
  - 零依赖、零配置

真实产品里这一层换成 SQLite + 空间索引，接口保持不变即可。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Optional

from .models import CheckTask, FireEvent, now_local


class AlertStore:
    """火情事件 + 核查任务的存储。

    两个集合写在同一个 JSON 文件里（`{"events": [...], "tasks": [...]}`），
    保证事件与任务的关联在一次原子写里同步落盘，不会出现半更新。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    # ---------- 基础读写 ----------

    def _load_raw(self) -> dict:
        if not self.path.exists():
            return {"events": [], "tasks": []}
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (json.JSONDecodeError, OSError):
            return {"events": [], "tasks": []}
        if not isinstance(data, dict):
            return {"events": [], "tasks": []}
        data.setdefault("events", [])
        data.setdefault("tasks", [])
        return data

    def load_events(self) -> list[FireEvent]:
        return [FireEvent.from_dict(d) for d in self._load_raw().get("events", [])]

    def load_tasks(self) -> list[CheckTask]:
        return [CheckTask.from_dict(d) for d in self._load_raw().get("tasks", [])]

    def save(self, events: list[FireEvent], tasks: list[CheckTask]) -> None:
        """原子写：先写临时文件再替换，避免中途崩溃留下半个 JSON。"""
        payload = json.dumps(
            {
                "events": [e.to_dict() for e in events],
                "tasks": [t.to_dict() for t in tasks],
            },
            ensure_ascii=False,
            indent=2,
        )
        fd, tmp_name = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_name, self.path)
        except BaseException:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    # ---------- 火情事件操作 ----------

    def add_event(self, event: FireEvent) -> tuple[bool, str]:
        """返回 (是否新增, 说明)。

        去重规则：同一天内、空间距离小于 200m 的事件视为同一事件。
        """
        events = self.load_events()
        for existing in events:
            if existing.status == "archived":
                continue
            if existing.acq_bjt[:10] != event.acq_bjt[:10]:
                continue
            if _haversine_m(existing.lat, existing.lon, event.lat, event.lon) <= 200:
                return False, f"已存在同一事件：{existing.id}"
        events.append(event)
        self.save(events, self.load_tasks())
        return True, event.id

    def get_event(self, event_id: str) -> Optional[FireEvent]:
        for event in self.load_events():
            if event.id == event_id:
                return event
        return None

    def update_event(self, event_id: str, **fields) -> bool:
        allowed = set(FireEvent.__dataclass_fields__.keys()) - {"id", "created_at"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"不允许修改的字段：{', '.join(sorted(unknown))}")
        events = self.load_events()
        for event in events:
            if event.id == event_id:
                for key, value in fields.items():
                    if value is not None:
                        setattr(event, key, value)
                self.save(events, self.load_tasks())
                return True
        return False

    # ---------- 核查任务操作 ----------

    def add_task(self, task: CheckTask) -> tuple[bool, str]:
        """返回 (是否新增, 说明)。同一事件的未关闭任务不重复创建。"""
        tasks = self.load_tasks()
        for existing in tasks:
            if existing.event_id == task.event_id and existing.is_open:
                return False, f"该事件已有未关闭的核查任务：{existing.id}"
        tasks.append(task)
        self.save(self.load_events(), tasks)
        return True, task.id

    def get_task(self, task_id: str) -> Optional[CheckTask]:
        for task in self.load_tasks():
            if task.id == task_id:
                return task
        return None

    def update_task(self, task_id: str, **fields) -> bool:
        """修改核查任务。

        状态机约束：只能沿 pending → dispatched → confirmed → archived 单向推进，
        不允许回退。违反时抛 ValueError，让调用方（以及 Agent）拿到明确错误。
        """
        allowed = set(CheckTask.__dataclass_fields__.keys()) - {"id", "created_at", "event_id"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"不允许修改的字段：{', '.join(sorted(unknown))}")

        tasks = self.load_tasks()
        for task in tasks:
            if task.id != task_id:
                continue
            new_status = fields.get("status")
            if new_status and new_status != task.status:
                _assert_transition(task.status, new_status)
            for key, value in fields.items():
                if value is not None:
                    setattr(task, key, value)
            if new_status == "dispatched" and not task.dispatched_at:
                task.dispatched_at = now_local().isoformat()
            if new_status == "confirmed":
                task.checked_at = now_local().isoformat()
            self.save(self.load_events(), tasks)
            return True
        return False

    def pending_tasks(self) -> list[CheckTask]:
        return [t for t in self.load_tasks() if t.is_open]

    def remove(self, task_id: str) -> bool:
        tasks = self.load_tasks()
        remaining = [t for t in tasks if t.id != task_id]
        if len(remaining) == len(tasks):
            return False
        self.save(self.load_events(), remaining)
        return True

    def clear_closed(self) -> int:
        tasks = self.load_tasks()
        remaining = [t for t in tasks if t.is_open]
        removed = len(tasks) - len(remaining)
        if removed:
            self.save(self.load_events(), remaining)
        return removed


def _assert_transition(old: str, new: str) -> None:
    """核查任务状态只能单向推进。"""
    from .models import TASK_STATUSES

    if new_status_index(new) < new_status_index(old):
        raise ValueError(f"状态不能回退：{old} → {new}")
    if new not in TASK_STATUSES:
        raise ValueError(f"未知状态：{new}")


def new_status_index(status: str) -> int:
    from .models import TASK_STATUSES

    return TASK_STATUSES.index(status) if status in TASK_STATUSES else -1


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """大圆距离（米）。Earth radius = 6371008.8 m (WGS84 平均半径)。"""
    import math

    r = 6371008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))
