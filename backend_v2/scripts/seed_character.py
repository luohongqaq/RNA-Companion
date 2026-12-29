r"""把一个现成的角色包灌进 V2：复制成草稿、交给 CharacterService.create_character()。

用法（在 backend_v2 下）：

    ..\backend\.venv\Scripts\python.exe scripts\seed_character.py <角色包目录>

包会被复制到数据目录下的 seed/，再挪进角色根目录；原目录不动。角色名已存在时直接跳过，
所以重复跑是安全的。
"""

import asyncio
import json
import shutil
import sys
from pathlib import Path

# 直接从脚本运行，需要把项目根加进 import 路径。
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from features.character import CHARACTER_SCHEMA, build  # noqa: E402
from infrastructure.data_directory import lock_data_directory  # noqa: E402
from infrastructure.sqlite import SchemaMigrator, open_sqlite  # noqa: E402


async def seed(source: Path) -> None:
    """把一个角色包登记进 V2。

    Args:
        source: 角色包目录，必须已通过校验。

    Raises:
        SystemExit: 目录不存在，或同名角色已登记。
    """

    if not source.is_dir():
        raise SystemExit(f"角色包目录不存在：{source}")
    settings = Settings()
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8-sig"))
    name = manifest.get("name", "").strip()
    # 后端可能正在跑：拿同一把目录锁，避免两个进程同时写库和角色目录。
    with lock_data_directory(settings.data_dir):
        async with open_sqlite(settings.database_path) as database:
            await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
            service = build(database, settings.characters_path)
            existing = await service.find_character_by_name(name)
            if existing is not None:
                print(f"已存在同名角色：{existing.character_id}（{name}），跳过")
                return
            staging = settings.data_dir / "seed" / source.name
            shutil.rmtree(staging, ignore_errors=True)
            shutil.copytree(source, staging)
            character = await service.create_character(staging)
        print(f"已登记：{character.character_id}（{character.name}）")
        print(f"角色包：{settings.characters_path / character.character_id}")


def main() -> None:
    """命令行入口。

    Raises:
        SystemExit: 没有给角色包目录。
    """

    if len(sys.argv) != 2:
        raise SystemExit("用法：python scripts\\seed_character.py <角色包目录>")
    asyncio.run(seed(Path(sys.argv[1]).resolve()))


if __name__ == "__main__":
    main()
