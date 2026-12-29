"""使用同一个查询向量并发检索固定快照的事件和主题。

先在 Qdrant 内限制角色、编码模型、正式版本和日期，避免范围外结果占用粗排名额。
单路故障保留另一侧结果，两路都不可用时向调用方报告失败。
"""

import asyncio
import logging

from qdrant_client import AsyncQdrantClient, models

from contracts.memory import DateFilterKind, SemanticSearchRequest
from shared.errors import TemporaryFailure

from ..domain.retrieval import SnapshotIndexVersions, SnapshotVectorHit
from ..domain.snapshot import SnapshotMemoryType
from .encoder import DenseEncoder
from .qdrant_index_store import EVENT_COLLECTION, TOPIC_COLLECTION
from .snapshot_search import SnapshotSearch


# 在线粗排单组内最多保留的相关点数：事件卡最多 3 条用于拼合精排，主题最多 8 条以覆盖多日。
DEFAULT_ONLINE_EVENT_GROUP_SIZE = 3
DEFAULT_ONLINE_TOPIC_GROUP_SIZE = 8


class QdrantSnapshotSearch(SnapshotSearch):
    """在两个集合内执行在线粗排，保留条目标识和概览分区。"""

    def __init__(self, client: AsyncQdrantClient, encoder: DenseEncoder) -> None:
        """复用运行时管理的向量库与编码器。

        Args:
            client: 已打开的向量库客户端。
            encoder: 与索引写入使用同一向量空间的编码器。
        """
        self._client = client
        self._encoder = encoder

    async def search(
        self, request: SemanticSearchRequest, versions: SnapshotIndexVersions, *, limit: int,
    ) -> tuple[SnapshotVectorHit, ...]:
        """编码一次查询，跳过空集合对应的检索。

        Args:
            request: 本轮角色、检索线索和日期约束。
            versions: 快照允许的两路版本键。
            limit: 每个集合的候选文档组上限。

        Returns:
            各路成功取回的分区命中。
        """
        routes = {
            SnapshotMemoryType.EVENT: versions.events,
            SnapshotMemoryType.TOPIC: versions.topics,
        }
        active = {kind: keys for kind, keys in routes.items() if keys}
        if not active:
            return ()
        vector, = await self._encoder.encode_queries([request.query])
        for condition in self._date_conditions(request):
            hits, complete = await self._search_routes(
                request.character_id, active, vector, limit, condition,
            )
            # 只有两路都确认没有发生日命中，才允许用同一向量改查获知日。
            if hits or not complete:
                return hits
        return ()

    @staticmethod
    def _date_conditions(request: SemanticSearchRequest) -> tuple[models.FieldCondition | None, ...]:
        """按查询优先级构造日期闭区间，无日期时只查一次。

        Args:
            request: 本次语义检索条件。

        Returns:
            每次查询使用的日期条件，None 表示不限日期。
        """
        if not request.start_date and not request.end_date:
            return (None,)
        bounds = models.Range(
            gte=request.start_date.toordinal() if request.start_date else None,
            lte=request.end_date.toordinal() if request.end_date else None,
        )
        acquire = models.FieldCondition(key="acquire_day", range=bounds)
        if request.date_basis is DateFilterKind.OCCURRENCE:
            return models.FieldCondition(key="occurrence_day", range=bounds), acquire
        return (acquire,)

    async def _search_routes(
        self, character_id: str, active: dict[SnapshotMemoryType, tuple[str, ...]],
        vector: list[float], limit: int, condition: models.FieldCondition | None,
    ) -> tuple[tuple[SnapshotVectorHit, ...], bool]:
        """并发检索同一日期口径下的可见集合。

        Args:
            character_id: 所属角色。
            active: 各集合允许读取的版本。
            vector: 本次查询共用的向量。
            limit: 每路文档组上限。
            condition: 分组前应用的日期限制。

        Returns:
            合并的命中和所有启用的集合是否查询成功。
        """
        results = await asyncio.gather(*(
            self._search_collection(character_id, kind, keys, vector, limit, condition)
            for kind, keys in active.items()
        ), return_exceptions=True)

        # 空结果与故障分开处理。取消由上层接手，不能当作空集合。
        hits = []
        failures = []
        for kind, result in zip(active, results, strict=True):
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                logging.getLogger(__name__).warning("快照检索失败 %s %s", kind, type(result).__name__)
                failures.append(result)
            else:
                hits.extend(result)
        if len(failures) == len(active):
            raise TemporaryFailure("快照向量检索不可用", error_type="SnapshotSearchUnavailable") from failures[0]
        return tuple(hits), not failures

    async def _search_collection(
        self, character_id: str, kind: SnapshotMemoryType, versions: tuple[str, ...],
        vector: list[float], limit: int, condition: models.FieldCondition | None,
    ) -> list[SnapshotVectorHit]:
        """按文档分组检索本集合的名称、条目和概览，避免单个大主题挤占全部名额。

        Args:
            character_id: 允许检索的角色。
            kind: 事件或主题。
            versions: 当前集合的正式版本键。
            vector: 两路共用的查询向量。
            limit: 允许返回的不同文档分组上限。
            condition: 限制粗排候选日期，避免区间外的高分点占满组内名额。

        Returns:
            供快照回表和条目精排的分区定位信息。
        """
        is_event = kind is SnapshotMemoryType.EVENT
        collection = EVENT_COLLECTION if is_event else TOPIC_COLLECTION
        if not await self._client.collection_exists(collection):
            return []
        document_key = "card_id" if is_event else "topic_id"
        group_size = DEFAULT_ONLINE_EVENT_GROUP_SIZE if is_event else DEFAULT_ONLINE_TOPIC_GROUP_SIZE
        scope = models.Filter(must=[
            models.FieldCondition(key="character_id", match=models.MatchValue(value=character_id)),
            models.FieldCondition(key="kind", match=models.MatchValue(value=kind.value)),
            models.FieldCondition(key="model_version", match=models.MatchValue(value=self._encoder.model_version)),
            models.FieldCondition(key="version_key", match=models.MatchAny(any=list(versions))),
        ])
        if condition is not None:
            scope.must.append(condition)
        response = await self._client.query_points_groups(
            collection,
            query=vector,
            using="dense",
            query_filter=scope,
            group_by=document_key,
            limit=limit,
            group_size=group_size,
            with_payload=[document_key, "revision", "section_key", "entry_ids"],
        )
        hits: list[SnapshotVectorHit] = []
        for group in response.groups:
            for point in group.hits:
                payload = point.payload
                hits.append(SnapshotVectorHit(
                    kind, payload[document_key], payload["revision"], payload["section_key"],
                    point.score, tuple(payload.get("entry_ids", ())),
                ))
        return hits
