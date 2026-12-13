"""工具系统：Tool 契约 + 注册表 + 参数校验 + 错误回喂。

本文件只包含**框架层**的工具契约（ToolSpec / ToolRegistry / 参数校验 / 错误回喂），
不包含任何领域业务逻辑。林业火情的具体工具集在 ``alert_tools.py``。

设计来源：nanobot 的 ``agent/tools/base.py`` 与 ``agent/tools/registry.py``。
三个照搬的关键决策：

1. 每个工具自己声明 JSON Schema（name / description / parameters），
   ``definitions()`` 缓存并**稳定排序**，避免每轮 prompt 变化导致 cache 失效。
2. ``prepare_call()`` 在执行前做参数校验和名称纠错建议。
3. 异常**不抛给循环**，而是包成带提示的 ToolResult 文本回填给模型，
   让模型自己决定重试还是换路——这是 agent 能自愈的核心。

工具是「函数」，SKILL.md 是「说明书」，两者分开才能热插拔。

复用说明：本文件的工具契约层复用自主开发的 Agent 框架项目 deadline-bot（MIT License）。
"""

from __future__ import annotations

import difflib
import json
from dataclasses import dataclass
from typing import Any, Callable


_ERROR_HINT = "\n[请结合用户目标判断是否需要重试或换一种做法。]"


class ToolResult(str):
    """字符串结果 + 结构化错误标记。"""

    is_error: bool

    def __new__(cls, content: str, *, is_error: bool = False) -> "ToolResult":
        obj = str.__new__(cls, content)
        obj.is_error = is_error
        return obj


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., str]
    read_only: bool = False

    def to_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def _obj(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required or []}


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self._cache: list[dict[str, Any]] | None = None

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec
        self._cache = None

    @property
    def tool_names(self) -> list[str]:
        return sorted(self._tools)

    def definitions(self) -> list[dict[str, Any]]:
        if self._cache is None:
            self._cache = [self._tools[name].to_schema() for name in self.tool_names]
        return self._cache

    @staticmethod
    def _coerce(args: Any) -> Any:
        if isinstance(args, str):
            stripped = args.strip()
            if stripped.startswith("{"):
                try:
                    return json.loads(stripped)
                except json.JSONDecodeError:
                    pass
            return {"text": stripped}
        return args if isinstance(args, dict) else {}

    def _validate(self, spec: ToolSpec, args: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        schema = spec.parameters or {}
        for key in schema.get("required", []):
            if key not in args:
                errors.append(f"缺少必填参数 {key}")
        props = schema.get("properties", {})
        for key, value in args.items():
            rule = props.get(key)
            if rule is None:
                errors.append(f"未知参数 {key}")
                continue
            expected = rule.get("type")
            if expected == "string" and not isinstance(value, str):
                errors.append(f"{key} 应为字符串")
            elif expected == "integer" and (not isinstance(value, int) or isinstance(value, bool)):
                errors.append(f"{key} 应为整数")
            if "enum" in rule and value not in rule["enum"]:
                errors.append(f"{key} 只能是 {rule['enum']}")
        return errors

    def prepare_call(self, name: str, args: Any) -> tuple[ToolSpec | None, dict[str, Any], str | None]:
        spec = self._tools.get(name)
        if spec is None:
            close = difflib.get_close_matches(name, self.tool_names, n=1)
            hint = f" 是否想用 '{close[0]}'？" if close else ""
            return None, {}, (
                f"错误：工具 '{name}' 不存在。{hint}可用工具：{', '.join(self.tool_names)}"
            )
        args = self._coerce(args)
        errors = self._validate(spec, args)
        if errors:
            return spec, args, f"错误：工具 '{name}' 参数不合法：{'；'.join(errors)}"
        return spec, args, None

    def execute(self, name: str, args: Any) -> ToolResult:
        spec, args, error = self.prepare_call(name, args)
        if error:
            return ToolResult(error + _ERROR_HINT, is_error=True)
        assert spec is not None
        try:
            return ToolResult(str(spec.handler(**args)))
        except Exception as exc:  # 关键：异常转成可恢复的文本
            return ToolResult(f"工具 {name} 执行失败：{exc}" + _ERROR_HINT, is_error=True)
