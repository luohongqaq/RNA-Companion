"""验证 V2 入口导入和 V1/V2 的运行时导入边界。"""

import ast
import subprocess
import sys
from pathlib import Path
from textwrap import dedent


V2_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_PACKAGES = ("app", "contracts", "features", "infrastructure", "shared")
V1_IMPORT_ROOTS = {"api", "backend", "logger", "module", "storage"}


def test_server_entry_imports_application_and_http_client():
    probe = dedent("""
        import platform
        import sys
        import sysconfig
        from pathlib import Path
        from unittest.mock import patch

        import httpx
        from uvicorn.importer import import_from_string

        import server

        stdlib = Path(sysconfig.get_path("stdlib")).resolve()
        assert Path(platform.__file__).resolve() == stdlib / "platform.py"
        assert callable(httpx.AsyncClient)

        with patch.object(server.uvicorn, "run") as run:
            server.main()
        assert run.call_count == 1
        assert callable(import_from_string(run.call_args.args[0]))
        assert "qdrant_client" not in sys.modules
    """)
    result = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=V2_ROOT,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert result.returncode == 0, result.stderr or result.stdout


def test_v2_runtime_has_no_direct_v1_imports():
    files = [V2_ROOT / "server.py"]
    for package in RUNTIME_PACKAGES:
        files.extend(sorted((V2_ROOT / package).rglob("*.py")))

    violations = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules = [node.module]
            else:
                continue

            for module in modules:
                if module.split(".", 1)[0] in V1_IMPORT_ROOTS:
                    violations.append(f"{path.relative_to(V2_ROOT)}:{node.lineno}: {module}")

    assert not violations, "V2 运行时代码导入了 V1 包：\n" + "\n".join(violations)
