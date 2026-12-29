"""构造主题、阶段和正文条目的版本化索引快照。

生成器按快照写入候选点，发布脚本复用索引前已持久化的版本号。
条目与事件卡共用构造规则，按获知日还原阅读范围由召回侧负责。
"""

import json
from dataclasses import dataclass
from uuid import uuid5

from shared.errors import StoredPayloadError

from ..index_representation import INDEX_POINT_NAMESPACE, IndexSection, _entry_sections, _text_hash, version_key
from .document import TopicDocument
from .generation import PublishedTopic
from .progress import TopicJobProgress


@dataclass(frozen=True)
class TopicIndexDocument:
    """通过审核和分段的候选版本，索引写入与激活共用已保存的随机版本号。

    Attributes:
        document: 待写入索引的候选或正式主题正文。
        revision: 对应的主题正文版本号。
        pool: 主题所属的向量召回池名称。
        sections: 切分出的整题、可见阶段与时间线条目文本分区元组。
        fingerprint: 包含分段布局在内的完整正文快照哈希。
        content_hash: 仅描述业务正文的哈希指纹。
    """

    document: TopicDocument
    revision: int
    pool: str
    sections: tuple[IndexSection, ...]
    fingerprint: str
    content_hash: str

    @classmethod
    def from_document(
        cls,
        document: TopicDocument,
        *,
        revision: int,
        pool: str,
    ) -> "TopicIndexDocument":
        """从正式或候选主题正文切出整题、可见阶段和时间线条目分区。

        Args:
            document: 已校验的主题正文。
            revision: 本次索引对应的主题版本号。
            pool: 主题所属冷热池。

        Returns:
            包含全部分区与指纹的索引快照。
        """
        texts = [
            ("topic_name", document.name),
            ("topic_identity", f"{document.name}\n{document.identity.description}"),
            ("topic_state", f"{document.name}\n{document.current_state.text}"),
        ]
        # 阶段编号与本版本布局一致。开放尾段的现状和整题相同，只编码一次。
        visible_segments = (segment for segment in document.segments if not segment.hidden)
        for number, segment in enumerate(visible_segments, 1):
            prefix = f"{document.name}｜{segment.segment_title}\n"
            texts.append((f"segment_identity:{number}", prefix + segment.topic_identity))
            if segment.cut_end_date and segment.current_state:
                texts.append((f"segment_state:{number}", prefix + segment.current_state.text))
        sections = [IndexSection(key, key.split(":")[0], text, _text_hash(text)) for key, text in texts]
        sections.extend(_entry_sections(document.name, "topic_entry", (
            (entry.kind.value, entry) for entry in document.collect_visible_entries()
        )))
        # 完整快照包含分段布局，正文哈希只描述业务内容。
        fingerprint = _text_hash(json.dumps(document.to_json(), ensure_ascii=False, sort_keys=True))
        return cls(document, revision, pool, tuple(sections), fingerprint, document.content_hash())

    @classmethod
    def from_published(cls, topic: PublishedTopic) -> "TopicIndexDocument":
        """从已发布正式主题构造用于向量重建的索引快照。

        Args:
            topic: 已通过指纹核对的正式主题记录。

        Returns:
            与当前正式版本一致的主题索引快照。
        """
        return cls.from_document(topic.document, revision=topic.revision, pool=topic.pool)

    @classmethod
    def build_batch(cls, progress: TopicJobProgress) -> tuple["TopicIndexDocument", ...]:
        """为每份申请建立整题、可见阶段和独立条目分区。

        Args:
            progress: 已分段的主题任务。

        Returns:
            按申请顺序排列的待发布版本。
        """
        if not progress.applications:
            return ()
        if not progress.review_source or not progress.review_summary:
            raise StoredPayloadError("主题索引缺少审核快照或通过依据")
        bases = {topic.topic_id: topic for topic in progress.review_source.base_topics}
        documents = []
        for application in progress.applications:
            doc = application.document
            base = bases.get(application.target_topic_id)
            if application.target_topic_id and not base:
                raise StoredPayloadError("主题更新缺少底稿")
            revision = progress.candidate_revisions.get(doc.topic_id)
            if revision is None or (base and revision == base.revision):
                raise StoredPayloadError("主题缺少候选版本号或版本与底稿相同")
            documents.append(cls.from_document(doc, revision=revision, pool=base.pool if base else "hot"))
        return tuple(documents)

    def point_id(self, section_key: str, model_version: str) -> str:
        """根据候选快照和分区生成重试稳定的向量点标识。

        Args:
            section_key: 唯一分区键。
            model_version: 编码空间版本。

        Returns:
            对应分区的 UUID 字符串。
        """
        return str(uuid5(INDEX_POINT_NAMESPACE, json.dumps(
            ["topic", self.fingerprint, self.revision, section_key, model_version],
        )))

    def payload_for(self, section: IndexSection, model_version: str) -> dict[str, object]:
        """生成候选点元数据，正式提交后才开放查询。

        Args:
            section: 当前文本分区。
            model_version: 编码空间版本。

        Returns:
            供检索过滤和核对版本的字段。
        """
        doc = self.document
        return {
            "character_id": doc.character_id, "topic_id": doc.topic_id, "kind": "topic",
            "version_key": version_key(doc.topic_id, self.revision),
            "revision": self.revision, "content_hash": self.content_hash,
            "fingerprint": self.fingerprint, "model_version": model_version,
            "section_key": section.section_key, "section_family": section.section_family,
            "text_hash": section.text_hash, "entry_ids": list(section.entry_ids),
            "entry_kind": section.entry_kind,
            "acquire_time": section.acquire_time.isoformat() if section.acquire_time else None,
            # 整题和阶段概览没有条目日期，不参与限定日期的粗排。
            "acquire_day": section.acquire_time.toordinal() if section.acquire_time else None,
            "occurrence_day": list(section.occurrence_days),
        }
