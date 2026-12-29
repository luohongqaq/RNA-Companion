"""把冻结范围内的回合和继承材料排成摘要模型的输入。

压缩服务传入对话契约中的完整回合。这里把时间编码为模型字段，将输入版本写入
来源引用，并汇总允许引用的回合。摘要输出由 summary 校验。
"""

from collections.abc import Awaitable, Callable

from shared.errors import PermanentFailure
from contracts.character import CharacterProfile
from contracts.conversation import InheritedSource, SourceMessage, TurnSource, WindowSource

from .compaction_store import CompactionStore
from .prompts import GENERATION_PROMPT
from .domain.summary import SummaryDocument
from .domain.policy import HandoffPolicy


MaterialLoader = Callable[[str], Awaitable[CharacterProfile]]


class CompactionInputProcessor:
    """准备摘要模型所需的角色材料、前驱摘要与冻结回合。"""

    def __init__(self, load_material: MaterialLoader, store: CompactionStore, policy: HandoffPolicy) -> None:
        """接入角色查询、摘要仓储与窗口策略。"""
        self._load_material = load_material
        self._store = store
        self._policy = policy

    async def build(self, source: WindowSource) -> tuple[str, dict]:
        """生成系统提示词和对应的模型输入。

        Args:
            source: 对话模块提供的冻结窗口材料。

        Returns:
            渲染后的提示词和含来源清单的输入。
        """
        if not source.turns:
            raise PermanentFailure("冻结范围里没有完整回合。")
        material = await self._load_material(source.conversation_id)
        inherited = None
        if source.inherited is not None:
            inherited = await self._build_inherited_context(source.inherited)
        payload = CompactionInputProcessor.build_compaction_payload(source.turns, inherited, material, self._policy)
        return CompactionInputProcessor.rendered_prompt(material.user_appellation), payload

    async def _build_inherited_context(self, inherited: InheritedSource) -> dict:
        """用对话提供的引用和原文组装继承材料。"""
        predecessor_id = inherited.predecessor_window_id
        snapshot = await self._store.read_inherited_snapshot(predecessor_id)
        start = 1
        snapshot_ref = None
        if snapshot is not None:
            start = snapshot.through_turn_seq + 1
            snapshot_ref = {
                "snapshot_id": snapshot.snapshot_id, "content_hash": snapshot.content_hash,
                "covered_through_turn_seq": snapshot.through_turn_seq,
            }
        return {
            "ref": {
                "predecessor_window_id": predecessor_id,
                "summary_snapshot_ref": snapshot_ref,
                "source_range": {"window_id": predecessor_id, "from_seq": start, "through_seq": inherited.through_seq},
                "source_hash": None,
            },
            "snapshot": None if snapshot is None else {
                "ref": snapshot_ref, "structured_summary": snapshot.summary_json, "summary_text": snapshot.summary_text,
            },
            "complete_turns": [
                CompactionInputProcessor.turn_payload(turn) for turn in inherited.complete_turns if turn.turn_seq >= start
            ],
            "memory_processing_pending": False,
        }

    @staticmethod
    def message_payload(message: SourceMessage) -> dict:
        """返回模型协议里的一条消息。

        Returns:
            带 local_date 的消息字典。
        """

        return {
            "message_id": message.message_id,
            "turn_id": message.turn_id,
            "message_seq": message.message_seq,
            "role": message.role,
            "content": message.content,
            "visual": message.visual,
            "created_at": message.created_at.isoformat(),
            "local_date": message.local_date.isoformat(),
        }

    @staticmethod
    def turn_payload(turn: TurnSource) -> dict:
        """返回模型协议里的一个完整回合。

        Returns:
            回合字典，消息带 local_date。
        """

        return {
            "turn_id": turn.turn_id,
            "window_id": turn.window_id,
            "turn_seq": turn.turn_seq,
            "user_messages": [CompactionInputProcessor.message_payload(message) for message in turn.user_messages],
            "accepted_reply": CompactionInputProcessor.message_payload(turn.accepted_reply),
        }

    @staticmethod
    def source_ref(turn: TurnSource) -> dict:
        """返回这一轮在模型协议里的来源引用。

        Returns:
            轮次、输入版本和所属窗口。
        """

        return {
            "turn_id": turn.turn_id,
            "revision": turn.input_version,
            "window_id": turn.window_id,
        }

    @staticmethod
    def build_compaction_payload(
        turns: tuple[TurnSource, ...],
        inherited: dict | None,
        material: CharacterProfile,
        policy: HandoffPolicy,
    ) -> dict[str, object]:
        """把冻结点以内的回合和继承材料排成模型协议里的输入。

        Args:
            turns: 冻结点以内的完整回合，每项带 turn 和 ref。
            inherited: 前驱窗口的摘要与尾部原文；第一个窗口为 None。
            material: 角色材料。
            policy: 窗口与摘要额度。

        Returns:
            可以序列化后发给模型的输入。
        """

        refs: dict[tuple, dict] = {}
        for turn in turns:
            ref = CompactionInputProcessor.source_ref(turn)
            refs[(ref["window_id"], ref["turn_id"], ref["revision"])] = ref
        if inherited is not None:
            snapshot = inherited.get("snapshot") or {}
            structured = snapshot.get("structured_summary")
            if structured:
                for ref in SummaryDocument.from_json(structured).collect_source_refs():
                    refs[(ref.window_id, ref.turn_id, ref.revision)] = ref.to_json()
        return {
            "owned_turns": [CompactionInputProcessor.turn_payload(turn) for turn in turns],
            "inherited_context": inherited,
            "context_only_turns": [],
            "allowed_source_refs": [refs[key] for key in sorted(refs)],
            "summary_target_tokens": policy.summary_target_tokens,
            "summary_token_limit": policy.summary_limit_tokens,
            "CHARACTER_CONTEXT": material.to_context(),
        }

    @staticmethod
    def rendered_prompt(user_appellation: str) -> str:
        """把提示词里的 `{{ user_name }}` 换成角色对使用者的称呼。

        Args:
            user_appellation: 角色卡里的称呼。

        Returns:
            可以直接发给模型的系统提示词。
        """

        return GENERATION_PROMPT.replace("{{ user_name }}", user_appellation)
