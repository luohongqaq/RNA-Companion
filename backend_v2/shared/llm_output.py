"""为回复、摘要压缩和记忆模块提供共用的模型输出解析器。

解析器去掉代码围栏并读取 JSON 对象。各模块负责校验业务字段，
将 json.JSONDecodeError 转换为对应的输出异常，再由调用方决定如何纠错。
"""

import json
import re
from collections.abc import Sequence
from typing import Any

from .errors import TemporaryFailure


class LlmOutputError(TemporaryFailure):
    """模型返回的内容无法采用，允许当前阶段重新生成。"""

    code = "llm_output_invalid"

    def __init__(
        self, message: str | Sequence[str], *, error_type: str | None = None,
        status_code: int | None = None, provider_code: str | None = None, model: str | None = None,
    ) -> None:
        """保留逐项纠错反馈，同时提供一条可记录的错误描述。

        Args:
            message: 单条说明或按输出位置排列的错误清单。
            error_type: 输出错误的诊断类型。
            status_code: 供应商响应状态码。
            provider_code: 供应商错误码。
            model: 本次调用使用的模型。
        """
        self.errors = (message,) if isinstance(message, str) else tuple(message)
        super().__init__(
            "；".join(self.errors), error_type=error_type, status_code=status_code,
            provider_code=provider_code, model=model,
        )


class LlmOutputParser:
    """解析模型返回的 JSON，业务字段由各模块自行校验。"""

    _FENCED = re.compile(r"^\s*```(?:json)?\s*\n(.*?)\n\s*```\s*$", re.DOTALL)

    @classmethod
    def load_json_object(cls, text: str) -> dict[str, Any]:
        """将模型正文解析为 JSON 对象。

        Args:
            text: 模型返回的正文，允许外包一层代码围栏。

        Returns:
            解析后的 JSON 对象。

        Raises:
            json.JSONDecodeError: JSON 语法错误、任一对象内有重复键或根值不是对象。
        """

        # 在构造字典前检查每层的键，避免后一个值覆盖前一个值。
        try:
            value = json.loads(cls.strip_code_fence(text), object_pairs_hook=cls._unique_object)
        except json.JSONDecodeError:
            raise
        except ValueError as error:
            raise json.JSONDecodeError(str(error), text, 0) from error
        if not isinstance(value, dict):
            raise json.JSONDecodeError("根不是 JSON 对象。", text, 0)
        return value

    @classmethod
    def strip_code_fence(cls, text: str) -> str:
        """去掉包住整段模型正文的代码围栏。

        Args:
            text: 模型返回的正文。

        Returns:
            去掉围栏和首尾空白的文本。没有围栏时只去掉首尾空白。
        """

        match = cls._FENCED.match(text)
        return (match.group(1) if match else text).strip()

    @staticmethod
    def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        """从 JSON 解码器传入的键值对构造字典。

        Args:
            pairs: 当前对象的全部键值对。

        Returns:
            当前对象对应的字典。

        Raises:
            ValueError: 同一对象内出现重复键。
        """

        data: dict[str, Any] = {}
        for key, value in pairs:
            if key in data:
                raise ValueError(f"JSON 里出现重复的键：{key}")
            data[key] = value
        return data
