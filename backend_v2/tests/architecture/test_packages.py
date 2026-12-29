"""锁定顶层包的依赖方向：shared 是叶子，infrastructure 不认识业务。"""

import ast
import importlib
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
# shared 只有值类型和错误码：它谁都能被依赖，所以不能反过来依赖任何人，也不能碰驱动和框架。
SHARED_FORBIDDEN = {"contracts", "features", "infrastructure", "app", "sqlalchemy", "qdrant_client", "fastapi", "starlette"}
# 基础设施只实现技术能力；认识 features 就会把业务规则拖进底层。
INFRASTRUCTURE_FORBIDDEN = {"contracts", "features", "app"}


def imported_roots(path: Path) -> set[str]:
    """列出文件导入的顶层包名。

    Args:
        path: 待检查的源文件。

    Returns:
        顶层包名集合，例如 features、sqlalchemy；相对导入记作 .
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                roots.add(".")
            elif node.module:
                roots.add(node.module.split(".")[0])
    return roots


def package_files(package: str) -> list[Path]:
    """列出包内所有源文件。

    Args:
        package: 顶层包目录名。

    Returns:
        源文件路径，忽略缓存目录。
    """
    return sorted(
        path for path in (ROOT / package).rglob("*.py") if "__pycache__" not in path.parts
    )


def name_of(path: Path) -> str:
    """返回相对仓库根的路径，用作用例名字。

    Args:
        path: 源文件路径。

    Returns:
        posix 形式的相对路径。
    """
    return path.relative_to(ROOT).as_posix()


@pytest.mark.parametrize("path", package_files("shared"), ids=name_of)
def test_shared_is_a_leaf(path):
    assert not imported_roots(path) & SHARED_FORBIDDEN


@pytest.mark.parametrize("path", package_files("infrastructure"), ids=name_of)
def test_infrastructure_does_not_know_business(path):
    assert not imported_roots(path) & INFRASTRUCTURE_FORBIDDEN


# 业务文件不许碰的技术：数据库、向量库、模型 SDK、HTTP 框架、读写环境变量和文件的库。
# pydantic 不在其中：它只做数据校验，contract 和 service 都在用。
FEATURE_TECHNOLOGY = {
    "infrastructure",
    "sqlalchemy", "aiosqlite", "sqlite3", "qdrant_client",
    "openai", "transformers", "tokenizers", "jinja2",
    "fastapi", "starlette", "sse_starlette", "httpx", "uvicorn",
    "dotenv", "pydantic_settings", "portalocker",
}
# 适配器所在的子包：仓储内部件、建表脚本、角色包文件读写、语音引擎外部协议适配。
ADAPTER_DIRECTORIES = {"store", "script", "resources", "providers"}
# 端口的文件名。实现叫 <机制>_<端口>.py，同目录下要有这里的端口文件才算适配器。
# 只认这张表：名字碰巧相同的普通业务文件（例如 domain/reply_input.py）不当端口。
# 编码、索引与重排三个端口由 08.4 交付，先登记在这里，实现落地当天就能被认出来。
PORT_FILES = {
    "character_store.py",
    "compaction_store.py",
    "conversation_store.py",
    "memory_store.py",
    "writer.py",
    "recall_store.py",
    "reply_job_store.py",
    "settings_store.py",
    "encoder.py",
    "index_store.py",
    "snapshot_search.py",
    "reranker.py",
    "tts_store.py",
    "audio_storage.py",
    "synthesizer.py",
}


def is_adapter_name(name: str, directory: Path) -> bool:
    """按文件名和同目录的判断，看它是不是某个端口的实现。

    按第一个下划线拆成机制和端口两半，端口名允许带下划线（`index_store.py`）。

    Args:
        name: 文件名，例如 `qdrant_index_store.py`。
        directory: 文件所在目录。

    Returns:
        是端口的实现时返回 True。
    """
    mechanism, separator, port = name.partition("_")
    if not mechanism or not separator or port not in PORT_FILES:
        return False
    return (directory / port).is_file()


def is_adapter_file(path: Path) -> bool:
    """判断 features 下的源文件是不是适配器文件。

    适配器负责和外部世界打交道，是 features 里唯一可以 import 技术依赖的地方：
    包根、模块内的装配点与配置、存储实现、端口的实现，以及 ADAPTER_DIRECTORIES 下的文件。

    Args:
        path: features 下的源文件。

    Returns:
        是适配器文件返回 True。
    """
    parts = path.relative_to(ROOT / "features").parts
    name = parts[-1]
    if name in ("__init__.py", "runtime.py", "config.py"):
        return True
    # 存储实现叫 <模块>_store_<机制>.py；<模块>_store.py 本身是端口，不算。
    if "_store_" in name:
        return True
    if is_adapter_name(name, path.parent):
        return True
    return bool(ADAPTER_DIRECTORIES.intersection(parts[:-1]))


def business_files() -> list[Path]:
    """列出 features 下的业务文件：适配器以外的全部源文件。"""
    return [path for path in package_files("features") if not is_adapter_file(path)]


@pytest.mark.parametrize(("name", "port"), [
    ("llm_writer.py", "writer.py"),
    ("stub_writer.py", "writer.py"),
    ("bge_encoder.py", "encoder.py"),
    ("qdrant_index_store.py", "index_store.py"),
    ("qdrant_snapshot_search.py", "snapshot_search.py"),
    ("dashscope_reranker.py", "reranker.py"),
])
def test_adapter_name_needs_a_matching_port(tmp_path, name, port):
    (tmp_path / port).write_text("", encoding="utf-8")

    assert is_adapter_name(name, tmp_path)


@pytest.mark.parametrize(("name", "siblings"), [
    # 没有同目录端口：纯转换，仍按业务文件检查。
    ("llm_exchange.py", ()),
    ("output_parser.py", ()),
    # 端口自己不是适配器。
    ("encoder.py", ("encoder.py",)),
    # 同名文件不是登记的端口：不能凭后缀放行业务代码。
    ("llm_reply_input.py", ("reply_input.py",)),
])
def test_adapter_name_rejects_unpaired_names(tmp_path, name, siblings):
    for sibling in siblings:
        (tmp_path / sibling).write_text("", encoding="utf-8")

    assert not is_adapter_name(name, tmp_path)


def test_adapter_name_needs_the_port_in_the_same_directory(tmp_path):
    (tmp_path / "ports").mkdir()
    (tmp_path / "ports" / "encoder.py").write_text("", encoding="utf-8")
    (tmp_path / "impl").mkdir()

    assert not is_adapter_name("bge_encoder.py", tmp_path / "impl")


def test_declared_ports_are_port_files():
    # 清单里登记的端口要么已经在仓库里，要么是 08.4 待交付的索引端口。
    pending = {"encoder.py", "index_store.py", "reranker.py"}
    ports = {path.name: path for path in (ROOT / "features").rglob("*.py")}
    missing = PORT_FILES - set(ports) - pending

    assert not missing, f"清单里的端口找不到文件：{sorted(missing)}"
    for name in PORT_FILES - pending:
        assert "(ABC)" in ports[name].read_text(encoding="utf-8"), f"{name} 不是端口"


def test_repository_ports_and_implementations_are_classified():
    adapters = [
        ROOT / "features" / "memory" / "llm_writer.py",
        ROOT / "features" / "context_compaction" / "llm_writer.py",
        ROOT / "features" / "recall" / "llm_writer.py",
        ROOT / "features" / "reply" / "llm_writer.py",
        ROOT / "features" / "reply" / "stub_writer.py",
    ]
    business = [
        ROOT / "features" / "reply" / "writer.py",
        ROOT / "features" / "reply" / "output_parser.py",
        ROOT / "features" / "memory" / "memory_store.py",
    ]

    assert [path.name for path in adapters if not is_adapter_file(path)] == []
    assert [path.name for path in business if is_adapter_file(path)] == []


@pytest.mark.parametrize("path", business_files(), ids=name_of)
def test_feature_business_files_do_not_depend_on_technology(path):
    # 业务文件只写规矩。存储、模型、框架这些技术依赖只出现在适配器文件里：
    # 换技术时业务一行不改，测业务也不用起库、起模型。
    technology = imported_roots(path) & FEATURE_TECHNOLOGY
    assert not technology, (
        f"{name_of(path)} 是业务文件，不能 import {sorted(technology)}；"
        "技术依赖放进适配器文件，或者先声明成端口、由装配处注入"
    )


def imported_modules(path: Path) -> set[str]:
    """列出文件导入的完整模块名，相对导入略过。

    Args:
        path: 待检查的源文件。

    Returns:
        绝对导入的模块名集合，例如 features.reply、shared.errors。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            modules.add(node.module)
    return modules


