"""将设置服务的装配参数绑定到各模块的运行配置。

容器提供启动基线，业务模块的配置类继续负责取值范围和字段组合校验。
"""

from urllib.parse import urlsplit

from pydantic import SecretStr, ValidationError

from contracts.settings import SettingsPlan
from infrastructure.llm.providers import SiliconFlowAdapter
from shared.errors import InvalidInputError


def _is_hosted_gemma(base_url: str, model: str) -> bool:
    """识别硅基流动国际版的 Gemma 预设，保留其他网关的思考配置。"""
    return (urlsplit(base_url).hostname == "api.siliconflow.com"
            and model.strip().lower() == SiliconFlowAdapter.GEMMA_26B.lower())


class RuntimeOptions:
    """持有一次完整装配所需的配置，避免改写正在使用的实例。"""

    def __init__(self, settings, configs: dict, plan: SettingsPlan):
        """保留原始缺省值用于界面重置，并在切换前验证各模块配置。"""
        self.defaults = {"recall.enabled": True}
        for group, fields in plan.fields.items():
            for field in fields:
                self.defaults[f"{group}.{field}"] = getattr(configs[group], field)
        self.recall_enabled = plan.recall_enabled
        self.search = plan.search
        self.summary = plan.summary
        self.chat_only = plan.chat_only
        self.settings = settings
        if plan.reply:
            self.settings = settings.model_copy(update={
                "reply_base_url": plan.reply.base_url,
                "reply_api_key": SecretStr(plan.reply.api_key),
            })
        self.configs = {}
        for group, config in configs.items():
            try:
                self.configs[group] = type(config)(_env_file=None, **(config.model_dump() | plan.changes[group]))
            except ValidationError as exc:
                field = ".".join(map(str, exc.errors()[0]["loc"]))
                if not field and group == "compaction":
                    raise InvalidInputError("准备压缩比例必须低于强制压缩比例") from None
                raise InvalidInputError(f"{group}.{field} 取值不符合要求") from None

        # 同一连接可以承担不同用途，思考开关随任务配置传给适配器。
        memory = self.configs["memory"]
        if memory.daily_base_url and memory.daily_model and _is_hosted_gemma(
            memory.daily_base_url, memory.daily_model,
        ):
            self.configs["memory"] = memory.model_copy(update={"daily_reasoning_effort": "low"})
        if self.summary and _is_hosted_gemma(self.summary.base_url, self.summary.model):
            self.configs["recall"] = self.configs["recall"].model_copy(
                update={"summary_reasoning_effort": "disabled"},
            )

        self.chat_config = self.configs["reply"]
        if self.chat_only:
            overrides = {"model": self.chat_only.model}
            if _is_hosted_gemma(self.chat_only.base_url, self.chat_only.model):
                # 完整回放的回复参数只在该专用连接下生效，表单显式覆盖优先。
                defaults = {"temperature": 0.8, "max_output_tokens": 4096}
                overrides["reasoning_effort"] = "disabled"
                self.defaults["reply.reasoning_effort"] = "disabled"
                for field, value in defaults.items():
                    self.defaults[f"reply.{field}"] = value
                    if field not in plan.changes["reply"]:
                        overrides[field] = value
                overrides["timeout_seconds"] = 120.0
            self.chat_config = self.chat_config.model_copy(update=overrides)

    def model_names(self) -> dict[str, str]:
        """列出用途实际选择的模型名，包括未单独指定时的继承关系。"""
        memory = self.configs["memory"]
        reply = self.configs["reply"].model
        search = reply
        if memory.review_api_key and memory.review_api_key.get_secret_value().strip():
            search = memory.review_model
        return {
            "reply": reply, "chat_only": self.chat_config.model,
            "compaction": self.configs["compaction"].model,
            "generation": memory.generation_model, "daily": memory.daily_model or memory.generation_model,
            "review": memory.review_model, "search": self.search.model if self.search else search,
            "summary": self.summary.model if self.summary else reply,
        }
