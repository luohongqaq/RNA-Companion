"""按业务概念组织记忆模块对外提供的公开数据契约。

各文件的职责与公开类型

- common.py 定义跨记忆类型共用的枚举与异常。MemoryDocumentKind 区分日记与主题，
  DateFilterKind 区分获知日与发生日口径；MemorySourceChanged 表示取材来源异常，
  SnapshotUnavailableError 表示请求的目录快照版本不可用或历史正文缺失。
- daily.py 定义正式日记的公开视图、无证据渲染、关键词匹配与长文续读切片。
  包括 DailyMomentView、DailyProfileFactView、DailyIntentionView、DailyCommitmentView、
  DailyReflectionView、DailyMemorySlice、DailyMemoryContent、DailyMemoryListItem、
  DailyMemoryPage、DailyMemoryDetail 和 DailyMemoryDetailPage。
- event.py 定义独立事件卡的公开视图、渲染、日期口径匹配与检索分页。
  包括 EventCardEntryView、EventCardMemoryContent、EventCardMemoryListItem、
  EventCardMemoryPage、EventCardMemoryDetail 和 EventCardMemorySearchPage。
- profile.py 定义单角色用户画像的 7 大分类枚举、公开视图与按栏目分页结构。
  包括 UserProfileCategory、UserProfileStatus、UserProfileOperation、
  UserProfileContent、UserProfileListRequest、UserProfileListItem、UserProfilePage 和 UserProfileDetail。
- topic.py 定义正式主题的公开视图、分段与日块阅读、时间线翻阅、时段概览与检索分页。
  包括 TopicTimelineDirection、TopicCurrentStateView、TopicEntryView、TopicSegmentView、
  TopicDayBlock、TopicSegmentBlock、TopicSegmentPreview、TopicTimelinePage、TopicOverview、TopicOverviewPage、
  TopicDayBlockMatch、TopicDayBlockSearchPage、TopicMemoryContent、TopicMemoryListItem、
  TopicMemoryPage 和 TopicMemoryDetail。
- search.py 定义 SnapshotListRequest、KeywordSearchRequest、SemanticSearchRequest、
  材料类型 SemanticMemoryKind 和命中位置 SemanticMemoryHit。主题时间线请求为 topic.py 的 TopicTimelineRequest。
- snapshot.py 定义角色记忆目录快照水位、覆盖范围与历史清理结果。
  包括 MemorySnapshotVersion、MemorySnapshotCoverage 和 SnapshotCleanupResult。
- status.py 定义窗口记忆生产状态与向量索引重建结果。
  包括 WindowMemoryState 和 IndexRebuildResult。

所有外部调用方统一从 contracts.memory 显式导入，不直接依赖内部文件名。
"""

from .search import KeywordSearchRequest, SemanticMemoryHit, SemanticMemoryKind, SemanticSearchRequest, SnapshotListRequest
from .topic import TopicTimelineRequest
from .common import (
    DateFilterKind,
    MemoryDocumentKind,
    MemorySourceChanged,
    SnapshotUnavailableError,
)
from .daily import (
    DailyCommitmentView,
    DailyIntentionView,
    DailyMemoryContent,
    DailyMemoryDetail,
    DailyMemoryDetailPage,
    DailyMemoryListItem,
    DailyMemoryPage,
    DailyMemorySlice,
    DailyMomentView,
    DailyProfileFactView,
    DailyReflectionView,
)
from .event import (
    EventCardEntryView,
    EventCardMemoryContent,
    EventCardMemoryDetail,
    EventCardMemoryListItem,
    EventCardMemoryPage,
    EventCardMemorySearchPage,
)
from .profile import (
    UserProfileCategory,
    UserProfileContent,
    UserProfileDetail,
    UserProfileListItem,
    UserProfileListRequest,
    UserProfileOperation,
    UserProfilePage,
    UserProfileStatus,
)
from .snapshot import (
    MemorySnapshotCoverage,
    MemorySnapshotVersion,
    SnapshotCleanupResult,
)
from .status import (
    IndexRebuildResult,
    WindowMemoryState,
)
from .topic import (
    TopicCurrentStateView,
    TopicDayBlock,
    TopicDayBlockMatch,
    TopicDayBlockSearchPage,
    TopicEntryView,
    TopicMemoryContent,
    TopicMemoryDetail,
    TopicMemoryListItem,
    TopicMemoryPage,
    TopicOverview,
    TopicOverviewPage,
    TopicSegmentBlock,
    TopicSegmentPreview,
    TopicSegmentView,
    TopicTimelineDirection,
    TopicTimelinePage,
)

__all__ = [
    "SemanticMemoryHit",
    "SnapshotListRequest",
    "KeywordSearchRequest",
    "TopicTimelineRequest",
    "SemanticMemoryKind",
    "SemanticSearchRequest",
    "DailyCommitmentView",
    "DailyIntentionView",
    "DailyMemoryContent",
    "DailyMemoryDetail",
    "DailyMemoryDetailPage",
    "DailyMemoryListItem",
    "DailyMemoryPage",
    "DailyMemorySlice",
    "DailyMomentView",
    "DailyProfileFactView",
    "DailyReflectionView",
    "EventCardEntryView",
    "EventCardMemoryContent",
    "EventCardMemoryDetail",
    "EventCardMemoryListItem",
    "EventCardMemoryPage",
    "EventCardMemorySearchPage",
    "UserProfileCategory",
    "UserProfileContent",
    "UserProfileDetail",
    "UserProfileListItem",
    "UserProfileListRequest",
    "UserProfileOperation",
    "UserProfilePage",
    "UserProfileStatus",
    "IndexRebuildResult",
    "DateFilterKind",
    "MemoryDocumentKind",
    "MemorySnapshotCoverage",
    "MemorySnapshotVersion",
    "MemorySourceChanged",
    "SnapshotCleanupResult",
    "SnapshotUnavailableError",
    "TopicCurrentStateView",
    "TopicDayBlock",
    "TopicDayBlockMatch",
    "TopicDayBlockSearchPage",
    "TopicEntryView",
    "TopicMemoryContent",
    "TopicMemoryDetail",
    "TopicMemoryListItem",
    "TopicMemoryPage",
    "TopicOverview",
    "TopicOverviewPage",
    "TopicSegmentBlock",
    "TopicSegmentPreview",
    "TopicSegmentView",
    "TopicTimelineDirection",
    "TopicTimelinePage",
    "WindowMemoryState",
]
