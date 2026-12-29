"""加载本地 DeepSeek 分词器并计算文本和对话的 token 数。

应用容器为回复和记忆流程共用一份计数器。已核对过的词表和聊天模板直接加载，
其他资源交给原加载器解释配置。两条路径沿用冻结输入中的资源版本和字符切点规则。
"""

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path


# 只有逐项核对过词表、特殊标记和聊天模板的版本才跳过 transformers 的配置处理。
_DIRECT_VERSION = "deepseek-v4:faf01992fe4e79bf"


class DeepSeekTokenizer:
    """从本地目录加载 tokenizer，按真实分词计数。

    这是全项目唯一的计数器，满足 shared.tokens.TokenCounter 要求的形状；
    调用方只按那个形状使用它，不需要继承任何基类。

    Args:
        directory: tokenizer 目录，必须包含 tokenizer.json 与配置。

    Raises:
        ValueError: 目录不存在或缺少必要文件。
    """

    def __init__(self, directory: Path) -> None:
        """从指定的本地目录初始化分词器。

        Args:
            directory: 包含 `tokenizer.json` 的本地分词器目录。
        """
        path = Path(directory).resolve()
        if not path.is_dir():
            raise ValueError(f"tokenizer 目录不存在：{path}")
        self._version = self._resource_version(path)
        self._chat_template = None
        if self._version == _DIRECT_VERSION:
            self._load_verified_resources(path)
        else:
            # 自定义目录可能还需要补齐特殊标记、读取独立模板或从旧词表构建分词器。
            from transformers import AutoTokenizer, PreTrainedTokenizerFast

            loader = PreTrainedTokenizerFast if (path / "tokenizer.json").is_file() else AutoTokenizer
            self._tokenizer = loader.from_pretrained(
                str(path), local_files_only=True, trust_remote_code=False
            )

    @staticmethod
    def _resource_version(path: Path) -> str:
        """按原有文件顺序和内容计算版本，保持已冻结输入的版本可比。"""
        digest = hashlib.sha256()
        for item in sorted(path.iterdir()):
            if item.is_file() and (
                item.name.startswith(("tokenizer", "vocab", "merges", "chat_template"))
                or item.name in ("special_tokens_map.json", "added_tokens.json")
            ):
                digest.update(item.name.encode("utf-8"))
                digest.update(item.read_bytes())
        return f"deepseek-v4:{digest.hexdigest()[:16]}"

    def _load_verified_resources(self, path: Path) -> None:
        """直接读取词表并编译随包模板，复用原配置中的特殊标记和空白处理规则。"""
        from jinja2.sandbox import ImmutableSandboxedEnvironment
        from tokenizers import Tokenizer

        self._tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
        config = json.loads((path / "tokenizer_config.json").read_text(encoding="utf-8"))
        environment = ImmutableSandboxedEnvironment(trim_blocks=True, lstrip_blocks=True)
        self._chat_template = environment.from_string(config["chat_template"])
        self._special_tokens = {
            name: config[name]["content"] for name in ("bos_token", "eos_token", "pad_token")
        }

    @property
    def version(self) -> str:
        """返回分词器版本标识。

        Returns:
            形如 deepseek-v4:1a2b3c4d 的版本串。
        """

        return self._version

    def count(self, text: str) -> int:
        """统计一段正文的 token 数。

        Args:
            text: 待统计的文本。

        Returns:
            token 数；空文本是 0。
        """

        if not text:
            return 0
        encoded = self._tokenizer.encode(text, add_special_tokens=False)
        if self._chat_template is not None:
            return len(encoded.ids)
        return len(encoded)

    def count_messages(self, messages: Sequence[tuple[str, str]]) -> int:
        """按 chat template 统计一次请求的 token 数。

        计入角色标记和消息分隔符，才是模型真正看到的输入量。

        Args:
            messages: (角色, 正文) 序列；角色用模型协议里的名字。

        Returns:
            token 数；没有任何消息时是 0。

        Raises:
            ValueError: 模板没有返回单条消息的 token 列表。
        """

        if not messages:
            return 0
        chat = [{"role": role, "content": content} for role, content in messages]
        add_generation_prompt = messages[-1][0] != "assistant"
        if self._chat_template is not None:
            rendered = self._chat_template.render(
                messages=chat,
                add_generation_prompt=add_generation_prompt,
                **self._special_tokens,
            )
            # 模板已经写入起始和角色标记，编码时不能再补一次。
            return self.count(rendered)

        encoded = self._tokenizer.apply_chat_template(
            chat,
            tokenize=True,
            return_dict=False,
            add_generation_prompt=add_generation_prompt,
        )
        if not isinstance(encoded, list) or any(type(token) is not int for token in encoded):
            raise ValueError("分词器没有返回单条消息的 token 列表。")
        return len(encoded)

    def find_prefix_end(self, text: str, max_tokens: int) -> int:
        """利用 Fast Tokenizer 的字符偏移映射，一步定位不超过 `max_tokens` 的原文切点。

        当第 `max_tokens` 个 token 落在某个多字节字符（如生僻字或 Emoji）中间时，
        会退回到前一个完整字符边界，保证对原文切片 `text[:end]` 绝不产生乱码。

        Args:
            text: 待截断的原始文本。
            max_tokens: 允许占用的最大 token 数。

        Returns:
            满足 `count(text[:end]) <= max_tokens` 的原文字符结束下标。
        """
        if not text or max_tokens <= 0:
            return 0
        if self._chat_template is not None:
            offsets = self._tokenizer.encode(text, add_special_tokens=False).offsets
        else:
            encoded = self._tokenizer(
                text,
                add_special_tokens=False,
                return_offsets_mapping=True,
            )
            offsets = encoded["offset_mapping"]
        if len(offsets) <= max_tokens:
            return len(text)

        # 第 max_tokens 个 token 对应下标 max_tokens - 1，其右边界为候选切点。
        candidate_end = int(offsets[max_tokens - 1][1])
        next_start = int(offsets[max_tokens][0])

        # 若下一个 token 与当前 token 共享同一个字符区间（多字节字符被拆成多个字节 token），
        # 说明切在了单个字符中间，退回到该字符起始位置之前。
        if next_start < candidate_end:
            return next_start
        return candidate_end
