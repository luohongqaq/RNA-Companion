"""按稠密向量分原序返回的恒等重排实现。

不加载本地模型、不发起网络请求，供纯向量基线、离线测试及未配置重排密钥时使用。
"""

from collections.abc import Sequence

from ..domain.retrieval import RerankCandidate, RerankResult
from .reranker import Reranker


class IdentityReranker(Reranker):
    """保持稠密检索顺序，按分数降序、标识升序截断前 top_n 项。"""

    async def rerank(
        self,
        query: str,
        candidates: Sequence[RerankCandidate],
        *,
        top_n: int,
        instruct: str | None = None,
    ) -> tuple[RerankResult, ...]:
        """原样沿用稠密分数排序并截取前 top_n 项。

        Args:
            query: 查询文本（恒等实现不使用）。
            candidates: 待排序的候选列表。
            top_n: 最多返回条数。
            instruct: 可选指令（恒等实现不使用）。

        Returns:
            按稠密分降序、候选标识升序排列的结果。
        """
        if not candidates or top_n <= 0:
            return ()
        ordered = sorted(candidates, key=lambda item: (-item.dense_score, item.candidate_id))
        return tuple(RerankResult(item.candidate_id, item.dense_score) for item in ordered[:top_n])
