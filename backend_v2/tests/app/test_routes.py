"""约定：对外接口一律挂在 /api/v1 下。"""

from app.main import create_app


def test_every_api_route_is_versioned():
    # 用 OpenAPI 的路径，而不是遍历 app.routes：FastAPI 会把 include 的路由包成
    # 一层内部对象，遍历拿不到最终的完整路径。
    paths = set(create_app().openapi()["paths"])

    # 健康检查是运行时探针，不属于业务接口。
    unversioned = {
        path for path in paths
        if path != "/health" and not path.startswith("/api/v1/")
    }

    assert unversioned == set(), f"这些路由没有 /api/v1 前缀：{sorted(unversioned)}"


def test_version_prefix_is_not_declared_twice():
    assert not [path for path in create_app().openapi()["paths"] if "/api/v1/api/v1" in path]
