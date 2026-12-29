"""检查业务模块的说明，公开源码和开发仓库共用同一条规则。"""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "path",
    sorted((ROOT / "features").rglob("*.py")),
    ids=lambda p: p.relative_to(ROOT).as_posix(),
)
def test_feature_module_docstrings(path):
    """features 下所有模块和包入口的文件头必须有中文摘要和独立的职责说明。"""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    doc = ast.get_docstring(tree, clean=False)
    assert doc, path
    summary, separator, detail = doc.partition("\n\n")
    assert separator and detail.strip() and "\n" not in summary, path
    assert summary.endswith("。") and re.search("[一-龥]", summary), path
    assert source.splitlines()[tree.body[0].end_lineno - 1] == '"""', path
