"""验证模型输出解析器的围栏处理和 JSON 校验。"""

import json

import pytest

from shared.llm_output import LlmOutputParser


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"a": 1}', '{"a": 1}'),
        ('  {"a": 1}  ', '{"a": 1}'),
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ('```\n{"a": 1}\n```', '{"a": 1}'),
        ('```json\n  {"a": 1}  \n```', '{"a": 1}'),
    ],
)
def test_a_code_fence_is_not_part_of_the_output(text, expected):
    assert LlmOutputParser.strip_code_fence(text) == expected


def test_fenced_json_is_read_as_an_object():
    assert LlmOutputParser.load_json_object('```json\n{"response_zh": "在。"}\n```') == {"response_zh": "在。"}


def test_duplicate_keys_are_a_parse_failure():
    # 后一个键会悄悄覆盖前一个，不该当正常输入。
    with pytest.raises(json.JSONDecodeError, match="重复"):
        LlmOutputParser.load_json_object('{"a": 1, "a": 2}')


def test_duplicate_keys_in_nested_objects_are_rejected():
    with pytest.raises(json.JSONDecodeError, match="重复"):
        LlmOutputParser.load_json_object('{"items": [{"id": 1, "id": 2}]}')


def test_a_non_object_root_is_a_parse_failure():
    with pytest.raises(json.JSONDecodeError, match="对象"):
        LlmOutputParser.load_json_object('["a"]')


def test_broken_json_is_a_parse_failure():
    with pytest.raises(json.JSONDecodeError):
        LlmOutputParser.load_json_object("不是 JSON")
