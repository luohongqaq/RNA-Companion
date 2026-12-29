"""定义在线召回的向量查询端口。

目录版本由仓储提供，端口只返回命中位置和粗排分，不读取正式正文。
"""

from abc import ABC, abstractmethod

from contracts.memory import SemanticSearchRequest

from ..domain.retrieval import SnapshotIndexVersions, SnapshotVectorHit


class SnapshotSearch(ABC):
    """在固定目录内检索独立事件与主题。"""

    @abstractmethod
    async def search(
        self, request: SemanticSearchRequest, versions: SnapshotIndexVersions, *, limit: int,
    ) -> tuple[SnapshotVectorHit, ...]:
        """共用查询向量，按集合分别取候选。

        Args:
            request: 角色、检索线索及粗排前的日期约束。
            versions: 两路可见版本。
            limit: 每路粗排最多读取的文档组数。

        Returns:
            尚未按文档归并的分区命中。
        """
