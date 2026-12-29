"""使用 Qdrant 持久化记忆稠密向量索引。

事件卡和主题共用分区编码与写入确认。SQLite 提供允许检索的正式版本，
向量点不维护可变业务状态。主题召回按版本合并名称、描述、现状和条目命中。
"""

import asyncio
from collections.abc import Sequence

from qdrant_client import AsyncQdrantClient, models

from shared.errors import PermanentFailure, TemporaryFailure

from ..domain.event.card import EventCard
from ..domain.event.retrieval import EventRecallConfig, EventVectorGroup, EventVectorHit
from ..domain.index_representation import EventIndexDocument
from ..domain.topic.index_representation import TopicIndexDocument
from ..domain.topic.retrieval import TopicRecallConfig, TopicVectorGroup, TopicVectorHit
from .encoder import DenseEncoder
from .index_store import MemoryIndexStore


EVENT_COLLECTION = "memory_objects"
TOPIC_COLLECTION = "memories"


class QdrantMemoryIndexStore(MemoryIndexStore):
    """基于 Qdrant 的记忆索引仓储实现。"""

    def __init__(self, client: AsyncQdrantClient, encoder: DenseEncoder) -> None:
        """绑定 Qdrant 客户端与稠密编码器，不负责客户端关闭。

        Args:
            client: 应用装配层打开的异步 Qdrant 客户端。
            encoder: 负责把索引文本转为稠密向量的编码器端口。
        """
        self._client = client
        self._encoder = encoder
        self._collection_lock = asyncio.Lock()

    async def ensure_event_collection(self) -> None:
        """确保事件卡向量集合与常用过滤字段索引已就绪。"""
        await self._ensure_collection(EVENT_COLLECTION)

    async def _create_collection(self, collection: str) -> None:
        """按当前编码器维度创建集合及常用过滤字段索引。

        调用方需已持有 `_collection_lock`。

        Args:
            collection: 事件或主题集合名称。
        """
        await self._client.create_collection(
            collection,
            vectors_config={
                "dense": models.VectorParams(
                    size=self._encoder.dimension,
                    distance=models.Distance.COSINE,
                )
            },
        )
        for field in (
            "character_id", "kind", "card_id", "version_key",
            "section_key", "section_family", "model_version", "topic_id", "fingerprint", "text_hash",
        ):
            await self._client.create_payload_index(
                collection,
                field_name=field,
                field_schema=models.PayloadSchemaType.KEYWORD,
            )
        for field_name in ("revision", "acquire_day", "occurrence_day"):
            await self._client.create_payload_index(
                collection,
                field_name=field_name,
                field_schema=models.PayloadSchemaType.INTEGER,
            )

    async def _ensure_collection(self, collection: str) -> None:
        """串行初始化集合，避免多条生产链同时建表。

        Args:
            collection: 事件或主题集合名称。
        """
        async with self._collection_lock:
            if await self._client.collection_exists(collection):
                return
            await self._create_collection(collection)

    async def _delete_collection(self, collection: str) -> None:
        """删除已有集合；本地持久化模式下先关闭集合存储句柄，避免 Windows 无法删目录。

        Args:
            collection: 待删除的集合名称。
        """
        inner = getattr(self._client, "_client", None)
        collections = getattr(inner, "collections", None)
        if isinstance(collections, dict):
            local_collection = collections.get(collection)
            close = getattr(local_collection, "close", None)
            if callable(close):
                close()
        await self._client.delete_collection(collection)

    async def reset_collections(self) -> None:
        """清空并按当前编码器维度重建事件与主题向量集合。

        Raises:
            TemporaryFailure: Qdrant 删除或重建集合失败。
        """
        try:
            async with self._collection_lock:
                for collection in (EVENT_COLLECTION, TOPIC_COLLECTION):
                    if await self._client.collection_exists(collection):
                        await self._delete_collection(collection)
                    await self._create_collection(collection)
        except (TemporaryFailure, PermanentFailure):
            raise
        except Exception as exc:
            raise TemporaryFailure(
                f"重建记忆向量集合失败：{type(exc).__name__}",
                error_type="QdrantIndexUnavailable",
            ) from exc

    async def delete_character_points(self, character_id: str) -> None:
        """删除指定角色在事件与主题集合中的全部向量点。

        Args:
            character_id: 需要清理旧向量点的角色标识。

        Raises:
            TemporaryFailure: Qdrant 删除失败或未确认完成。
        """
        selector = models.FilterSelector(
            filter=models.Filter(must=[
                models.FieldCondition(key="character_id", match=models.MatchValue(value=character_id)),
            ])
        )
        try:
            for collection in (EVENT_COLLECTION, TOPIC_COLLECTION):
                if not await self._client.collection_exists(collection):
                    continue
                response = await self._client.delete(collection, points_selector=selector, wait=True)
                if response.status != models.UpdateStatus.COMPLETED:
                    raise TemporaryFailure("清理角色向量点尚未确认完成", error_type="QdrantDeleteUnconfirmed")
        except (TemporaryFailure, PermanentFailure):
            raise
        except Exception as exc:
            raise TemporaryFailure(
                f"清理角色向量点失败：{type(exc).__name__}",
                error_type="QdrantIndexUnavailable",
            ) from exc

    async def index_event_cards(self, documents: Sequence[EventIndexDocument]) -> None:
        """编码并确认写入一批事件卡的向量点。

        Args:
            documents: 需要写入向量的事件卡版本快照及全部分区。

        Raises:
            PermanentFailure: 同一批次出现重复卡片标识或参数非法。
            TemporaryFailure: 编码或 Qdrant 写入失败或未确认完成。
        """
        if not documents:
            return
        if len({doc.card_id for doc in documents}) != len(documents):
            raise PermanentFailure("待索引事件卡标识重复", error_type="DuplicateEventIndexCard")

        await self._write_sections(EVENT_COLLECTION, documents)

    async def index_topics(self, documents: Sequence[TopicIndexDocument]) -> None:
        """写入未开放检索的主题点，重复写入使用相同点标识。

        Args:
            documents: 主题候选及分区。
        """
        await self._write_sections(TOPIC_COLLECTION, documents)

    async def _write_sections(
        self, collection: str, documents: Sequence[EventIndexDocument | TopicIndexDocument],
    ) -> None:
        """统一编码并等待向量库确认本批写入。

        Args:
            collection: 目标集合。
            documents: 包含分区、点标识和元数据的版本快照。
        """
        if not documents:
            return

        try:
            await self._ensure_collection(collection)
            model_version = self._encoder.model_version
            # 同一角色、同一模型下只编码缺失文本。正文相同也要写独立版本点，保留旧快照。
            by_character = {}
            for doc in documents:
                character_id = doc.character_id if isinstance(doc, EventIndexDocument) else doc.document.character_id
                by_character.setdefault(character_id, []).extend((doc, section) for section in doc.sections)
            points = []
            for character_id, items in by_character.items():
                texts = {section.text_hash: section.text for _, section in items}
                vectors = await self._encode_missing(collection, character_id, texts)
                points.extend(
                    models.PointStruct(
                        id=doc.point_id(section.section_key, model_version),
                        payload=doc.payload_for(section, model_version),
                        vector={"dense": vectors[section.text_hash]},
                    )
                    for doc, section in items
                )
            if not points:
                return
            response = await self._client.upsert(collection, points=points, wait=True)
            if response.status != models.UpdateStatus.COMPLETED:
                raise TemporaryFailure("记忆向量写入尚未确认完成", error_type="QdrantUpsertUnconfirmed")
        except (TemporaryFailure, PermanentFailure):
            raise
        except Exception as exc:
            raise TemporaryFailure(
                f"记忆向量索引写入失败：{type(exc).__name__}",
                error_type="QdrantIndexUnavailable",
            ) from exc

    async def _encode_missing(
        self, collection: str, character_id: str, texts: dict[str, str],
    ) -> dict[str, list[float]]:
        """按文本指纹复用旧向量，只对剩余分区调用编码器。

        Args:
            collection: 当前写入的集合。
            character_id: 复用范围限定在当前角色。
            texts: 本批去重后的指纹与编码原文。

        Returns:
            每个文本指纹对应的稠密向量。
        """
        vectors = {}
        offset = None
        while texts:
            # 历史版本可能保留同一文本的多个点，读到一个即可。
            points, offset = await self._client.scroll(
                collection, offset=offset, limit=100, with_vectors=["dense"], with_payload=["text_hash"],
                scroll_filter=models.Filter(must=[
                    models.FieldCondition(key="character_id", match=models.MatchValue(value=character_id)),
                    models.FieldCondition(key="model_version", match=models.MatchValue(value=self._encoder.model_version)),
                    models.FieldCondition(key="text_hash", match=models.MatchAny(any=list(texts))),
                ]),
            )
            for point in points:
                fingerprint = point.payload["text_hash"]
                vectors[fingerprint] = point.vector["dense"]
                texts.pop(fingerprint, None)
            if offset is None:
                break

        if texts:
            encoded = await self._encoder.encode_documents(list(texts.values()))
            if len(encoded) != len(texts):
                raise PermanentFailure("编码器返回的向量数量与分区数量不符", error_type="EmbeddingCountMismatch")
            vectors.update(zip(texts, encoded, strict=True))
        return vectors

    async def search_event_cards(
        self,
        queries: Sequence[EventCard],
        *,
        versions: Sequence[str],
        config: EventRecallConfig,
        exclude_card_ids: Sequence[str] = (),
    ) -> tuple[EventVectorGroup, ...]:
        """按名称与条目双路检索历史事件卡并去重取最高分。

        Args:
            queries: 同角色的一批查询事件卡。
            versions: SQLite 允许的正式版本键。
            config: 每路取数和候选上限配置。
            exclude_card_ids: 需排除的卡片标识，查询卡自身默认一并排除。

        Returns:
            与 queries 顺序一致的事件卡粗排命中分组。

        Raises:
            PermanentFailure: 同一批次包含多个角色的查询卡。
            TemporaryFailure: 编码或 Qdrant 查询失败。
        """
        if not queries:
            return ()
        character_id = queries[0].character_id
        if any(card.character_id != character_id for card in queries):
            raise PermanentFailure("同一批事件关联检索不能跨角色", error_type="CrossCharacterRetrieval")

        try:
            if not versions or not await self._client.collection_exists(EVENT_COLLECTION):
                return tuple(EventVectorGroup(card.card_id, ()) for card in queries)

            # 查询卡与历史卡都按条目匹配，多个命中仍归并到同一张卡。
            by_query: list[tuple[tuple[str, str], ...]] = []
            for card in queries:
                fallback_day = card.collect_entries()[0].acquire_time
                doc = EventIndexDocument.from_card(card, acquire_date=fallback_day, revision=1)
                by_query.append(tuple((section.section_family, section.text) for section in doc.sections))

            flat_sections = [pair for group in by_query for pair in group]
            vectors = await self._encoder.encode_queries([text for _, text in flat_sections])
            if len(vectors) != len(flat_sections):
                raise PermanentFailure("编码器返回的查询向量数量不符", error_type="EmbeddingCountMismatch")

            excluded = list(dict.fromkeys((*(card.card_id for card in queries), *exclude_card_ids)))
            allowed = models.FieldCondition(key="version_key", match=models.MatchAny(any=list(versions)))
            base_must = [
                models.FieldCondition(key="character_id", match=models.MatchValue(value=character_id)),
                models.FieldCondition(key="kind", match=models.MatchValue(value="event")),
                models.FieldCondition(key="model_version", match=models.MatchValue(value=self._encoder.model_version)),
            ]
            must_not = [models.FieldCondition(key="card_id", match=models.MatchAny(any=excluded))]
            # 按卡片分组取每张卡最高分点，避免单张多条目卡片挤占粗排名额。
            tasks = [
                self._query_grouped_points(
                    EVENT_COLLECTION,
                    group_by="card_id",
                    query_vector=vector,
                    query_filter=models.Filter(
                        must=[
                            *base_must,
                            models.FieldCondition(key="section_family", match=models.MatchValue(value=family)),
                            allowed,
                        ],
                        must_not=must_not,
                    ),
                    limit=config.fetch_limit,
                    group_size=1,
                )
                for (family, _), vector in zip(flat_sections, vectors, strict=True)
            ]
            responses = iter(await asyncio.gather(*tasks))

            groups: list[EventVectorGroup] = []
            for card, sections in zip(queries, by_query, strict=True):
                merged: dict[tuple[str, int], tuple[float, tuple[str, ...]]] = {}
                truncated = False
                for family, _ in sections:
                    path = "name" if family == "card_name" else "content"
                    points = next(responses)
                    truncated |= len(points) >= config.fetch_limit
                    for point in points:
                        payload = point.payload or {}
                        hit_card_id = payload.get("card_id")
                        hit_rev = payload.get("revision")
                        if not isinstance(hit_card_id, str) or type(hit_rev) is not int:
                            continue
                        identity = (hit_card_id, hit_rev)
                        prev_score, prev_paths = merged.get(identity, (float(point.score), ()))
                        merged[identity] = (
                            max(prev_score, float(point.score)),
                            tuple(dict.fromkeys((*prev_paths, path))),
                        )
                ordered = sorted(merged.items(), key=lambda item: (-item[1][0], item[0][0], item[0][1]))
                hits = tuple(
                    EventVectorHit(
                        source_card_id=card.card_id,
                        card_id=hit_card_id,
                        revision=hit_rev,
                        score=score,
                        paths=paths,
                    )
                    for (hit_card_id, hit_rev), (score, paths) in ordered[:config.candidate_limit]
                )
                groups.append(EventVectorGroup(card.card_id, hits, truncated or len(ordered) > config.candidate_limit))
            return tuple(groups)
        except (TemporaryFailure, PermanentFailure):
            raise
        except Exception as exc:
            raise TemporaryFailure(
                f"事件向量检索失败：{type(exc).__name__}",
                error_type="QdrantSearchUnavailable",
            ) from exc

    async def search_topics(
        self,
        queries: Sequence[EventCard],
        *,
        versions: Sequence[str],
        config: TopicRecallConfig,
    ) -> tuple[TopicVectorGroup, ...]:
        """用卡名检索主题名称，用卡片全文检索主题条目及整题、分段的描述和现状。

        Args:
            queries: 同角色的一批查询事件卡。
            versions: SQLite 允许的正式版本键。
            config: 每路取数和直接命中上限配置。

        Returns:
            与 queries 顺序一致的主题粗排命中分组。

        Raises:
            PermanentFailure: 同一批次包含多个角色的查询卡。
            TemporaryFailure: 编码或 Qdrant 查询失败。
        """
        if not queries:
            return ()
        character_id = queries[0].character_id
        if any(card.character_id != character_id for card in queries):
            raise PermanentFailure("同一批主题关联检索不能跨角色", error_type="CrossCharacterRetrieval")

        try:
            if not versions or not await self._client.collection_exists(TOPIC_COLLECTION):
                return tuple(TopicVectorGroup(card.card_id, ()) for card in queries)

            # 每张卡只编码两次。卡名与主题名称比较，其他分区共用含有效陈述的全文向量。
            texts = [text for card in queries for text in (card.name, card.render_index_text())]
            vectors = await self._encoder.encode_queries(texts)
            if len(vectors) != len(texts):
                raise PermanentFailure("编码器返回的查询向量数量不符", error_type="EmbeddingCountMismatch")

            allowed = models.FieldCondition(key="version_key", match=models.MatchAny(any=list(versions)))
            base_must = [
                models.FieldCondition(key="character_id", match=models.MatchValue(value=character_id)),
                models.FieldCondition(key="kind", match=models.MatchValue(value="topic")),
                models.FieldCondition(key="model_version", match=models.MatchValue(value=self._encoder.model_version)),
            ]
            # 请求与响应共用相同的分区顺序，避免多卡批量查询时发生错位。
            sections = (
                "topic_name", "topic_identity", "topic_state",
                "segment_identity", "segment_state", "topic_entry",
            )
            # 按主题分组只保留每个主题在当前分区的最高分点，防止大主题多条目挤占粗排名额。
            tasks = [
                self._query_grouped_points(
                    TOPIC_COLLECTION,
                    group_by="topic_id",
                    query_vector=name_vector if section_key == "topic_name" else content_vector,
                    query_filter=models.Filter(must=[
                        *base_must,
                        models.FieldCondition(key="section_family", match=models.MatchValue(value=section_key)),
                        allowed,
                    ]),
                    limit=config.fetch_limit,
                    group_size=1,
                )
                for name_vector, content_vector in zip(vectors[::2], vectors[1::2], strict=True)
                for section_key in sections
            ]
            responses = iter(await asyncio.gather(*tasks))

            groups: list[TopicVectorGroup] = []
            for card in queries:
                merged: dict[tuple[str, int], tuple[float, tuple[str, ...]]] = {}
                truncated = False
                for section_key in sections:
                    points = next(responses)
                    truncated |= len(points) >= config.fetch_limit
                    for point in points:
                        payload = point.payload or {}
                        topic_id = payload.get("topic_id") or payload.get("document_id")
                        hit_rev = payload.get("revision")
                        if not isinstance(topic_id, str) or type(hit_rev) is not int:
                            continue
                        identity = (topic_id, hit_rev)
                        # 同一主题版本只取最高分。条目用于选题，生成时仍由关联卡日期决定取材。
                        path = payload.get("section_key", section_key)
                        score = float(point.score)
                        if identity not in merged or score > merged[identity][0]:
                            merged[identity] = (score, (path,))
                        elif score == merged[identity][0]:
                            merged[identity] = (score, tuple(dict.fromkeys((*merged[identity][1], path))))
                ordered = sorted(merged.items(), key=lambda item: (-item[1][0], item[0][0], item[0][1]))
                hits = tuple(
                    TopicVectorHit(
                        source_card_id=card.card_id,
                        topic_id=topic_id,
                        revision=hit_rev,
                        score=score,
                        paths=paths,
                    )
                    for (topic_id, hit_rev), (score, paths) in ordered[:config.direct_limit]
                )
                groups.append(TopicVectorGroup(card.card_id, hits, truncated or len(ordered) > config.direct_limit))
            return tuple(groups)
        except (TemporaryFailure, PermanentFailure):
            raise
        except Exception as exc:
            raise TemporaryFailure(
                f"主题向量检索失败：{type(exc).__name__}",
                error_type="QdrantSearchUnavailable",
            ) from exc

    async def _query_grouped_points(
        self,
        collection: str,
        *,
        group_by: str,
        query_vector: list[float],
        query_filter: models.Filter,
        limit: int,
        group_size: int = 1,
    ) -> list[models.ScoredPoint]:
        """按指定 payload 字段分组检索，每组最多返回分数最高的前 group_size 个向量点。

        Args:
            collection: 目标 Qdrant 集合名称。
            group_by: 用于分组的 payload 字段名（如 card_id 或 topic_id）。
            query_vector: 本次查询使用的稠密向量。
            query_filter: 角色、版本键和分区过滤条件。
            limit: 最多返回的不同分组数量。
            group_size: 每个分组内最多返回的命中点数，默认 1。

        Returns:
            按分组顺序展开的命中点列表。
        """
        response = await self._client.query_points_groups(
            collection,
            query=query_vector,
            using="dense",
            query_filter=query_filter,
            group_by=group_by,
            limit=limit,
            group_size=group_size,
            with_payload=True,
        )
        return [hit for group in response.groups for hit in group.hits]
