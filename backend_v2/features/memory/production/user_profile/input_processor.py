"""组装用户画像提取阶段的模型输入。

读取尚未覆盖的封存窗口、首窗前情与角色精简背景（不含口癖与回复指令），
为本批完整回合分配从 1 开始的整数编号，并记录每轮的用户原话与最晚时间供解析器
自动回填 `evidence_quotes` 与 `acquired_at`。
"""

from collections.abc import Sequence
from copy import deepcopy
import json

from contracts.character import CharacterProfile
from contracts.conversation import InheritedSource, TurnSource
from contracts.memory import UserProfileCategory
from shared.errors import StoredPayloadError
from shared.time import BackendTime

from ...domain.job import ClaimedMemoryJob
from ...domain.llm_progress import LlmCallProgress
from ...domain.profile.extraction import (
    UserProfileExtraction,
    UserProfileExtractionRequest,
    UserProfileInput,
    UserProfileReviewSource,
    UserProfileTurnEvidence,
)
from ...domain.profile.review import (
    DEFAULT_REVIEW_PAGE_SIZE,
    PublishedUserProfile,
    UserProfileReviewBase,
    UserProfileReviewNumbering,
    UserProfileReviewRequest,
    collect_involved_categories,
)
from ...prompts import render_prompt
from .prompts.extraction import GENERATION_PROMPT
from .prompts.review import REVIEW_PROMPT
from ..input_processor import MemoryInputProcessor