# 允许跨模块的名字：只有对方的接口，而且要具体到名字。
# 数据类、具体实现类、内部模块一律不许出现——调用方只该知道"能调什么"。
ALLOWED_EDGE_NAMES = {
    # 对话驱动生成，也驱动摘要：两条边都是"被调用方"，不是数据依赖。
    ("conversation", "reply"): {"ReplyService"},
    ("conversation", "context_compaction"): {"ContextCompactionService"},
}
APP_SERVICES = {
    "features.memory": {
        "MemoryQueryService", "MemoryProductionService",
        "MemoryRetentionService", "MemorySnapshotService",
    },
    "features.character": {"CharacterService"},
    "features.wizard": {"CharacterWizardService"},
    "features.conversation": {"ConversationService", "EventService", "HandoffService", "MessageService"},
    "features.reply": {"ReplyService"},
    "features.settings": {"SettingsService"},
    "features.tts": {"SpeechService", "VoiceProfileService"},
}
APP_ASSEMBLY = {
    "app/assembly.py": {
        "features.character": {"migrate"},
        "features.conversation": {"migrate"},
        "features.context_compaction": {"migrate"},
        "features.memory": {"migrate"},
        "features.recall": {"migrate"},
        "features.tts": {"migrate"},
    },
    "app/container.py": {
        "features.character": {"build_character_service"},
        "features.context_compaction": {"CompactionConfig", "build_context_compaction_runtime"},
        "features.conversation": {
            "ContextService", "WindowEventService", "ConversationConfig",
            "build_conversation_runtime",
        },
        "features.memory": {
            "MemoryConfig", "MemoryRuntime",
            "build_memory_query_service", "build_memory_retention_service",
            "build_memory_runtime", "build_memory_snapshot_service",
        },
        "features.recall": {
            "RecallConfig", "RecallProgressService", "RecallService",
            "build_recall_progress_service", "build_recall_runtime",
        },
        "features.reply": {"ReplyConfig", "build_reply_runtime"},
        "features.settings": {"build_settings_service"},
        "features.tts": {"TtsConfig", "TtsRuntime", "build_tts_runtime"},
    },
}


