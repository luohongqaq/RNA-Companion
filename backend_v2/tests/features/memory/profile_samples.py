"""构造带真实回合引用的画像草稿。"""

from contracts.memory import UserProfileCategory
from features.memory.domain.profile.extraction import UserProfileCandidate, UserProfileExtraction


def profile_draft(source, *items):
    candidates = []
    for item in items:
        candidates.append(UserProfileCandidate.from_evidence(
            source.turn_evidences[:1],
            category=UserProfileCategory(item["category"]),
            related_categories=tuple(UserProfileCategory(value) for value in item.get("related_categories", [])),
            name=item["name"],
            statement=item["statement"],
            explicit_action=None,
            usage_scenarios=("聊天时",),
            rationale=None,
        ))
    return UserProfileExtraction(tuple(candidates), ())
