"""统一生成选材工具声明并校验参数。

各分支提供自己的工具表和交卷工具，声明与运行时校验使用同一个适配器。
"""

from enum import StrEnum
from typing import Generic, TypeVar

from pydantic import TypeAdapter

Arguments = TypeVar("Arguments")


class ToolDefinitions(Generic[Arguments]):
    """按工具名查找参数类型，强制交卷时只暴露提交工具。"""

    submission_tool: StrEnum
    _tools: dict[StrEnum, tuple[str, TypeAdapter]]

    @classmethod
    def build(cls, *, submission_only: bool = False) -> list[dict]:
        """生成本轮模型可用的工具声明。

        Args:
            submission_only: 进入交卷阶段时仅向模型提供提交工具。

        Returns:
            每个工具的名称、说明和参数 JSON Schema。
        """
        tools = []
        for name, (description, adapter) in cls._tools.items():
            if submission_only and name != cls.submission_tool:
                continue
            schema = adapter.json_schema()
            # Pydantic 将嵌套数据类的 Schema 放在 $defs 中。
            nested_schemas = schema.get("$defs", {}).values()

            # 根参数和嵌套参数都禁止模型添加未声明的字段。
            for parameter_schema in (schema, *nested_schemas):
                if parameter_schema.get("type") == "object":
                    parameter_schema["additionalProperties"] = False

            tools.append({"type": "function", "function": {
                "name": name.value, "description": description, "parameters": schema,
            }})
        return tools

    @classmethod
    def parse_arguments(cls, name: str, arguments: str) -> Arguments:
        """按工具名解析模型提交的 JSON 参数。

        Args:
            name: 模型请求的工具名。
            arguments: 单个工具调用的原始参数 JSON。

        Returns:
            对应工具的不可变参数对象。

        Raises:
            ValueError: 未知工具、参数类型错误或字段组合无效，供执行器反馈给模型。
        """
        try:
            _, adapter = cls._tools[name]
        except KeyError as error:
            raise ValueError(f"未知选材工具：{name}") from error
        return adapter.validate_json(arguments, strict=True, extra="forbid")
