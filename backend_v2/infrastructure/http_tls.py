"""为外部服务客户端复用进程内的 TLS 验证配置。

沿用 HTTPX 的证书来源和主机名验证。各客户端仍独立管理认证信息和连接池，
避免在启动和切换模型时反复加载同一套根证书。
"""

from functools import cache
from ssl import SSLContext

import httpx


@cache
def client_tls_context() -> SSLContext:
    """加载进程启动环境的信任证书，调用方不得修改共享配置。"""
    return httpx.create_ssl_context()
