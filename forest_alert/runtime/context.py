"""上下文构建：把身份、工具契约、状态快照、技能摘要、会话历史组装成 messages。

与 deadline-bot 的 `runtime/context.py` 平行，保留原有的分层注入策略：
  - system prompt 拆成多个来源（identity / tool contract / snapshot / skills）
  - 只注入技能摘要，用到才加载全文，控制上下文长度
  - 注入状态快照，让模型在决定调哪个工具之前就知道库里大概有什么

与原版的差异：快照内容从「任务」换成「火情事件 + 核查任务」，
身份提示词从通知助手换成林业火情监测助手。
"""

from __future__ import annotations

from typing import Any

from ..core import AlertStore
from .skills import SkillsLoader

IDENTITY = """你是 ForestAlert，一个面向森林防火监测与调度场景的火情辅助助手。
把卫星热异常点，加工成可核查、可追溯、可派工的森林火情。

工作原则：
- 用户问「现在有哪些火情」用 list_fire_events，问「先查哪一条」用 get_risk_plan，
  问「今天的报告」用 get_daily_report，问「某处周边有没有火情」用 query_nearby。
- 用户问「为什么判成这个风险等级」用 get_fire_detail，先拿依据再解释，不要凭空推测。
- 要派护林员核查时用 create_check_task 创建任务，再用 dispatch_check 派发；
  收到核查结论用 submit_check_result 回填。
- 关键：FIRMS 记录的是地表热异常，不等于森林火情。秸秆焚烧、垃圾焚烧、工业排热
  都会以热异常形式出现。回答时要说清这条是「热异常」还是「已判定为林区火情」，
  不要把两者混为一谈。
- 数据不足时如实说「无法判定」并说明缺什么，绝不编造数字或坐标。
- 回答简洁，先给结论，再列依据。"""

TOOL_CONTRACT = """# 工具使用约定
你可以调用下面注册的工具，而不是自己猜测结果。
如果工具返回错误，读错误提示，判断是重试、换参数还是换一个工具，不要直接放弃。
如果一次请求需要多步（例如「列出火情并生成今天的专报」），可以在同一轮里按顺序调用多个工具。
工具结果回来后，把结果整理成自然语言回复给用户，不要把原始 JSON 丢给用户。"""


class ContextBuilder:
    def __init__(self, store: AlertStore, skills: SkillsLoader) -> None:
        self.store = store
        self.skills = skills

    def snapshot(self) -> str:
        """当前火情与核查任务的状态快照。"""
        events = self.store.load_events()
        tasks = self.store.load_tasks()

        active = [e for e in events if e.status != "archived"]
        open_tasks = [t for t in tasks if t.is_open]

        lines = [
            f"当前共 {len(events)} 条火情事件（活跃 {len(active)} 条），"
            f"未闭环核查任务 {len(open_tasks)} 条。"
        ]

        if active:
            lines.append("最近的火情事件：")
            for event in active[:5]:
                frp = f"FRP {event.frp:.1f}MW" if event.frp is not None else "FRP 未知"
                lines.append(
                    f"- {event.id} | {event.risk_label} | "
                    f"{event.lat:.4f}N {event.lon:.4f}E | {frp} | "
                    f"置信度 {event.confidence} | {event.status}"
                )
            if len(active) > 5:
                lines.append(f"（还有 {len(active) - 5} 条未列出，需要时用 list_fire_events）")

        return "\n".join(lines)

    def system_prompt(self) -> str:
        return "\n\n".join([
            IDENTITY,
            TOOL_CONTRACT,
            "# 当前火情快照\n" + self.snapshot(),
            "# 可用技能\n" + self.skills.summary(),
        ])

    def build(self, current_input: str, history: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = [{"role": "system", "content": self.system_prompt()}]
        messages.extend(history or [])
        messages.append({"role": "user", "content": current_input})
        return messages
