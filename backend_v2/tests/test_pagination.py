"""验证连续分页与两轮分页的边界。"""

from shared.pagination import RankedPaginator, SequentialPaginator


def test_partial_page_keeps_database_cursor():
    assert SequentialPaginator.advance("first", 2, 3, "second") == ("first", 2)
    assert SequentialPaginator.advance("first", 3, 3, "second") == ("second", 0)


def test_ranked_page_skips_large_item_and_preserves_order():
    assert RankedPaginator.select(
        ["aa", "ab", "bbb", "c"], group_key=lambda item: item[0],
        cost=len, limit=2, distinct_target=2, budget=3,
    ) == ("aa", "c")
