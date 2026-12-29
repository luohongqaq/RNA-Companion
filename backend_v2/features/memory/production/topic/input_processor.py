"""组装主题生成、审核和局部分段的模型输入。

按领取阶段固定的增量清单读取本批最新事件卡、已绑定主题和关联检索召回的历史材料，
拆分为本批必处理卡 `BATCH_CARDS` 以及去重后的公共候选池 `CANDIDATE_HISTORICAL_CARDS`
和 `CANDIDATE_TOPICS`。审核从原快照补齐变更邻域，分段只展示局部日块。
输出解析器负责校验模型返回的操作与引用。
"""

from dataclasses import replace
from datetime import date

from shared.errors import StoredPayloadError

from ...domain.event.card import CardEntry, CardEvent, CardState
from ...domain.event.delta import EventDelta
from ...domain.job import ClaimedMemoryJob
from ...domain.topic.generation import (
    MIN_TOPIC_DISTINCT_DAYS, PublishedTopic,
    TopicApplication, TopicGenerationRequest, TopicInput, TopicNumbering, TopicReviewSource, TopicSourceReferences,
)
from ...domain.topic.document import TopicEntry
from ...domain.topic.progress import TopicJobProgress
from ...domain.topic.segmentation import MAX_SEGMENT_BLOCKS, TopicSegmentWindow
from ...domain.event.retrieval import RelatedEventRecall, StoredEventCardRecord
from ...memory_store import MemoryStore
from ...prompts import render_prompt
from .prompts.generation import GENERATION_PROMPT
from .prompts.review import REVIEW_PROMPT
from ...retrieval.related_retrieval import RelatedMemoryRetrieval
from ..input_processor import ModelInputProcessor, ReadProfile


