"""配置 V2 应用的控制台日志。"""

import logging
from time import localtime


def configure_logging() -> None:
    """为 V2 应用配置一份带后端本地时间的控制台输出。"""
    logger = logging.getLogger("rna_companion")
    if logger.handlers:
        return
    # 创建控制台处理器
    handler = logging.StreamHandler()
    # 创建日志格式化器，控制台按后端本机时区显示，便于实时排查进度。
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    formatter.converter = localtime
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
