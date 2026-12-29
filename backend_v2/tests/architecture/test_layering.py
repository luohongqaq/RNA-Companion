"""检查对话模块分层和各模块 domain 目录的依赖边界。"""

import ast
import sys
from importlib.util import resolve_name
from pathlib import Path

import pytest


FEATURES = Path(__file__).resolve().parents[2] / "features"
CONVERSATION = FEATURES / "conversation"
STORE_SCRIPTS = CONVERSATION / "store"
STORE_ADAPTERS = frozenset(CONVERSATION.glob("*_store_sqlite.py"))
DOMAIN_FILES = sorted(FEATURES.glob("**/domain/**/*.py"))
SERVICE_FILES = sorted(CONVERSATION.glob("*_service.py"))
SERVICE_MODULES = {path.stem for path in SERVICE_FILES}


def imports_of(path: Path) -> set[str]:
    """列出文件里所有导入的模块名。

    Args:
        path: 待检查的源文件。

    Returns:
        模块名集合；相对导入只保留模块部分。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


@pytest.mark.parametrize(
    "path",
    [*SERVICE_FILES, *DOMAIN_FILES],
    ids=lambda path: path.relative_to(FEATURES).as_posix(),
)
def test_application_layer_has_no_database_dependency(path):
    modules = imports_of(path)

    # 算"数据库依赖"的是能拿到会话或行的那几样：sqlalchemy、sqlite 实现、store/ 里的事务脚本。
    # 这条比 test_packages.py 的"业务文件不依赖技术"更早，留在这里是因为它还钉着下面那条：
    # 应用层不许伸手进 store/ 的内部脚本。
    assert not [name for name in modules if name.startswith(("sqlalchemy", "infrastructure.sqlite"))]
    assert not [
        name for name in modules
        if name == "store" or name.startswith("store.") or name.endswith("_store_sqlite")
    ]


@pytest.mark.parametrize("path", DOMAIN_FILES, ids=lambda path: path.relative_to(FEATURES).as_posix())
def test_domain_depends_only_on_values(path):
    """领域类型只能使用标准库、shared、本模块的领域类型和契约。"""
    package = ".".join(path.parent.relative_to(FEATURES.parent).parts)
    feature, scope, *_ = path.relative_to(FEATURES).parts
    allowed = {f"features.{feature}.domain", f"contracts.{feature}"}
    # 根进度和总结可组合各分支的值。分支只能使用自身与模块共享的领域类型。
    for directory in (FEATURES / feature).glob("branches/*/domain"):
        if scope == "domain" or path.is_relative_to(directory):
            allowed.add(".".join(directory.relative_to(FEATURES.parent).parts))
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            modules = [module]
        else:
            continue
        for module in modules:
            root = module.split(".", 1)[0]
            assert root in sys.stdlib_module_names or root == "shared" or any(
                module == prefix or module.startswith(prefix + ".") for prefix in allowed
            ), f"{path.name} 越界导入 {module}"


def test_compaction_keeps_jobs_and_snapshots_internal():
    from contracts import context_compaction as public_types
    from features import context_compaction

    internal = {"ClaimedCompactionJob", "GeneratedSummary", "SummaryDocument", "SummarySnapshot", "HandoffPolicy"}
    assert "CompactionState" in public_types.__all__
    assert internal.isdisjoint(public_types.__all__)
    assert (internal | {"CompactionState"}).isdisjoint(context_compaction.__all__)


def test_reply_contract_excludes_frozen_input_and_model_protocol():
    from contracts import reply as public_types
    from features import reply

    assert {"ReplyDraft", "ReplyRequest"} <= set(public_types.__all__)
    internal = {"ReplyInput", "ReplyBudget", "LlmResponse", "CharacterMaterial"}
    assert internal.isdisjoint(public_types.__all__)
    assert (internal | set(public_types.__all__)).isdisjoint(reply.__all__)


def test_internal_read_models_are_not_public():
    import contracts.conversation as public_types
    from features import conversation

    internal = {"ClaimedReplyJob", "MessageCursor", "WindowTitle"}
    public = {
        "WindowSource", "InheritedSource", "SourceMessage", "TurnSource", "ConversationContext", "ContextMessage",
        "SealTarget", "SealState", "SealRequest", "CancelSealResult",
        "MessageCommand", "AcceptedMessage", "ConversationMessage", "MessagePage",
        "CancelReplyResult", "Conversation", "ConversationSummary", "OpenConversationResult",
        "Window", "WindowUsage", "WindowPage", "ConversationEvent", "ConversationEventKind",
    }
    assert internal.isdisjoint(conversation.__all__)
    assert internal.isdisjoint(public_types.__all__)
    assert public.isdisjoint(conversation.__all__)
    assert public <= set(public_types.__all__)


def test_conversation_services_are_named_and_at_module_root():
    assert not list(CONVERSATION.rglob("service.py"))
    assert sorted(CONVERSATION.rglob("*_service.py")) == SERVICE_FILES
    assert {
        "conversation_service", "message_service", "context_service",
        "event_service", "handoff_service",
    } <= SERVICE_MODULES


def imports_service(path: Path) -> bool:
    """检查相对和绝对导入是否指向服务文件。"""
    return any(
        name.rsplit(".", 1)[-1] == "service" or name.endswith("_service")
        for name in imports_of(path)
    )


def test_request_face_and_dispatch_face_stay_apart():
    # 请求面不知道派发器怎么干活，派发服务也不回调请求面；
    # 两边只通过装配处传进去的回调来往（notify、invalidate、events）。
    for path in SERVICE_FILES:
        assert all(name.rsplit(".", 1)[-1] != "reply_processing" for name in imports_of(path)), path
    assert not imports_service(CONVERSATION / "reply_processing.py")


def test_store_layer_does_not_call_services():
    offenders = [
        str(path.relative_to(CONVERSATION))
        for path in (*STORE_ADAPTERS, *STORE_SCRIPTS.rglob("*.py"))
        if imports_service(path)
    ]
    assert offenders == []


def test_only_the_store_layer_opens_sessions():
    # 行类型（orm_models.py）本来就要 import sqlalchemy 声明列；
    # 这里限制的是"谁能拿到事务会话"：只有 store/ 里的事务脚本和它的入口。
    # 按位置判断而不是按文件名列举，新增脚本不用再来改这份清单。
    offenders = [
        str(path.relative_to(CONVERSATION))
        for path in CONVERSATION.rglob("*.py")
        if not path.is_relative_to(STORE_SCRIPTS)
        and path not in STORE_ADAPTERS
        and any(name.startswith("sqlalchemy.ext.asyncio") for name in imports_of(path))
    ]

    assert offenders == []
