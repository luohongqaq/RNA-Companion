"""映射记忆任务、登记记录和正式记忆的数据库行。

事务脚本用任务行保存阶段、领取代次和恢复数据；登记行一窗一链一行，
记录这一链已经登记过。
行对象只在持久化实现内使用，表结构以迁移脚本为准。
"""

from collections.abc import Sequence
from datetime import date, datetime
from typing import Any

from sqlalchemy import CheckConstraint, Date, Index, Integer, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from infrastructure.sqlite.base import Base
from infrastructure.sqlite.types import JSONText, UTCDateTime
from shared.jobs import Phase

from ..domain.job import MemoryTask
from ..domain.registration import MemoryRegistration


class MemoryRegistrationRow(Base):
    """一窗一链的登记记录。

    先写这一链登记出的全部任务，再写这一行；同一事务提交。没有任务时也写，
    空结果同样是"这一链处理过了"的凭证。
    """

    __tablename__ = "memory_registrations"
    __table_args__ = (
        CheckConstraint("chain IN ('daily', 'event', 'topic', 'profile')"),
        Index("ix_memory_registrations_chain", "chain", "registered_at"),
    )

    window_id: Mapped[str] = mapped_column(Text, primary_key=True)
    chain: Mapped[str] = mapped_column(Text, primary_key=True)
    character_id: Mapped[str] = mapped_column(Text, nullable=False)
    predecessor_window_id: Mapped[str | None] = mapped_column(Text)
    source_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    registered_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSONText())
    sealed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    @classmethod
    def record(
        cls, registration: MemoryRegistration, job_ids: Sequence[str], now: datetime,
    ) -> "MemoryRegistrationRow":
        """记下这一窗这一链登记过，并留下这次产出的任务标识。

        Args:
            registration: 登记请求。
            job_ids: 这次登记出的任务；空列表表示这一链没有活。
            now: 登记时间。

        Returns:
            尚未落库的登记行。
        """

        return cls(
            window_id=registration.window_id,
            chain=registration.chain.value,
            character_id=registration.character_id,
            predecessor_window_id=registration.predecessor_window_id,
            source_order=registration.source_order,
            sealed_at=registration.sealed_at,
            registered_at=now,
            result_json={"jobs": list(job_ids)},
        )


class MemoryJobRow(Base):
    """一条记忆生产任务。

    阶段是恢复点：失败和租约回收都退回本阶段的 ready，重启后从这里继续。
    领取代次每次领取 +1，用来拒绝旧执行者写回结果。
    """

    __tablename__ = "memory_jobs"
    __table_args__ = (
        UniqueConstraint("window_id", "job_type", "scope", "dedupe_key"),
        CheckConstraint(
            "job_type IN ('create_daily', 'extract_events', "
            "'consolidate_topic', 'publish_topic_window', 'extract_profile')"
        ),
        CheckConstraint(
            "state IN ('ready', 'running', 'done', 'failed', 'obsolete', 'cancelled')"
        ),
        # 允许所有生产链同目标多条 ready 排队或退避，仅锁定 running 状态互斥。
        Index(
            "ux_memory_jobs_live_target", "job_type", "target_key", unique=True,
            sqlite_where=text("state = 'running'"),
        ),
        Index(
            "ix_memory_daily_queue", "target_key", "window_id",
            sqlite_where=text("job_type = 'create_daily' AND state IN ('ready', 'running')"),
        ),
        Index(
            "ix_memory_event_queue", "target_key", "window_id",
            sqlite_where=text("job_type = 'extract_events' AND completed_by IS NULL"),
        ),
        Index("ix_memory_jobs_ready", "state", "available_at", "created_at"),
        Index("ix_memory_jobs_character", "character_id", "job_type", "state"),
    )

    job_id: Mapped[str] = mapped_column(Text, primary_key=True)
    job_type: Mapped[str] = mapped_column(Text, nullable=False)
    character_id: Mapped[str] = mapped_column(Text, nullable=False)
    window_id: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[str] = mapped_column(Text, nullable=False, server_default="production")
    stage: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    dedupe_key: Mapped[str] = mapped_column(Text, nullable=False)
    target_key: Mapped[str] = mapped_column(Text, nullable=False)
    serial_key: Mapped[str] = mapped_column(Text, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime())
    failure_json: Mapped[dict[str, Any] | None] = mapped_column(JSONText())
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSONText())
    reopened_reason: Mapped[str | None] = mapped_column(Text)
    reopened_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 实际发布本窗当日日记的任务。另一窗补写成功时，本任务可能仍在退避。
    completed_by: Mapped[str | None] = mapped_column(Text)

    @classmethod
    def schedule(
        cls, registration: MemoryRegistration, task: MemoryTask, now: datetime,
    ) -> "MemoryJobRow":
        """排一条待领取的记忆任务。

        Args:
            registration: 这条任务所属的窗口与角色。
            task: 链给出的任务描述。
            now: 登记时间。

        Returns:
            尚未落库的任务行。
        """

        return cls(
            job_id=task.job_id,
            job_type=task.kind.value,
            character_id=registration.character_id,
            window_id=registration.window_id,
            scope=task.scope,
            stage=task.stage,
            state=Phase.READY,
            dedupe_key=task.dedupe_key,
            target_key=task.target_key,
            serial_key=task.serial_key,
            priority=task.priority,
            attempt=0,
            failure_count=0,
            available_at=now,
            created_at=now,
            updated_at=now,
            result_json=task.kind.store_progress(task.progress),
        )

    def is_running_attempt(self, attempt: int) -> bool:
        """判断这一行是否仍由指定代次执行。

        Args:
            attempt: 领取时拿到的代次。

        Returns:
            仍由这次执行负责时为 True。
        """

        return self.state == Phase.RUNNING and self.attempt == attempt


