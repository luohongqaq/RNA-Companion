"""RNA Companion V2 的启动入口。

命令行独立运行，桌面模式由 Electron 持有输入管道。管道关闭只通知
Uvicorn 结束服务，应用资源仍交给 app.main.lifespan 统一释放。
"""

import os
import sys
from threading import Thread

import uvicorn

from app.config import settings
from infrastructure.logging import configure_logging


def main(*, desktop: bool = False) -> None:
    """在本机回环地址启动 V2 后端，桌面模式下跟随父进程退出。"""
    configure_logging()
    if not desktop:
        uvicorn.run("app.main:asgi_app", host="127.0.0.1", port=settings.port, access_log=False)
        return

    config = uvicorn.Config(
        "app.main:asgi_app", host="127.0.0.1", port=settings.port,
        access_log=False, timeout_graceful_shutdown=5,
    )
    DesktopServer(config).run()


class DesktopServer(uvicorn.Server):
    """等待原生扩展初始化后再阻塞读取桌面管道。"""

    async def startup(self, sockets=None) -> None:
        """在启动完成后监听父进程，启动期间退出的父进程同样会留下 EOF。"""
        await super().startup(sockets=sockets)
        if self.started:
            Thread(target=_watch_parent, args=(self,), daemon=True).start()


def _watch_parent(server: uvicorn.Server) -> None:
    """等待 Electron 关闭管道，父进程异常退出时也能收到 EOF。"""
    try:
        while os.read(0, 1024):
            pass
    finally:
        server.should_exit = True


if __name__ == "__main__":
    main(desktop="--desktop" in sys.argv[1:])
