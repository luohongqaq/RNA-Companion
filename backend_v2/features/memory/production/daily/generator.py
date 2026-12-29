"""组织日记的取材、候选生成和后续发布阶段。

输入处理器按归属日选轮、读取前情并组装请求，生成器调用模型并把正文交给解析器。
审核完成后保存最终候选，发布阶段由执行器交给仓储原子提交。
"""

from collections.abc import Callable, Mapping
from dataclasses import asdict, replace

from shared.errors import PermanentFailure, StoredPayloadError
from shared.llm_output import LlmOutputError

from ...domain.daily.document import DailyChange, DailyChangeOperation, DailyDocument, DailyEntryError, DailyOutputError
from ...domain.daily.generation import DailyGenerationRequest, DailyParseResult, DailyReviewSource
from ...domain.llm_progress import LlmCallProgress, LlmSample
from ...domain.daily.progress import DailyJobProgress, DailyRevisionRef
from ...domain.daily.review import DailyReviewIssue, DailyReviewResult, DailyRevision
from ...domain.execution import MemoryJobExecutionContext
from ...domain.job import LLM_OUTPUT_ATTEMPTS_EXHAUSTED, MemoryTaskKind
from .input_processor import DailyInputProcessor
from .output_parser import DailyOutputParser
from ...writer import MemoryWriter
from ..base import AppendUsage, MemoryGenerator, MemoryStageHandler, StageResult


# 每次进入生成、审核或修改阶段，首次调用加两次立即纠错。
MAX_LLM_OUTPUT_ATTEMPTS = 3

# 解析回调可以直接交付阶段结果，也可以返回需要继续修复的条目。
DailyStageOutput = DailyParseResult | DailyDocument | DailyJobProgress
DailyPartialOutput = DailyParseResult | DailyReviewResult | DailyRevision


