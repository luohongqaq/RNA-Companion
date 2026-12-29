"""业务窗口统一叫 Window，SQLAlchemy 会话保留 Session。"""

import re
from pathlib import Path


def test_window_names():
    root = Path(__file__).resolve().parents[2]
    legacy_keys = {
        "features/conversation/store/mappers.py": {"session_id", "predecessor_session_id"},
        "features/context_compaction/store/read_summary_snapshot.py": {"session_id"},
    }
    forbidden = re.compile(
        r"(?<!Async)Session[A-Z]\w*|(?i:session_[a-z]|\bsessions\b|"
        r"(?:switch|rename|current|owner|topic|registered|list)_sessions?\b)"
    )
    violations = []
    for folder in ("app", "contracts", "features"):
        for path in (root / folder).rglob("*.py"):
            if path.name == "module_db_schema.py":
                continue
            name = path.relative_to(root).as_posix()
            source = path.read_text(encoding="utf-8")
            for key in legacy_keys.get(name, ()):
                source = source.replace(f'"{key}"', '""')
            if re.search(r"(^|/)(session|sessions)[./]", name) or forbidden.search(name + "\n" + source):
                violations.append(name)
    assert not violations


def test_chinese_window_terms():
    """检查源码注释和文档，允许数据库会话等技术用法。"""
    root = Path(__file__).resolve().parents[2]
    obsolete = re.compile(r"会话草稿|发布会话|对话与会话|多会话并行|角色[或/]会话选模型|开会话、归档")
    violations = []
    for folder in ("app", "contracts", "features", "docs"):
        for path in (root / folder).rglob("*"):
            if path.suffix not in {".py", ".md"}:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if obsolete.search(line):
                    violations.append(f"{path.relative_to(root)}:{number} {line.strip()}")
    assert not violations
