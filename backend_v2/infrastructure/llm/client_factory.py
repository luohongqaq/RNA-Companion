"""按连接复用 LLM 客户端，并在退出时统一关闭。

业务模块按用途取得绑定厂商适配器的聊天客户端。底层 SDK 连接仅在工厂内创建和释放。
"""

from collections.abc import Mapping
from contextlib import AsyncExitStack
from types import TracebackType
from urllib.parse import urlsplit

from openai import AsyncOpenAI, DefaultAsyncHttpxClient

from infrastructure.http_tls import client_tls_context

from .chat_client import LlmChatClient
from .domain.connection import LlmConnection
from .providers import LlmProviderAdapter, select_provider


class LlmClientPool:
    """集中管理 SDK 连接，每个使用该连接的工厂绑定各持有一份引用。"""

    def __init__(self) -> None:
        """以地址、密钥和厂商共同标识连接。"""
        self._clients: dict[LlmConnection, AsyncOpenAI] = {}
        self._chat_clients: dict[LlmConnection, LlmChatClient] = {}
        self._references: dict[LlmConnection, int] = {}

    def acquire(self, connection: LlmConnection, adapter: LlmProviderAdapter) -> LlmChatClient:
        """首次使用时创建连接，每个新绑定增加一次引用。"""
        if connection not in self._chat_clients:
            client = AsyncOpenAI(
                api_key=connection.api_key.get_secret_value(),
                base_url=connection.base_url,
                max_retries=0,
                http_client=DefaultAsyncHttpxClient(verify=client_tls_context()),
            )
            self._clients[connection] = client
            self._chat_clients[connection] = LlmChatClient(client, adapter)
            self._references[connection] = 0
        self._references[connection] += 1
        return self._chat_clients[connection]

    async def release(self, connections: tuple[LlmConnection, ...]) -> None:
        """先从缓存移除最后一份引用，再异步关闭对应的 SDK 客户端。"""
        async with AsyncExitStack() as cleanup:
            for connection in connections:
                self._references[connection] -= 1
                if self._references[connection] == 0:
                    del self._references[connection]
                    del self._chat_clients[connection]
                    cleanup.push_async_callback(self._clients.pop(connection).close)


class LlmClientFactory:
    """按用途提供客户端，同一连接只建一个。

    重试交给上层：客户端自己重试会把一次调用的实际耗时和次数藏起来，
    任务层的退避就失去意义。

    Args:
        connections: 用途名到连接的映射。
    """

    def __init__(self, connections: Mapping[str, LlmConnection], *, pool: LlmClientPool | None = None) -> None:
        """按用途选择适配器，延迟到首次请求客户端时再创建连接。

        Args:
            connections: 用途名到模型连接配置的映射。
            pool: 同一应用内共享的连接池，单独使用时自行创建。
        """
        self._connections = dict(connections)
        self._adapters = {
            purpose: select_provider(connection.provider, urlsplit(connection.base_url).hostname)
            for purpose, connection in self._connections.items()
        }
        self._pool = pool or LlmClientPool()
        self._used: dict[LlmConnection, LlmChatClient] = {}

    def bind(self, connections: Mapping[str, LlmConnection]) -> "LlmClientFactory":
        """为一组用途创建独立绑定，共享连接缓存，最后一个绑定退出才关闭连接。"""
        return LlmClientFactory(connections, pool=self._pool)

    async def __aenter__(self) -> "LlmClientFactory":
        """进入当前绑定的使用范围，首次获取时再创建客户端。"""
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """正常退出、异常或取消时都释放本绑定持有的连接。"""
        await self.close()

    def adapter(self, purpose: str) -> LlmProviderAdapter:
        """取得和客户端使用同一连接配置的厂商适配器。

        Args:
            purpose: 已登记的客户端用途。

        Returns:
            该用途选定的适配器。

        Raises:
            KeyError: 用途没有登记连接。
        """
        return self._adapters[purpose]

    def chat_client(self, purpose: str) -> LlmChatClient:
        """取得指定用途的公共聊天客户端。

        Args:
            purpose: 已登记的客户端用途。

        Returns:
            同一连接配置复用的聊天客户端。

        Raises:
            KeyError: 用途没有登记连接。
        """
        connection = self._connections[purpose]
        if connection not in self._used:
            self._used[connection] = self._pool.acquire(connection, self.adapter(purpose))
        return self._used[connection]

    def get_client(self, connection: LlmConnection) -> LlmChatClient:
        """按连接取客户端，同一个绑定重复获取只登记一次。"""
        if connection not in self._used:
            adapter = select_provider(connection.provider, urlsplit(connection.base_url).hostname)
            self._used[connection] = self._pool.acquire(connection, adapter)
        return self._used[connection]

    async def close(self) -> None:
        """释放本绑定，先同步移出无引用连接，再等待网络资源关闭。"""

        connections = tuple(self._used)
        self._used.clear()
        await self._pool.release(connections)
