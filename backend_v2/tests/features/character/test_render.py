"""角色卡渲染：替换称呼、按清单重建允许列表。"""

import json
import re

import pytest

from features.character.resources.manifest import CharacterManifest
from features.character.resources.render import CharacterCardRenderer
from tests.support.character_package import default_manifest


CARD = """# 测试角色

称呼：{{ user_name }}。

示例：{"name": "{{ user_name | json_string }}"}。

{# poses:begin 以下清单由 manifest.json 生成 #}
旧的手抄列表
{# poses:end #}

{# expressions:begin 以下清单由 manifest.json 生成 #}
{# expressions:end #}
"""


def manifest_with(**overrides):
    """拼一份清单，可以按需改字段。"""
    data = default_manifest("char_test")
    data.update(overrides)
    return CharacterManifest.parse(json.dumps(data))


def test_variables_are_replaced():
    rendered = CharacterCardRenderer().render(CARD, manifest_with(), "主人")

    assert "称呼：主人。" in rendered
    assert "{{ user_name }}" not in rendered


def test_json_string_filter_escapes_the_appellation():
    rendered = CharacterCardRenderer().render(CARD, manifest_with(), '主"人\n')

    # 卡片里已经写了外层引号，过滤器只负责转义内容，转义后仍然是合法 JSON 字符串。
    match = re.search(r"示例：(\{.*?\})", rendered)
    assert match is not None
    assert json.loads(match.group(1))["name"] == '主"人\n'


def test_derived_blocks_come_from_the_manifest():
    rendered = CharacterCardRenderer().render(CARD, manifest_with(), "主人")

    assert "旧的手抄列表" not in rendered
    assert "- `正面自然站姿`：身体正对画面。" in rendered
    assert "- `平静`。" in rendered


def test_commented_markers_are_recognised():
    card = '<!-- {# poses:begin 生成 #} -->\n手抄\n<!-- {# poses:end #} -->\n'

    rendered = CharacterCardRenderer().render(card, manifest_with(), "主人")

    assert "手抄" not in rendered
    assert "正面自然站姿" in rendered


def test_unknown_variable_is_rejected():
    with pytest.raises(ValueError, match="未替换"):
        CharacterCardRenderer().render("你好 {{ other }}", manifest_with(), "主人")


def test_card_without_markers_only_replaces_the_name():
    rendered = CharacterCardRenderer().render("你好，{{ user_name }}。", manifest_with(), "主人")

    assert rendered == "你好，主人。"
