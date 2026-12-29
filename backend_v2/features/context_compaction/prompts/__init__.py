"""公开摘要生成使用的提示词和版本。

输入处理器按用户称呼渲染提示词，版本标记用于识别生成规则。
"""

from .generation import GENERATION_PROMPT, PROMPT_VERSION, SUMMARY_SCHEMA

__all__ = ["GENERATION_PROMPT", "PROMPT_VERSION", "SUMMARY_SCHEMA"]
