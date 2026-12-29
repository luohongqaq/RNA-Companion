"""读取在线记忆召回的搜索时间上限、孤儿回收宽限与快照清理间隔。

搜索阶段默认最多探索 10 秒；
搜索、强制交卷、总结与结果提交共用一次召回的总时限。
"""

from pathlib import Path
from typing import Self

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from shared import env_keys


class RecallConfig(BaseSettings):
    """在线记忆召回的运行时时间参数。

    Attributes:
        search_timeout_seconds: 两条选材分支共享的搜索时限（秒），默认 10 秒。
        query_generation_timeout_seconds: 首轮查询生成模型的单次超时上限（秒），默认 5 秒。
        fallback_context_message_limit: 查询生成失败时兜底拼接语义查询词使用的最近消息条数，默认 6 条。
        orphan_grace_seconds: 搜索截止后释放无人认领运行记录的宽限期（秒），默认 300 秒。
        snapshot_cleanup_interval_seconds: 快照目录历史自动清理的轮询间隔（秒），默认 3600 秒。
        page_token_budget: 任意选材查阅工具单页返回正文的总 Token 硬上限，默认 8192。
        page_item_limit: 任意选材查阅工具单页最多返回的记忆条数，默认 15。
        semantic_page_distinct_memory_docs: 语义搜索单页两轮分配时，第一轮优先覆盖的不同记忆文档数
            （每张独立事件卡或每个主题算 1 份记忆文档），默认 10。
        finish_selection_max_items: `finish_selection` 交卷时单轮最多允许提交的选材条数，默认 5。
        user_profile_selection_max_items: `finish_user_profile_selection` 交卷时单轮最多允许提交的用户画像条数，默认 8。
        user_profile_inline_directory_limit: 角色当前有效用户画像总数不超过该值时，首屏直接展示精简目录并编号，默认 30。
        user_profile_category_page_size: `read_user_profile_category` 单页最多返回的有效用户画像条数，默认 15。
        max_selection_steps: 选材探索阶段最多允许的模型调用步数，防止死循环，默认 20 步。
        max_submission_retries: 强制交卷校验失败时最多允许的修正重试次数，默认 1 次。
        forced_submission_timeout_seconds: 长期记忆分支强制交卷上限，默认 5 秒。
        user_profile_forced_submission_timeout_seconds: 用户画像分支强制交卷上限，默认 5 秒。
        summary_material_token_budget: 交付给总结模型的全部记忆材料（含自动附带日记）的 Token 总上限，默认 48000。
        summary_item_token_limit: 交付给总结模型的单份正式材料硬上限（Token），默认 6000，防止单条超长材料挤占名额。
        max_attached_dailies: 按事件与主题日块获知日自动附带日记的最大篇数，默认 5 篇。
        summary_max_chars: 最终记忆总结正文允许的最大字符数，默认 2400 字。
        total_timeout_seconds: 从召回入口到交付结果的总秒数。
        summary_timeout_seconds: 总结模型首答与纠错合计可用的秒数。
        max_summary_retries: 总结输出不合规时最多允许的纠错重试次数，默认 1 次。
    """

    model_config = SettingsConfigDict(extra="ignore", populate_by_name=True)

    # 搜索结束后，强制交卷、总结和写库只能用总时限内剩下的时间。
    total_timeout_seconds: float = Field(default=30.0, gt=0)
    search_timeout_seconds: float = Field(
        default=10.0, gt=0, validation_alias=env_keys.RECALL_SEARCH_TIMEOUT_SECONDS,
    )
    # 首轮查询生成默认 5 秒超时、不重试，超时或格式异常时自动走兜底查询。
    query_generation_timeout_seconds: float = Field(default=5.0, gt=0)
    # 查询生成失败兜底时，取最近 6 条对话消息加本轮用户输入拼接语义查询词。
    fallback_context_message_limit: int = Field(default=6, gt=0)
    # 超过搜索截止时间再额外宽限 5 分钟仍未推进或完成的 running 记录，视为崩溃孤儿释放快照引用。
    orphan_grace_seconds: float = Field(
        default=300.0, ge=0, validation_alias=env_keys.RECALL_ORPHAN_GRACE_SECONDS,
    )
    # 定期回收 Memory 失效超 24 小时且无活跃召回依赖的目录历史区间。
    snapshot_cleanup_interval_seconds: float = Field(
        default=3600.0, gt=0, validation_alias=env_keys.RECALL_SNAPSHOT_CLEANUP_INTERVAL_SECONDS,
    )
    # 选材工具单页展示预算与终选数量上限（先提供合理默认值，后续可按需开放配置）。
    page_token_budget: int = Field(default=8192, gt=0)
    page_item_limit: int = Field(default=15, gt=0, le=100)
    # 语义搜索单页两轮分配的第一轮广度目标：优先覆盖 10 个不同的记忆文档（独立事件卡或主题）。
    semantic_page_distinct_memory_docs: int = Field(default=10, ge=0)
    # finish_selection 交卷时单轮最多允许提交的选材编号数量，与自动附带日记上限 5 对齐。
    finish_selection_max_items: int = Field(default=5, gt=0)
    # 用户画像选材分支的终选上限、首屏直出阈值与按栏目翻页大小。
    user_profile_selection_max_items: int = Field(default=8, gt=0)
    user_profile_inline_directory_limit: int = Field(default=30, gt=0, le=100)
    user_profile_category_page_size: int = Field(default=15, gt=0)
    # 探索阶段最大模型调用步数护栏，达到后同样切入强制交卷。
    max_selection_steps: int = Field(default=20, gt=0)
    # 交卷校验失败时的最大修正重试次数（兼顾速度与纠错，默认 1 次）。
    max_submission_retries: int = Field(default=1, ge=0)
    # 两个选材分支共用设置页指定的强制交卷上限。
    forced_submission_timeout_seconds: float = Field(default=5.0, gt=0)
    user_profile_forced_submission_timeout_seconds: float = Field(default=5.0, gt=0)
    # 总结阶段正式材料总预算、单份硬上限与自动附带日记篇数上限。
    summary_material_token_budget: int = Field(default=48000, gt=0)
    summary_item_token_limit: int = Field(default=6000, gt=0)
    max_attached_dailies: int = Field(default=5, ge=0)
    # 总结首答和纠错共享 5 秒，避免一次格式错误使等待时间翻倍。
    summary_max_chars: int = Field(default=2400, gt=0)
    summary_timeout_seconds: float = Field(default=10.0, gt=0)
    max_summary_retries: int = Field(default=1, ge=0)
    summary_reasoning_effort: str = Field(
        default="low", validation_alias=env_keys.RECALL_SUMMARY_REASONING_EFFORT,
    )

    @field_validator("summary_reasoning_effort", mode="before")
    @classmethod
    def normalize_summary_reasoning_effort(cls, value: object) -> object:
        """将 off/none/空串统一转换为 disabled，便于对支持关闭思考的模型停用思考。"""
        if value is None:
            return "disabled"
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if cleaned in ("", "off", "none"):
                return "disabled"
            return cleaned
        return value

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Self:
        """按 `.env` 和进程环境读取在线召回配置。

        Args:
            env_file: dotenv 文件路径；None 表示只读进程环境。

        Returns:
            校验后的在线召回配置对象。
        """
        return cls(_env_file=env_file)
