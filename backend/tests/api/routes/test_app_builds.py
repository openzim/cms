from collections.abc import Callable
from http import HTTPStatus
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session as OrmSession

from cms_backend.api.token import generate_access_token
from cms_backend.context import Context
from cms_backend.db.app_build_permission import create_app_build_permission
from cms_backend.db.collection_permission import create_collection_permission
from cms_backend.db.models import (
    Account,
    AppBuildPhase,
    Application,
    ApplicationBuild,
    Book,
    Collection,
    Title,
)
from cms_backend.roles import RoleEnum
from cms_backend.utils.datetime import getnow
from cms_backend.utils.github import github_client


def test_create_app_build(
    client: TestClient,
    create_title: Callable[..., Title],
    create_book: Callable[..., Book],
    create_application: Callable[..., Application],
    access_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Context, "app_build_stores", ["android"])

    title = create_title(name="phet_mul_all", flavours=["maxi"])
    create_application(
        title=title, flavour="maxi", store="android", name="phet", enabled=True
    )
    create_book(
        title_id=title.id,
        flavour="maxi",
        filename="phet_mul_all_maxi_2026-05.zim",
        location_kind="prod",
        date="2026-05-01",
    )

    response = client.post(
        "/v1/app-builds",
        json={
            "title_identifier": str(title.id),
            "flavour": "maxi",
            "store": "android",
        },
        headers={"Authorization": f"Bearer {access_token}"},
    )

    assert response.status_code == HTTPStatus.CREATED
    data = response.json()
    assert data["store"] == "android"
    assert data["content_version"] == "2026-05"
    assert data["tag"] is None
    assert data["status"] == "pending"
    assert data["phase"] == "requested"
    assert data["repository"] == "kiwix/kiwix-android-branded"
    assert len(data["events"]) == 1
    assert "Build requested" in data["events"][0]


def test_create_app_build_rejects_active_build(
    client: TestClient,
    create_title: Callable[..., Title],
    create_book: Callable[..., Book],
    create_application: Callable[..., Application],
    create_app_build: Callable[..., ApplicationBuild],
    access_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Context, "app_build_stores", ["android"])

    title = create_title(name="phet_mul_all", flavours=["maxi"])
    application = create_application(
        title=title, flavour="maxi", store="android", name="phet", enabled=True
    )
    create_book(
        title_id=title.id,
        flavour="maxi",
        filename="phet_mul_all_maxi_2026-05.zim",
        location_kind="prod",
        date="2026-05-01",
    )
    create_app_build(application=application)

    response = client.post(
        "/v1/app-builds",
        json={
            "title_identifier": str(title.id),
            "flavour": "maxi",
            "store": "android",
        },
        headers={"Authorization": f"Bearer {access_token}"},
    )

    assert response.status_code == HTTPStatus.CONFLICT