def imported_bindings(path: Path) -> list[tuple[str, set[str]]]:
    """列出文件导入的模块和名字，并将相对路径解析成绝对路径。

    Args:
        path: 待检查的源文件。

    Returns:
        (模块名, 该模块导进来的名字) 列表；`import x` 记为空名字集合。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    bindings: list[tuple[str, set[str]]] = []
    package = path.relative_to(ROOT).parts[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            bindings.extend((alias.name, set()) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                prefix = package[:len(package) - node.level + 1]
                module = ".".join((*prefix, node.module) if node.module else prefix)
            else:
                module = node.module
            bindings.append((module, {alias.name for alias in node.names}))
    return bindings


def is_public_contract_import(module: str, names: set[str]) -> bool:
    """只允许从契约入口显式导入公开名字，禁止整包和通配导入。"""
    parts = module.split(".")
    if parts[0] != "contracts":
        return False
    assert module in contract_entry_modules(), f"公开数据只从 contracts.<业务> 导入，实际为 {module}"
    exported = set(importlib.import_module(module).__all__)
    assert names and names <= exported, f"{module} 只能显式导入 {sorted(exported)}，实际为 {names}"
    return True


def judge_cross_feature_import(own: str, module: str, names: set[str]) -> None:
    """校验一条跨模块 import 是否合法。

    Args:
        own: 发起导入的模块名。
        module: 被导入的完整模块名。
        names: 从该模块导入的名字；`import x` 为空集合。

    Raises:
        AssertionError: 目标不是 contract，也不是允许的包根名字。
    """
    if is_public_contract_import(module, names):
        return
    target = module.split(".")[1]
    if target == own:
        return
    # 只认对方的包名：子模块是对方的内部实现，随时可能改名或拆开。
    assert (own, target) in ALLOWED_EDGE_NAMES, (
        f"{own} 不能 import {module}；跨模块拿数据请走 contract 或装配处传入的方法"
    )
    assert module == f"features.{target}", (
        f"{own} 只能从 features.{target} 取接口，不能伸手进 {module}"
    )
    allowed = ALLOWED_EDGE_NAMES[(own, target)]
    assert names and names <= allowed, (
        f"{own} 只能引用 {sorted(allowed)}，不能引用 {sorted(names - allowed)}；"
        "公开数据请从对方的 contract 导入"
    )


def contract_entry_modules() -> list[str]:
    """单文件和包形式的契约共用同一种导入路径。"""
    return sorted(
        f"contracts.{path.stem}"
        for path in (ROOT / "contracts").iterdir()
        if (path.suffix == ".py" and path.name != "__init__.py") or (path / "__init__.py").is_file()
    )


def test_contracts_have_business_owners():
    assert {"contracts.conversation", "contracts.reply", "contracts.settings", "contracts.character", "contracts.wizard"} <= set(contract_entry_modules())
    for module in contract_entry_modules():
        assert (ROOT / "features" / module.split(".")[1]).is_dir()
    assert not [p for p in package_files("features") if p.stem == "contract" or "contract" in p.parts]


@pytest.mark.parametrize("module", contract_entry_modules())
def test_contract_exports_are_explicit(module):
    contract = importlib.import_module(module)
    assert contract.__all__ and len(set(contract.__all__)) == len(contract.__all__)
    if hasattr(contract, "__path__"):
        for node in ast.parse(Path(contract.__file__).read_text(encoding="utf-8")).body:
            if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
                assert f"{node.module}.py" in contract.__doc__, (module, node.module)
                for alias in node.names:
                    assert alias.name in contract.__doc__, (module, alias.name)
    for name in contract.__all__:
        assert not name.startswith("_") and hasattr(contract, name), (module, name)


@pytest.mark.parametrize("reverse", [False, True])
def test_contracts_import_in_fresh_interpreter(reverse):
    """隔离模块缓存，分别从消费方和提供方一侧开始导入。"""
    modules = sorted(contract_entry_modules(), reverse=reverse)
    services = ["features.conversation", "features.context_compaction"]
    if reverse:
        services.reverse()
    services.extend(("features.reply", "features.wizard", "features.character"))
    probe = (
        "import sys\nimport " + ", ".join(modules)
        + "\nassert not {'features','app','infrastructure'}.intersection(sys.modules)"
    )
    subprocess.run([sys.executable, "-c", probe], cwd=ROOT, check=True, timeout=30)
    # 不预加载契约，单独验证业务包冷启动顺序。
    subprocess.run(
        [sys.executable, "-c", "import " + ", ".join(services)],
        cwd=ROOT, check=True, timeout=30,
    )


def contract_files() -> list[Path]:
    """包含根包在内的全部契约源文件。"""
    return package_files("contracts")


@pytest.mark.parametrize("path", contract_files(), ids=name_of)
def test_contract_modules_are_leaves(path):
    """契约只使用标准库、shared 和同一业务自己的契约。"""
    parts = path.relative_to(ROOT / "contracts").parts
    own = f"contracts.{parts[0]}" if len(parts) > 1 else None
    for module, names in imported_bindings(path):
        root = module.split(".")[0]
        if root in sys.stdlib_module_names or root == "shared":
            continue
        assert own and (module == own or module.startswith(own + ".")), (path, module)


def feature_package_edges() -> dict[str, set[str]]:
    """列出功能模块之间的 import 边，包括仅用于类型注解的导入。"""
    edges: dict[str, set[str]] = {}
    for path in package_files("features"):
        own = path.relative_to(ROOT / "features").parts[0]
        for module, _names in imported_bindings(path):
            if not module.startswith("features."):
                continue
            target = module.split(".")[1]
            if target != own:
                edges.setdefault(own, set()).add(target)
    return edges


def storage_files() -> list[Path]:
    """列出功能模块的存储层文件：store/ 子树、*_store* 适配器。"""
    files: list[Path] = []
    for path in package_files("features"):
        parts = path.relative_to(ROOT / "features").parts
        name = path.name
        if (
            "store" in parts
            or name.endswith("_store.py") or "_store_" in name
            or name.startswith("store_")
        ):
            files.append(path)
    return sorted(files)


@pytest.mark.parametrize("path", storage_files(), ids=name_of)
def test_storage_layer_does_not_import_other_features(path):
    """仓储只返回自己的模型；跨模块投影由 service 做。"""
    own = path.relative_to(ROOT / "features").parts[0]
    for module, _names in imported_bindings(path):
        if module.split(".")[0] == "contracts":
            assert module == f"contracts.{own}", (path, module)
            continue
        if not module.startswith("features."):
            continue
        target = module.split(".")[1]
        assert target == own, (
            f"{name_of(path)} 是存储层，不能 import {module}；"
            "跨模块的类型投影放在 service 里"
        )


def test_feature_dependency_graph_is_acyclic():
    """contract 放开以后，跨模块 import 仍然要无环。"""
    edges = feature_package_edges()
    visiting: list[str] = []
    done: set[str] = set()

    def visit(node: str) -> None:
        if node in done:
            return
        assert node not in visiting, f"循环依赖：{' → '.join((*visiting, node))}"
        visiting.append(node)
        for next_node in edges.get(node, ()):
            visit(next_node)
        visiting.pop()
        done.add(node)

    for node in edges:
        visit(node)


def judge_app_import(path: str, module: str, names: set[str]) -> None:
    """路由只使用服务和公开契约，装配文件额外允许构建和迁移入口。"""
    if is_public_contract_import(module, names):
        return
    assembly = APP_ASSEMBLY.get(path, {})
    allowed = APP_SERVICES.get(module, set()) | assembly.get(module, set())
    assert names and names <= allowed, f"{path} 越界导入 {module} {names}"
    exported = set(importlib.import_module(module).__all__)
    assert names <= exported, f"{module} 没有公开导出的名字 {names - exported}"


@pytest.mark.parametrize("caller", ["app/routes/messages.py", "reply"])
def test_public_contract_imports(caller):
    judge = judge_app_import if caller.startswith("app/") else judge_cross_feature_import
    judge(caller, "contracts.character", {"CharacterProfile", "CharacterVisuals"})
    judge(caller, "contracts.conversation", {"SealTarget", "MessageCommand", "AcceptedMessage"})
    for module, names in [
        ("contracts", {"character"}),
        ("features.character.contract", {"CharacterProfile"}),
        ("contracts.character", set()),
        ("contracts.character", {"*"}),
        ("contracts.character", {"CharacterProfile", "dataclass"}),
        ("contracts.character.profile", {"CharacterProfile"}),
        ("features.character.contract_impl", {"CharacterProfile"}),
        ("features.conversation", {"SealTarget"}),
        ("contracts.conversation.message", {"MessageCommand"}),
        ("features.conversation.domain.seal", {"SealState"}),
        ("features.conversation.conversation_service", {"ConversationService"}),
        ("features.conversation.conversation_store", {"ConversationStore"}),
        ("features.conversation.store.orm_models", {"ConversationRow"}),
        ("features.conversation.store.seal.begin_seal", {"SealBeginning"}),
    ]:
        with pytest.raises(AssertionError):
            judge(caller, module, names)


def test_service_whitelist_does_not_leak_other_package_names():
    judge_cross_feature_import("conversation", "features.reply", {"ReplyService"})
    with pytest.raises(AssertionError):
        judge_cross_feature_import("conversation", "features.reply", {"ReplyDraft"})


@pytest.mark.parametrize("path", package_files("app"), ids=name_of)
def test_app_uses_only_public_feature_entries(path):
    for module, names in imported_bindings(path):
        if module.split(".")[0] in {"features", "contracts"}:
            judge_app_import(name_of(path), module, names)


@pytest.mark.parametrize("path", package_files("features"), ids=name_of)
def test_features_depend_on_each_other_only_through_allowed_edges(path):
    # 跨模块只认两种入口：对方包根上的指定行为，或对方的 contract 数据形状。
    own = path.relative_to(ROOT / "features").parts[0]
    for module, names in imported_bindings(path):
        assert module != "features", f"{name_of(path)} 必须明确写出目标 feature"
        if module.split(".")[0] not in {"features", "contracts"}:
            continue
        try:
            judge_cross_feature_import(own, module, names)
        except AssertionError as error:
            raise AssertionError(f"{name_of(path)}: {error}") from error


def test_the_allowed_cross_feature_names_are_public():
    # 过界的名字必须是对方 __all__ 里的公开名：内部类和实现细节都拿不到。
    for (_, target), names in ALLOWED_EDGE_NAMES.items():
        module = importlib.import_module(f"features.{target}")
        exported = set(getattr(module, "__all__", ()))
        assert names <= exported, (
            f"{sorted(names - exported)} 不在 features.{target}.__all__ 里；"
            "跨模块只能引用对方公开的名字"
        )


@pytest.mark.parametrize("path", package_files("features"), ids=name_of)
def test_features_do_not_reach_into_the_http_layer(path):
    # 功能模块由装配调用，不认识 app/，也不该自己 import FastAPI。
    roots = imported_roots(path)

    assert "app" not in roots
    assert not roots & {"fastapi", "starlette"}


def test_current_time_comes_from_the_shared_clock():
    # AGENTS：取当前时间只用 shared.time.BackendTime.now()，不在各处各写一遍。
    offenders = [
        name_of(path)
        for package in ("app", "features", "contracts", "infrastructure")
        for path in package_files(package)
        if "datetime.now(" in path.read_text(encoding="utf-8")
    ]

    assert offenders == [], f"这些文件绕开了 BackendTime：{offenders}"


@pytest.mark.parametrize("feature", ["reply", "context_compaction", "memory"])
def test_model_components_have_consistent_locations(feature):
    """检查三条生成链的组件位置，确保模型适配器与业务解析器分开。"""
    root = ROOT / "features" / feature
    for name in ("writer.py", "llm_writer.py", "prompts/__init__.py"):
        assert (root / name).is_file()
    directories = model_component_directories(root)
    input_files = [directory / "input_processor.py" for directory in directories]
    output_files = [directory / "output_parser.py" for directory in directories]
    assert input_files and all(p.is_file() for p in input_files)
    assert output_files and all(p.is_file() for p in output_files)
    assert is_adapter_file(root / "llm_writer.py")
    assert all(not is_adapter_file(p) for p in (*input_files, *output_files))


MEMORY_BRANCHES = ("daily", "event", "topic", "user_profile")


def model_component_directories(root):
    """列出单链模块的根目录，或多链模块的公共目录和各分支。"""
    if root.name != "memory":
        return [root]
    production = root / "production"
    return [production, *(production / branch for branch in MEMORY_BRANCHES)]


@pytest.mark.parametrize("branch", MEMORY_BRANCHES)
def test_memory_production_branches_are_independent(branch):
    """各链独立组织模型步骤，共用领域数据和仓储，禁止依赖兄弟分支的实现。"""
    directory = ROOT / "features" / "memory" / "production" / branch
    for filename in ("generator.py", "prompts/__init__.py"):
        assert (directory / filename).is_file()
    for path in directory.rglob("*.py"):
        for module, names in imported_bindings(path):
            for imported in {module, *(f"{module}.{name}" for name in names)}:
                if imported.startswith("features.memory.production."):
                    component = imported.split(".")[3]
                    if component in MEMORY_BRANCHES:
                        assert component == branch, (path, imported)


def test_data_classes_belong_to_domain_or_contracts():
    """禁止在服务、运行时、输入处理器、适配器等位置就地声明数据类。"""
    misplaced = []
    for package in ("app", "features", "shared", "infrastructure"):
        for path in package_files(package):
            if "domain" in path.relative_to(ROOT).parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            names = {"dataclass", "TypedDict", "NamedTuple", "StrEnum", "Enum"}
            if package == "features":
                names.add("BaseModel")
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    names.update(alias.asname for alias in node.names if alias.name in names and alias.asname)
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                for expression in (*node.decorator_list, *node.bases):
                    target = expression.func if isinstance(expression, ast.Call) else expression
                    if isinstance(target, ast.Subscript):
                        target = target.value
                    if ast.unparse(target).split(".")[-1] in names:
                        misplaced.append(f"{name_of(path)}:{node.lineno} {node.name}")
                        break
    assert not misplaced, "数据类必须放在 domain 或 contracts 中：" + ", ".join(misplaced)


@pytest.mark.parametrize("branch", ["memory", "user_profile"])
def test_recall_branches_are_internal_and_independent(branch):
    """两路选材通过主流程协作，内部服务不能成为跨模块入口。"""
    recall = ROOT / "features" / "recall"
    directory = recall / "branches" / branch
    assert (directory / "selection_service.py").is_file()
    assert (directory / "domain" / "__init__.py").is_file()
    for path in directory.rglob("*.py"):
        for module, names in imported_bindings(path):
            imports = {module, *(f"{module}.{name}" for name in names)}
            for name in imports:
                if name.startswith("features.recall.branches."):
                    assert name.split(".")[3] == branch, (path, name)
    for module, names in imported_bindings(recall / "__init__.py"):
        if module.startswith(f"features.recall.branches.{branch}"):
            assert not any(name.endswith("Service") or name == "*" for name in names)


def test_memory_domain_root_only_contains_shared_types():
    """日记、事件卡和主题专用类型应进入相应的领域子包。"""
    root = ROOT / "features" / "memory" / "domain"
    for path in root.glob("*.py"):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.ClassDef):
                assert not node.name.startswith(("Daily", "EventCard", "EventJob", "Topic")), (path, node.name)


@pytest.mark.parametrize("feature", ["reply", "context_compaction", "memory"])
def test_model_processing_steps_belong_to_processors(feature):
    """模型输入输出的专用步骤由各自处理器负责。"""
    root = ROOT / "features" / feature
    directories = model_component_directories(root)
    for path in [directory / name for directory in directories for name in ("input_processor.py", "output_parser.py")]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        standalone = [node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        assert not standalone, (path, standalone)
