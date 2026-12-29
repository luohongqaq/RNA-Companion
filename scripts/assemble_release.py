"""使用新版后端、默认角色和本地词表组装便携版发行包。

用法（先在 frontend/ 跑 npm run electron:dist 产出 exe）：
    python scripts/assemble_release.py [--version 0.2.0]

仅打包运行时代码、分词器与默认角色。排除本机配置、历史库及用户添加的角色。
"""
import argparse
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Windows 上控制台默认不是 UTF-8（GitHub runner 是 cp1252），
# 直接 print 中文会抛 UnicodeEncodeError。这里统一按 UTF-8 输出，
# 无法编码的字符降级替换，避免"打包成功但脚本崩溃"。
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def tracked_backend_files() -> list[str]:
    """仅收录新版运行时代码、公开默认资源与安装依赖。

    用 -z 输出（NUL 分隔、不做路径转义），中文路径原样保留。
    未跟踪的本地个人角色天然不会进入发行包。
    """
    result = subprocess.run(["git", "ls-tree", "-r", "--name-only", "-z", "HEAD", "backend_v2"], cwd=REPO_ROOT,
                            capture_output=True, check=True)
    roots = ("app/", "contracts/", "features/", "infrastructure/", "shared/",
             "resources/characters/char_ae0eda80/", "resources/deepseek_v4_tokenizer/")
    files = []
    for line in result.stdout.decode("utf-8").split("\0"):
        name = line.removeprefix("backend_v2/")
        # 模块 README 引用仓库里的 Wiki，便携包中没有这些页面。保留模型运行所需的 Markdown 提示词。
        if name.startswith(roots[:5]) and Path(name).name == "README.md":
            continue
        runtime = name.startswith(roots[:5]) and name.endswith((".py", ".md", ".json", ".txt", ".jinja2"))
        asset = name.startswith(roots[5:]) and name.endswith((".png", ".md", ".json", ".txt"))
        if name in ("server.py", "requirements.txt", ".env.example") or runtime or asset:
            files.append(line)
    required = ("resources/characters/char_ae0eda80/manifest.json",
                "resources/deepseek_v4_tokenizer/tokenizer.json", "app/routes/preferences.py")
    for name in required:
        if "backend_v2/" + name not in files:
            raise SystemExit(f"发行清单缺少 {name}，请检查新版源码及默认资源。")
    return files


def main() -> None:
    """核对版本与提交内容，组装便携包并验证归档。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="发行版本号；缺省读 frontend/package.json 的 version")
    args = parser.parse_args()

    frontend = REPO_ROOT / "frontend"
    version = json.loads((frontend / "package.json").read_text(encoding="utf-8"))["version"]
    lock = json.loads((frontend / "package-lock.json").read_text(encoding="utf-8"))
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or (
        args.version and args.version.removeprefix("v") != version
    ) or lock["version"] != version or lock["packages"][""]["version"] != version:
        raise SystemExit("请核对发行标签、package.json 与锁文件版本。")
    subprocess.run(["git", "diff", "--exit-code", "--quiet", "HEAD", "--",
                    "frontend", "backend_v2", "安装依赖.bat", "首次使用说明.txt", "LICENSE", "CHANGELOG.md",
                    "scripts/assemble_release.py"], cwd=REPO_ROOT, check=True)

    unpacked = REPO_ROOT / "frontend" / "release-build" / "win-unpacked"
    if not unpacked.is_dir():
        raise SystemExit("未找到 exe 产物，请先在 frontend/ 执行: npm run electron:dist")

    files = tracked_backend_files()
    prefix = f"RNA-Companion-{version}-portable-win64"
    payload = {file.relative_to(unpacked).as_posix(): file for file in unpacked.rglob("*") if file.is_file()}
    for name in ("RNA Companion.exe", "resources/app/dist/index.html", "resources/app/dist-electron/main.js",
                 "resources/app/dist-electron/preload.js", "resources/app/package.json"):
        if name not in payload:
            raise SystemExit(f"缺少桌面端文件 {name}")
    if json.loads(payload["resources/app/package.json"].read_text("utf-8"))["version"] != version:
        raise SystemExit("桌面端产物版本不符，请重新构建。")
    for relative in files:
        payload["backend/" + relative.removeprefix("backend_v2/")] = REPO_ROOT / relative
    for name in ("安装依赖.bat", "首次使用说明.txt", "LICENSE", "CHANGELOG.md"):
        payload[name] = REPO_ROOT / name
    for name in payload:
        if set(Path(name.lower()).parts) & {".env", ".venv", "memory_record", "var", ".git"} or name.lower().endswith(
            (".sqlite", ".sqlite3", ".db", ".log", ".xlsx", ".pem", ".key")
        ):
            raise SystemExit(f"发行包包含本地数据 {name}")

    # 先检查临时归档，再替换同版本 ZIP，不触碰已解压的用户目录。
    zip_path = REPO_ROOT / "dist" / f"{prefix}.zip"
    zip_path.parent.mkdir(exist_ok=True)
    temporary = zip_path.with_suffix(".zip.tmp")
    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for name, file in sorted(payload.items()):
            bundle.write(file, f"{prefix}/{name}")
    with zipfile.ZipFile(temporary) as bundle:
        if bundle.testzip() or len(bundle.namelist()) != len(payload):
            raise SystemExit("压缩包完整性校验失败。")
    temporary.replace(zip_path)
    print(f"发行包  : {zip_path}  ({zip_path.stat().st_size / 1048576:.1f} MB)")
    print("发布：把 zip 上传到 GitHub Release（或直接 git tag 推送触发 Actions）")


if __name__ == "__main__":
    main()
