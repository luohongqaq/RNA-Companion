"""组织单角色用户画像的内部领域模型、提取协议与任务进度规则。

供记忆任务状态机、输入处理器、解析器与快照读取器复用，对外公开只读视图与
栏目枚举统一位于 `contracts.memory`。
"""

from .document import USER_PROFILE_FORMAT_VERSION, UserProfileDocument
from .extraction import (
    UserProfileCandidate,
    UserProfileExplicitAction,
    UserProfileExtraction,
    UserProfileExtractionRequest,
    UserProfileInput,
    UserProfileOutputError,
    UserProfileReviewSource,
    UserProfileSelectionDecision,
    UserProfileSelectionNote,
    UserProfileTurnEvidence,
)
from .progress import UserProfileJobProgress
from .review import (
    DEFAULT_REVIEW_PAGE_SIZE,
    PublishedUserProfile,
    UserProfileChange,
    UserProfileReviewBase,
    UserProfileReviewNumbering,
    UserProfileReviewRequest,
    UserProfileReviewResult,
    UserProfileReviewTurnOutcome,
)

__all__ = [
    "USER_PROFILE_FORMAT_VERSION",
    "UserProfileDocument",
    "UserProfileCandidate",
    "UserProfileExplicitAction",
    "UserProfileExtraction",
    "UserProfileExtractionRequest",
    "UserProfileInput",
    "UserProfileOutputError",
    "UserProfileReviewSource",
    "UserProfileSelectionDecision",
    "UserProfileSelectionNote",
    "UserProfileTurnEvidence",
    "UserProfileJobProgress",
    "DEFAULT_REVIEW_PAGE_SIZE",
    "PublishedUserProfile",
    "UserProfileChange",
    "UserProfileReviewBase",
    "UserProfileReviewNumbering",
    "UserProfileReviewRequest",
    "UserProfileReviewResult",
    "UserProfileReviewTurnOutcome",
]
