"""角色列表按最近聊天排序。"""

from features.character import CHARACTER_SCHEMA, build_character_service as build_character
from features.conversation import (
    CONVERSATION_SCHEMA,
    build_conversation_services,
)
from contracts.conversation import MessageCommand
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from tests.support.character_package import build_package, default_manifest


def stage(tmp_path, package_name, name):
    """建一个待登记的角色包，名字互不相同。"""
    manifest = default_manifest(package_name)
    manifest["name"] = name
    return build_package(tmp_path / "staging", package_name, manifest=manifest)


async def test_characters_are_ordered_by_last_message(tmp_path):
    first = stage(tmp_path, "draft_a", "角色A")
    second = stage(tmp_path, "draft_b", "角色B")

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA, CONVERSATION_SCHEMA))
        services = build_conversation_services(database)
        # 装配处就是这么接的：角色服务拿对话服务的查询，两个模块不互相 import。
        characters = build_character(database, tmp_path / "characters", last_chats=services.conversations.get_last_chat_times)
        character_a = await characters.create_character(first)
        character_b = await characters.create_character(second)

        # 标识是随机生成的，所以没聊过天时只能保证"都在"，顺序按标识来。
        assert sorted(item.name for item in await characters.list_characters()) == ["角色A", "角色B"]

        conversation = (await services.conversations.open_conversation(character_b.character_id)).conversation
        await services.messages.accept_message(
            conversation.conversation_id, MessageCommand(request_id="r1", content="你好"),
        )

        assert [item.name for item in await characters.list_characters()] == ["角色B", "角色A"]