class DailyGenerator(MemoryGenerator):
    """组织日记生成、审核、返工和发布。"""

    def __init__(
        self,
        input_processor: DailyInputProcessor,
        parser: DailyOutputParser,
        review_writer: MemoryWriter,
        *,
        writer: MemoryWriter,
        append_usage: AppendUsage,
    ) -> None:
        """装配日记取材、审核和发布所需的能力。

        Args:
            input_processor: 读取材料并组装各阶段模型请求的处理器。
            parser: 校验模型输出并还原来源的解析器。
            review_writer: 独立的审核模型写入器。
            writer: 首次生成、续写与返工共用的模型写入器。
            append_usage: 保存单次模型调用用量的方法。

        Raises:
            ValueError: 没有配置审核模型写入器。
        """
        super().__init__(writer=writer, append_usage=append_usage)
        self.input_processor = input_processor
        self.parser = parser
        self.review_writer = review_writer
        if review_writer is None:
            raise ValueError("日记审核需要配置 RNA_REVIEW_API_KEY")

    def stages_for(self, kind: MemoryTaskKind) -> Mapping[str, MemoryStageHandler]:
        """绑定日记任务的六个业务阶段，修改阶段只在审核驳回后执行。

        Args:
            kind: 记忆任务类型。

        Returns:
            阶段名到处理方法的映射，不支持该类型时返回空映射。
        """
        if kind != MemoryTaskKind.CREATE_DAILY:
            return {}
        return {
            "generate": self.generate, "review": self.review_candidate, "revise": self.revise,
            "publish": self.publish,
        }

    async def publish(self, job_context: MemoryJobExecutionContext) -> DailyJobProgress:
        """将审核通过的进度原样交给仓储发布。

        Args:
            job_context: 当前领取代次及已提交的审核结果。

        Returns:
            包含最终候选和底稿版本的进度。
        """
        # 正式写入由 DailyJobPolicy 在阶段提交事务内完成，恢复时不再调用模型。
        return job_context.job.daily_progress

    async def generate(self, job_context: MemoryJobExecutionContext) -> DailyJobProgress:
        """读取已封存的整窗，生成可供审核阶段重读的日记候选。

        Args:
            job_context: 本次执行的任务快照和调用计数。

        Returns:
            同时提交的日记候选、审核材料和底稿版本引用，首次生成的底稿引用为 None。

        Raises:
            MemorySourceChanged: 窗口或前情与任务不符。
            DailyOutputError: 模型正文或来源引用不合法。
        """
        job = job_context.job
        call = job.llm_call_progress
        if call is None:
            # 同一套生成流程处理首写和续写。当天已有正式日记时，模型读取底稿，
            # 后端另存版本引用，用于识别模型生成期间发生的人工编辑。
            daily_input = await self.input_processor.prepare_daily(job)
            request = self.input_processor.build_daily_request(daily_input)
            base = daily_input.base
            base_ref = DailyRevisionRef(base.document_id, base.revision, base.content_hash) if base else None
            source = request.review_source().to_json()
            source["base_ref"] = asdict(base_ref) if base_ref else None
            call = LlmCallProgress.start(request.system_prompt, request.payload, source)
        else:
            # 已返回的正文只能用当时的编号表解释，提交时仓储仍会复核底稿版本。
            source = call.restore_source()
            ref = source.pop("base_ref")
            base_ref = DailyRevisionRef.from_json(ref) if ref else None
            saved = DailyReviewSource.from_json(source)
            request = DailyGenerationRequest(
                call.system_prompt, saved.payload, job.daily_progress.memory_date,
                saved.source_window_ids, saved.numbering,
            )
        # 纠错期间沿用原始编号表。只有通过校验的正文才能进入审核。
        result = await self._call_with_correction(
            job_context, request, lambda content: self.parser.parse_daily_with_errors(content, request),
            call=call,
        )
        # 快照只存原始材料，避免把上一次的错误输出带入审核。
        return replace(
            job_context.job.daily_progress,
            candidate=result.candidate,
            review_source=request.review_source(),
            base_daily_ref=base_ref,
        )

    async def review_candidate(self, job_context: MemoryJobExecutionContext) -> StageResult:
        """从任务记录恢复候选及其生成材料，再交给审核器。

        Args:
            job_context: 已完成生成、等待审核的执行上下文。

        Returns:
            审核器返回的阶段产物。

        Raises:
            StoredPayloadError: 已保存的候选或审核材料损坏。
        """
        # 审核重试沿用候选生成时的证据，避免后来发布的摘要改变审核依据。
        job = job_context.job
        review_input = job.daily_progress.build_review_input()
        request = self.input_processor.build_review_request(review_input)
        progress = job.daily_progress

        def parse_review(content: str) -> DailyJobProgress | DailyReviewResult:
            """按审核决定生成本阶段的任务进度。

            Args:
                content: 审核模型本次返回的正文。

            Returns:
                原进度、合并修正后的进度、含返工意见的进度，或待局部纠错的审核结果。

            Raises:
                DailyOutputError: 审核结果无法解析或修改无法采用。
                PermanentFailure: 已完成一次返工，复审仍被驳回。
            """
            result = self.parser.parse_daily_review(content, request, local_changes=True)
            # 驳回是有效的业务决定，保存意见交给修改阶段，不重复询问审核模型。
            if result.rejection:
                if progress.revision_count:
                    raise PermanentFailure("日记修改后仍被驳回", error_type="DailyReviewRejected")
                return replace(progress, review_summary=result.summary, review_issues=result.issues)
            # 审核通过且没有修改时直接沿用候选。局部修正只允许改动审核意见指定的位置。
            if result.daily_revision is None:
                return progress
            # 直接修正后就会发布，先核对危险条目是否逐一处理。返工阶段另有复审。
            revision = result.daily_revision.check_required_changes(review_input.candidate, result.issues)
            if self._can_correct_entry_changes(revision):
                return replace(result, daily_revision=revision)

            # 审核模型直接修正时，合并失败或非条目错误仍由同一模型纠正。
            candidate = self._apply_revision(review_input.candidate, result.issues, revision)
            return replace(progress, candidate=candidate)

        return await self._call_with_correction(job_context, request, parse_review, writer=self.review_writer)

    async def revise(self, job_context: MemoryJobExecutionContext) -> DailyJobProgress:
        """让生成模型对照原始材料修改指定条目，将合并后的日记交回复审。

        Args:
            job_context: 包含原候选和审核意见的执行上下文。

        Returns:
            等待复审的新候选。只有成功提交后才消耗一次修改机会。
        """
        progress = job_context.job.daily_progress
        if not progress.review_summary or not progress.review_issues:
            raise StoredPayloadError("日记修改缺少审核摘要或逐条意见")

        # 复用生成时的材料和编号表，避免重试时改变意见指向的条目。
        review_input = progress.build_review_input()
        request = self.input_processor.build_revision_request(
            review_input, review_summary=progress.review_summary, review_issues=progress.review_issues,
        )

        def parse_revision(content: str) -> DailyDocument | DailyRevision:
            """按修改前的编号将本次操作合并到原候选。

            Args:
                content: 修改模型本次返回的操作列表和可选标题。

            Returns:
                合并指定修改后等待复审的日记，或待局部纠错的修改结果。

            Raises:
                DailyOutputError: 修改结果无法解析或合并。
            """
            daily_revision = self.parser.parse_daily_revision(content, request)
            if self._can_correct_entry_changes(daily_revision):
                return daily_revision
            return self._apply_revision(review_input.candidate, progress.review_issues, daily_revision)

        # 多次格式纠错只算一次业务返工，提交成功后才清空意见并进入复审。
        candidate = await self._call_with_correction(job_context, request, parse_revision)
        return replace(
            progress, candidate=candidate,
            review_summary=None, review_issues=(), revision_count=progress.revision_count + 1,
        )

    async def _call_with_correction(
        self, job_context: MemoryJobExecutionContext, request: DailyGenerationRequest,
        parse: Callable[[str], DailyStageOutput | DailyPartialOutput],
        *, writer: MemoryWriter | None = None, call: LlmCallProgress | None = None,
    ) -> DailyStageOutput:
        """在当前租约内调用模型并立即反馈输出错误。

        Args:
            job_context: 本次领取的任务和调用计数。
            request: 尚未加入纠错信息的原始请求。
            call: 生成阶段额外保存的编号表和底稿信息。
            parse: 当前阶段的解析和业务校验方法。
            writer: 审核阶段使用独立的审核模型，其他阶段沿用生成模型。

        Returns:
            首次通过校验的阶段结果，或合并已通过项后的结果。

        Raises:
            DailyOutputError: 所有输出机会均已用完，任务停止自动重试。
        """
        sample = LlmSample(call or job_context.job.llm_call_progress or LlmCallProgress.start(
            request.system_prompt, request.payload,
        ))
        feedback = ""
        for llm_output_attempt in range(1, MAX_LLM_OUTPUT_ATTEMPTS + 1):
            try:
                content = await self.call_model(job_context, sample, feedback, writer=writer)
                result = parse(content)
                if isinstance(result, DailyParseResult):
                    if not result.errors:
                        return result
                    # 标题和栏目结构无法靠替换单条记忆修复。
                    if result.candidate is None or len(result.errors) != sum(
                        len(item.errors) for item in result.invalid_entries
                    ):
                        raise DailyOutputError(result.errors)
                elif isinstance(result, (DailyDocument, DailyJobProgress)):
                    return result
            except LlmOutputError as error:
                # 仅纠正模型输出。网络异常、限流、租约失效等继续交由执行器处理。
                errors = error.errors
                if llm_output_attempt == MAX_LLM_OUTPUT_ATTEMPTS:
                    break
                feedback = self.input_processor.build_correction_feedback(errors)
                continue

            # 一旦能定位到条目，只将本阶段剩余次数交给局部纠错。
            return await self._correct_entries(
                job_context, request, result, MAX_LLM_OUTPUT_ATTEMPTS - llm_output_attempt, writer, sample,
            )

        # 不把模型原文或错误细节写入任务失败记录，也不启动第二轮后台退避。
        raise DailyOutputError("日记模型输出纠错次数已用完", error_type=LLM_OUTPUT_ATTEMPTS_EXHAUSTED)

    async def _correct_entries(
        self, job_context: MemoryJobExecutionContext, request: DailyGenerationRequest,
        result: DailyPartialOutput,
        remaining_attempts: int, writer: MemoryWriter | None, sample: LlmSample,
    ) -> DailyStageOutput:
        """保留有效内容，只重试有错误的条目，最后按原始编号合并。

        Args:
            job_context: 当前任务的进度和模型调用计数。
            request: 原始请求，提供未改变的材料和编号表。
            result: 含局部错误的生成结果、直接审核结果或返工修改。
            remaining_attempts: 本阶段剩余的调用次数，可能已经为零。
            sample: 与整轮纠错共用的历史和重放位置。
            writer: 本阶段使用的模型，空值表示使用生成模型。

        Returns:
            生成阶段的解析结果、审核后的进度或返工后的日记。

        Raises:
            DailyOutputError: 纠错后仍无可采用的修改。
        """
        review = None
        if isinstance(result, DailyReviewResult):
            # parse_review 只将需要局部修正的审核决定交给这里。
            review = result
            draft = result.daily_revision
            assert draft is not None
        else:
            draft = result
        # pending 只跟踪还没修好的条目，corrections 按原条目编号累计已接受的修正。
        # 后续响应即使换了顺序，也不能用数组下标覆盖已经正确的内容。
        pending = draft.invalid_entries
        corrections: dict[str, DailyChange] = {}
        for _ in range(remaining_attempts):
            feedback = self.input_processor.build_entry_correction_feedback(request, pending, review=review)
            if feedback is None:
                break
            try:
                content = await self.call_model(job_context, sample, feedback, writer=writer)
                revision = self.parser.parse_daily_revision(content, request)
            except LlmOutputError as error:
                # 局部响应损坏时保留已修好的内容，只刷新剩余目标的错误说明。
                pending = tuple(replace(item, errors=error.errors) for item in pending)
                continue
            pending = self._accept_entry_corrections(
                pending, revision, corrections, allow_add=isinstance(draft, DailyRevision),
            )
            if not pending:
                break

        # 初稿纠错把修好的内容放回原位置。审核和返工还要对照意见，处理未修好的危险条目。
        if isinstance(draft, DailyParseResult):
            return draft.merge_corrections(corrections)

        # 审核意见来自本次响应，返工意见来自已提交的进度。两者都对应原候选。
        progress = job_context.job.daily_progress
        issues = review.issues if review else progress.review_issues
        merged = DailyRevision((*draft.entry_changes, *corrections.values()), draft.revised_title, ())
        if pending:
            merged = merged.discard_unresolved_entries(issues, pending)
        try:
            candidate = self._apply_revision(progress.get_candidate(), issues, merged)
        except DailyOutputError as error:
            raise DailyOutputError(
                "日记模型输出纠错次数已用完", error_type=LLM_OUTPUT_ATTEMPTS_EXHAUSTED,
            ) from error
        return replace(progress, candidate=candidate) if review else candidate

    @staticmethod
    def _can_correct_entry_changes(daily_revision: DailyRevision) -> bool:
        """判断修改结果的错误是否全部为可定位的单个条目错误。

        Args:
            daily_revision: 本次解析出的修改操作与错误列表。

        Returns:
            所有错误均对应到带编号的单个条目时返回 True。
        """
        return bool(
            daily_revision.invalid_entries
            and len(daily_revision.errors) == len(daily_revision.invalid_entries)
            and all(item.entry_id is not None for item in daily_revision.invalid_entries)
        )

    @staticmethod
    def _accept_entry_corrections(
        pending: tuple[DailyEntryError, ...], daily_revision: DailyRevision, corrections: dict[str, DailyChange],
        *, allow_add: bool = False,
    ) -> tuple[DailyEntryError, ...]:
        """收下本轮有效操作，为遗漏或仍有错误的条目准备反馈。

        Args:
            pending: 本轮允许修改的原始条目。
            daily_revision: 局部纠错模型返回的操作和解析错误。
            corrections: 按原始编号累积的有效修改，本方法原地更新。
            allow_add: 审核和修改阶段允许修复新增操作。

        Returns:
            保留原栏目和位置、附带最新错误的待修条目。
        """
        allowed = {item.entry_id for item in pending}
        for change in daily_revision.entry_changes:
            if change.entry_id in allowed and (allow_add or change.operation != DailyChangeOperation.ADD):
                corrections.setdefault(change.entry_id, change)

        # 反馈按编号匹配，模型返回的顺序可能与请求不同。
        failures = {item.entry_id: item for item in daily_revision.invalid_entries}
        remaining = []
        for item in pending:
            if item.entry_id in corrections:
                continue
            failure = failures.get(item.entry_id)
            if failure is None:
                expected = "有效修改操作" if allow_add else "replace 或 delete 操作"
                remaining.append(replace(item, errors=(f"请对该编号返回 {expected}",)))
            else:
                raw = failure.raw
                entry = raw.get("entry", item.raw) if isinstance(raw, dict) and not allow_add else raw
                remaining.append(replace(item, raw=entry, errors=failure.errors))
        return tuple(remaining)

    @staticmethod
    def _apply_revision(
        candidate: DailyDocument, issues: tuple[DailyReviewIssue, ...], daily_revision: DailyRevision,
    ) -> DailyDocument:
        """只合并审核意见点名的修改。

        Args:
            candidate: 分配临时编号时使用的原候选。
            issues: 指定可修改位置的审核意见。
            daily_revision: 审核或返工模型返回的修改结果。

        Returns:
            保留未指定条目的新候选。

        Raises:
            DailyOutputError: 存在解析错误或没有可采用的修改。
        """
        # 解析有误时保留原候选，下一次调用按错误位置纠正。
        if daily_revision.errors:
            raise DailyOutputError(daily_revision.errors)
        # 修改权限来自审核意见，忽略模型顺手改写的其他条目。
        revised = candidate.apply_changes(
            daily_revision.entry_changes,
            allowed_ids=frozenset(issue.entry_id for issue in issues),
            revised_title=daily_revision.revised_title,
        )
        if revised is candidate:
            raise DailyOutputError("未提供可采用的日记修改")
        return revised
