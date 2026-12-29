"""定义回复模型的调用参数和输出错误。

运行时提供模型参数，公共客户端返回模型响应，回复解析器从正文读出草稿。
调用失败、输出不合规和截断分别表示不同的失败原因。是否重试由任务执行方决定。
"""

from dataclasses import dataclass

from shared.llm_output import LlmOutputError


@dataclass(frozen=True)
class ReplyLlmConfig:
    """一次生成用的模型与调用参数。

    Attributes:
        model: 模型名。
        temperature: 采样温度；None 用服务端缺省。
        max_output_tokens: 输出上限；None 用服务端缺省。
        timeout_seconds: 单次调用的超时。
        reasoning_effort: 思考强度 low / high / max；None 表示关闭思考。
    """

    model: str
    temperature: float | None = None
    max_output_tokens: int | None = None
    timeout_seconds: float | None = None
    reasoning_effort: str | None = None


class ReplyOutputError(LlmOutputError):
    """模型返回的内容不符合输出契约。

    缺正文、不是 JSON 会到这里；这是内容问题，不是传输问题。

    Attributes:
        raw_output: 模型返回的原文。解析器读不出内容时挂上来，任务层把它记进任务行。
    """

    code = "reply_output_invalid"

    raw_output: str | None = None


class ReplyTruncatedError(ReplyOutputError):
    """模型的回复没写完。

    只认撞到输出上限。它和"格式不对"分开，是因为重试一次通常就能拿到完整的回复，
    而格式错误重试也未必好。台词是不是停在半句不判断：靠词表猜会拦掉完整的短句。
    """

    code = "reply_truncated"
