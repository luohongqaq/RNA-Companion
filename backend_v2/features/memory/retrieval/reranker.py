"""定义记忆关联检索使用的重排端口。

粗排并回表核对正式版本后，关联检索通过本端口对候选进行排序与截断。
具体实现放在同目录下的 `<机制>_reranker.py`。
"""

from abc import ABC, abstractmethod
from collections.abc import Sequence

from ..domain.retrieval import RerankCandidate, RerankResult


class Reranker(ABC):
    """对单张查询卡的一组历史候选进行相关性重排。"""

    @abstractmethod
    async def rerank(
        self,
        query: str,
        candidates: Sequence[RerankCandidate],
        *,
        top_n: int,
        instruct: str | None = None,
    ) -> tuple[RerankResult, ...]:
        """按与查询的相关性重排候选并返回前 top_n 项。

        Args:
            query: 待匹配的新事件卡检索文本。
            candidates: 已通过 SQLite 回表核对的历史候选列表。
            top_n: 最多返回的候选数量。
            instruct: 可选的重排任务指令，省略时使用实现默认策略。

        Returns:
            按相关性降序排列的重排结果元组。
        """
