"""协调记忆生产的关联检索：向量粗召回、SQLite 回表核对与可选重排。

SQLite 按角色、状态和冷热池提供正式版本，向量仓储按版本键过滤。
命中后再回表核对最新归属和版本，交给可替换的 Reranker 排序截断。
召回上限只影响历史参考材料，不改变本批必处理增量清单。
"""

import asyncio
import logging
from collections.abc import Sequence

from shared.errors import PermanentFailure, TemporaryFailure

from ..domain.event.card import CardState, EventCard
from ..domain.event.retrieval import (
    EventRecallConfig, EventVectorGroup, EventVectorHit, RelatedEventCard, RelatedEventRecall,
)
from ..domain.retrieval import RerankCandidate, RerankResult
from ..domain.topic.generation import PublishedTopic
from ..domain.topic.retrieval import LinkedTopicNavigation, TopicRecallConfig, TopicVectorGroup
from ..memory_store import MemoryStore
from ..prompts.event_rerank import DEFAULT_EVENT_RERANK_INSTRUCT, DEFAULT_TOPIC_RERANK_INSTRUCT
from ..vector.index_store import MemoryIndexStore
from .identity_reranker import IdentityReranker
from .reranker import Reranker


logger = logging.getLogger("rna_companion.memory.retrieval")


