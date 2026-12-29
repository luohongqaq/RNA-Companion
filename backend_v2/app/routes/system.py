"""提供本机前端使用的健康检查。

Electron 通过版本识别 V2，存储探测通过后才通知界面加载数据。
"""

from asyncio import timeout

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from ..dependencies import get_container


router = APIRouter(tags=["system"])
HEALTH_TIMEOUT_SECONDS = 1.0


@router.get("/health")
async def health(request: Request) -> dict[str, str | int]:
    """在同一个超时预算内检查 SQLite 和 Qdrant 是否可读。"""
    container = get_container(request)
    try:
        async with timeout(HEALTH_TIMEOUT_SECONDS):
            async with container.database.db_session() as session:
                await session.execute(text("SELECT 1"))
            await container.qdrant.get_collections()
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail="健康检查超时。") from exc
    except (SQLAlchemyError, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail="存储资源暂不可用。") from exc
    return {"status": "ok", "architecture": "api-core-storage", "backend_version": 2}