class UserProfileInputProcessor(MemoryInputProcessor):
    """为用户画像提取准备跨窗原文、首窗前情、精简角色背景与回合证据表。"""

    async def prepare_user_profile(
        self, job: ClaimedMemoryJob,
    ) -> UserProfileInput[TurnSource, InheritedSource, CharacterProfile]:
        """读取截至本窗尚未完成的完整轮次、首窗前情和角色资料。

        Args:
            job: 已领取的用户画像提取任务。

        Returns:
            包含本批完整对话、前情上下文与角色资料的输入对象。

        Raises:
            MemorySourceChanged: 来源窗口未封存、归属不符或前驱上下文异常。
        """
        window_ids = await self._store.read_pending_user_profile_windows(job.job_id)
        conversation_id, context = await self._merge_pending_window_contexts(
            job.character_id, window_ids, day=None,
        )
        profile = await self._read_profile(job.character_id)
        return UserProfileInput(
            source_window_ids=window_ids,
            conversation_id=conversation_id,
            character_id=job.character_id,
            profile=profile,
            window_context=context,
        )

    @staticmethod
    def build_extraction_request(
        profile_input: UserProfileInput[TurnSource, InheritedSource, CharacterProfile],
    ) -> UserProfileExtractionRequest:
        """把窗口材料组装为模型请求，并生成供解析器自动回填原话与得知时间的证据表。

        Args:
            profile_input: 本批用户画像取材结果。

        Returns:
            可直接交给提取模型与解析器的 `UserProfileExtractionRequest`。
        """
        context = profile_input.window_context
        window_turns: list[dict[str, object]] = []
        turn_evidences: list[UserProfileTurnEvidence] = []

        # 编号跨窗口连续，首窗前情仅供消歧，不能作为新增画像的独立证据。
        for turn_number, turn in enumerate(context.current_turns, start=1):
            window_turns.append({
                "turn": turn_number,
                "user_messages": [
                    UserProfileInputProcessor._message_payload(message) for message in turn.user_messages
                ],
                "accepted_reply": UserProfileInputProcessor._message_payload(turn.accepted_reply),
            })
            latest_turn_time = max(
                BackendTime.utc(message.created_at) for message in turn.user_messages
            )
            user_texts = tuple(
                message.content.strip()
                for message in turn.user_messages
                if message.content.strip()
            )
            turn_evidences.append(
                UserProfileTurnEvidence(
                    turn_number=turn_number,
                    turn_id=turn.turn_id,
                    window_id=turn.window_id,
                    acquired_at=latest_turn_time,
                    user_messages=user_texts,
                )
            )

        payload: dict[str, object] = {
            "CHARACTER_CONTEXT": profile_input.profile.to_background_context(),
            "WINDOW_TURNS": window_turns,
            "INHERITED_CONTEXT": UserProfileInputProcessor._inherited_context_payload(context),
        }
        return UserProfileExtractionRequest(
            system_prompt=render_prompt(GENERATION_PROMPT, profile_input.profile.user_appellation),
            payload=payload,
            source_window_ids=profile_input.source_window_ids,
            character_id=profile_input.character_id,
            user_appellation=profile_input.profile.user_appellation,
            turn_evidences=tuple(turn_evidences),
        )

    @staticmethod
    def _inherited_context_payload(context) -> dict[str, object] | None:
        """构造仅供消歧的前驱背景材料，不分配可引用回合编号。

        Args:
            context: 当前封存窗口上下文。

        Returns:
            包含前驱摘要与尾部原文的字典；无前驱时返回 None。
        """
        summary = context.predecessor_summary
        predecessor = context.predecessor_source
        if summary is None and predecessor is None:
            return None
        payload: dict[str, object] = {}
        if summary is not None:
            payload["summary"] = summary.text
        if predecessor is not None:
            payload["complete_turns"] = [
                {
                    "user_messages": [
                        UserProfileInputProcessor._message_payload(message) for message in turn.user_messages
                    ],
                    "accepted_reply": UserProfileInputProcessor._message_payload(turn.accepted_reply),
                }
                for turn in predecessor.complete_turns
            ]
        return payload

    async def prepare_review(
        self,
        source: UserProfileReviewSource,
        drafts: Sequence[UserProfileExtraction],
        *,
        page_size: int = DEFAULT_REVIEW_PAGE_SIZE,
    ) -> UserProfileReviewRequest:
        """在同一只读会话中读取候选涉及栏目的全部有效画像，并组装首轮审核请求。

        后端收集多路提取候选的 `category ∪ related_categories`，仅拉取这些涉及栏目的
        有效画像，既避免无关栏目白翻页，又能靠候选栏目兜住主分类偏差。
        不重新读取对话原文或角色设定，直接沿用生成阶段保存的 `source`。

        Args:
            source: 生成阶段保存的跨窗来源材料与回合证据表。
            drafts: 阶段 1 通过校验的多路提取结果。
            page_size: 审核阶段每页展示给模型的已有画像条数，默认 15 条。

        Returns:
            包含锁定底稿、全局编号表、候选编号及第 1 页载荷的审核请求。
        """
        involved_categories = collect_involved_categories(drafts)
        active_profiles = await self._store.read_active_user_profiles(
            source.character_id,
            categories=involved_categories if involved_categories else None,
        )
        return self.build_review_request(
            source,
            drafts,
            active_profiles,
            page_size=page_size,
        )

    @classmethod
    def build_review_request(
        cls,
        source: UserProfileReviewSource,
        drafts: Sequence[UserProfileExtraction],
        active_profiles: Sequence[PublishedUserProfile],
        *,
        page_size: int = DEFAULT_REVIEW_PAGE_SIZE,
    ) -> UserProfileReviewRequest:
        """按栏目固定编号并切片，组装审核首轮请求（零画像同样可审核）。

        Args:
            source: 生成阶段保存的来源材料与回合证据表。
            drafts: 多路提取结果。
            active_profiles: 本角色当前全部有效画像及版本号。
            page_size: 每页展示给审核模型的已有画像条数，默认 15 条。

        Returns:
            可直接送入审核模型与解析器的 `UserProfileReviewRequest`。
        """
        for profile in active_profiles:
            if profile.document.character_id != source.character_id:
                raise StoredPayloadError("有效用户画像角色归属与审核来源不一致")

        base = UserProfileReviewBase.from_revisions(
            {item.fact_id: item.revision for item in active_profiles}
        )
        active_documents = {item.fact_id: item.document for item in active_profiles}
        numbering = UserProfileReviewNumbering.build(active_profiles)
        numbered_candidates, candidate_refs = cls._number_candidates(drafts, source)

        # 先构造不含分页字段的请求对象，再用统一的 page_slice(1) 切出第 1 页载荷。
        base_payload: dict[str, object] = {
            **deepcopy(source.payload),
            "CANDIDATES": numbered_candidates,
        }
        draft_request = UserProfileReviewRequest(
            system_prompt=render_prompt(REVIEW_PROMPT, source.user_appellation),
            payload=base_payload,
            source=source,
            base=base,
            active_documents=active_documents,
            numbering=numbering,
            candidate_refs=candidate_refs,
            page_size=page_size,
        )
        page1_profiles, page1_meta = draft_request.page_slice(1)
        payload = {
            **base_payload,
            "EXISTING_PROFILES": page1_profiles,
            "EXISTING_PROFILES_PAGE": page1_meta,
        }
        return UserProfileReviewRequest(
            system_prompt=draft_request.system_prompt,
            payload=payload,
            source=source,
            base=base,
            active_documents=active_documents,
            numbering=numbering,
            candidate_refs=candidate_refs,
            page_size=page_size,
        )

    @staticmethod
    def restore_review_request(
        source: UserProfileReviewSource,
        call: LlmCallProgress,
    ) -> UserProfileReviewRequest:
        """从已持久化的 `LlmCallProgress` 还原审核请求，回放时不重查数据库或原文。

        Args:
            source: 生成阶段保存的跨窗来源材料。
            call: 审核阶段已保存的模型调用快照。

        Returns:
            与首次发起审核时完全一致的 `UserProfileReviewRequest`。
        """
        restored = call.restore_source()
        return UserProfileReviewRequest.from_call_source(
            system_prompt=call.system_prompt,
            payload=restored["payload"],
            source=source,
            call_source=call.source,
        )

    @staticmethod
    def build_next_page_message(
        request: UserProfileReviewRequest,
        page_number: int,
    ) -> str:
        """构造多轮审核翻页时发给模型的下一页用户消息。

        Args:
            request: 当前审核请求（含全局编号表与全量底稿）。
            page_number: 要展示的 1-based 页码（必须 >= 2）。

        Returns:
            附带明确剩余条数提示与本页画像 JSON 的用户消息文本。
        """
        if page_number < 2 or page_number > request.total_pages:
            raise ValueError(f"翻页页码 {page_number} 必须在 2..{request.total_pages} 之间")
        grouped, page_meta = request.page_slice(page_number)
        if page_meta["has_more"]:
            header = (
                f"以下是第 {page_meta['page']}/{page_meta['total_pages']} 页已有用户画像"
                f"（累计已展示 {page_meta['shown_so_far']}/{page_meta['total_count']} 条，"
                f"后续还有 {page_meta['remaining_count']} 条未展示，请先阅读并回复 "
                '{"status": "continue"} 查看下一页，暂不要提交最终变更）：'
            )
        else:
            header = (
                f"以下是第 {page_meta['page']}/{page_meta['total_pages']} 页已有用户画像"
                f"（全部 {page_meta['total_count']} 条已展示完毕，无更多页，"
                "现在请输出最终的 selection_notes 与 operations）："
            )
        body = json.dumps(
            {"EXISTING_PROFILES": grouped, "EXISTING_PROFILES_PAGE": page_meta},
            ensure_ascii=False,
        )
        return f"{header}\n{body}"

    @staticmethod
    def _number_candidates(
        drafts: Sequence[UserProfileExtraction], source: UserProfileReviewSource,
    ) -> tuple[list[dict[str, object]], tuple[int, ...]]:
        """给跨草稿的候选连续编号，并按原始提取快照还原模型看到的回合编号。

        Args:
            drafts: 按采样顺序保存的有效草稿。
            source: 提取时的原文和编号表。

        Returns:
            审核载荷中的候选列表和允许审核模型引用的候选编号。
        """
        turn_numbers = {turn.turn_id: turn.turn_number for turn in source.turn_evidences}
        numbered = []
        for draft_index, draft in enumerate(drafts, start=1):
            for candidate in draft.candidates:
                numbered.append({
                    "candidate_ref": len(numbered) + 1,
                    "draft_index": draft_index,
                    **candidate.to_fields(),
                    "source_turn_ids": [turn_numbers[key] for key in candidate.source_turn_ids],
                })
        return numbered, tuple(range(1, len(numbered) + 1))