class RelatedMemoryRetrieval:
    """为 Topic 整合召回同角色的历史独立事件卡与主题导航线索。"""

    def __init__(
        self,
        store: MemoryStore,
        index_store: MemoryIndexStore,
        *,
        reranker: Reranker | None = None,
        event_config: EventRecallConfig | None = None,
        topic_config: TopicRecallConfig | None = None,
    ) -> None:
        """装配记忆仓储、向量检索端口与重排端口。

        Args:
            store: 用于批量回表核对正式版本和状态的记忆仓储。
            index_store: 负责事件卡与主题稠密检索的索引仓储端口。
            reranker: 候选精排端口，省略时使用按稠密分原序返回的恒等重排。
            event_config: 事件卡粗排与精排上限配置。
            topic_config: 历史主题召回上限配置。
        """
        self._store = store
        self._index_store = index_store
        self._reranker: Reranker = reranker if reranker is not None else IdentityReranker()
        self._fallback_reranker = IdentityReranker()
        self._event_config = event_config if event_config is not None else EventRecallConfig()
        self._topic_config = topic_config if topic_config is not None else TopicRecallConfig()

    async def _rerank_with_fallback(
        self,
        *,
        kind: str,
        character_id: str,
        source_card_id: str,
        query: str,
        candidates: Sequence[RerankCandidate],
        top_n: int,
        instruct: str,
    ) -> tuple[RerankResult, ...]:
        """调用精排端口；遇到暂时故障时记录告警并降级回稠密向量排序。

        永久故障（如鉴权或参数配置错误）与异步取消不吞掉，继续向上传播。

        Args:
            kind: 召回类别（event 或 topic），用于日志定位。
            character_id: 所属角色标识。
            source_card_id: 当前查询事件卡标识。
            query: 精简查询文本。
            candidates: 已回表核对的粗排候选列表。
            top_n: 精排截断上限。
            instruct: 本次召回使用的短英文重排指令。

        Returns:
            精排结果或降级后的稠密排序结果元组。
        """
        try:
            return await self._reranker.rerank(query, candidates, top_n=top_n, instruct=instruct)
        except TemporaryFailure as exc:
            logger.warning(
                "memory.rerank_degraded kind=%s character_id=%s source_card_id=%s "
                "candidates=%d error_type=%s",
                kind, character_id, source_card_id, len(candidates), exc.error_type,
            )
            return await self._fallback_reranker.rerank(query, candidates, top_n=top_n, instruct=instruct)

    @staticmethod
    def _render_rerank_text(card: EventCard) -> str:
        """构造送入重排模型的精简事件卡文本，附带可用的检索背景。

        Args:
            card: 已核对的正式或查询事件卡。

        Returns:
            不含证据原话和已更正旧条目的精简检索文本。
        """
        text = card.render_index_text()
        if card.context and card.context.strip():
            return f"{text}\n背景：{card.context.strip()}"
        return text

    @staticmethod
    def _render_topic_rerank_text(topic: PublishedTopic) -> str:
        """构造送入重排模型的精简主题文本，仅保留名称、身份边界与当前状态。

        Args:
            topic: 已回表核对的正式主题。

        Returns:
            不含长历史时间线的精简主题重排文本。
        """
        doc = topic.document
        return f"主题：{doc.name}\n边界：{doc.identity.description}\n现状：{doc.current_state.text}"

    async def recall_staged_events(
        self,
        queries: Sequence[EventCard],
        *,
        exclude_card_ids: Sequence[str] = (),
    ) -> tuple[RelatedEventRecall, ...]:
        """为本批未关联事件卡召回历史 STAGED 独立事件卡，并经回表核对与重排。

        Args:
            queries: 本批同角色的查询事件卡。
            exclude_card_ids: 需要额外排除的卡片标识，查询卡自身始终排除。

        Returns:
            与 queries 顺序一致的历史独立事件卡参考集合。

        Raises:
            PermanentFailure: 同一批次包含多个角色的查询卡。
        """
        if not queries:
            return ()
        character_id = queries[0].character_id
        if any(card.character_id != character_id for card in queries):
            raise PermanentFailure("同一批关联检索不能跨角色", error_type="CrossCharacterRetrieval")

        config = self._event_config
        versions = await self._store.read_event_versions(character_id, CardState.STAGED, config.pools)
        groups = await self._index_store.search_event_cards(
            queries, versions=versions, config=config, exclude_card_ids=exclude_card_ids,
        )
        all_ids = tuple(dict.fromkeys(hit.card_id for group in groups for hit in group.hits))
        formal = await self._store.read_event_cards_by_ids(character_id, all_ids) if all_ids else {}

        async def _rank_group(card: EventCard, group: EventVectorGroup) -> RelatedEventRecall:
            """核对一张查询卡命中的历史卡，再对有效候选去重和精排。

            Args:
                card: 本批主动选取的查询卡。
                group: 该卡的向量命中和粗排截断标记。

            Returns:
                按相关性排列的历史暂存卡，以及粗排或精排是否截断了结果。
            """
            # 回表核对：只保留当前正式版本、状态仍为 STAGED 的唯一卡片。
            valid_by_id: dict[str, EventVectorHit] = {}
            for hit in group.hits:
                record = formal.get(hit.card_id)
                if (
                    record is None
                    or record.revision != hit.revision
                    or record.pool not in self._event_config.pools
                    or record.state is not CardState.STAGED
                ):
                    continue
                prev = valid_by_id.get(hit.card_id)
                if prev is None or hit.score > prev.score:
                    valid_by_id[hit.card_id] = hit

            if not valid_by_id:
                return RelatedEventRecall(card.card_id, (), group.truncated)

            candidates = [
                RerankCandidate(
                    candidate_id=hit.card_id,
                    text=self._render_rerank_text(formal[hit.card_id].card),
                    dense_score=hit.score,
                )
                for hit in sorted(valid_by_id.values(), key=lambda item: (-item.score, item.card_id))
            ]
            reranked = await self._rerank_with_fallback(
                kind="event",
                character_id=character_id,
                source_card_id=card.card_id,
                query=self._render_rerank_text(card),
                candidates=candidates,
                top_n=config.rerank_limit,
                instruct=DEFAULT_EVENT_RERANK_INSTRUCT,
            )
            historical_event_cards = tuple(
                RelatedEventCard(
                    record=formal[res.candidate_id],
                    dense_score=valid_by_id[res.candidate_id].score,
                    rerank_score=res.score,
                    paths=valid_by_id[res.candidate_id].paths,
                )
                for res in reranked
                if res.candidate_id in valid_by_id
            )
            truncated = group.truncated or len(valid_by_id) > config.rerank_limit
            return RelatedEventRecall(card.card_id, historical_event_cards, truncated)

        results = await asyncio.gather(*(_rank_group(card, group) for card, group in zip(queries, groups, strict=True)))
        return tuple(results)

    async def recall_linked_topics(
        self, queries: Sequence[EventCard],
    ) -> tuple[LinkedTopicNavigation, ...]:
        """通过历史 LINKED 事件卡导航到相关主题，只返回主题标识与最高稠密分。

        Args:
            queries: 本批同角色的查询事件卡。

        Returns:
            与 queries 顺序一致的主题导航线索分组。

        Raises:
            PermanentFailure: 同一批次包含多个角色的查询卡。
        """
        if not queries:
            return ()
        character_id = queries[0].character_id
        if any(card.character_id != character_id for card in queries):
            raise PermanentFailure("同一批主题导航检索不能跨角色", error_type="CrossCharacterRetrieval")

        versions = await self._store.read_event_versions(character_id, CardState.LINKED, self._event_config.pools)
        groups = await self._index_store.search_event_cards(
            queries, versions=versions, config=self._event_config,
        )
        all_ids = tuple(dict.fromkeys(hit.card_id for group in groups for hit in group.hits))
        formal = await self._store.read_event_cards_by_ids(character_id, all_ids) if all_ids else {}

        results: list[LinkedTopicNavigation] = []
        for group in groups:
            by_topic: dict[str, float] = {}
            for hit in group.hits:
                record = formal.get(hit.card_id)
                if (
                    record is None
                    or record.revision != hit.revision
                    or record.pool not in self._event_config.pools
                    or record.state is not CardState.LINKED
                    or not record.linked_topic_id
                ):
                    continue
                prev = by_topic.get(record.linked_topic_id)
                if prev is None or hit.score > prev:
                    by_topic[record.linked_topic_id] = hit.score
            ordered = tuple(sorted(by_topic.items(), key=lambda item: (-item[1], item[0])))
            results.append(LinkedTopicNavigation(group.source_card_id, ordered, group.truncated))
        return tuple(results)

    async def recall_related_topics(
        self, queries: Sequence[EventCard],
    ) -> tuple[dict[str, tuple[str, ...]], dict[str, PublishedTopic]]:
        """为每张事件卡合并主题相似度检索和历史绑定线索。

        Args:
            queries: 本批同角色的查询事件卡。

        Returns:
            各事件卡对应的有序主题标识，以及按主题标识去重的正式主题。

        Raises:
            PermanentFailure: 同一批次包含多个角色的查询卡。
        """
        if not queries:
            return {}, {}
        character_id = queries[0].character_id
        if any(card.character_id != character_id for card in queries):
            raise PermanentFailure("同一批主题关联检索不能跨角色", error_type="CrossCharacterRetrieval")

        versions = await self._store.read_topic_versions(character_id, self._topic_config.pools)
        # 两路召回独立执行。同一个主题跨组命中时只读一次正式正文。
        direct_groups, linked_groups = await asyncio.gather(
            self._index_store.search_topics(queries, versions=versions, config=self._topic_config),
            self.recall_linked_topics(queries),
        )
        topics = await self._read_candidate_topics(character_id, direct_groups, linked_groups)

        # 每张卡独立合并粗排候选并做精排截断，正文只保留最终入选的主题。
        card_by_id = {card.card_id: card for card in queries}
        linked_by_card = {group.source_card_id: group for group in linked_groups}
        ranked_lists = await asyncio.gather(*(
            self._rank_topics_for_card(
                card_by_id[direct.source_card_id], direct, linked_by_card[direct.source_card_id], topics,
            )
            for direct in direct_groups
        ))
        topic_ids_by_card = {}
        related_topics = {}
        for direct, topic_ids in zip(direct_groups, ranked_lists, strict=True):
            topic_ids_by_card[direct.source_card_id] = topic_ids
            for topic_id in topic_ids:
                related_topics[topic_id] = topics[topic_id]
        return topic_ids_by_card, related_topics

    async def _read_candidate_topics(
        self, character_id: str, direct_groups: Sequence[TopicVectorGroup],
        linked_groups: Sequence[LinkedTopicNavigation],
    ) -> dict[str, PublishedTopic]:
        """合并两路候选标识，批量读取允许召回的正式主题。

        Args:
            character_id: 本批查询卡所属的角色标识。
            direct_groups: 通过主题名称、日块或整题与分段的描述、现状命中的候选。
            linked_groups: 通过历史绑定卡找到的候选。

        Returns:
            按主题标识索引的正式主题，已排除缺失和检索范围外的记录。
        """
        candidate_ids = [hit.topic_id for group in direct_groups for hit in group.hits]
        candidate_ids.extend(tid for group in linked_groups for tid, _ in group.topic_scores)
        if not candidate_ids:
            return {}
        topics = await self._store.read_topics_by_ids(character_id, tuple(dict.fromkeys(candidate_ids)))
        return {tid: topic for tid, topic in topics.items() if topic.pool in self._topic_config.pools}

    async def _rank_topics_for_card(
        self,
        card: EventCard,
        direct: TopicVectorGroup,
        linked: LinkedTopicNavigation,
        topics: dict[str, PublishedTopic],
    ) -> tuple[str, ...]:
        """合并两路候选后经重排端口精排，并截断到单卡主题上限。

        Args:
            card: 当前查询事件卡。
            direct: 当前事件卡的主题向量命中。
            linked: 同一张卡通过历史绑定关系找到的主题和分数。
            topics: 已核对检索范围的正式主题。

        Returns:
            限定在单卡召回上限内的主题标识，按相关度降序排列。
        """
        # 直接命中的向量必须对应当前主题版本。绑定线索只依赖已核对的事件卡。
        scores = {tid: score for tid, score in linked.topic_scores if tid in topics}
        for hit in direct.hits:
            topic = topics.get(hit.topic_id)
            if topic is None or topic.revision != hit.revision:
                continue
            scores[hit.topic_id] = max(hit.score, scores.get(hit.topic_id, hit.score))
        if not scores:
            return ()
        coarse_ids = sorted(scores, key=lambda tid: (-scores[tid], tid))[:self._topic_config.candidate_limit]
        candidates = [
            RerankCandidate(
                candidate_id=tid,
                text=self._render_topic_rerank_text(topics[tid]),
                dense_score=scores[tid],
            )
            for tid in coarse_ids
        ]
        reranked = await self._rerank_with_fallback(
            kind="topic",
            character_id=card.character_id,
            source_card_id=card.card_id,
            query=self._render_rerank_text(card),
            candidates=candidates,
            top_n=self._topic_config.limit,
            instruct=DEFAULT_TOPIC_RERANK_INSTRUCT,
        )
        return tuple(res.candidate_id for res in reranked if res.candidate_id in scores)
