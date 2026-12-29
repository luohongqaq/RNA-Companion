"""定义窗口、消息和事件查询共用的分页规则。

路由通过服务取得默认条数和上限。直接调用服务时也要限制每页条数，
避免空页无法生成游标。游标的解析和编码由各自的查询类型负责。
"""

# 一页多少条只在这里写一次：路由用它校验，服务用它兜底。
PAGE_LIMIT_DEFAULT = 20
EVENT_PAGE_DEFAULT = 50
PAGE_LIMIT_MAX = 100


def clamp_page_limit(limit: int) -> int:
    """把一页的条数夹进允许范围。

    直接调用服务时也要保证每页至少能取一条记录，才能从末行生成游标。

    Args:
        limit: 调用方要的条数。

    Returns:
        夹在 1 和上限之间的条数。
    """
    return max(1, min(limit, PAGE_LIMIT_MAX))
