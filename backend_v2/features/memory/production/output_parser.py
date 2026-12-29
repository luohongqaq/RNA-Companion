"""提供各记忆链共用的模型 JSON 解析辅助方法。

子类指定各自的顶层字段，负责具体的编号还原和业务校验。
"""

import json
from typing import Any

from shared.llm_output import LlmOutputError, LlmOutputParser


class MemoryOutputParser:
    """共用模型 JSON 读取规则，按生成类型检查输出。"""

    @staticmethod
    def _read_lists(content: str, *fields: str) -> dict[str, Any]:
        """要求模型只返回协议中的数组字段，拒绝缺项和多余字段。

        Args:
            content: 模型返回的 JSON 文本。
            *fields: 顶层必须且只能出现的数组字段名。

        Returns:
            通过顶层字段和数组类型检查的 JSON 对象。

        Raises:
            LlmOutputError: 输出无法解析为对象、字段集合不符或字段值不是数组。
        """
        try:
            raw = LlmOutputParser.load_json_object(content)
        except json.JSONDecodeError as error:
            raise LlmOutputError("记忆输出不是合法的 JSON 对象。") from error
        if raw.keys() != set(fields) or any(not isinstance(raw[key], list) for key in fields):
            raise LlmOutputError(f"记忆输出必须且只能包含数组字段 {fields}")
        return raw
