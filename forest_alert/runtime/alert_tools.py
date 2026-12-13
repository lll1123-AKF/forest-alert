"""林业火情工具集：把 core 层的确定性能力包装成 Agent 可调用的工具。

与 deadline-bot 的 `runtime/tools.py` 平行：
  - 每个工具自己声明 JSON Schema
  - 参数校验与错误回喂由 ToolRegistry 统一处理（复用 runtime 层）
  - 异常不抛给循环，而是包成带提示的 ToolResult 回填给模型

林业工具集与原工具集的关键差别：
  1. 读操作占比更高（查询、空间统计、研判），写操作只有派工与回填
  2. 有一个"生成研判专报"的复合工具，对应业务里的每日巡检
  3. 空间参数（lat/lon/radius）是核心，不是附属
"""

from __future__ import annotations

import json
from typing import Any, Callable, Optional

from ..core import (
    CHECK_VERDICTS,
    RISK_LEVEL_LABELS,
    AlertStore,
    assess_risk,
    build_daily,
    build_plan,
    build_report,
    make_task,
    now_local,
)
from ..geo import haversine_m
from .tools import ToolRegistry, ToolResult, ToolSpec, _obj


def build_alert_registry(
    store: AlertStore,
    scheduler: Any = None,
    fire_records: Optional[list] = None,
) -> ToolRegistry:
    """构造火情工具集。

    fire_records 可选：传入当前已加载的归一化火点，供空间查询工具使用。
    """
    registry = ToolRegistry()

    # ------------------------------------------------------------------
    # 查询类
    # ------------------------------------------------------------------

    def list_fire_events(status: str = "") -> str:
        """列出火情事件。"""
        events = store.load_events()
        if status:
            events = [e for e in events if e.status == status]
        if not events:
            return "当前没有火情事件。"
        lines = [f"共 {len(events)} 条火情事件："]
        for event in events[:30]:
            lines.append(
                f"- {event.id} | {event.risk_label} | {event.lat:.4f}N {event.lon:.4f}E "
                f"| 置信度 {event.confidence} | {event.status} | {event.title if hasattr(event, 'title') else event.region or ''}"
            )
        return "\n".join(lines)

    def query_nearby(lat: float, lon: float, radius_m: int = 5000) -> str:
        """查询指定坐标给定半径内的火情事件，按距离排序。"""
        events = store.load_events()
        hits = []
        for event in events:
            dist = haversine_m(lat, lon, event.lat, event.lon)
            if dist <= radius_m:
                hits.append((dist, event))
        if not hits:
            return f"以 {lat:.4f}N {lon:.4f}E 为中心 {radius_m}m 半径内没有火情事件。"

        hits.sort(key=lambda x: x[0])
        lines = [f"以 {lat:.4f}N {lon:.4f}E 为中心 {radius_m}m 内共 {len(hits)} 条火情："]
        for dist, event in hits[:20]:
            lines.append(
                f"- {event.risk_label} | 距离 {dist:.0f}m | {event.lat:.4f}N {event.lon:.4f}E "
                f"| 置信度 {event.confidence} | id={event.id}"
            )
        return "\n".join(lines)

    def get_fire_detail(event_id: str) -> str:
        """查看单条火情的完整判定依据。"""
        event = store.get_event(event_id)
        if event is None:
            return f"找不到火情事件 {event_id}，请先用 list_fire_events 查看 id。"
        payload = {
            "id": event.id,
            "坐标": f"{event.lat:.5f}N {event.lon:.5f}E",
            "区域": event.region,
            "卫星": event.satellite,
            "过境时间": event.acq_bjt,
            "置信度": event.confidence,
            "FRP": event.frp,
            "落在林地": event.in_forest,
            "固定热源": event.is_fixed_source,
            "合并检出数": event.source_count,
            "风险分": event.risk_score,
            "风险等级": event.risk_label,
            "判定理由": event.risk_reason_text,
            "因子明细": event.risk_reasons,
            "状态": event.status,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def get_risk_plan(top: int = 5) -> str:
        """按核查优先级排序，给出每条的理由。"""
        plan = build_plan(store.load_events(), now=now_local(), top=top)
        if not plan["ranked"]:
            return "当前没有待核查的火情。"
        lines = [f"共 {plan['total']} 条火情，建议优先核查顺序："]
        for i, item in enumerate(plan["ranked"], 1):
            lines.append(
                f"{i}. [{RISK_LEVEL_LABELS.get(item['risk_level'], item['risk_level'])}] "
                f"得分 {item['score']} | {item['title']}"
            )
            lines.append(f"   理由：{item['reason']}")
        return "\n".join(lines)

    def get_daily_report() -> str:
        """生成每日巡检报告。"""
        daily = build_daily(store.load_events(), store.load_tasks(), now=now_local())
        lines = [
            f"火情巡检日报 · {daily['date']}",
            f"火情事件总数：{daily['total_events']}　未闭环核查任务：{daily['open_tasks']}",
            "按风险分级：",
        ]
        for level, count in daily["by_risk_level"].items():
            lines.append(f"    {RISK_LEVEL_LABELS.get(level, level)}：{count} 条")
        if daily["top_priority"]:
            lines.append("优先核查：")
            for i, item in enumerate(daily["top_priority"], 1):
                lines.append(f"    {i}. {item['title']}（得分 {item['score']}）")
        return "\n".join(lines)

    def generate_bulletin() -> str:
        """生成可打印的巡检专报。"""
        return build_report(store.load_events(), store.load_tasks(), now=now_local())

    # ------------------------------------------------------------------
    # 写操作类
    # ------------------------------------------------------------------

    def dispatch_check(task_id: str, note: str = "") -> str:
        """派发核查任务（pending → dispatched）。"""
        if not store.update_task(task_id, status="dispatched"):
            return f"找不到核查任务 {task_id}，请先用 list_check_tasks 查看 id。"
        task = store.get_task(task_id)
        if task is None:
            return f"任务 {task_id} 状态更新后读取失败。"
        lines = [f"已派发核查任务 {task_id}。", task.to_report()]
        if note:
            lines.append(f"派工备注：{note}")
        return "\n".join(lines)

    def submit_check_result(
        task_id: str,
        verdict: str,
        notes: str = "",
        checked_by: str = "",
    ) -> str:
        """回填核查结论（dispatched → confirmed）。"""
        if verdict not in CHECK_VERDICTS:
            return (
                f"未知的核查结论：{verdict}。"
                f"可用值：{'、'.join(CHECK_VERDICTS.keys())}"
            )
        ok = store.update_task(
            task_id,
            status="confirmed",
            check_result={
                "verdict": verdict,
                "notes": notes,
                "checked_by": checked_by or "未署名",
            },
        )
        if not ok:
            return f"找不到核查任务 {task_id}。"

        # 同步更新火情事件状态与结论
        task = store.get_task(task_id)
        if task is not None:
            store.update_event(
                task.event_id,
                status="confirmed",
                check_verdict=verdict,
                check_notes=notes,
                checked_by=checked_by or "未署名",
            )

        return (
            f"已记录核查结论：{CHECK_VERDICTS[verdict]}（任务 {task_id}）。"
            f"火情事件状态已同步为 confirmed。"
        )

    def list_check_tasks(status: str = "") -> str:
        """列出核查任务。"""
        tasks = store.load_tasks()
        if status:
            tasks = [t for t in tasks if t.status == status]
        if not tasks:
            return "当前没有核查任务。"
        lines = [f"共 {len(tasks)} 条核查任务："]
        for task in tasks[:30]:
            lines.append(
                f"- {task.id} | {RISK_LEVEL_LABELS.get(task.risk_level, task.risk_level)} "
                f"| {task.status} | 优先级 {task.priority} | {task.lat:.4f}N {task.lon:.4f}E"
            )
        return "\n".join(lines)

    def create_check_task(event_id: str) -> str:
        """为火情事件创建核查任务。"""
        event = store.get_event(event_id)
        if event is None:
            return f"找不到火情事件 {event_id}。"
        task = make_task(event)
        ok, message = store.add_task(task)
        if not ok:
            return f"创建失败：{message}"
        return f"已创建核查任务 {task.id}。\n{task.to_report()}"

    def schedule_scan(cron_expr: str, message: str) -> str:
        """创建定时巡检任务，到点自动生成当日专报。"""
        if scheduler is None:
            return "调度器未启用，无法创建定时任务。"
        job = scheduler.add(cron_expr, message)
        return f"已创建定时巡检 {job.job_id}：{cron_expr} → {message}"

    # ------------------------------------------------------------------
    # 注册
    # ------------------------------------------------------------------

    registry.register(ToolSpec(
        name="list_fire_events",
        description="列出火情事件。可用 status 过滤（pending/dispatched/confirmed/archived）。",
        parameters=_obj({"status": {"type": "string", "enum": ["", "pending", "dispatched", "confirmed", "archived"]}}),
        handler=list_fire_events,
        read_only=True,
    ))

    registry.register(ToolSpec(
        name="query_nearby",
        description="查询指定坐标给定半径（米）内的火情事件，按距离排序。用于判断某处周边是否有火情。",
        parameters=_obj({
            "lat": {"type": "number"},
            "lon": {"type": "number"},
            "radius_m": {"type": "integer"},
        }, ["lat", "lon"]),
        handler=query_nearby,
        read_only=True,
    ))

    registry.register(ToolSpec(
        name="get_fire_detail",
        description="查看单条火情的完整判定依据，包括各风险因子的取值与权重。回答「为什么判成这个风险等级」时先用它。",
        parameters=_obj({"event_id": {"type": "string"}}, ["event_id"]),
        handler=get_fire_detail,
        read_only=True,
    ))

    registry.register(ToolSpec(
        name="get_risk_plan",
        description="按核查优先级排序火情，给出每条的得分与排序理由。回答「先查哪一条」用这个。",
        parameters=_obj({"top": {"type": "integer"}}),
        handler=get_risk_plan,
        read_only=True,
    ))

    registry.register(ToolSpec(
        name="get_daily_report",
        description="生成当日火情巡检报告：总数、按风险分级分布、优先核查清单。",
        parameters=_obj({}),
        handler=get_daily_report,
        read_only=True,
    ))

    registry.register(ToolSpec(
        name="generate_bulletin",
        description="生成可打印的巡检专报文本，含优先级清单与每条的排序理由。",
        parameters=_obj({}),
        handler=generate_bulletin,
        read_only=True,
    ))

    registry.register(ToolSpec(
        name="list_check_tasks",
        description="列出核查任务及其状态（pending/dispatched/confirmed/archived）。",
        parameters=_obj({"status": {"type": "string", "enum": ["", "pending", "dispatched", "confirmed", "archived"]}}),
        handler=list_check_tasks,
        read_only=True,
    ))

    registry.register(ToolSpec(
        name="create_check_task",
        description="为指定火情事件创建核查任务，附带完整判定依据。",
        parameters=_obj({"event_id": {"type": "string"}}, ["event_id"]),
        handler=create_check_task,
    ))

    registry.register(ToolSpec(
        name="dispatch_check",
        description="派发核查任务给护林员，任务状态从 pending 变为 dispatched。",
        parameters=_obj({"task_id": {"type": "string"}, "note": {"type": "string"}}, ["task_id"]),
        handler=dispatch_check,
    ))

    registry.register(ToolSpec(
        name="submit_check_result",
        description="回填护林员的核查结论，任务状态变为 confirmed，并同步更新火情事件。",
        parameters=_obj({
            "task_id": {"type": "string"},
            "verdict": {"type": "string", "enum": list(CHECK_VERDICTS.keys())},
            "notes": {"type": "string"},
            "checked_by": {"type": "string"},
        }, ["task_id", "verdict"]),
        handler=submit_check_result,
    ))

    registry.register(ToolSpec(
        name="schedule_scan",
        description="创建定时巡检，到点自动生成当日火情专报。cron_expr 形如 '0 8 * * *'（每天 8 点）。",
        parameters=_obj({"cron_expr": {"type": "string"}, "message": {"type": "string"}}, ["cron_expr", "message"]),
        handler=schedule_scan,
    ))

    return registry