def test_create_app_build_disabled(
    client: TestClient,
    create_title: Callable[..., Title],
    create_book: Callable[..., Book],
    create_application: Callable[..., Application],
    access_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Context, "app_build_stores", ["android"])

    title = create_title(name="phet_mul_all", flavours=["maxi"])
    create_application(
        title=title, flavour="maxi", store="android", name="phet", enabled=False
    )
    create_book(
        title_id=title.id,
        flavour="maxi",
        filename="phet_mul_all_maxi_2026-05.zim",
        location_kind="prod",
        date="2026-05-01",
    )

    response = client.post(
        "/v1/app-builds",
        json={
            "title_identifier": str(title.id),
            "flavour": "maxi",
            "store": "android",
        },
        headers={"Authorization": f"Bearer {access_token}"},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST


def test_create_app_build_store_not_enabled(
    client: TestClient,
    create_title: Callable[..., Title],
    create_book: Callable[..., Book],
    create_application: Callable[..., Application],
    access_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Context, "app_build_stores", ["android"])

    title = create_title(name="phet_mul_all", flavours=["maxi"])
    create_application(
        title=title, flavour="maxi", store="apple", name="phet", enabled=True
    )
    create_book(
        title_id=title.id,
        flavour="maxi",
        filename="phet_mul_all_maxi_2026-05.zim",
        location_kind="prod",
        date="2026-05-01",
    )

    response = client.post(
        "/v1/app-builds",
        json={
            "title_identifier": str(title.id),
            "flavour": "maxi",
            "store": "apple",
        },
        headers={"Authorization": f"Bearer {access_token}"},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST


def test_create_app_build_without_book(
    client: TestClient,
    create_title: Callable[..., Title],
    create_application: Callable[..., Application],
    access_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Context, "app_build_stores", ["android"])

    title = create_title(name="phet_mul_all", flavours=["maxi"])
    create_application(
        title=title, flavour="maxi", store="android", name="phet", enabled=True
    )

    response = client.post(
        "/v1/app-builds",
        json={
            "title_identifier": str(title.id),
            "flavour": "maxi",
            "store": "android",
        },
        headers={"Authorization": f"Bearer {access_token}"},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST


@pytest.mark.parametrize(
    ("name", "store", "expected_status", "expected_count", "expected_tags"),
    [
        pytest.param(
            "phet",
            "android",
            HTTPStatus.OK,
            1,
            ["phet_2026.05.0"],
            id="phet-android",
        ),
        pytest.param(
            "phet2",
            "android",
            HTTPStatus.OK,
            1,
            ["phet2_2026.05.0"],
            id="phet2-android",
        ),
        pytest.param(
            "wikipedia",
            "apple",
            HTTPStatus.OK,
            1,
            ["wikipedia_2026.05.0"],
            id="wikipedia-apple",
        ),
        pytest.param(
            "wikipedia",
            "android",
            HTTPStatus.NOT_FOUND,
            None,
            None,
            id="wrong-store",
        ),
        pytest.param(
            "unknown",
            "android",
            HTTPStatus.NOT_FOUND,
            None,
            None,
            id="unknown-application",
        ),
    ],
)
def test_list_builds(
    client: TestClient,
    create_title: Callable[..., Title],
    create_application: Callable[..., Application],
    create_app_build: Callable[..., ApplicationBuild],
    access_token: str,
    name: str,
    store: str,
    expected_status: HTTPStatus,
    expected_count: int | None,
    expected_tags: list[str] | None,
) -> None:
    phet_title = create_title(name="phet_mul_all", flavours=["maxi", "mini"])
    wikipedia_title = create_title(name="wikipedia_en_all", flavours=["maxi"])
    phet_maxi = create_application(
        title=phet_title, flavour="maxi", store="android", name="phet"
    )
    phet_mini = create_application(
        title=phet_title, flavour="mini", store="android", name="phet2"
    )
    wikipedia_apple = create_application(
        title=wikipedia_title, flavour="maxi", store="apple", name="wikipedia"
    )
    create_app_build(application=phet_maxi)
    create_app_build(application=phet_mini)
    create_app_build(application=wikipedia_apple)

    response = client.get(
        "/v1/app-builds",
        params={"name": name, "store": store},
        headers={"Authorization": f"Bearer {access_token}"},
    )

    assert response.status_code == expected_status
    if expected_count is not None:
        data = response.json()
        assert data["meta"]["count"] == expected_count
        assert len(data["items"]) == expected_count
        if expected_tags is not None:
            assert [item["tag"] for item in data["items"]] == expected_tags


def test_cancel_app_build(
    client: TestClient,
    create_title: Callable[..., Title],
    create_application: Callable[..., Application],
    create_app_build: Callable[..., ApplicationBuild],
    account: Account,
    access_token: str,
) -> None:
    title = create_title(name="phet_mul_all", flavours=["maxi"])
    application = create_application(
        title=title, flavour="maxi", store="android", name="phet", enabled=True
    )
    build = create_app_build(
        application=application,
        status="running",
        phase="checks",
    )

    response = client.post(
        f"/v1/app-builds/{build.id}/cancel",
        headers={"Authorization": f"Bearer {access_token}"},
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()
    assert data["status"] == "cancelled"
    assert data["phase"] is None
    assert data["cancelled_by"] == account.display_name
    assert f"cancelled by {account.display_name}" in data["events"][-1]


def test_cancel_finished_build(
    client: TestClient,
    create_title: Callable[..., Title],
    create_application: Callable[..., Application],
    create_app_build: Callable[..., ApplicationBuild],
    access_token: str,
) -> None:
    title = create_title(name="phet_mul_all", flavours=["maxi"])
    application = create_application(
        title=title, flavour="maxi", store="android", name="phet", enabled=True
    )
    build = create_app_build(
        application=application,
        status="success",
    )

    response = client.post(
        f"/v1/app-builds/{build.id}/cancel",
        headers={"Authorization": f"Bearer {access_token}"},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST


def test_create_app_build_forbidden_without_build_grant(
    client: TestClient,
    dbsession: OrmSession,
    create_title: Callable[..., Title],
    create_book: Callable[..., Book],
    create_application: Callable[..., Application],
    create_collection: Callable[..., Collection],
    create_account: Callable[..., Account],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Context, "app_build_stores", ["android"])

    title = create_title(name="phet_mul_all", flavours=["maxi"])
    create_application(
        title=title, flavour="maxi", store="android", name="phet", enabled=True
    )
    create_book(
        title_id=title.id,
        flavour="maxi",
        filename="phet_mul_all_maxi_2026-05.zim",
        location_kind="prod",
        date="2026-05-01",
    )
    collection = create_collection(title_ids_with_paths=[(title.id, "other")])
    editor = create_account(permission=RoleEnum.COLLECTION_EDITOR)
    create_collection_permission(dbsession, collection.id, editor.id)
    token = generate_access_token(issue_time=getnow(), account_id=str(editor.id))

    response = client.post(
        "/v1/app-builds",
        json={
            "title_identifier": str(title.id),
            "flavour": "maxi",
            "store": "android",
        },
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


def test_create_app_build_allowed_with_build_grant(
    client: TestClient,
    dbsession: OrmSession,
    create_title: Callable[..., Title],
    create_book: Callable[..., Book],
    create_application: Callable[..., Application],
    create_collection: Callable[..., Collection],
    create_account: Callable[..., Account],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Context, "app_build_stores", ["android"])

    title = create_title(name="phet_mul_all", flavours=["maxi"])
    create_application(
        title=title, flavour="maxi", store="android", name="phet", enabled=True
    )
    create_book(
        title_id=title.id,
        flavour="maxi",
        filename="phet_mul_all_maxi_2026-05.zim",
        location_kind="prod",
        date="2026-05-01",
    )
    collection = create_collection(title_ids_with_paths=[(title.id, "other")])
    editor = create_account(permission=RoleEnum.COLLECTION_EDITOR)
    create_collection_permission(dbsession, collection.id, editor.id)
    create_app_build_permission(dbsession, title.id, editor.id)
    token = generate_access_token(issue_time=getnow(), account_id=str(editor.id))

    response = client.post(
        "/v1/app-builds",
        json={
            "title_identifier": str(title.id),
            "flavour": "maxi",
            "store": "android",
        },
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == HTTPStatus.CREATED


def test_retry_app_build(
    client: TestClient,
    create_title: Callable[..., Title],
    create_application: Callable[..., Application],
    create_app_build: Callable[..., ApplicationBuild],
    account: Account,
    access_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Context, "app_build_stores", ["android"])

    title = create_title(name="phet_mul_all", flavours=["maxi"])
    application = create_application(
        title=title, flavour="maxi", store="android", name="phet", enabled=True
    )
    build = create_app_build(
        application=application,
        status="failure",
        phase=AppBuildPhase.MERGE.value,
        pr_number=12,
        pr_url="https://github.test/pr/12",
        error="Failed to merge pull request #12",
        release_id=None,
        release_url=None,
    )

    with patch.object(
        github_client,
        "get_pull_request",
        return_value={"state": "open", "merged": False},
    ):
        response = client.post(
            f"/v1/app-builds/{build.id}/retry",
            headers={"Authorization": f"Bearer {access_token}"},
        )

    assert response.status_code == HTTPStatus.OK
    data = response.json()
    assert data["status"] == "running"
    assert data["phase"] == "merge"
    assert data["error"] is None
    assert f"Retry requested by {account.display_name}" in data["events"][-1]


def test_retry_app_build_rejects_non_failed_build(
    client: TestClient,
    create_title: Callable[..., Title],
    create_application: Callable[..., Application],
    create_app_build: Callable[..., ApplicationBuild],
    access_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Context, "app_build_stores", ["android"])

    title = create_title(name="phet_mul_all", flavours=["maxi"])
    application = create_application(
        title=title, flavour="maxi", store="android", name="phet", enabled=True
    )
    build = create_app_build(
        application=application,
        status="running",
        phase=AppBuildPhase.CHECKS.value,
    )

    response = client.post(
        f"/v1/app-builds/{build.id}/retry",
        headers={"Authorization": f"Bearer {access_token}"},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST


def test_retry_app_build_rejects_when_active_build_exists(
    client: TestClient,
    create_title: Callable[..., Title],
    create_application: Callable[..., Application],
    create_app_build: Callable[..., ApplicationBuild],
    access_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Context, "app_build_stores", ["android"])

    title = create_title(name="phet_mul_all", flavours=["maxi"])
    application = create_application(
        title=title, flavour="maxi", store="android", name="phet", enabled=True
    )
    failed = create_app_build(
        application=application,
        status="failure",
        phase=AppBuildPhase.REQUESTED.value,
        build=0,
    )
    create_app_build(
        application=application,
        status="running",
        phase=AppBuildPhase.CHECKS.value,
        build=1,
    )

    response = client.post(
        f"/v1/app-builds/{failed.id}/retry",
        headers={"Authorization": f"Bearer {access_token}"},
    )

    assert response.status_code == HTTPStatus.CONFLICT


def test_retry_app_build_rejects_closed_unmerged_pr(
    client: TestClient,
    create_title: Callable[..., Title],
    create_application: Callable[..., Application],
    create_app_build: Callable[..., ApplicationBuild],
    access_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Context, "app_build_stores", ["android"])

    title = create_title(name="phet_mul_all", flavours=["maxi"])
    application = create_application(
        title=title, flavour="maxi", store="android", name="phet", enabled=True
    )
    build = create_app_build(
        application=application,
        status="failure",
        phase=AppBuildPhase.MERGE.value,
        pr_number=12,
        pr_url="https://github.test/pr/12",
        release_id=None,
        release_url=None,
    )

    with patch.object(
        github_client,
        "get_pull_request",
        return_value={"state": "closed", "merged": False},
    ):
        response = client.post(
            f"/v1/app-builds/{build.id}/retry",
            headers={"Authorization": f"Bearer {access_token}"},
        )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "closed without merging" in response.json()["message"]


def test_retry_app_build_reruns_failed_workflow_jobs(
    client: TestClient,
    create_title: Callable[..., Title],
    create_application: Callable[..., Application],
    create_app_build: Callable[..., ApplicationBuild],
    access_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Context, "app_build_stores", ["android"])

    title = create_title(name="phet_mul_all", flavours=["maxi"])
    application = create_application(
        title=title, flavour="maxi", store="android", name="phet", enabled=True
    )
    build = create_app_build(
        application=application,
        status="failure",
        phase=AppBuildPhase.BUILDING.value,
        run_id=77,
        run_url="https://github.test/run/77",
        error="Build failed: failure",
    )

    with (
        patch.object(
            github_client,
            "get_workflow_run",
            return_value={"id": 77, "status": "completed", "conclusion": "failure"},
        ),
        patch.object(github_client, "rerun_failed_jobs") as mock_rerun,
    ):
        response = client.post(
            f"/v1/app-builds/{build.id}/retry",
            headers={"Authorization": f"Bearer {access_token}"},
        )

    assert response.status_code == HTTPStatus.OK
    mock_rerun.assert_called_once_with(repo=build.repository, run_id=77)
    data = response.json()
    assert data["status"] == "running"
    assert data["phase"] == "building"


def test_retry_app_build_forbidden_without_build_grant(
    client: TestClient,
    dbsession: OrmSession,
    create_title: Callable[..., Title],
    create_application: Callable[..., Application],
    create_app_build: Callable[..., ApplicationBuild],
    create_collection: Callable[..., Collection],
    create_account: Callable[..., Account],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Context, "app_build_stores", ["android"])

    title = create_title(name="phet_mul_all", flavours=["maxi"])
    application = create_application(
        title=title, flavour="maxi", store="android", name="phet", enabled=True
    )
    build = create_app_build(
        application=application,
        status="failure",
        phase=AppBuildPhase.REQUESTED.value,
    )
    collection = create_collection(title_ids_with_paths=[(title.id, "other")])
    editor = create_account(permission=RoleEnum.COLLECTION_EDITOR)
    create_collection_permission(dbsession, collection.id, editor.id)
    token = generate_access_token(issue_time=getnow(), account_id=str(editor.id))

    response = client.post(
        f"/v1/app-builds/{build.id}/retry",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
