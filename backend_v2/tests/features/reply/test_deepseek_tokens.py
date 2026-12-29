"""DeepSeek 分词器：真实计数，版本号稳定。"""

import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.config import Settings
from infrastructure.tokenizer import DeepSeekTokenizer


TOKENIZER_DIR = Settings().tokenizer_path
PACKAGE_DIR = Path(__file__).resolve().parents[3] / "resources" / "deepseek_v4_tokenizer"


@pytest.mark.skipif(not TOKENIZER_DIR.is_dir(), reason="本机没有 DeepSeek 分词器资源")
def test_counts_with_the_local_deepseek_tokenizer():
    counter = DeepSeekTokenizer(TOKENIZER_DIR)

    assert counter.count("") == 0
    # 中文按词表切分，token 数不会等于字符数，也不会超过字符数太多。
    tokens = counter.count("今天过得怎么样？")
    assert 0 < tokens <= len("今天过得怎么样？")
    assert counter.version.startswith("deepseek-v4:")


@pytest.mark.skipif(not TOKENIZER_DIR.is_dir(), reason="本机没有 DeepSeek 分词器资源")
def test_message_counting_includes_protocol_overhead():
    counter = DeepSeekTokenizer(TOKENIZER_DIR)

    assert counter.count_messages(()) == 0
    text_only = counter.count("今天过得怎么样？")
    with_protocol = counter.count_messages(
        (("system", "你是助手。"), ("user", "今天过得怎么样？"))
    )

    # 角色标记、分隔符和结尾的生成提示都算进去，所以比两段正文之和更多。
    assert with_protocol > text_only


@pytest.mark.skipif(not PACKAGE_DIR.is_dir(), reason="本机没有随包分词器资源")
def test_bundled_tokenizer_does_not_import_transformers():
    probe = """
import sys
from pathlib import Path
from infrastructure.tokenizer import DeepSeekTokenizer

counter = DeepSeekTokenizer(Path(sys.argv[1]))
assert counter.version == 'deepseek-v4:faf01992fe4e79bf'
assert counter.count_messages([('user', 'hello')]) > 0
assert counter.find_prefix_end('hello', 1) == 5
assert 'transformers' not in sys.modules
"""
    subprocess.run(
        [sys.executable, "-B", "-c", probe, str(PACKAGE_DIR)],
        cwd=PACKAGE_DIR.parents[1], check=True, timeout=30,
    )


@pytest.mark.skipif(not PACKAGE_DIR.is_dir(), reason="本机没有随包分词器资源")
def test_direct_loading_preserves_ids_offsets_and_chat_template():
    from transformers import PreTrainedTokenizerFast

    reference = PreTrainedTokenizerFast.from_pretrained(
        str(PACKAGE_DIR), local_files_only=True, trust_remote_code=False,
    )
    counter = DeepSeekTokenizer(PACKAGE_DIR)
    for text in ("", "中文 Mixed 123\r\n", "e\u0301🧑🏽‍💻𠮷", "<｜User｜>你好<｜Assistant｜>"):
        original = reference(text, add_special_tokens=False, return_offsets_mapping=True)
        encoded = counter._tokenizer.encode(text, add_special_tokens=False)
        assert encoded.ids == original.input_ids
        assert encoded.offsets == original.offset_mapping
        assert counter.count(text) == len(original.input_ids)
        for budget in range(-1, len(encoded.ids) + 2):
            if budget <= 0:
                expected = 0
            elif budget >= len(original.input_ids):
                expected = len(text)
            else:
                offsets = original.offset_mapping
                expected = min(offsets[budget - 1][1], offsets[budget][0])
            assert counter.find_prefix_end(text, budget) == expected

    messages = [
        ("system", "规则一"), ("system", "规则二"), ("user", "你好！"),
        ("assistant", "你好"), ("tool", "结果一"), ("tool", "结果二"), ("assistant", "完成"),
    ]
    for end in range(1, len(messages) + 1):
        chat = messages[:end]
        expected = reference.apply_chat_template(
            [{"role": role, "content": text} for role, text in chat],
            tokenize=True, return_dict=False, add_generation_prompt=chat[-1][0] != "assistant",
        )
        assert counter.count_messages(chat) == len(expected)


@pytest.mark.parametrize("has_json", [False, True])
def test_unverified_resources_keep_original_loading_rules(tmp_path, monkeypatch, has_json):
    if has_json:
        (tmp_path / "tokenizer.json").write_text("{}", encoding="utf-8")
    loaders = Mock()
    monkeypatch.setitem(sys.modules, "transformers", loaders)
    loader = loaders.PreTrainedTokenizerFast if has_json else loaders.AutoTokenizer
    tokenizer = loader.from_pretrained.return_value
    tokenizer.encode.return_value = [1]
    tokenizer.apply_chat_template.return_value = [2, 1, 3]
    tokenizer.return_value = {"offset_mapping": [(0, 1), (1, 2)]}

    counter = DeepSeekTokenizer(tmp_path)
    loader.from_pretrained.assert_called_once_with(
        str(tmp_path.resolve()), local_files_only=True, trust_remote_code=False,
    )
    assert counter.count("a") == 1
    assert counter.count_messages([("user", "a")]) == 3
    assert counter.find_prefix_end("ab", 1) == 1
