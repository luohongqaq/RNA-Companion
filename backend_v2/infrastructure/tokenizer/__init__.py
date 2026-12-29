"""本地分词器：按真实分词计数，不下载模型。"""

from .deepseek import DeepSeekTokenizer

__all__ = ["DeepSeekTokenizer"]
