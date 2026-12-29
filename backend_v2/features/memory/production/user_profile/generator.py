"""组织用户画像的多路提取、分页审核与原子发布三个生产阶段。

阶段 1 与 `EventGenerator` 同构：多路独立采样共用一次窗口取材，各自最多执行
3 次输出尝试并记录用量；若全部有效草稿均无候选，任务直接完成并跳过审核。
阶段 2 按涉及栏目分页展示已有有效画像，强制看完所有页后汇总核验并支持无损重放。
阶段 3 将已通过审核的结果交给仓储在同一事务内完成正式发布与目录快照推进。
"""

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TypeVar

from shared.errors import PermanentFailure, StoredPayloadError, TemporaryFailure
from shared.llm_output import LlmOutputError

from ...domain.execution import MemoryJobExecutionContext
from ...domain.job import LLM_OUTPUT_ATTEMPTS_EXHAUSTED, MemoryTaskKind
from ...domain.llm_progress import LlmCallProgress, LlmSample
from ...domain.profile.extraction import (
    UserProfileExtraction,
    UserProfileExtractionRequest,
    UserProfileOutputError,
    UserProfileReviewSource,
)
from ...domain.profile.progress import UserProfileJobProgress
from ...domain.profile.review import (
    DEFAULT_REVIEW_PAGE_SIZE,
    UserProfileReviewRequest,
    UserProfileReviewTurnOutcome,
)
from .input_processor import UserProfileInputProcessor
from .output_parser import UserProfileOutputParser
from ...writer import MemoryWriter
from ..base import AppendUsage, MemoryGenerator, MemoryStageHandler

MAX_LLM_OUTPUT_ATTEMPTS = 3
Output = TypeVar("Output")


