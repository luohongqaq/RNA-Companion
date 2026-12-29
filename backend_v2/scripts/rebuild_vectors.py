"""核验迁移库的可索引正文，仅在显式指定 --online 时调用 Qwen。

每次在线执行都新建向量目录，失败不会清空旧索引。通过点数核对后才写验收报告。
"""

import argparse
import asyncio
import json
import hashlib
from pathlib import Path
from tempfile import mkdtemp

from app.config import ENV_FILE
from features.memory.config import MemoryConfig
from features.memory.domain.index_representation import EventIndexDocument
from features.memory.domain.topic.index_representation import TopicIndexDocument
from features.memory.memory_index_rebuild_service import MemoryIndexRebuildService
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from infrastructure.data_directory import lock_data_directory
from infrastructure.sqlite import open_sqlite


def index_source(cards, topics) -> str:
    """核对索引使用的文档归属、版本、分段、日期和冷热池。"""
    rows = [
        ("event", card.card.character_id, card.card_id, card.revision, str(card.acquire_date), card.card.to_json())
        for card in cards
    ]
    rows.extend(
        ("topic", topic.document.character_id, topic.document.topic_id, topic.revision,
         topic.pool, topic.document.to_json()) for topic in topics
    )
    payload = json.dumps(sorted(rows), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


async def rebuild(folder: Path, online: bool) -> None:
    """校验正式版本与指纹，离线模式只计算分区数量。"""
    database = folder / "companion.db"
    if not database.is_file() or not (folder / "verified.json").is_file():
        raise ValueError("请选择已通过迁移校验的目录")
    config = MemoryConfig.from_env(ENV_FILE)
    async with open_sqlite(database) as db:
        store = SQLiteMemoryStore(db)
        cards = await store.list_indexable_event_cards()
        topics = await store.list_indexable_topics()
        events = sum(len(EventIndexDocument.from_card(
            item.card, acquire_date=item.acquire_date, revision=item.revision,
        ).sections) for item in cards)
        sections = sum(len(TopicIndexDocument.from_published(item).sections) for item in topics)
        report = dict(model=config.embedding_model, dimension=config.embedding_dimension,
                      event_points=events, topic_points=sections)
        print(report)
        report["source"] = index_source(cards, topics)
        if not online:
            return
        from features.memory.vector.qdrant_index_store import EVENT_COLLECTION, TOPIC_COLLECTION, QdrantMemoryIndexStore
        from features.memory.vector.qwen_encoder import QwenDenseEncoder
        from infrastructure.qdrant import open_qdrant

        if not config.embedding_api_key or not config.embedding_api_key.get_secret_value().strip():
            raise ValueError("未配置 Qwen 密钥")
        path = Path(mkdtemp(prefix="vectors-", dir=folder))
        encoder = QwenDenseEncoder(
            base_url=config.embedding_url, api_key=config.embedding_api_key.get_secret_value(),
            model=config.embedding_model, dimension=config.embedding_dimension,
            batch_size=config.embedding_batch_size, timeout_seconds=config.embedding_timeout_seconds,
        )
        try:
            async with open_qdrant(path) as client:
                service = MemoryIndexRebuildService(store, QdrantMemoryIndexStore(client, encoder))
                await service.rebuild()
                for collection, expected in ((EVENT_COLLECTION, events), (TOPIC_COLLECTION, sections)):
                    if (await client.count(collection, exact=True)).count != expected:
                        raise ValueError("向量点数量校验失败")
        finally:
            await encoder.aclose()
        report["directory"] = path.name
        (folder / "vectors.json").write_text(json.dumps(report), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--online", action="store_true", help="发送正式事件和主题分区给已配置的嵌入服务")
    args = parser.parse_args()
    if not args.directory.is_dir():
        parser.error("目录不存在")
    with lock_data_directory(args.directory):
        asyncio.run(rebuild(args.directory.resolve(), args.online))
