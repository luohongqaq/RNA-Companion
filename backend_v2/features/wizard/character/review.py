"""草稿的审核与预览。

审核把角色包校验问题归到向导步骤，再结合名称占用情况给出提示。预览与正式角色共用渲染规则，
返回模型会看到的角色卡、系统提示词和视觉选项。是否提交由向导服务决定。
"""

from collections.abc import Callable
from pathlib import Path

from contracts.character import DraftPreview, Issue
from contracts.wizard import CharacterDraft, DraftIssue

from .compose import DraftComposer
from .steps import CharacterWizardSteps


CheckPackage = Callable[[Path, dict[str, str]], tuple[Issue, ...]]
PreviewPackage = Callable[[dict[str, str], str], DraftPreview]


class DraftReview:
    """草稿的校验与预览。

    Args:
        composer: 负责把草稿组装成角色包。
        check: 按正式角色包的规则检查草稿。
        preview: 根据称呼渲染角色卡和提示词。
    """

    def __init__(self, composer: DraftComposer, check: CheckPackage, preview: PreviewPackage) -> None:
        """接入审核和预览共用的组装器。"""
        self._composer = composer
        self._check_package = check
        self._preview_package = preview

    def check_draft(self, draft: CharacterDraft) -> list[DraftIssue]:
        """校验草稿。

        Args:
            draft: 草稿。

        Returns:
            问题列表；每条带它属于哪一步。
        """

        # 文本用内存里刚拼的那份：校验不写盘，也就不会和别的请求互相覆盖包里的文件。
        files = self._composer.build_files(draft)
        issues = self._check_package(self._composer.package_directory(draft), files)
        results = [
            DraftIssue(
                step=CharacterWizardSteps.step_of(issue.code),
                code=issue.code,
                level=issue.level,
                target=issue.target,
                message=issue.message,
                hint=issue.hint,
            )
            for issue in issues
        ]
        populated = {item.pose_id for item in draft.expressions}
        outfit_names = set()
        for outfit_id, name in draft.outfits.items():
            if not name.strip() or name.strip() in outfit_names:
                results.append(DraftIssue(
                    "images", "pak.expression.outfit_name", "error", outfit_id,
                    "服装名称为空或重复。", "请为每套服装填写不同的名称。",
                ))
            outfit_names.add(name.strip())
        seen = set()
        for pose_id, name in draft.poses.items():
            outfit_id = draft.pose_outfits[pose_id]
            outfit = draft.outfits[outfit_id]
            key = (outfit_id, name.strip())
            if key in seen:
                results.append(DraftIssue(
                    "images", "pak.expression.duplicate_pose", "error", pose_id,
                    f"「{outfit}」中姿势「{name}」重复。", "同一套服装内请使用不同的姿势名称。",
                ))
            seen.add(key)
            if pose_id not in populated:
                results.append(DraftIssue(
                    "images", "pak.expression.empty_pose", "error", pose_id,
                    f"「{outfit}」的姿势「{name}」没有立绘。", "请上传表情立绘或移除空姿势。",
                ))
        return results

    def preview_draft(self, draft: CharacterDraft) -> DraftPreview:
        """渲染草稿当前的样子。

        Args:
            draft: 草稿。

        Returns:
            渲染后的角色卡、追加了输出契约的系统提示词，以及视觉选项。

        Raises:
            InvalidInputError: 角色卡里有未替换的模板变量。
        """

        files = self._composer.build_files(draft)
        return self._preview_package(files, draft.user_appellation.strip() or "你")