class UserProfileGenerator(MemoryGenerator):
    """用户画像生产生成器：负责多路提取、分页审核与发布提交。"""

    def __init__(
        self,
        input_processor: UserProfileInputProcessor,
        parser: UserProfileOutputParser,
        *,
        writer: MemoryWriter,
        review_writer: MemoryWriter | None = None,
        append_usage: AppendUsage,
        generation_count: int = 3,
        review_page_size: int = DEFAULT_REVIEW_PAGE_SIZE,
    ) -> None:
        """装配用户画像取材、解析与模型调用依赖。

        Args:
            input_processor: 读取封存窗口并构造请求的画像输入处理器。
            parser: 画像提取与审核输出解析器。
            writer: 阶段 1 多路提取使用的模型客户端（默认 `glm-5.3-flash` 低思考）。
            review_writer: 阶段 2 审核使用的独立模型客户端（默认 DeepSeek `low` 思考）。
            append_usage: 保存单次模型调用用量与响应快照的回调。
            generation_count: 同一封存窗口并行独立采样的份数。
            review_page_size: 审核阶段每页展示的已有画像条数，默认 15 条。
        """
        super().__init__(writer=writer, append_usage=append_usage)
        self.input_processor = input_processor
        self.parser = parser
        self.review_writer = review_writer
        self.generation_count = generation_count
        self.review_page_size = review_page_size

    def stages_for(self, kind: MemoryTaskKind) -> Mapping[str, MemoryStageHandler]:
        """按任务类型提供用户画像处理阶段。

        Args:
            kind: 记忆任务类型。

        Returns:
            阶段名到处理方法的映射，不支持该类型时返回空映射。
        """
        if kind != MemoryTaskKind.EXTRACT_PROFILE:
            return {}
        return {
            "generate": self.generate,
            "review": self.review,
            "publish": self.publish,
        }

    async def generate(self, job_context: MemoryJobExecutionContext) -> UserProfileJobProgress:
        """对本批未完成窗口并发执行多路独立提取，返回审核快照与全部合法草稿。

        Args:
            job_context: 当前执行的任务快照和调用计数。

        Returns:
            包含审核快照和各路有效草稿的 `UserProfileJobProgress`。

        Raises:
            UserProfileOutputError: 所有采样均耗尽格式纠错机会。
            TemporaryFailure: 无可用草稿且遇到暂时性网络或限流故障。
            PermanentFailure: 无可用草稿且遇到永久性模型故障。
        """
        call = job_context.job.llm_call_progress
        if call is None:
            user_profile_input = await self.input_processor.prepare_user_profile(job_context.job)
            request = self.input_processor.build_extraction_request(user_profile_input)
            call = LlmCallProgress.start(
                request.system_prompt,
                request.payload,
                request.review_source().to_json(),
                self.generation_count,
            )
        else:
            source = UserProfileReviewSource.from_json(call.restore_source())
            request = UserProfileExtractionRequest(
                system_prompt=call.system_prompt,
                payload=source.payload,
                source_window_ids=source.source_window_ids,
                character_id=source.character_id,
                user_appellation=source.user_appellation,
                turn_evidences=source.turn_evidences,
            )

        tasks = [
            asyncio.create_task(self._extract_candidate(job_context, request, LlmSample(call, index)))
            for index in range(call.sample_count)
        ]
        try:
            outputs = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        # 空草稿也是一次有效判断。只有所有采样都失败才交给任务层处理。
        drafts = tuple(output for output in outputs if isinstance(output, UserProfileExtraction))
        if not drafts:
            for failure in outputs:
                if isinstance(failure, PermanentFailure):
                    raise failure
            for failure in outputs:
                if isinstance(failure, TemporaryFailure) and not isinstance(failure, LlmOutputError):
                    raise failure
            raise UserProfileOutputError("所有用户画像提取均纠错耗尽", error_type=LLM_OUTPUT_ATTEMPTS_EXHAUSTED)

        return UserProfileJobProgress(
            review_source=request.review_source(),
            drafts=drafts,
        )

    async def review(self, job_context: MemoryJobExecutionContext) -> UserProfileJobProgress:
        """按页强制看完涉及栏目的已有画像，再汇总核验并输出唯一一套审核结果。

        每页对话均通过 `LlmSample` 与 `call_model()` 持久化响应与下一页消息，
        进程重启或租约过期后自动无损重放已翻过的页，不重查原文、不重复扣费。

        Args:
            job_context: 当前审核阶段的执行上下文。

        Returns:
            携带 `review_result` 与 `selection_notes` 的 `UserProfileJobProgress`。

        Raises:
            ValueError: 未配置独立审核客户端。
            StoredPayloadError: 缺少生成阶段提交的来源快照或提取草稿。
            UserProfileOutputError: 单页审核输出连续 3 次纠错均失败。
        """
        if self.review_writer is None:
            raise ValueError("用户画像审核需要配置独立审核客户端")
        progress = job_context.job.user_profile_progress
        if progress.review_source is None or not progress.drafts:
            raise StoredPayloadError("用户画像审核缺少已提交的生成材料或候选")

        call = job_context.job.llm_call_progress
        if call is None:
            request = await self.input_processor.prepare_review(
                progress.review_source,
                progress.drafts,
                page_size=self.review_page_size,
            )
            call = LlmCallProgress.start(
                request.system_prompt,
                request.payload,
                request.to_call_source(),
            )
        else:
            request = self.input_processor.restore_review_request(progress.review_source, call)

        sample = LlmSample(call)
        current_page = 1
        next_user_message = ""
        while True:
            outcome = await self._review_single_page(
                job_context,
                request,
                sample,
                current_page=current_page,
                initial_feedback=next_user_message,
            )
            if not outcome.continue_paging:
                if outcome.result is None:
                    raise StoredPayloadError("审核结束但缺少审核结果")
                return replace(
                    progress,
                    review_result=outcome.result,
                    selection_notes=outcome.selection_notes,
                )
            current_page += 1
            next_user_message = self.input_processor.build_next_page_message(request, current_page)

    async def _review_single_page(
        self,
        job_context: MemoryJobExecutionContext,
        request: UserProfileReviewRequest,
        sample: LlmSample,
        *,
        current_page: int,
        initial_feedback: str,
    ) -> UserProfileReviewTurnOutcome:
        """在单页审核内调用模型并最多执行两次输出纠错（共 3 次机会）。"""
        assert self.review_writer is not None

        def validate(content: str) -> UserProfileReviewTurnOutcome:
            """最后一页之前只允许请求续读，末页才核对候选去向。"""
            return self.parser.parse_review(content, request, current_page=current_page)

        return await self._call_with_correction(
            job_context, sample, self.review_writer, validate, initial_feedback=initial_feedback,
        )

    async def publish(self, job_context: MemoryJobExecutionContext) -> UserProfileJobProgress:
        """将已通过审核的用户画像进度原样交给仓储在同一写事务内发布。

        Args:
            job_context: 当前发布阶段的执行上下文。

        Returns:
            待原子落库的完整用户画像进度。

        Raises:
            StoredPayloadError: 缺少生成快照或审核结果。
        """
        progress = job_context.job.user_profile_progress
        if progress.review_source is None or progress.review_result is None:
            raise StoredPayloadError("用户画像发布缺少已提交的生成快照或审核结果")
        # 正式写入、MVCC 快照推进与窗口完成标记由 UserProfileJobRules 在提交事务内原子完成。
        return progress

    async def _extract_candidate(
        self,
        job_context: MemoryJobExecutionContext,
        request: UserProfileExtractionRequest,
        sample: LlmSample,
    ) -> UserProfileExtraction | TemporaryFailure | PermanentFailure:
        """独立校验单路提取草稿，返回结构化结果或模型故障。"""
        def validate(content: str) -> UserProfileExtraction:
            """将模型正文校验并还原成可保存的草稿。"""
            return self.parser.parse_extraction(content, request)

        try:
            return await self._call_with_correction(job_context, sample, self.writer, validate)
        except StoredPayloadError:
            raise
        except (TemporaryFailure, PermanentFailure) as error:
            return error

    async def _call_with_correction(
        self,
        job_context: MemoryJobExecutionContext,
        sample: LlmSample,
        writer: MemoryWriter,
        parse: Callable[[str], Output],
        *,
        initial_feedback: str = "",
    ) -> Output:
        """每路提取或每页审核各有三次输出机会，恢复时已保存的响应也计入次数。

        Args:
            job_context: 本次领取的任务和用量记录上下文。
            sample: 提取各路独立保存，审核各页共用一段模型对话。
            writer: 当前阶段使用的模型客户端。
            parse: 校验本次输出并还原业务结果。
            initial_feedback: 翻页时提供下一页材料，首次请求留空。

        Returns:
            通过校验的提取草稿或当前页审核结果。

        Raises:
            UserProfileOutputError: 三次输出均未通过校验。
        """
        feedback = initial_feedback
        for llm_output_attempt in range(1, MAX_LLM_OUTPUT_ATTEMPTS + 1):
            try:
                content = await self.call_model(job_context, sample, feedback, writer=writer)
                return parse(content)
            except LlmOutputError as error:
                if llm_output_attempt == MAX_LLM_OUTPUT_ATTEMPTS:
                    break
                # 原始材料和上一次回复已在对话里，只需补充本次校验失败的原因。
                feedback = self.input_processor.build_correction_feedback(error.errors)
        raise UserProfileOutputError("用户画像模型输出纠错次数已用完", error_type=LLM_OUTPUT_ATTEMPTS_EXHAUSTED)