class MemoryDailyRow(Base):
    """一天的正式日记。

    当前版本指针只增不减：激活时先写版本行，再把指针移到新版本，两件事同一事务。
    标题和内容哈希跟着指针落在这里，列表按日期取用时不读版本表。
    """

    __tablename__ = "memory_dailies"
    __table_args__ = (UniqueConstraint("character_id", "memory_date"),)

    document_id: Mapped[str] = mapped_column(Text, primary_key=True)
    character_id: Mapped[str] = mapped_column(Text, nullable=False)
    memory_date: Mapped[date] = mapped_column(Date, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    current_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    published_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class MemoryEventCardRow(Base):
    """一张事件卡片。

    卡片可以先以 staged 出现：抽取完只存候选和来源指纹，写点确认后才把状态和
    当前版本指针一起推进。linked 之后才有关联主题。
    """

    __tablename__ = "memory_event_cards"
    __table_args__ = (
        CheckConstraint("state IN ('staged', 'linked', 'discarded')"),
        CheckConstraint("pool IN ('hot', 'cold')"),
        Index("ix_memory_event_cards_character", "character_id", "state"),
        Index("ix_memory_event_cards_same_day", "character_id", "acquire_date", "state"),
    )

    card_id: Mapped[str] = mapped_column(Text, primary_key=True)
    character_id: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default="staged")
    current_revision: Mapped[int | None] = mapped_column(Integer)
    content_hash: Mapped[str | None] = mapped_column(Text)
    forgetfulness: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    linked_topic_id: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    acquire_date: Mapped[date | None] = mapped_column(Date)
    pool: Mapped[str] = mapped_column(Text, nullable=False, server_default="hot")


class MemoryEventDeltaRow(Base):
    """一次事件卡发布产生的增量记录。

    同一张卡可以有多条增量。仅补证时正文版本不变（prev_revision == next_revision），
    仍单独留痕并由 Topic 消费结算。
    """

    __tablename__ = "memory_event_deltas"
    __table_args__ = (
        UniqueConstraint("source_job_id", "card_id"),
        CheckConstraint("delta_kind IN ('create', 'update', 'evidence_only')"),
        CheckConstraint("settlement_state IN ('pending', 'assessed', 'evidence_only', 'integrated')"),
        Index("ix_memory_event_deltas_pending", "character_id", "settlement_state", "card_id", "created_at"),
        Index("ix_memory_event_deltas_card", "card_id", "created_at"),
        Index("ix_memory_event_deltas_window", "source_window_id", "settlement_state"),
    )

    delta_id: Mapped[str] = mapped_column(Text, primary_key=True)
    character_id: Mapped[str] = mapped_column(Text, nullable=False)
    card_id: Mapped[str] = mapped_column(Text, nullable=False)
    acquire_date: Mapped[date] = mapped_column(Date, nullable=False)
    source_window_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_job_id: Mapped[str] = mapped_column(Text, nullable=False)
    prev_revision: Mapped[int | None] = mapped_column(Integer)
    next_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    delta_kind: Mapped[str] = mapped_column(Text, nullable=False)
    changes_json: Mapped[dict[str, Any]] = mapped_column(JSONText(), nullable=False)
    settlement_state: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    settled_topic_id: Mapped[str | None] = mapped_column(Text)
    settled_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class MemoryReservedRevisionRow(Base):
    """登记文档用过的随机版本号，候选废弃后仍保留。"""

    __tablename__ = "memory_reserved_revisions"
    document_id: Mapped[str] = mapped_column(Text, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)