class TopicInputProcessor(ModelInputProcessor):
    """为 Topic 批次整合准备本批事件卡、关联历史材料与四套整数编号表。"""

    def __init__(
        self,
        store: MemoryStore,
        read_profile: ReadProfile,
        *,
        retrieval: RelatedMemoryRetrieval | None = None,
        min_distinct_days: int = MIN_TOPIC_DISTINCT_DAYS,
    ) -> None:
        """装配记忆仓储、角色称呼查询和可选的关联检索器。

        Args:
            store: 读取本批事件增量、事件卡与正式主题的记忆仓储。
            read_profile: 按角色标识读取称呼的查询方法。
            retrieval: 为未绑定事件卡召回历史 STAGED 卡和主题的关联检索器。
            min_distinct_days: 新建主题所需的最低不同讨论日数，默认 3。
        """
        self._store = store
        self._read_profile = read_profile
        self._retrieval = retrieval
        self._min_distinct_days = min_distinct_days

    async def prepare_topic(self, job: ClaimedMemoryJob) -> TopicInput:
        """读取本批固定的事件卡、增量详情、已绑定主题和历史关联材料。

        Args:
            job: 领取阶段已固定 delta_ids 和 card_ids 的主题任务。

        Returns:
            可直接排成模型请求的完整主题取材对象。

        Raises:
            StoredPayloadError: 批次清单缺失，或本批事件卡/绑定主题在正式表中缺失。
        """
        progress = job.topic_progress
        if not progress.delta_ids or not progress.card_ids:
            raise StoredPayloadError("主题整合任务缺少固定的增量或卡片清单")

        deltas = await self._store.read_event_deltas_by_ids(job.character_id, progress.delta_ids)
        if len(deltas) != len(progress.delta_ids):
            raise StoredPayloadError("主题批次的部分事件增量已不存在")

        batch_event_cards = await self._read_batch_event_cards(job.character_id, progress.card_ids)
        linked_topic_ids_by_card, linked_topics = await self._read_linked_topics(job.character_id, batch_event_cards)
        recalled_event_groups, recalled_topic_ids_by_card, recalled_topics = await self._recall_related_memories(
            batch_event_cards,
        )

        # 多组可复用同一个主题。绑定卡只允许更新原主题，召回排序只影响未绑定卡。
        profile = await self._read_profile(job.character_id)
        return TopicInput(
            character_id=job.character_id,
            user_appellation=profile.user_appellation,
            deltas=deltas,
            batch_event_cards=batch_event_cards,
            recalled_event_groups=recalled_event_groups,
            # 按本批卡 ID 查候选主题。后面挑选某个主题的历史记录时，会反查哪些卡关联它。
            related_topic_ids_by_card={**recalled_topic_ids_by_card, **linked_topic_ids_by_card},
            related_topics={**linked_topics, **recalled_topics},
            min_distinct_days=self._min_distinct_days,
        )

    async def _read_batch_event_cards(
        self, character_id: str, card_ids: tuple[str, ...],
    ) -> tuple[StoredEventCardRecord, ...]:
        """按领取顺序读取本批事件卡，避免数据库返回顺序影响模型编号。

        Args:
            character_id: 本批事件卡所属的角色标识。
            card_ids: 领取任务时按处理顺序保存的事件卡标识。

        Returns:
            与 card_ids 顺序一致的正式事件卡记录。

        Raises:
            StoredPayloadError: 当前角色名下缺少本批指定的事件卡。
        """
        cards_by_id = await self._store.read_event_cards_by_ids(character_id, card_ids)
        missing_cards = [card_id for card_id in card_ids if card_id not in cards_by_id]
        if missing_cards:
            raise StoredPayloadError("主题批次的事件卡缺失：" + "、".join(missing_cards))
        return tuple(cards_by_id[card_id] for card_id in card_ids)

    async def _read_linked_topics(
        self, character_id: str, cards: tuple[StoredEventCardRecord, ...],
    ) -> tuple[dict[str, tuple[str, ...]], dict[str, PublishedTopic]]:
        """直接读取已绑定事件卡的所属主题，不占用相似度召回名额。

        Args:
            character_id: 事件卡和主题所属的角色标识。
            cards: 本批全部事件卡，仅处理其中已绑定的卡。

        Returns:
            两个字典。第一个将事件卡标识映射到只含所属主题标识的元组，
            与召回结果共用分组格式。第二个按主题标识保存去重后的正式主题。

        Raises:
            StoredPayloadError: 已绑定卡缺少主题标识，或找不到对应的正式主题。
        """
        targets = {}
        for record in cards:
            if record.state is CardState.LINKED:
                if not record.linked_topic_id:
                    raise StoredPayloadError("已绑定事件卡缺少主题标识")
                targets[record.card_id] = (record.linked_topic_id,)
        if not targets:
            return {}, {}
        linked_topic_ids = tuple(dict.fromkeys(topic_ids[0] for topic_ids in targets.values()))
        linked_topics = await self._store.read_topics_by_ids(character_id, linked_topic_ids)
        missing_topics = [topic_id for topic_id in linked_topic_ids if topic_id not in linked_topics]
        if missing_topics:
            raise StoredPayloadError("已关联事件卡指向的正式主题缺失：" + "、".join(missing_topics))

        return targets, linked_topics

    async def _recall_related_memories(
        self, cards: tuple[StoredEventCardRecord, ...],
    ) -> tuple[tuple[RelatedEventRecall, ...], dict[str, tuple[str, ...]], dict[str, PublishedTopic]]:
        """为本批未绑定的事件卡召回历史暂存卡和候选主题。

        Args:
            cards: 本批全部事件卡，召回历史暂存卡时排除这些卡。

        Returns:
            依次为按查询卡分组的历史暂存卡、每张查询卡的有序候选主题标识、
            按主题标识去重的正式主题。没有未绑定卡或未配置检索器时三者均为空。
        """
        staged = tuple(record.card for record in cards if record.state is CardState.STAGED)
        if not staged or self._retrieval is None:
            return (), {}, {}
        recalled_event_groups = await self._retrieval.recall_staged_events(
            staged, exclude_card_ids=tuple(record.card_id for record in cards),
        )
        recalled_topic_ids_by_card, recalled_topics = await self._retrieval.recall_related_topics(staged)
        return recalled_event_groups, recalled_topic_ids_by_card, recalled_topics

    @staticmethod
    def build_topic_request(topic_input: TopicInput) -> TopicGenerationRequest:
        """把主题取材结果排成模型协议 JSON，并建立四套独立整数编号表。

        Args:
            topic_input: 包含本批事件卡、历史参考卡和候选主题的取材结果。

        Returns:
            可直接交给模型和解析器的主题生成请求。
        """
        batch_event_cards = {rec.card_id: rec for rec in topic_input.batch_event_cards}
        historical_cards = TopicInputProcessor._collect_historical_cards(topic_input)
        # 领取时的 5 张上限只约束本批必处理卡。历史卡去重后一起编号，不能在这里截回 5 张。
        # 每份申请至少采用一张本批卡，仅供比较的历史卡不会绑定或结算。
        ordered_cards = (*topic_input.batch_event_cards, *historical_cards.values())
        references = TopicInputProcessor._collect_source_references(
            ordered_cards, topic_input,
        )
        deltas_by_card: dict[str, list[EventDelta]] = {}
        for delta in topic_input.deltas:
            deltas_by_card.setdefault(delta.card_id, []).append(delta)

        payload = TopicInputProcessor._build_payload(
            topic_input, references, historical_cards, deltas_by_card,
        )
        return TopicGenerationRequest(
            system_prompt=render_prompt(GENERATION_PROMPT, topic_input.user_appellation),
            payload=payload,
            character_id=topic_input.character_id,
            user_appellation=topic_input.user_appellation,
            delta_ids=tuple(delta.delta_id for delta in topic_input.deltas),
            card_ids=tuple(batch_event_cards),
            references=references,
            linked_topics={card_id: record.linked_topic_id for card_id, record in batch_event_cards.items()
                           if record.linked_topic_id is not None},
            related_topics=dict(topic_input.related_topics),
            card_revisions={record.card_id: record.revision for record in ordered_cards},
            # 本批按领取清单结算，历史暂存卡只有被实际采用才接管其已有增量。
            delta_ids_by_card={card.card_id: card.pending_delta_ids for card in historical_cards.values()} | {
                card_id: tuple(delta.delta_id for delta in deltas) for card_id, deltas in deltas_by_card.items()
            },
            min_distinct_days=topic_input.min_distinct_days,
        )

    @staticmethod
    def restore_request(source: TopicReviewSource) -> TopicGenerationRequest:
        """按生成时的快照恢复编号与证据，重试期间不重新召回。

        生成载荷不再单独输出 DISCUSSION_DAYS。恢复过程分两步：
        1. 遍历 BATCH_CARDS 与 CANDIDATE_HISTORICAL_CARDS，还原卡片绑定、回合获知日和原话。
        2. 对照 base_topics 恢复生成阶段展示过的旧条目及其获知日与原话。

        Args:
            source: 与模型材料一起保存的编号、增量和完整主题。

        Returns:
            可以重新校验同一套操作的生成请求。
        """
        numbers = source.numbering
        dates: dict[str, date] = {}
        quotes = {turn: {} for turn in numbers.turn_ids}
        card_turns = {}
        links = {}
        # 还原卡片绑定、各卡回合集合、获知日与原话。
        for card in (*source.payload["BATCH_CARDS"], *source.payload["CANDIDATE_HISTORICAL_CARDS"]):
            card_id = numbers.card_id(card["event_card_id"])
            if card.get("linked_topic_id") is not None:
                links[card_id] = numbers.topic_id(card["linked_topic_id"])
            turns = set()
            for entry in (*card.get("events", ()), *card.get("plans", ())):
                day = date.fromisoformat(entry["acquire_time"])
                for ref in entry["source_refs"]:
                    turn = numbers.turn_id(ref)
                    dates.setdefault(turn, day)
                    turns.add(turn)
                    quotes[turn].update(dict.fromkeys(entry["evidence_quotes"]))
            card_turns[card_id] = frozenset(turns)

        # 还原生成阶段展示过的旧主题条目及其原话和获知日。
        visible = {}
        for topic in source.base_topics:
            doc = topic.document
            visible[topic.topic_id] = tuple(e for e in doc.entries if e.entry_id in numbers.entry_ids)
            for item in (doc.identity, *visible[topic.topic_id]):
                for turn in item.source_turn_ids:
                    quotes[turn].update(dict.fromkeys(item.evidence_quotes))
            for entry in visible[topic.topic_id]:
                for turn in entry.source_turn_ids:
                    dates.setdefault(turn, entry.acquire_time)
        return TopicGenerationRequest(
            system_prompt=render_prompt(GENERATION_PROMPT, source.user_appellation), payload=source.payload,
            character_id=source.character_id, user_appellation=source.user_appellation,
            delta_ids=source.delta_ids, card_ids=source.card_ids, linked_topics=links,
            references=TopicSourceReferences(numbers, visible, card_turns, dates,
                                             {turn: tuple(items) for turn, items in quotes.items()}),
            related_topics={topic.topic_id: topic for topic in source.base_topics},
            delta_ids_by_card=source.delta_ids_by_card, min_distinct_days=source.min_distinct_days,
            card_revisions=source.card_revisions,
        )

    @staticmethod
    def _review_entries(application: TopicApplication) -> tuple[TopicEntry, ...]:
        """在合成后的时间线上查找变更两侧的有效记录。

        Args:
            application: 一个主题的合并结果。

        Returns:
            按时间排列的近期、变更邻域和现状依据。
        """
        doc = application.document
        changed = {op.entry.entry_id if op.entry else op.target_entry_id for op in application.operations}
        visible = doc.collect_visible_entries()
        days = sorted({entry.acquire_time for entry in visible})
        selected = {entry.acquire_time for entry in doc.collect_generation_entries()}
        # 生成时同日命中只补当天。审核要判断新增记录是否与前后重复，因此在合并后的
        # 时间线上再取左右各一个有记录的日期，即使变更日本身已在最近七日内也要检查。
        for day in {entry.acquire_time for entry in visible if entry.entry_id in changed}:
            index = days.index(day)
            selected.update(days[max(0, index - 1):index + 2])
        return tuple(e for e in visible if e.acquire_time in selected or e.entry_id in doc.current_state.source_entry_ids)

    @staticmethod
    def _entry_fields(entry: TopicEntry) -> dict:
        """投影可由模型填写的条目属性。

        Args:
            entry: 已回填标识的候选条目。

        Returns:
            不含永久标识、获知日及后端证据的操作正文。
        """
        fields = entry.to_json()
        return {key: fields[key] for key in (
            "statement", "actor", "kind", "resolution", "target_time", "occurrence_time",
        )}

    @classmethod
    def _candidate_payload(cls, progress: TopicJobProgress, request: TopicGenerationRequest) -> dict:
        """把申请还原成可供审核局部替换或返工的模型协议。

        Args:
            progress: 已保存的整批候选。
            request: 含本次可引用编号和基线的请求。

        Returns:
            只使用临时编号的候选申请及暂存清单。
        """
        n = request.references.numbering
        applications = []
        for app in progress.applications:
            doc = app.document
            base = request.related_topics[app.target_topic_id].document if app.target_topic_id else None
            operations = []
            # 永久条目 ID → 申请内的操作序号。新增条目在原底稿里没有编号，
            # 现状用 operation_id 指向它，历史插入改变排序后也能找到同一项。
            results = {}
            for index, op in enumerate(app.operations, 1):
                results[op.entry.entry_id if op.entry else op.target_entry_id] = index
                operations.append({
                    "kind": op.kind.value, "event_card_ids": [n.card_number(card_id) for card_id in op.card_ids],
                    "source_refs": [n.turn_number(turn) for turn in op.source_turn_ids],
                    "target_entry_id": n.entry_number(op.target_entry_id) if op.target_entry_id else None,
                    "entry": cls._entry_fields(op.entry) if op.entry else None,
                })
            applications.append({
                "action": app.action.value, "topic": doc.name, "reason": app.reason,
                "target_topic_id": n.topic_number(app.target_topic_id) if base else None,
                "operations": operations, "discussion_source_refs": [n.turn_number(t) for t in app.discussion_turn_ids],
                "topic_identity": None if base and base.identity == doc.identity else {
                    "description": doc.identity.description,
                    "source_refs": [n.turn_number(t) for t in doc.identity.source_turn_ids],
                },
                "current_state": None if base and base.current_state == doc.current_state else {
                    "text": doc.current_state.text,
                    "source_entries": [
                        {"operation_id": results[eid]} if eid in results else {"entry_id": n.entry_number(eid)}
                        for eid in doc.current_state.source_entry_ids
                    ],
                },
            })
        return {"applications": applications, "pending_event_card_ids": [
            n.card_number(card_id) for card_id in progress.pending_card_ids
        ]}

    @classmethod
    def build_review_request(cls, progress: TopicJobProgress) -> TopicGenerationRequest:
        """扩充审核邻域并给底稿与合并结果使用一致的临时编号。

        过程：先按生成快照恢复编号与材料，再为每份申请补齐变更日左右相邻的旧条目
        （新增条目编号追加在原编号之后，不改写原候选引用），最后沿用生成阶段的
        BATCH_CARDS / CANDIDATE_HISTORICAL_CARDS，替换扩充后的 CANDIDATE_TOPICS
        （未涉及更新的候选主题省略 entries，仅保留身份与现状供核对归属与防重），
        并追加 CANDIDATE（变更申请）与 AFTER（合并结果）。

        目标载荷形状：
            {
              "MIN_DISTINCT_DAYS": 3,
              "BATCH_CARDS": [...],
              "CANDIDATE_HISTORICAL_CARDS": [...],
              "CANDIDATE_TOPICS": [...],
              "CANDIDATE": {"applications": [...], "pending_event_card_ids": [...]},
              "AFTER": [{
                "application_id": 1, "topic": "...", "description": "...", "current_state": "...",
                "entries": [
                  {"entry_id": 11, "kind": "event", ..., "acquire_time": "..."},
                  {"operation_id": 1, "kind": "event", ..., "source_refs": [...], "evidence_quotes": [...]}
                ]
              }]
            }

        Args:
            progress: 生成提交后保存的批次进度。

        Returns:
            包含原卡、变更前后对照、操作及可修改范围的审核请求。
        """
        if not progress.review_source:
            raise StoredPayloadError("主题审核缺少生成材料")
        request = cls.restore_request(progress.review_source)
        refs = request.references
        before = dict(refs.entries_by_topic)
        quotes = dict(refs.turn_quotes)
        after = []
        for app in progress.applications:
            entries = cls._review_entries(app)
            after.append(entries)
            if not app.target_topic_id:
                continue
            # 底稿额外展示相邻记录，供重复新增转为对原条目的补证或更新。
            base = request.related_topics[app.target_topic_id].document
            review_entry_ids = {e.entry_id for e in (*entries, *before[base.topic_id])}
            review_entry_ids.update(base.current_state.source_entry_ids)
            before[base.topic_id] = tuple(e for e in base.collect_visible_entries() if e.entry_id in review_entry_ids)
            for entry in before[base.topic_id]:
                for turn in entry.source_turn_ids:
                    quotes.setdefault(turn, entry.evidence_quotes)
        old = refs.numbering
        # 审核多看到的旧条目追加在生成编号之后，避免改写原候选中编号的含义。
        numbers = TopicNumbering.build(
            topic_ids=old.topic_ids, card_ids=old.card_ids, turn_ids=quotes,
            entry_ids=(*old.entry_ids, *(e.entry_id for group in before.values() for e in group)),
        )
        refs = replace(refs, entries_by_topic=before, numbering=numbers, turn_quotes=quotes)
        request = replace(request, references=refs)
        # 用扩充后的候选主题替换原池（未涉及更新的主题省略时间线条目），并追加本次申请与合并后的精简邻域。
        updated_topic_ids = {app.target_topic_id for app in progress.applications if app.target_topic_id}
        payload = dict(request.payload)
        payload["CANDIDATE_TOPICS"] = [
            cls._build_topic_payload(topic, refs, include_entries=topic_id in updated_topic_ids)
            for topic_id, topic in request.related_topics.items()
        ]
        payload["CANDIDATE"] = cls._candidate_payload(progress, request)
        payload["AFTER"] = []
        # AFTER 和 CANDIDATE 用相同的申请顺序。模型可从合并后的某条记录反查产生它的操作。
        for index, (app, entries) in enumerate(zip(progress.applications, after, strict=True), 1):
            changed = {op.entry.entry_id if op.entry else op.target_entry_id: i
                       for i, op in enumerate(app.operations, 1)}
            after_entries = []
            for entry in entries:
                op_id = changed.get(entry.entry_id)
                item = {
                    key: value for key, value in cls._entry_fields(entry).items()
                    if value is not None
                }
                item["acquire_time"] = entry.acquire_time.isoformat()
                if entry.entry_id in numbers.entry_ids:
                    item["entry_id"] = numbers.entry_number(entry.entry_id)
                if op_id is not None:
                    item["operation_id"] = op_id
                if entry.entry_id in app.document.current_state.source_entry_ids:
                    item["supports_state"] = True
                # 未修改的邻域旧条目省略来源与原话，减少审核输入重复；变动条目保留完整证据。
                if op_id is not None:
                    item["source_refs"] = [numbers.turn_number(t) for t in entry.source_turn_ids]
                    item["evidence_quotes"] = list(entry.evidence_quotes)
                after_entries.append(item)
            payload["AFTER"].append({
                "application_id": index, "topic": app.document.name,
                "description": app.document.identity.description, "current_state": app.document.current_state.text,
                "entries": after_entries,
            })
        return replace(request, system_prompt=render_prompt(REVIEW_PROMPT, request.user_appellation), payload=payload)

    @classmethod
    def build_regeneration_request(cls, progress: TopicJobProgress) -> TopicGenerationRequest:
        """带上原始材料、整批候选和审核意见进行一次返工。

        Args:
            progress: 含驳回理由和原申请的进度。

        Returns:
            沿用生成编号的返工请求。
        """
        if not progress.review_source:
            raise StoredPayloadError("主题返工缺少原始材料")
        request = cls.restore_request(progress.review_source)
        return replace(request, payload={
            **request.payload, "PREVIOUS_CANDIDATE": cls._candidate_payload(progress, request),
            "REVIEW_FEEDBACK": progress.review_feedback,
        })

    @staticmethod
    def build_segment_payload(
        application: TopicApplication, window: TopicSegmentWindow, cuts: list[date | None] | None,
    ) -> dict:
        """给局部段分配临时编号，固定切点时只让模型补写描述。

        Args:
            application: 已审核的申请。
            window: 本次受影响的日期范围。
            cuts: 后端已确定的分段结束日，空值表示让模型提出自然切点。

        Returns:
            可直接交给分段模型的日块或固定分段。
        """
        doc = application.document
        payload = {
            "TOPIC": doc.name, "TOPIC_IDENTITY": doc.identity.description,
            "MAX_SEGMENT_BLOCKS": MAX_SEGMENT_BLOCKS,
            "WINDOW_END_DATE": window.end.isoformat() if window.end else None,
        }
        if window.previous_segments:
            payload["PREVIOUS_SEGMENTS"] = [{
                "segment_title": previous.segment_title, "topic_identity": previous.topic_identity,
                "current_state": previous.current_state.text if previous.current_state else None,
                "cut_end_date": previous.cut_end_date.isoformat() if previous.cut_end_date else None,
            } for previous in window.previous_segments]
        blocks = {}
        for index, entry in enumerate(window.entries, 1):
            key = (entry.acquire_time, entry.kind)
            block = blocks.setdefault(key, {
                "acquire_time": entry.acquire_time.isoformat(), "kind": entry.kind.value, "entries": [],
            })
            block["entries"].append({"entry_id": index, **TopicInputProcessor._entry_fields(entry)})
        if cuts is None:
            payload["DAY_BLOCKS"] = list(blocks.values())
        else:
            fixed = []
            remaining = list(blocks.items())
            for end in cuts:
                count = sum(end is None or day <= end for (day, _), _block in remaining)
                fixed.append({
                    "cut_end_date": end.isoformat() if end else None,
                    "day_blocks": [block for _, block in remaining[:count]],
                })
                remaining = remaining[count:]
            payload["FIXED_SEGMENTS"] = fixed
        return payload

    @staticmethod
    def _collect_historical_cards(topic_input: TopicInput) -> dict[str, StoredEventCardRecord]:
        """按首次召回顺序去重历史事件卡，排除本批必须处理的卡。

        Args:
            topic_input: 包含本批事件卡及各卡召回结果的取材对象。

        Returns:
            以历史事件卡标识为键的记录字典，供多个分组共用同一份正文。
        """
        batch_ids = {record.card_id for record in topic_input.batch_event_cards}
        historical_cards: dict[str, StoredEventCardRecord] = {}
        for recall in topic_input.recalled_event_groups:
            for match in recall.historical_event_cards:
                if match.record.card_id not in batch_ids:
                    historical_cards.setdefault(match.record.card_id, match.record)
        return historical_cards

    @staticmethod
    def _collect_source_references(
        ordered_cards: tuple[StoredEventCardRecord, ...], topic_input: TopicInput,
    ) -> TopicSourceReferences:
        """为模型可见的材料分配编号，并整理输出校验所需的来源信息。

        Args:
            ordered_cards: 按编号顺序排列的本批事件卡和历史暂存卡。
            topic_input: 按绑定和召回关系确定各主题的可见时间线。

        Returns:
            包含临时编号表、事件卡来源回合、获知日和原话的引用对象。
        """
        # 收集所有可供引用的回合、获知日和原话，用于建档门槛统计和解析回填。
        card_turn_ids: dict[str, frozenset[str]] = {}
        turn_dates: dict[str, date] = {}
        turn_quotes: dict[str, dict[str, None]] = {}

        def add_sources(turn_ids: tuple[str, ...], quotes: tuple[str, ...], day: date | None = None) -> None:
            """按首次出现顺序将来源和证据加入当前批次的反查表。

            Args:
                turn_ids: 同一条目或主题描述引用的回合标识。
                quotes: 该材料的全部证据原话，与回合没有逐句对应关系。
                day: 条目的获知日。主题描述没有获知日，省略时只收集证据。
            """
            for turn_id in turn_ids:
                if day is not None:
                    turn_dates.setdefault(turn_id, day)
                turn_quotes.setdefault(turn_id, {}).update(dict.fromkeys(quotes))

        for rec in ordered_cards:
            card_turns: set[str] = set()
            for entry in rec.card.collect_entries():
                card_turns.update(entry.source_turn_ids)
                add_sources(entry.source_turn_ids, entry.evidence_quotes, entry.acquire_time)
            card_turn_ids[rec.card_id] = frozenset(card_turns)

        ordered_entries: list[str] = []
        entries_by_topic = {}
        for topic in topic_input.related_topics.values():
            identity = topic.document.identity
            add_sources(identity.source_turn_ids, identity.evidence_quotes)
            entries_by_topic[topic.topic_id] = topic_input.select_topic_entries(topic)
            for entry in entries_by_topic[topic.topic_id]:
                if entry.entry_id is not None:
                    ordered_entries.append(entry.entry_id)
                add_sources(entry.source_turn_ids, entry.evidence_quotes, entry.acquire_time)

        numbering = TopicNumbering.build(
            topic_ids=topic_input.related_topics,
            card_ids=(rec.card_id for rec in ordered_cards),
            entry_ids=ordered_entries,
            turn_ids=turn_quotes,
        )
        return TopicSourceReferences(
            numbering=numbering,
            entries_by_topic=entries_by_topic,
            card_turn_ids=card_turn_ids,
            turn_dates=turn_dates,
            turn_quotes={turn_id: tuple(quotes) for turn_id, quotes in turn_quotes.items()},
        )

    @staticmethod
    def _build_payload(
        topic_input: TopicInput, references: TopicSourceReferences,
        historical_cards: dict[str, StoredEventCardRecord], deltas_by_card: dict[str, list[EventDelta]],
    ) -> dict[str, object]:
        """组装主题生成材料，将本批必处理卡与去重后的公共候选池清晰分开。

        过程：把已编号的本批必处理卡、去重历史暂存卡和去重候选主题分别投影为独立数组，
        省略所有空值与空列表字段；不再输出 DISCUSSION_DAYS 和 GROUPS（获知日由各条目
        acquire_time 承载，未绑定卡可自由从公共候选池匹配，已绑定卡通过 linked_topic_id
        固定目标主题）。

        目标载荷形状：
            {
              "MIN_DISTINCT_DAYS": 3,
              "BATCH_CARDS": [
                {"event_card_id": 1, "name": "...", "acquire_date": "...", "linked_topic_id": 2,
                 "events": [...], "plans": [...], "pending_deltas": [{"delta_kind": "...", "changed_events": [1]}]}
              ],
              "CANDIDATE_HISTORICAL_CARDS": [
                {"event_card_id": 4, "name": "...", "acquire_date": "...", "events": [...]}
              ],
              "CANDIDATE_TOPICS": [
                {"topic_id": 1, "topic": "...", "topic_identity": {...}, "current_state": {...}, "entries": [...]}
              ]
            }

        Args:
            topic_input: 本批取材结果，包含本批卡、关联主题和建档门槛。
            references: 提供本次请求的编号表与已选定的主题条目。
            historical_cards: 去重后的历史暂存卡，按真实事件卡标识索引。
            deltas_by_card: 按真实事件卡标识分组的本批待结算增量。

        Returns:
            包含建档门槛、本批必处理卡、历史暂存卡候选池和主题候选池的模型输入字典。
        """
        # 分别投影本批必处理卡与两个公共候选池。
        numbering = references.numbering
        return {
            "MIN_DISTINCT_DAYS": topic_input.min_distinct_days,
            "BATCH_CARDS": [
                TopicInputProcessor._build_event_card_payload(
                    rec, numbering, deltas=tuple(deltas_by_card.get(rec.card_id, ())),
                )
                for rec in topic_input.batch_event_cards
            ],
            "CANDIDATE_HISTORICAL_CARDS": [
                TopicInputProcessor._build_event_card_payload(rec, numbering, deltas=())
                for rec in historical_cards.values()
            ],
            "CANDIDATE_TOPICS": [
                TopicInputProcessor._build_topic_payload(topic, references)
                for topic in topic_input.related_topics.values()
            ],
        }

    @staticmethod
    def _build_card_entry_payload(item: CardEntry, numbering: TopicNumbering) -> dict[str, object]:
        """将事件或计划转换为模型可读的条目，省略为空的可选时间字段。

        Args:
            item: 事件卡中的一条已发生事件或计划。
            numbering: 用于将来源回合标识转换为临时编号的编号表。

        Returns:
            包含主体、陈述、获知时间、来源编号和原话的紧凑字典。
        """
        fields: dict[str, object] = {
            "actor": item.actor.value,
            "statement": item.statement,
            "acquire_time": item.acquire_time.isoformat(),
            "source_refs": [numbering.turn_number(turn_id) for turn_id in item.source_turn_ids],
            "evidence_quotes": list(item.evidence_quotes),
        }
        if isinstance(item, CardEvent) and item.occurrence_time is not None:
            fields["occurrence_time"] = item.occurrence_time.isoformat()
        elif not isinstance(item, CardEvent) and item.target_time is not None:
            fields["target_time"] = item.target_time.isoformat()
        return fields

    @staticmethod
    def _build_event_card_payload(
        record: StoredEventCardRecord,
        numbering: TopicNumbering,
        *,
        deltas: tuple[EventDelta, ...],
    ) -> dict[str, object]:
        """组装模型可读的事件卡正文和本批增量，省略空字段。

        Args:
            record: 已回表核对的正式事件卡记录。
            numbering: 本任务使用的四套整数编号表。
            deltas: 该卡在本任务中的待结算增量列表，历史卡传空元组。

        Returns:
            可直接放入 BATCH_CARDS 或 CANDIDATE_HISTORICAL_CARDS 的事件卡字典。
        """
        card = record.card
        projected: dict[str, object] = {
            "event_card_id": numbering.card_number(record.card_id),
            "name": card.name,
        }
        if record.acquire_date is not None:
            projected["acquire_date"] = record.acquire_date.isoformat()
        if record.linked_topic_id is not None and record.linked_topic_id in numbering.topic_ids:
            projected["linked_topic_id"] = numbering.topic_number(record.linked_topic_id)
        if card.events:
            projected["events"] = [TopicInputProcessor._build_card_entry_payload(item, numbering) for item in card.events]
        if card.plans:
            projected["plans"] = [TopicInputProcessor._build_card_entry_payload(item, numbering) for item in card.plans]
        if deltas:
            delta_items = []
            for delta in deltas:
                delta_item: dict[str, object] = {
                    "delta_kind": delta.delta_kind.value,
                    "acquire_date": delta.acquire_date.isoformat(),
                }
                changed_events = [
                    position for position, entry in enumerate(card.events, start=1)
                    if entry.entry_id in delta.changes.get("changed_entry_ids", ())
                ]
                changed_plans = [
                    position for position, entry in enumerate(card.plans, start=1)
                    if entry.entry_id in delta.changes.get("changed_entry_ids", ())
                ]
                if changed_events:
                    delta_item["changed_events"] = changed_events
                if changed_plans:
                    delta_item["changed_plans"] = changed_plans
                delta_items.append(delta_item)
            projected["pending_deltas"] = delta_items
        return projected

    @staticmethod
    def _build_topic_payload(
        topic: PublishedTopic,
        references: TopicSourceReferences,
        *,
        include_entries: bool = True,
    ) -> dict[str, object]:
        """将正式主题投影为 CANDIDATE_TOPICS 中的紧凑主题字典。

        Args:
            topic: 已回表核对的正式主题及其当前版本信息。
            references: 已选定的时间线条目和本批编号表。
            include_entries: 是否包含时间线条目；审核阶段对未更新主题设为 False 以精简上下文。

        Returns:
            只包含非空字段的主题协议字典。
        """
        doc = topic.document
        numbering = references.numbering
        projected: dict[str, object] = {
            "topic_id": numbering.topic_number(topic.topic_id),
            "topic": doc.name,
            "topic_identity": {
                "description": doc.identity.description,
                "source_refs": [numbering.turn_number(turn_id) for turn_id in doc.identity.source_turn_ids],
            },
            "current_state": {"text": doc.current_state.text},
        }
        if not include_entries:
            return projected

        entries = []
        for entry in references.entries_by_topic[topic.topic_id]:
            item: dict[str, object] = {
                "entry_id": numbering.entry_number(entry.entry_id or ""),
                "kind": entry.kind.value,
                "actor": entry.actor.value,
                "statement": entry.statement,
                "acquire_time": entry.acquire_time.isoformat(),
                "source_refs": [numbering.turn_number(turn_id) for turn_id in entry.source_turn_ids],
            }
            if entry.occurrence_time is not None:
                item["occurrence_time"] = entry.occurrence_time.isoformat()
            if entry.target_time is not None:
                item["target_time"] = entry.target_time.isoformat()
            if entry.resolution is not None:
                item["resolution"] = entry.resolution.value
            entries.append(item)
        projected["current_state"] = {
            "text": doc.current_state.text,
            "source_entries": [
                {"entry_id": numbering.entry_number(eid)}
                for eid in doc.current_state.source_entry_ids
                if eid in numbering.entry_ids
            ],
        }
        projected["entries"] = entries
        return projected
