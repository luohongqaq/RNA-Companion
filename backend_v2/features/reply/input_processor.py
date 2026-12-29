"""把角色材料、历史与当前输入组装成一次生成要读的内容。

运行时注入角色、对话和摘要查询。组装器按模型实际接收的消息计算预算，返回可冻结的 ReplyInput。
超过已配置的上限时拒绝本次输入，避免静默丢弃历史。冻结与生成由 ReplyService 安排。
"""

import json
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime

from shared.errors import InvalidStateError
from shared.time import BackendTime, render_message_time
from shared.tokens import TokenCounter

from contracts.conversation import Conversation, ConversationContext
from contracts.character import CharacterProfile, CharacterVisuals
from contracts.recall import RecallResult, RecallStatus
from contracts.reply import ReplyRequest

from .domain.reply_input import (
    CharacterMaterial,
    ChatMessage,
    HistoryMessage,
    ReplyBudget,
    ReplyContext,
    ReplyContextTooLarge,
    ReplyInput,
    ReplyMessageSection,
)
from .prompts import (
    CONTEXT_RULES,
    CURRENT_TIME_NOTE,
    INHERITED_SUMMARY_LABEL,
    JAPANESE_SPEECH_OUTPUT_NOTE,
    RECALL_MEMORY_LABEL,
    REPLY_ANCHOR,
    REPLY_ANCHOR_JAPANESE,
)


# 角色卡里的默认中文固定示例段落：整段抽出来，逐条变成独立的 user/assistant 消息。
_EXAMPLES_SECTION = re.compile(r"^## 固定示例[^\n]*\n(?P<body>.*?)(?=^## |\Z)", re.M | re.S)
# 角色卡里可选的日语配音固定示例段落：仅当角色语音设为日语时替代默认示例。
_JAPANESE_EXAMPLES_SECTION = re.compile(
    r"^## 日语固定示例[^\n]*\n(?P<body>.*?)(?=^## |\Z)", re.M | re.S,
)
_USER_PREFIXES = ("｛｛user｝｝：", "{{user}}：", "{{user}}:", "用户：", "user:")


WEEKDAY_NAMES = "一二三四五六日"


# 两个数据来源由装配处注入：角色材料来自 character，上下文来自 conversation。
MaterialLoader = Callable[[str], Awaitable[CharacterMaterial]]
ContextLoader = Callable[[str, str], Awaitable[ReplyContext]]
RecallResultReader = Callable[[str, str, int], Awaitable[RecallResult | None]]
# 时间的来源也由装配处注入：默认取当前 UTC 时间，测试可以固定一个时刻。
NowSource = Callable[[], datetime]