class MemoryDocumentVersionRow(Base):
    """一条链上的一份正式正文版本。

    日记、事件和主题共用这张表：正文按链各自解析，版本号、哈希、来源指纹和基准
    版本是同一套规矩。行一旦写入不再修改，只追加。
    """

    __tablename__ = "memory_document_versions"
    __table_args__ = (
        CheckConstraint("kind IN ('daily', 'event', 'topic', 'profile')"),
        Index("ix_memory_document_versions_kind", "kind", "document_id"),
    )

    document_id: Mapped[str] = mapped_column(Text, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    parent_revision: Mapped[int | None] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    document_json: Mapped[dict[str, Any]] = mapped_column(JSONText(), nullable=False)
    format_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_fingerprint: Mapped[str | None] = mapped_column(Text)
    job_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class MemoryTopicRow(Base):
    """一篇正式的长期记忆主题。

    正文内容存在 memory_document_versions (kind='topic')，这里维护当前版本指针、
    内容指纹与冷热池标签，供关联检索回表核对与列表查询。
    """

    __tablename__ = "memory_topics"
    __table_args__ = (
        CheckConstraint("pool IN ('hot', 'cold')"),
        Index("ix_memory_topics_character", "character_id", "pool", "updated_at"),
    )

    topic_id: Mapped[str] = mapped_column(Text, primary_key=True)
    character_id: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    current_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    pool: Mapped[str] = mapped_column(Text, nullable=False, server_default="hot")
    published_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class UserProfileFactRow(Base):
    """单角色用户画像的轻量主表。

    每版不可变正文与演变元信息统一存在 `memory_document_versions(kind='profile')`，
    这里仅保存分类、状态、取代指向与当前版本指针，供按分类全量审核与目录查询使用。
    """

    __tablename__ = "user_profile_facts"
    __table_args__ = (
        CheckConstraint(
            "category IN ('identity_background', 'interests_tastes', 'communication_style', "
            "'personality_values', 'habits_routines', 'emotions_boundaries', 'long_term_aspirations')"
        ),
        CheckConstraint("status IN ('active', 'archived')"),
        CheckConstraint("current_revision > 0"),
        Index(
            "ix_user_profile_facts_character_category",
            "character_id", "status", "category", "acquired_at",
        ),
    )

    fact_id: Mapped[str] = mapped_column(Text, primary_key=True)
    character_id: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")
    current_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    acquired_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class MemorySnapshotVersionRow(Base):
    """每个角色的正式记忆目录版本水位与最早可读下限。

    current_version 为 0 表示空目录；每次有可见内容或关联映射变化的正式发布
    在同一事务内原子递增。清理旧区间后同步推进 oldest_available_version。
    """

    __tablename__ = "memory_snapshot_versions"
    __table_args__ = (
        CheckConstraint("current_version >= 0"),
        CheckConstraint("oldest_available_version >= 0 AND oldest_available_version <= current_version"),
    )

    character_id: Mapped[str] = mapped_column(Text, primary_key=True)
    current_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    oldest_available_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    migration_warnings_json: Mapped[list[str] | None] = mapped_column(JSONText())


class MemorySnapshotRow(Base):
    """描述一份正式记忆正文在左闭右开目录版本区间内的可见性或关联去向。

    linked_topic_id 为空表示可独立阅读的目录项；非空时仅表示已结算事件卡到
    同版主题的间接检索映射，不进入独立事件目录、计数和预览。
    """

    __tablename__ = "memory_snapshots"
    __table_args__ = (
        CheckConstraint("memory_type IN ('daily', 'event', 'topic', 'profile')"),
        CheckConstraint("revision > 0"),
        CheckConstraint("valid_from > 0"),
        CheckConstraint("valid_until IS NULL OR valid_until > valid_from"),
        CheckConstraint("(valid_until IS NULL) = (invalidated_at IS NULL)"),
        CheckConstraint("linked_topic_id IS NULL OR memory_type = 'event'"),
        CheckConstraint(
            "(memory_type = 'daily' AND memory_date IS NOT NULL) "
            "OR (memory_type = 'event' AND (linked_topic_id IS NOT NULL OR memory_date IS NOT NULL)) "
            "OR (memory_type IN ('topic', 'profile') AND memory_date IS NULL)"
        ),
        Index(
            "ux_memory_snapshots_active", "character_id", "memory_type", "document_id",
            unique=True, sqlite_where=text("valid_until IS NULL"),
        ),
        Index(
            "ix_memory_snapshots_date",
            "character_id", "memory_type", "memory_date", "document_id", "valid_from", "valid_until",
            sqlite_where=text("linked_topic_id IS NULL"),
        ),
        Index(
            "ix_memory_snapshots_updated",
            "character_id", "memory_type", "updated_at", "document_id", "valid_from", "valid_until",
            sqlite_where=text("linked_topic_id IS NULL"),
        ),
        Index(
            "ix_memory_snapshots_cleanup", "character_id", "valid_until", "invalidated_at",
            sqlite_where=text("valid_until IS NOT NULL"),
        ),
        Index(
            "ix_memory_snapshots_linked", "character_id", "linked_topic_id", "valid_from", "valid_until",
            sqlite_where=text("linked_topic_id IS NOT NULL"),
        ),
    )

    character_id: Mapped[str] = mapped_column(Text, primary_key=True)
    memory_type: Mapped[str] = mapped_column(Text, primary_key=True)
    document_id: Mapped[str] = mapped_column(Text, primary_key=True)
    valid_from: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    valid_until: Mapped[int | None] = mapped_column(Integer)
    invalidated_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    linked_topic_id: Mapped[str | None] = mapped_column(Text)
    memory_date: Mapped[date | None] = mapped_column(Date)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
