"""管理本地 Qdrant 客户端的生命周期。

打开向量库时才加载客户端，避免导入应用入口时提前加载 gRPC 原生扩展。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from qdrant_client import AsyncQdrantClient


@asynccontextmanager
async def open_qdrant(path: Path) -> AsyncIterator[AsyncQdrantClient]:
    """打开本地向量库，验证可读取集合并在退出时释放目录。

    Args:
        path: 本地向量库目录。

    Yields:
        已通过读取检查的异步客户端。
    """
    from qdrant_client import AsyncQdrantClient

    client = AsyncQdrantClient(path=str(path))
    try:
        await client.get_collections()
        yield client
    finally:
        await client.close()