class ReplyInputProcessor:
    """组装一次生成的输入。

    Args:
        load_material: 按对话取角色材料。
        load_context: 按对话和回合取历史与当前输入。
        counter: token 计数器，装配处注入本地 DeepSeek 分词器。
        limit_tokens: 输入上限；None 表示不检查。
        now: 取当前时间的办法；None 表示用系统时间。
        read_recall_result: 按对话、回合与输入版本回取已完成召回结果的回调；None 表示不注入长期记忆。
    """

    def __init__(
        self,
        load_material: MaterialLoader,
        load_context: ContextLoader,
        counter: TokenCounter,
        limit_tokens: int | None = None,
        now: NowSource | None = None,
        read_recall_result: RecallResultReader | None = None,
    ) -> None:
        """接入材料查询、上下文查询、计数器、额度、时间来源和可选召回结果查询。"""
        self._load_material = load_material
        self._load_context = load_context
        self._counter = counter
        self._limit_tokens = limit_tokens
        self._clock = now or BackendTime.now
        self._read_recall_result = read_recall_result

    async def build(self, request: ReplyRequest) -> ReplyInput:
        """组装输入。

        Args:
            request: 生成请求，只带定位信息。

        Returns:
            组装好的输入。

        Raises:
            ReplyContextTooLarge: 配置了上限，且整份输入超过它。
        """

        material = await self._load_material(request.conversation_id)
        context = await self._load_context(request.conversation_id, request.turn_id)
        recall_summary = context.recall_summary
        if recall_summary is None and self._read_recall_result is not None:
            recall_result = await self._read_recall_result(
                request.conversation_id, request.turn_id, request.input_version,
            )
            if recall_result is not None and recall_result.status is RecallStatus.READY:
                recall_summary = recall_result.summary

        # 时间在组装这一刻定下来，跟着冻结内容一起存；重试不再重新取时间。
        sections = ReplyInputProcessor.build_sections(
            material,
            context.history,
            context.current_input,
            now=self._clock(),
            inherited_summary=context.inherited_summary,
            recall_summary=recall_summary,
        )
        messages = tuple(message for section in sections for message in section.messages)
        tokens = self._counter.count_messages(
            tuple((message.role, message.content) for message in messages)
        )
        if self._limit_tokens is not None and tokens > self._limit_tokens:
            raise ReplyContextTooLarge(
                f"这次输入估算 {tokens} token，超过了配置的上限 {self._limit_tokens}；"
                "历史该由窗口交接收短，而不是在这里截断。"
            )

        return ReplyInput(
            conversation_id=request.conversation_id,
            turn_id=request.turn_id,
            input_version=request.input_version,
            material=material,
            history=context.history,
            current_input=context.current_input,
            messages=messages,
            estimated_tokens=tokens,
            token_counter_version=self._counter.version,
            inherited_summary=context.inherited_summary,
            recall_summary=recall_summary,
            section_tokens=self._count_sections(sections),
        )

    def _count_sections(self, sections: tuple[ReplyMessageSection, ...]) -> ReplyBudget:
        """量各段材料各自的 token 数。

        每段单独按消息协议计数：分节上限按同一个口径配，和总数不同源会差出一条协议开销。

        Args:
            sections: `ReplyInputProcessor.build_sections` 排好的四段。

        Returns:
            四段各自的 token 数。
        """

        counts = {
            section.kind: self._counter.count_messages(
                tuple((message.role, message.content) for message in section.messages)
            )
            for section in sections
        }
        return ReplyBudget(
            material=counts["material"],
            summary=counts["summary"],
            history=counts["history"],
            current_input=counts["current_input"],
        )

    @staticmethod
    def build_sections(
        material: CharacterMaterial,
        history: Sequence[HistoryMessage],
        current_input: Sequence[HistoryMessage],
        now: datetime | None = None,
        inherited_summary: str | None = None,
        recall_summary: str | None = None,
    ) -> tuple[ReplyMessageSection, ...]:
        """按来源把一次请求的消息分成四段。

        顺序是 system（提示词 + 输出契约 + 【角色卡】+ 上下文规则）→ 固定示例 →
        上一段对话的摘要 → 已完成回合 → 锚点 → 长期记忆（如有）→ 当前时间 → 当前回合。
        锚点、长期记忆和当前时间属于"当前输入"这一段；四段拼起来就是发给模型的完整消息序列。

        Args:
            material: 角色材料。
            history: 已完成的回合，从旧到新。
            current_input: 当前回合用户说的话，从旧到新。
            now: 组装这一刻的时间；None 表示不写时间。
            inherited_summary: 上一段对话的摘要；None 表示不写。
            recall_summary: 本轮在线召回的长期记忆总结；None 或空白表示不写。

        Returns:
            四段消息，顺序和发给模型的顺序一致。

        Raises:
            InvalidStateError: 角色卡里的固定示例不成对或不是完整 JSON。
        """

        is_japanese_speech = material.requires_japanese_speech
        card, examples = ReplyInputProcessor.split_examples(
            material.card,
            material.character_name,
            use_japanese_examples=is_japanese_speech,
        )
        system_prompt = material.system_prompt
        if is_japanese_speech:
            system_prompt = f"{system_prompt}\n\n{JAPANESE_SPEECH_OUTPUT_NOTE}"
        system_parts = [system_prompt]
        if card.strip():
            system_parts.append(f"【角色卡】\n{card}")
        system_parts.append(CONTEXT_RULES.replace("{{ user_name }}", material.user_appellation))
        material_messages = (
            ChatMessage(role="system", content="\n\n".join(system_parts)), *examples,
        )
        summary_messages: tuple[ChatMessage, ...] = ()
        if inherited_summary:
            summary_messages = (ChatMessage("system", INHERITED_SUMMARY_LABEL + inherited_summary),)
        history_messages = tuple(
            ChatMessage(
                ReplyInputProcessor._to_model_role(message.role),
                ReplyInputProcessor._with_history_time(message),
            )
            for message in history
        )
        # 按当前语音语种选择生成锚点：日语语音时要求额外输出 response_ja。
        reply_anchor = REPLY_ANCHOR_JAPANESE if is_japanese_speech else REPLY_ANCHOR
        current_messages = [ChatMessage("system", reply_anchor)]
        if recall_summary and recall_summary.strip():
            current_messages.append(
                ChatMessage("system", RECALL_MEMORY_LABEL + recall_summary.strip())
            )
        if now is not None:
            current_messages.append(ChatMessage("system", ReplyInputProcessor.render_current_time(now)))
        current_messages.extend(ChatMessage("user", message.content) for message in current_input)
        return (
            ReplyMessageSection("material", material_messages),
            ReplyMessageSection("summary", summary_messages),
            ReplyMessageSection("history", history_messages),
            ReplyMessageSection("current_input", tuple(current_messages)),
        )

    @staticmethod
    def build_messages(
        material: CharacterMaterial,
        history: Sequence[HistoryMessage],
        current_input: Sequence[HistoryMessage],
        now: datetime | None = None,
        inherited_summary: str | None = None,
        recall_summary: str | None = None,
    ) -> tuple[ChatMessage, ...]:
        """排出一次请求的消息序列。

        顺序是 system（提示词 + 输出契约 + 【角色卡】+ 上下文规则）→ 固定示例 →
        上一段对话的摘要 → 已完成回合 → 锚点 → 长期记忆（如有）→ 当前时间 → 当前回合；
        当前回合总在末尾，冻结输入和"最后一轮原文"的核对都依赖这个位置。

        system 里三段的顺序是固定的：先作者写的说明（末尾接着服务生成的输出契约），再是这个
        角色是谁，最后是跨角色的通用规则。三段都是常量，每轮一字不变。

        角色卡里的"固定示例"不留在正文里：逐条拆成 user/assistant 消息，模型看到的是真正的
        一问一答，而不是一段带引号的样本文本；示例之后跟一条"示例结束"，把真实历史隔开。

        摘要也单独成条，排在历史之前：它只描述更早的对话，和真实历史不是同一种东西。

        后几条的先后是缓存决定的：锚点每轮一字不变，排在长期记忆和当前时间之前，就和提示词、
        角色卡、已完成回合连成一段稳定前缀；长期记忆和当前时间每轮都变，放在最靠近当前回合的位置。

        Args:
            material: 角色材料。
            history: 已完成的回合，从旧到新。
            current_input: 当前回合用户说的话，从旧到新。
            now: 组装这一刻的时间；None 表示不写时间。
            inherited_summary: 上一段对话的摘要；None 表示不写。
            recall_summary: 本轮在线召回的长期记忆总结；None 或空白表示不写。

        Returns:
            发给模型的消息，从旧到新。
        """

        return tuple(
            message
            for section in ReplyInputProcessor.build_sections(
                material, history, current_input,
                now=now, inherited_summary=inherited_summary, recall_summary=recall_summary,
            )
            for message in section.messages
        )

    @staticmethod
    def split_examples(
        card: str,
        speaker: str,
        *,
        use_japanese_examples: bool = False,
    ) -> tuple[str, tuple[ChatMessage, ...]]:
        """把角色卡里的固定示例拆成独立的 user/assistant 示范消息。

        角色卡中可并存 `## 固定示例`（中文默认）与 `## 日语固定示例`（日语配音）。
        本方法按 `use_japanese_examples` 选出其中一份拆成 user/assistant 消息，
        并将未选中的另一份从角色卡正文中移除，避免两套示例同时送给模型。

        Args:
            card: 渲染后的角色卡。
            speaker: 角色在这个包里的名字，示例里用它作为回复的前缀。
            use_japanese_examples: 是否优先使用角色卡里的 `## 日语固定示例` 段落。

        Returns:
            去掉示例正文（换成一句说明）的角色卡，以及示范消息。

        Raises:
            InvalidStateError: 示例分组缺配对台词、台词为空，或回复不是完整的 JSON。
        """

        cleaned_card, match = ReplyInputProcessor._select_examples_section(
            card, use_japanese_examples=use_japanese_examples,
        )
        if match is None:
            return cleaned_card, ()
        messages: list[ChatMessage] = []
        introduction: list[str] = []
        in_group = False
        pending_user = False
        pairs = 0
        for raw_line in match["body"].splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("### "):
                if pending_user or (in_group and pairs == 0):
                    raise InvalidStateError("固定示例分组含未配对的消息或空对话。")
                in_group, pairs = True, 0
                messages.append(ChatMessage(
                    "system",
                    "【独立固定示例】\n" + line[4:]
                    + "\n以下仅为表达示范，不属于真实历史，也不与其他示例构成连续经历。",
                ))
                continue
            if not in_group:
                introduction.append(raw_line)
                continue
            prefix = next((item for item in _USER_PREFIXES if line.startswith(item)), None)
            if prefix is not None:
                if pending_user:
                    raise InvalidStateError("固定示例的用户台词缺少对应的角色回复。")
                content = line[len(prefix):].strip()
                if not content:
                    raise InvalidStateError("固定示例的用户台词是空的。")
                messages.append(ChatMessage("user", content))
                pending_user = True
                continue
            prefix = next(
                (item for item in (speaker + "：", speaker + ":", "assistant:") if line.startswith(item)),
                None,
            )
            if prefix is None or not pending_user:
                raise InvalidStateError("固定示例必须是成对的用户台词和角色 JSON 回复。")
            content = line[len(prefix):].strip()
            ReplyInputProcessor._require_example_reply(content)
            messages.append(ChatMessage("assistant", content))
            pending_user = False
            pairs += 1
        if pending_user or not in_group or pairs == 0:
            raise InvalidStateError("固定示例缺少完整的示范对话。")
        messages.append(ChatMessage(
            "system",
            "【固定示例结束】\n以上只示范角色怎样反应和说话。"
            "下面才是本次参考资料、真实历史与当前输入。示范内容仅用于学习表达。",
        ))
        replacement = (
            "## 固定示例\n" + "\n".join(introduction) + "\n"
            "固定示例以独立的 user/assistant 示范消息提供；其人物和事件不属于真实聊天历史。\n\n"
        )
        return cleaned_card[: match.start()] + replacement + cleaned_card[match.end():], tuple(messages)

    @staticmethod
    def _select_examples_section(
        card: str,
        *,
        use_japanese_examples: bool,
    ) -> tuple[str, re.Match[str] | None]:
        """在中文默认示例与日语示例之间二选一，并从角色卡正文里清掉未选中的那份。"""
        has_japanese_examples = _JAPANESE_EXAMPLES_SECTION.search(card) is not None
        if use_japanese_examples and has_japanese_examples:
            cleaned_card = _EXAMPLES_SECTION.sub("", card)
            return cleaned_card, _JAPANESE_EXAMPLES_SECTION.search(cleaned_card)
        cleaned_card = _JAPANESE_EXAMPLES_SECTION.sub("", card)
        return cleaned_card, _EXAMPLES_SECTION.search(cleaned_card)

    @staticmethod
    def _require_example_reply(content: str) -> None:
        """检查一条示范回复是不是完整的台词加 visual。

        Args:
            content: 示例里的回复原文。

        Raises:
            InvalidStateError: 不是 JSON 对象，或结构不完整。
        """

        try:
            value = json.loads(content)
            keys = set(value) if isinstance(value, dict) else set()
            if (
                not isinstance(value, dict)
                or keys not in ({"response_zh", "visual"}, {"response_zh", "response_ja", "visual"})
                or not isinstance(value["response_zh"], str)
                or not value["response_zh"].strip()
                or ("response_ja" in value and (not isinstance(value["response_ja"], str) or not value["response_ja"].strip()))
                or not isinstance(value["visual"], dict)
                or set(value["visual"]) != {"pose_name", "expression_name"}
                or any(not isinstance(item, str) or not item.strip() for item in value["visual"].values())
            ):
                raise ValueError("示范回复结构不完整")
        except (ValueError, TypeError) as exc:
            raise InvalidStateError("固定示例的角色回复不是完整的台词和 visual JSON。") from exc

    # 时间每轮都变，单独成条贴在当前输入前面；锚点排在它前面，前缀才能整段缓存。
    @staticmethod
    def render_current_time(now: datetime) -> str:
        """把这一刻的当地日期和时刻写成角色视角的一句话。

        Args:
            now: 组装时的时间戳，必须带时区。

        Returns:
            含当地日期、星期、时段和时刻的中文说明。

        Raises:
            ValueError: 传入的时间没有时区。
        """

        local = BackendTime.local(now)
        period = ReplyInputProcessor.time_of_day(local.hour)
        return (
            f"现在是{local.year}年{local.month}月{local.day}日 星期{WEEKDAY_NAMES[local.weekday()]}"
            f" {period} {local.hour:02d}:{local.minute:02d}。{CURRENT_TIME_NOTE}"
        )

    @staticmethod
    def time_of_day(hour: int) -> str:
        """把小时划分成角色会说的时段。

        Args:
            hour: 当地小时数，0 到 23。

        Returns:
            时段的中文说法。
        """

        if hour < 5:
            return "凌晨"
        if hour < 9:
            return "早上"
        if hour < 11:
            return "上午"
        if hour < 13:
            return "中午"
        if hour < 17:
            return "下午"
        if hour < 19:
            return "傍晚"
        if hour < 23:
            return "晚上"
        return "深夜"

    @staticmethod
    def _to_model_role(role: str) -> str:
        """把库里存的消息角色换成模型协议里的名字。

        Args:
            role: user 或 character。

        Returns:
            user 或 assistant。
        """

        return "assistant" if role == "character" else "user"

    @staticmethod
    def _with_history_time(message: HistoryMessage) -> str:
        """给历史消息加上落库时间前缀；没有时间时原样返回。

        Args:
            message: 一条历史消息。

        Returns:
            可以直接发给模型的正文。
        """

        if message.created_at is None:
            return message.content
        return render_message_time(message.created_at) + message.content

    @staticmethod
    def build_material_loader(
        get_conversation: Callable[[str], Awaitable[Conversation]],
        read_profile: Callable[[str], Awaitable[CharacterProfile]],
        get_visuals: Callable[[str], Awaitable[CharacterVisuals]],
        read_speech_language: Callable[[str], Awaitable[str | None]] | None = None,
    ) -> MaterialLoader:
        """把对话、角色、立绘与语音语种查询拼成"按对话取角色材料"的读取器。

        Args:
            get_conversation: 按标识读对话，取角色标识。
            read_profile: 按角色读公开资料。
            get_visuals: 按角色读立绘选项。
            read_speech_language: 可选按角色查询当前启用语音配音目标语种的回调（如 `"ja"` / `"zh"`）。

        Returns:
            按对话标识取角色材料的方法。
        """

        async def load_material(conversation_id: str) -> CharacterMaterial:
            """把按角色查到的公开字段转换为生成材料。"""
            conversation = await get_conversation(conversation_id)
            character_id = conversation.character_id
            profile = await read_profile(character_id)
            visuals = await get_visuals(character_id)
            raw_speech_lang = (
                await read_speech_language(character_id)
                if read_speech_language is not None
                else None
            )
            speech_language = (
                raw_speech_lang.strip().lower()
                if isinstance(raw_speech_lang, str) and raw_speech_lang.strip()
                else "zh"
            )
            poses = {option.option_id: option.name for option in visuals.poses}
            expressions = {option.option_id: option.name for option in visuals.expressions}
            return CharacterMaterial(
                character_name=profile.name,
                user_appellation=profile.user_appellation,
                card=profile.card,
                system_prompt=profile.system_prompt,
                poses=tuple(poses.values()),
                expressions=tuple(expressions.values()),
                default_pose=poses.get(visuals.default_pose_id, next(iter(poses.values()), "")),
                default_expression=expressions.get(
                    visuals.default_expression_id, next(iter(expressions.values()), ""),
                ),
                speech_language=speech_language,
            )

        return load_material

    @staticmethod
    def build_context_loader(
        get_turn_context: Callable[[str, str], Awaitable[ConversationContext]],
        read_predecessor_summary: Callable[[str], Awaitable[str | None]] | None,
    ) -> ContextLoader:
        """把对话的历史查询拼成"按回合取生成上下文"的读取器。

        Args:
            get_turn_context: 读已完成历史、当前输入与前驱窗口。
            read_predecessor_summary: 读前驱窗口摘要；没接摘要服务时为 None。

        Returns:
            按对话和回合取历史与当前输入的方法。
        """

        async def load_context(conversation_id: str, turn_id: str) -> ReplyContext:
            """把公开的历史和当前输入转换为生成上下文。"""
            context = await get_turn_context(conversation_id, turn_id)
            predecessor_window_id = context.predecessor_window_id
            summary = None
            if predecessor_window_id is not None and read_predecessor_summary is not None:
                summary = await read_predecessor_summary(predecessor_window_id)
            return ReplyContext(
                history=tuple(
                    HistoryMessage(m.role, m.content, m.created_at) for m in context.history
                ),
                current_input=tuple(
                    HistoryMessage(m.role, m.content, m.created_at) for m in context.current_input
                ),
                inherited_summary=summary,
            )

        return load_context
