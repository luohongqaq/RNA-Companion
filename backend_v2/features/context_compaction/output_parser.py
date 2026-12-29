"""解析摘要并核对来源和篇幅。

结构规则由摘要文档维护。这里按本次请求的来源清单与额度验收，交由任务执行器发布。
"""

import json
from collections.abc import Mapping

from shared.llm_output import LlmOutputParser
from shared.tokens import TokenCounter

from .domain.policy import HandoffPolicy
from .domain.summary import GeneratedSummary, SummaryDocument, SummaryOutputError


class CompactionOutputParser:
    """将模型正文解析成可发布的摘要。"""

    def __init__(self, counter: TokenCounter, policy: HandoffPolicy) -> None:
        """保存用于核对摘要预算的计数器与额度。"""
        self._counter = counter
        self._policy = policy

    def parse(self, content: str, payload: Mapping[str, object]) -> GeneratedSummary:
        """根据本次输入验收模型生成的摘要。

        Args:
            content: 模型返回的正文。
            payload: 生成时使用的输入，包含允许引用的来源。

        Returns:
            通过校验的摘要发布材料。
        """
        document = SummaryDocument.from_json(CompactionOutputParser._load_json(content))
        self._check_summary(document, payload)
        return document.for_publication()

    def _check_summary(
        self, document: SummaryDocument, payload: Mapping[str, object],
    ) -> None:
        """核对摘要引用范围与交接额度。

        Args:
            document: 模型写的摘要。
            payload: 这次发出去的输入，里面带着允许引用的来源。

        Raises:
            SummaryOutputError: 引用了范围外的来源或超过交接额度。
        """

        allowed = {
            (item["turn_id"], item["revision"])
            for item in payload["allowed_source_refs"]  # type: ignore[index]
        }
        for ref in document.collect_source_refs():
            if (ref.turn_id, ref.revision) not in allowed:
                raise SummaryOutputError(f"摘要引用了冻结范围外的来源：{ref.turn_id}")
        # 短对话的指代、承诺等交接信息可能比原话长，统一按实际交接文本的预算验收。
        tokens = self._counter.count(document.render())
        if tokens > self._policy.summary_limit_tokens:
            raise SummaryOutputError(
                f"摘要写了 {tokens} token，超过上限 {self._policy.summary_limit_tokens}。"
            )

    @staticmethod
    def _load_json(content: str) -> object:
        """把模型正文读成 JSON，允许外面包一层代码围栏。

        Args:
            content: 模型返回的正文。

        Returns:
            解析后的 JSON。

        Raises:
            SummaryOutputError: 正文不是合法的 JSON 对象。
        """

        try:
            return LlmOutputParser.load_json_object(content)
        except json.JSONDecodeError as error:
            raise SummaryOutputError(f"模型摘要不是合法 JSON：{error.msg}") from error
