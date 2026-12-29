"""测试用的应用容器替身。

ASGITransport 不执行 lifespan，路由需要的服务由用例自己挂上。这里只造一个
带指定字段的对象，不启动资源、不建后台任务。
"""

from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient

from app.main import create_app
from features.conversation import ConversationServices, build_conversation_services


def stub_container(*, conversation_services: ConversationServices | None = None, **services) -> SimpleNamespace:
    """造一个只带指定服务的容器样子。

    Args:
        conversation_services: 对话模块装配结果。
        services: 字段名到服务实例。

    Returns:
        可以挂到 `app.state.container` 的对象。
    """

    if conversation_services is not None:
        services.update(
            conversation_service=conversation_services.conversations,
            message_service=conversation_services.messages,
            event_service=conversation_services.events,
        )
    services.setdefault("reply_job_runner", None)
    return SimpleNamespace(**services)


def open_client(database):
    """把只带对话服务的替身容器挂到应用上，返回可以发请求的客户端。

    Args:
        database: 已打开并迁移过的业务库。

    Returns:
        还没建立连接的 HTTP 客户端，用 `async with` 使用。
    """

    app = create_app()
    app.state.container = stub_container(conversation_services=build_conversation_services(database))
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
