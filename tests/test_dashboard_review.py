import asyncio
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, update

from gen_automation.api.routes import dashboard as dashboard_routes
from gen_automation.app import create_app
from gen_automation.config import Environment
from gen_automation.db.models import (
    Asset,
    Release,
    ReleaseVersion,
    ReviewDecision,
    ReviewTask,
    ReviewXSelection,
)
from gen_automation.db.session import Database
from gen_automation.domain.enums import AdminRole, ReviewDecisionValue, ReviewTaskState
from gen_automation.middleware import (
    asset_connection_source,
    content_security_policy,
    model_artifact_connection_source,
)
from gen_automation.services.review import create_review_task
from gen_automation.storage.base import ObjectMetadata, PresignedUpload
from tests.test_review_api import (
    ORIGIN,
    ReviewApiContext,
    _login,
    _review_inspection_state,
    _seed_review_api,
    _settings,
)

_FORM_KEY = re.compile(r"web-review-[0-9a-f]{64}")
_FORM_HEADERS = {
    "Origin": ORIGIN,
    "Sec-Fetch-Site": "same-origin",
}


@dataclass(frozen=True, slots=True)
class ParsedForm:
    action: str
    method: str
    fields: dict[str, str]


class FormCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[ParsedForm] = []
        self._action: str | None = None
        self._method = ""
        self._fields: dict[str, str] = {}
        self._textarea_name: str | None = None
        self._textarea_value: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        attributes = dict(attrs)
        if tag == "form":
            self._action = attributes.get("action", "")
            self._method = attributes.get("method", "get")
            self._fields = {}
        elif tag == "input" and self._action is not None:
            name = attributes.get("name")
            input_type = attributes.get("type", "text")
            if name is not None and input_type != "submit":
                self._fields[name] = attributes.get("value", "")
        elif tag == "textarea" and self._action is not None:
            self._textarea_name = attributes.get("name")
            self._textarea_value = []

    def handle_data(self, data: str) -> None:
        if self._textarea_name is not None:
            self._textarea_value.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "textarea" and self._textarea_name is not None:
            self._fields[self._textarea_name] = "".join(self._textarea_value)
            self._textarea_name = None
            self._textarea_value = []
        elif tag == "form" and self._action is not None:
            self.forms.append(
                ParsedForm(
                    action=self._action,
                    method=self._method,
                    fields=dict(self._fields),
                )
            )
            self._action = None
            self._method = ""
            self._fields = {}


class SameOriginReviewStore:
    backend = "s3"
    bucket = "private-review-api-bucket"

    def __init__(self) -> None:
        self.download_calls = 0

    async def ping(self) -> None:
        return None

    async def presign_upload(
        self,
        *,
        key: str,
        content_type: str,
        metadata: dict[str, str],
        expires_in: int,
        max_bytes: int,
    ) -> PresignedUpload:
        raise AssertionError("review dashboard must not request upload access")

    async def presign_download(
        self,
        *,
        key: str,
        expires_in: int,
        download_name: str | None = None,
        version_id: str | None = None,
    ) -> str:
        self.download_calls += 1
        kind = "download" if download_name is not None else "view"
        return f"{ORIGIN}/private-review/{kind}/{self.download_calls}"

    async def head(self, key: str) -> ObjectMetadata | None:
        raise AssertionError("review dashboard must use the frozen score snapshot")

    async def read_bytes(
        self,
        key: str,
        *,
        max_bytes: int,
        version_id: str | None = None,
        etag: str | None = None,
    ) -> bytes:
        raise AssertionError("review dashboard must not proxy raw bytes")

    async def write_bytes_if_absent(
        self,
        *,
        key: str,
        body: bytes,
        content_type: str,
        metadata: dict[str, str],
        max_bytes: int,
    ) -> ObjectMetadata:
        raise AssertionError("review dashboard is read-only")

    async def copy_if_absent(
        self,
        *,
        source_key: str,
        destination_key: str,
        content_type: str,
        metadata: dict[str, str],
        source_version_id: str | None = None,
        source_etag: str | None = None,
    ) -> ObjectMetadata:
        raise AssertionError("review dashboard is read-only")

    async def delete(self, key: str, *, version_id: str | None = None) -> None:
        raise AssertionError("review dashboard is read-only")

    async def close(self) -> None:
        return None


def _forms(html: str, action: str) -> list[ParsedForm]:
    collector = FormCollector()
    collector.feed(html)
    return [form for form in collector.forms if form.action == action]


def _one_form(html: str, action: str) -> ParsedForm:
    matching = _forms(html, action)
    assert len(matching) == 1
    return matching[0]


def _rendered_bulk_action_fields(
    html: str,
    action_url: str,
    *,
    expected_lock_version: int,
    asset_ids: tuple[UUID, ...],
    action: str,
) -> dict[str, str | list[str]]:
    form = _one_form(html, action_url)
    assert _FORM_KEY.fullmatch(form.fields["idempotency_key"])
    assert form.fields["expected_lock_version"] == str(expected_lock_version)
    return {
        **form.fields,
        "asset_id": [str(asset_id) for asset_id in asset_ids],
        "action": action,
    }


async def _release_id(context: ReviewApiContext) -> UUID:
    database = Database(context.settings.database_url)
    try:
        async with database.sessions() as session:
            release_id = await session.scalar(select(Release.id))
            assert release_id is not None
            return release_id
    finally:
        await database.dispose()


async def _set_release_final_set_goal(
    context: ReviewApiContext,
    *,
    desired_accepted_count: int,
) -> None:
    database = Database(context.settings.database_url)
    try:
        async with database.sessions() as session:
            await session.execute(
                update(Release).values(desired_accepted_count=desired_accepted_count)
            )
            await session.commit()
    finally:
        await database.dispose()


async def _create_task(
    context: ReviewApiContext,
    *,
    role: AdminRole = AdminRole.OWNER,
) -> UUID:
    database = Database(context.settings.database_url)
    try:
        async with database.sessions() as session:
            await session.execute(
                update(Asset).values(available_at=datetime.now(UTC) - timedelta(minutes=1))
            )
            result = await create_review_task(
                session,
                scoring_run_id=context.scoring_run_id,
                created_by_user_id=context.users[role].id,
                idempotency_key=f"dashboard-seed-{role.value}",
            )
            return result.task_id
    finally:
        await database.dispose()


async def _advance_release_without_a_ranking(context: ReviewApiContext) -> None:
    database = Database(context.settings.database_url)
    try:
        async with database.sessions() as session:
            release = await session.scalar(select(Release))
            assert release is not None
            session.add(
                ReleaseVersion(
                    release_id=release.id,
                    version_no=2,
                    specification={"schema_version": 2},
                    specification_sha256="f" * 64,
                    created_by="test",
                    created_at=datetime.now(UTC),
                )
            )
            release.current_version_no = 2
            await session.commit()
    finally:
        await database.dispose()


async def _review_state_and_actor(
    context: ReviewApiContext,
    *,
    task_id: UUID,
    asset_id: UUID | None = None,
) -> tuple[ReviewTaskState, UUID | None]:
    database = Database(context.settings.database_url)
    try:
        async with database.sessions() as session:
            task = await session.get(ReviewTask, task_id)
            assert task is not None
            actor = None
            if asset_id is not None:
                actor = await session.scalar(
                    select(ReviewDecision.decided_by_user_id)
                    .where(
                        ReviewDecision.review_task_id == task_id,
                        ReviewDecision.asset_id == asset_id,
                    )
                    .order_by(ReviewDecision.revision.desc())
                    .limit(1)
                )
            return task.state, actor
    finally:
        await database.dispose()


async def _single_task_identity(
    context: ReviewApiContext,
) -> tuple[int, UUID | None, UUID | None]:
    database = Database(context.settings.database_url)
    try:
        async with database.sessions() as session:
            tasks = list((await session.scalars(select(ReviewTask))).all())
            if len(tasks) != 1:
                return len(tasks), None, None
            return (
                1,
                tasks[0].scoring_run_id,
                tasks[0].created_by_user_id,
            )
    finally:
        await database.dispose()


async def _review_decisions(
    context: ReviewApiContext,
) -> tuple[ReviewDecision, ...]:
    database = Database(context.settings.database_url)
    try:
        async with database.sessions() as session:
            return tuple(
                (
                    await session.scalars(
                        select(ReviewDecision).order_by(
                            ReviewDecision.asset_id,
                            ReviewDecision.revision,
                        )
                    )
                ).all()
            )
    finally:
        await database.dispose()


async def _x_selected_assets(
    context: ReviewApiContext,
    *,
    task_id: UUID,
) -> tuple[UUID, ...]:
    database = Database(context.settings.database_url)
    try:
        async with database.sessions() as session:
            return tuple(
                (
                    await session.scalars(
                        select(ReviewXSelection.asset_id)
                        .where(ReviewXSelection.review_task_id == task_id)
                        .order_by(ReviewXSelection.selected_at)
                    )
                ).all()
            )
    finally:
        await database.dispose()


def _assert_safe_error(body: str) -> None:
    assert "private-secret" not in body
    assert "private-review-api-bucket" not in body
    assert "private-version" not in body
    assert "do-not-reflect-this-value" not in body


def test_csp_allows_http_images_only_in_local_and_test() -> None:
    test_sources = (
        content_security_policy(Environment.TEST)
        .split("img-src ", maxsplit=1)[1]
        .split(";", maxsplit=1)[0]
        .split()
    )
    production_sources = (
        content_security_policy(Environment.PRODUCTION)
        .split("img-src ", maxsplit=1)[1]
        .split(";", maxsplit=1)[0]
        .split()
    )
    assert test_sources == ["'self'", "https:", "blob:", "http:"]
    assert production_sources == ["'self'", "https:", "blob:"]


def test_csp_allows_dashboard_to_fetch_clean_asset_copies() -> None:
    default_connect_sources = (
        content_security_policy(Environment.PRODUCTION)
        .split("connect-src ", maxsplit=1)[1]
        .split(";", maxsplit=1)[0]
        .split()
    )
    test_connect_sources = (
        content_security_policy(
            Environment.TEST,
            asset_connect_source="http://assets.test:9000",
        )
        .split("connect-src ", maxsplit=1)[1]
        .split(";", maxsplit=1)[0]
        .split()
    )
    production_connect_sources = (
        content_security_policy(
            Environment.PRODUCTION,
            asset_connect_source="https://private-assets.s3.eu-central-1.amazonaws.com",
        )
        .split("connect-src ", maxsplit=1)[1]
        .split(";", maxsplit=1)[0]
        .split()
    )
    assert default_connect_sources == ["'self'"]
    assert test_connect_sources == ["'self'", "http://assets.test:9000"]
    assert production_connect_sources == [
        "'self'",
        "https://private-assets.s3.eu-central-1.amazonaws.com",
    ]


def test_csp_allows_signed_asset_origin_for_recent_video_playback() -> None:
    media_sources = (
        content_security_policy(
            Environment.PRODUCTION,
            asset_connect_source="https://private-assets.s3.eu-central-1.amazonaws.com",
        )
        .split("media-src ", maxsplit=1)[1]
        .split(";", maxsplit=1)[0]
        .split()
    )
    assert media_sources == [
        "'self'",
        "https://private-assets.s3.eu-central-1.amazonaws.com",
    ]


def test_csp_allows_dashboard_to_post_to_exact_model_artifact_origin() -> None:
    connect_sources = (
        content_security_policy(
            Environment.PRODUCTION,
            asset_connect_source="https://private-assets.s3.eu-central-1.amazonaws.com",
            model_artifact_connect_source=("https://private-models.s3.eu-central-1.amazonaws.com"),
        )
        .split("connect-src ", maxsplit=1)[1]
        .split(";", maxsplit=1)[0]
        .split()
    )
    assert connect_sources == [
        "'self'",
        "https://private-assets.s3.eu-central-1.amazonaws.com",
        "https://private-models.s3.eu-central-1.amazonaws.com",
    ]


def test_asset_connection_source_is_restricted_to_the_configured_origin(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path / "csp-origin.sqlite3").model_copy(
        update={
            "storage_enabled": True,
            "storage_bucket": "private-assets",
            "storage_region": "eu-central-1",
        }
    )
    assert asset_connection_source(settings) == (
        "https://private-assets.s3.eu-central-1.amazonaws.com"
    )

    custom_endpoint = settings.model_copy(
        update={"storage_endpoint_url": "https://objects.example.test:9443/private"}
    )
    assert asset_connection_source(custom_endpoint) == "https://objects.example.test:9443"


def test_model_artifact_connection_source_is_restricted_to_configured_origin(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path / "model-csp-origin.sqlite3").model_copy(
        update={
            "salad_worker_artifact_bucket": SecretStr("private-models"),
            "salad_worker_artifact_region": SecretStr("eu-central-1"),
        }
    )
    assert model_artifact_connection_source(settings) == (
        "https://private-models.s3.eu-central-1.amazonaws.com"
    )

    custom_endpoint = settings.model_copy(
        update={
            "salad_worker_artifact_endpoint_url": SecretStr(
                "https://models.example.test:9443/private"
            )
        }
    )
    assert model_artifact_connection_source(custom_endpoint) == ("https://models.example.test:9443")


@pytest.mark.parametrize(
    ("role", "allowed"),
    [
        (AdminRole.OWNER, True),
        (AdminRole.REVIEWER, True),
        (AdminRole.ADMIN, False),
        (AdminRole.PUBLISHER, False),
    ],
)
def test_browser_review_detail_is_owner_or_reviewer_only(
    tmp_path: Path,
    role: AdminRole,
    allowed: bool,
) -> None:
    context = asyncio.run(_seed_review_api(_settings(tmp_path / f"browser-role-{role.value}.db")))
    task_id = asyncio.run(_create_task(context))
    app = create_app(context.settings)

    store = SameOriginReviewStore()
    with TestClient(
        app,
        base_url=ORIGIN,
        client=("192.0.2.90", 50000),
    ) as client:
        app.state.object_store = store
        _login(client, context.settings, context.users[role])
        detail = client.get(f"/dashboard/review-tasks/{task_id}")
        mutation = client.post(
            f"/dashboard/review-tasks/{task_id}:cancel",
            data={},
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )

    if allowed:
        assert detail.status_code == 200
        assert store.download_calls == 0
        assert "/previews/" in detail.text
        assert "/view" in detail.text
        assert "/download" in detail.text
        assert "/private-review/" not in detail.text
        assert mutation.status_code == 415
        assert "submitted form type is not supported" in mutation.text
    else:
        assert detail.status_code == 403
        assert detail.json() == {"detail": "permission denied"}
        assert mutation.status_code == 403
        assert mutation.json() == {"detail": "permission denied"}
        assert store.download_calls == 0
        assert asyncio.run(_review_state_and_actor(context, task_id=task_id)) == (
            ReviewTaskState.OPEN,
            None,
        )


def test_release_auto_bootstrap_is_bounded_idempotent_and_renders_unified_review(
    tmp_path: Path,
) -> None:
    context = asyncio.run(_seed_review_api(_settings(tmp_path / "browser-forms.db")))
    release_id = asyncio.run(_release_id(context))
    app = create_app(context.settings)
    action = f"/dashboard/releases/{release_id}/review-tasks"

    with TestClient(
        app,
        base_url=ORIGIN,
        client=("192.0.2.91", 50000),
    ) as client:
        app.state.object_store = SameOriginReviewStore()
        csrf = _login(
            client,
            context.settings,
            context.users[AdminRole.REVIEWER],
        )
        first_page = client.get(f"/dashboard/releases/{release_id}")
        second_page = client.get(f"/dashboard/releases/{release_id}")
        first_form = _one_form(first_page.text, action)
        second_form = _one_form(second_page.text, action)

        assert "data-review-bootstrap" in first_page.text
        assert "data-review-workspace" not in first_page.text
        assert "Start ranked review" not in first_page.text
        assert "Open ranked review" not in first_page.text
        assert "Continue review" not in first_page.text
        assert first_form.fields["csrf_token"] == csrf
        assert first_form.fields["idempotency_key"] == second_form.fields["idempotency_key"]
        assert _FORM_KEY.fullmatch(first_form.fields["idempotency_key"])

        missing_origin = client.post(
            action,
            data=first_form.fields,
            follow_redirects=False,
        )
        wrong_hidden_csrf = client.post(
            action,
            data={**first_form.fields, "csrf_token": "wrong-hidden-token"},
            headers={**_FORM_HEADERS, "X-CSRF-Token": csrf},
            follow_redirects=False,
        )
        malformed = client.post(
            action,
            content=(f"csrf_token=%ZZ&idempotency_key={first_form.fields['idempotency_key']}"),
            headers={
                **_FORM_HEADERS,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            follow_redirects=False,
        )
        duplicate_body = urlencode(
            [
                ("csrf_token", first_form.fields["csrf_token"]),
                ("csrf_token", first_form.fields["csrf_token"]),
                ("idempotency_key", first_form.fields["idempotency_key"]),
            ]
        )
        duplicate = client.post(
            action,
            content=duplicate_body,
            headers={
                **_FORM_HEADERS,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            follow_redirects=False,
        )
        oversized = client.post(
            action,
            content=b"x" * (64 * 1024 + 1),
            headers={
                **_FORM_HEADERS,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            follow_redirects=False,
        )
        unsupported = client.post(
            action,
            content=b"{}",
            headers={**_FORM_HEADERS, "Content-Type": "application/json"},
            follow_redirects=False,
        )
        created = client.post(
            action,
            data=first_form.fields,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        replay = client.post(
            action,
            data=first_form.fields,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        canonical = client.get(f"/dashboard/releases/{release_id}")

    assert missing_origin.status_code == 403
    assert wrong_hidden_csrf.status_code == 403
    assert malformed.status_code == 400
    assert duplicate.status_code == 400
    assert oversized.status_code == 413
    assert unsupported.status_code == 415
    for response in (
        missing_origin,
        wrong_hidden_csrf,
        malformed,
        duplicate,
        oversized,
        unsupported,
    ):
        _assert_safe_error(response.text)
    assert created.status_code == 303
    assert replay.status_code == 303
    assert created.headers["location"] == f"/dashboard/releases/{release_id}"
    assert replay.headers["location"] == created.headers["location"]
    assert canonical.status_code == 200
    assert "data-review-workspace" in canonical.text
    assert 'data-review-task-id="' in canonical.text
    assert "everything starts kept" in canonical.text
    assert "Start ranked review" not in canonical.text
    assert "Open ranked review" not in canonical.text
    assert "Continue review" not in canonical.text
    assert 'data-decision="hold"' not in canonical.text
    assert "Hold selected" not in canonical.text
    assert "data-anatomy-feedback-form" not in canonical.text
    assert canonical.text.count('data-decision="reject"') == len(context.asset_ids)
    assert asyncio.run(_single_task_identity(context)) == (
        1,
        context.scoring_run_id,
        context.users[AdminRole.REVIEWER].id,
    )
    default_decisions = asyncio.run(_review_decisions(context))
    assert len(default_decisions) == len(context.asset_ids)
    assert all(row.revision == 1 for row in default_decisions)
    assert all(row.decision == ReviewDecisionValue.ACCEPT for row in default_decisions)
    assert all(row.reason_code == "sorting_default_accept" for row in default_decisions)
    assert all(
        row.decided_by_user_id == context.users[AdminRole.REVIEWER].id for row in default_decisions
    )


def test_browser_review_inspections_require_csrf_and_union_retried_batches(
    tmp_path: Path,
) -> None:
    context = asyncio.run(_seed_review_api(_settings(tmp_path / "browser-inspections.db")))
    task_id = asyncio.run(_create_task(context))
    app = create_app(context.settings)
    action = f"/dashboard/review-tasks/{task_id}/inspections"

    with TestClient(
        app,
        base_url=ORIGIN,
        client=("192.0.2.92", 50000),
    ) as client:
        app.state.object_store = SameOriginReviewStore()
        csrf = _login(client, context.settings, context.users[AdminRole.OWNER])
        detail = client.get(f"/dashboard/review-tasks/{task_id}")
        assert detail.status_code == 200
        form = _one_form(detail.text, action)
        assert form.action.startswith("/")
        assert "://" not in form.action
        assert form.fields["csrf_token"] == csrf
        assert _FORM_KEY.fullmatch(form.fields["idempotency_key"])

        def body(asset_ids: tuple[UUID, ...], *, token: str | None = None) -> str:
            return urlencode(
                [
                    ("csrf_token", form.fields["csrf_token"]),
                    ("idempotency_key", token or form.fields["idempotency_key"]),
                    *(("asset_id", str(asset_id)) for asset_id in asset_ids),
                ]
            )

        form_headers = {
            **_FORM_HEADERS,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        missing_origin = client.post(
            action,
            content=body((context.asset_ids[0],)),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        wrong_csrf = client.post(
            action,
            content=body((context.asset_ids[0],)).replace(csrf, "wrong-hidden-token"),
            headers={**form_headers, "X-CSRF-Token": csrf},
        )
        invalid_token = client.post(
            action,
            content=body((context.asset_ids[0],), token=f"web-review-{'0' * 64}"),
            headers=form_headers,
        )
        duplicate_asset = client.post(
            action,
            content=body((context.asset_ids[0], context.asset_ids[0])),
            headers=form_headers,
        )
        first = client.post(
            action,
            content=body((context.asset_ids[0],)),
            headers=form_headers,
        )
        overlap = client.post(
            action,
            content=body(context.asset_ids),
            headers=form_headers,
        )
        repeated = client.post(
            action,
            content=body(context.asset_ids),
            headers=form_headers,
        )

    assert missing_origin.status_code == 403
    assert wrong_csrf.status_code == 403
    assert invalid_token.status_code == 400
    assert duplicate_asset.status_code == 400
    assert first.status_code == 200
    assert first.json() == {
        "ok": True,
        "inspected_asset_ids": [str(context.asset_ids[0])],
        "created_count": 1,
    }
    assert overlap.status_code == 200
    assert overlap.json()["created_count"] == 1
    assert repeated.status_code == 200
    assert repeated.json()["created_count"] == 0
    lock_version, count, inspected_ids = asyncio.run(
        _review_inspection_state(context.settings, task_id=task_id)
    )
    assert lock_version == 1
    assert count == 2
    assert set(inspected_ids) == set(context.asset_ids)


def test_review_detail_reads_its_exact_run_after_release_advances(
    tmp_path: Path,
) -> None:
    context = asyncio.run(_seed_review_api(_settings(tmp_path / "browser-exact-run.db")))
    task_id = asyncio.run(_create_task(context))
    asyncio.run(_advance_release_without_a_ranking(context))
    app = create_app(context.settings)

    with TestClient(
        app,
        base_url=ORIGIN,
        client=("192.0.2.94", 50000),
    ) as client:
        app.state.object_store = SameOriginReviewStore()
        _login(
            client,
            context.settings,
            context.users[AdminRole.REVIEWER],
        )
        page = client.get(f"/dashboard/review-tasks/{task_id}")

    assert page.status_code == 200
    assert "Frozen release version 1" in page.text
    assert str(context.asset_ids[0]) in page.text
    assert str(context.asset_ids[1]) in page.text


def test_review_detail_resolves_anatomy_threshold_through_activation_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = asyncio.run(_seed_review_api(_settings(tmp_path / "browser-threshold-guard.db")))
    task_id = asyncio.run(_create_task(context))
    calls: list[str | None] = []

    async def guarded_threshold(
        _session: object,
        *,
        settings: object,
        profile_sha256: str | None,
    ) -> int:
        calls.append(profile_sha256)
        return context.settings.semantic_anatomy_severe_confidence_micros

    monkeypatch.setattr(dashboard_routes, "_effective_semantic_threshold", guarded_threshold)
    app = create_app(context.settings)

    with TestClient(
        app,
        base_url=ORIGIN,
        client=("192.0.2.93", 50000),
    ) as client:
        app.state.object_store = SameOriginReviewStore()
        _login(client, context.settings, context.users[AdminRole.OWNER])
        page = client.get(f"/dashboard/review-tasks/{task_id}")

    assert page.status_code == 200
    assert calls == [None]


def test_owner_selects_and_removes_specific_x_image_from_review_dashboard(
    tmp_path: Path,
) -> None:
    context = asyncio.run(_seed_review_api(_settings(tmp_path / "browser-x-selection.db")))
    task_id = asyncio.run(_create_task(context))
    app = create_app(context.settings)
    detail_action = f"/dashboard/review-tasks/{task_id}"
    x_action = f"{detail_action}/x-selections"

    with TestClient(
        app,
        base_url=ORIGIN,
        client=("192.0.2.95", 50000),
    ) as client:
        app.state.object_store = SameOriginReviewStore()
        _login(client, context.settings, context.users[AdminRole.OWNER])
        page = client.get(detail_action)
        x_forms = _forms(page.text, x_action)
        assert len(x_forms) == 2
        assert {form.fields["selected"] for form in x_forms} == {"true"}

        selected = client.post(
            x_action,
            data=x_forms[0].fields,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        select_replay = client.post(
            x_action,
            data=x_forms[0].fields,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        updated = client.get(detail_action)
        remove_form = _forms(updated.text, x_action)[0]
        assert remove_form.fields["selected"] == "false"
        removed = client.post(
            x_action,
            data=remove_form.fields,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        final_page = client.get(detail_action)

    assert selected.status_code == 303
    assert select_replay.status_code == 303
    assert "Selected for X</dt><dd>1 / 4" in updated.text
    assert removed.status_code == 303
    assert "Selected for X</dt><dd>0 / 4" in final_page.text
    assert asyncio.run(_x_selected_assets(context, task_id=task_id)) == ()


def test_owner_can_choose_x_images_after_review_completion(
    tmp_path: Path,
) -> None:
    context = asyncio.run(_seed_review_api(_settings(tmp_path / "browser-late-x-selection.db")))
    task_id = asyncio.run(_create_task(context))
    app = create_app(context.settings)
    detail_action = f"/dashboard/review-tasks/{task_id}"
    decision_action = f"{detail_action}/decisions"
    complete_action = f"{detail_action}:complete"
    x_action = f"{detail_action}/x-selections"

    with TestClient(
        app,
        base_url=ORIGIN,
        client=("192.0.2.95", 50001),
    ) as client:
        app.state.object_store = SameOriginReviewStore()
        _login(client, context.settings, context.users[AdminRole.OWNER])
        open_page = client.get(detail_action)
        accepted = client.post(
            decision_action,
            data={
                **_forms(open_page.text, decision_action)[0].fields,
                "decision": "accept",
            },
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        assert accepted.status_code == 303
        ready_page = client.get(detail_action)
        completed = client.post(
            complete_action,
            data=_one_form(ready_page.text, complete_action).fields,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        completed_page = client.get(detail_action)
        completed_x_forms = _forms(completed_page.text, x_action)
        selected = client.post(
            x_action,
            data=completed_x_forms[0].fields,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        selected_page = client.get(detail_action)

    assert completed.status_code == 303
    assert completed_page.status_code == 200
    assert "The finished-set contents are read-only" in completed_page.text
    assert "You can still choose up to four finished-set images for X" in completed_page.text
    assert len(completed_x_forms) == 1
    assert completed_x_forms[0].fields["selected"] == "true"
    assert selected.status_code == 303
    assert "Selected for X</dt><dd>1 / 4" in selected_page.text
    assert asyncio.run(_review_state_and_actor(context, task_id=task_id))[0] == (
        ReviewTaskState.COMPLETED
    )
    assert asyncio.run(_x_selected_assets(context, task_id=task_id)) == (context.asset_ids[0],)


def test_review_dashboard_exposes_progressive_bulk_controls(tmp_path: Path) -> None:
    context = asyncio.run(_seed_review_api(_settings(tmp_path / "browser-bulk-ui.db")))
    task_id = asyncio.run(_create_task(context))
    app = create_app(context.settings)
    detail_action = f"/dashboard/review-tasks/{task_id}"
    bulk_action = f"{detail_action}/bulk-actions"

    with TestClient(
        app,
        base_url=ORIGIN,
        client=("192.0.2.96", 50000),
    ) as client:
        app.state.object_store = SameOriginReviewStore()
        _login(client, context.settings, context.users[AdminRole.OWNER])
        page = client.get(detail_action)
        patch = client.get(detail_action, headers={"X-Review-Patch": "1"})

    assert patch.status_code == page.status_code == 200
    assert patch.text.count("data-review-deferred") == len(context.asset_ids)
    assert patch.text.count("data-review-prototype=") == 1
    assert patch.text.count('form="bulk-action-form"') == len(context.asset_ids)
    assert "data-reuse-in-new-set" in patch.text
    for asset_id in context.asset_ids:
        assert f'id="asset-{asset_id}"' in patch.text
    assert "data-review-deferred" not in page.text
    assert page.text.count("data-reuse-in-new-set") == len(context.asset_ids)
    bulk_form = _one_form(page.text, bulk_action)
    assert _FORM_KEY.fullmatch(bulk_form.fields["idempotency_key"])
    assert bulk_form.fields["expected_lock_version"] == "1"
    assert page.text.count('form="bulk-action-form"') == len(context.asset_ids)
    assert "Restore selected" in page.text
    assert "Reject selected" in page.text
    assert "Hold selected" not in page.text
    assert 'data-decision="hold"' not in page.text
    assert "Add to X" in page.text
    assert "Remove from X" in page.text
    assert "data-review-asset" in page.text
    assert "data-review-batch" in page.text
    assert page.text.count("data-batch-name=") == len(context.asset_ids)
    assert 'data-x-selected-count="0"' in page.text
    assert 'data-x-capacity="4"' in page.text
    assert "data-bulk-selection-status" in page.text


def test_owner_can_expand_open_review_to_every_ranked_image(tmp_path: Path) -> None:
    context = asyncio.run(_seed_review_api(_settings(tmp_path / "browser-expand-target.db")))
    asyncio.run(_set_release_final_set_goal(context, desired_accepted_count=1))
    release_id = asyncio.run(_release_id(context))
    task_id = asyncio.run(_create_task(context))
    app = create_app(context.settings)
    detail_action = f"/dashboard/review-tasks/{task_id}"
    expand_action = f"{detail_action}:expand-target"

    with TestClient(
        app,
        base_url=ORIGIN,
        client=("192.0.2.97", 50001),
    ) as client:
        app.state.object_store = SameOriginReviewStore()
        _login(client, context.settings, context.users[AdminRole.OWNER])
        open_page = client.get(detail_action)
        expand_form = _one_form(open_page.text, expand_action)
        expanded = client.post(
            expand_action,
            data=expand_form.fields,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        updated_page = client.get(detail_action)
        summary = client.get(f"/api/v1/review-tasks/{task_id}")

    assert expanded.status_code == 303
    assert expanded.headers["location"] == f"/dashboard/releases/{release_id}"
    assert "Allow all" not in updated_page.text
    assert _forms(updated_page.text, expand_action) == []
    assert summary.status_code == 200
    assert summary.json()["desired_accepted_count"] == len(context.asset_ids)


def test_review_dashboard_can_complete_a_nonempty_subset_below_goal(tmp_path: Path) -> None:
    context = asyncio.run(_seed_review_api(_settings(tmp_path / "browser-subset-ui.db")))
    asyncio.run(_set_release_final_set_goal(context, desired_accepted_count=2))
    task_id = asyncio.run(_create_task(context))
    app = create_app(context.settings)
    detail_action = f"/dashboard/review-tasks/{task_id}"
    decision_action = f"{detail_action}/decisions"
    complete_action = f"{detail_action}:complete"

    with TestClient(
        app,
        base_url=ORIGIN,
        client=("192.0.2.98", 50000),
    ) as client:
        app.state.object_store = SameOriginReviewStore()
        _login(client, context.settings, context.users[AdminRole.REVIEWER])
        empty_page = client.get(detail_action)
        empty_button = re.search(
            r"<button(?P<attributes>[^>]*)>\s*Finish set with 0\s+images\s*</button>",
            empty_page.text,
            re.DOTALL,
        )
        assert empty_button is not None
        assert "disabled" in empty_button.group("attributes")

        decision_form = _forms(empty_page.text, decision_action)[0]
        accepted = client.post(
            decision_action,
            data={
                **decision_form.fields,
                "decision": "accept",
                "reason_code": "manual_qc_pass",
                "note": "Curated final-set selection.",
            },
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        subset_page = client.get(detail_action)
        complete_form = _one_form(subset_page.text, complete_action)
        completed = client.post(
            complete_action,
            data={
                **complete_form.fields,
                "inspected_asset_id": [str(asset_id) for asset_id in context.asset_ids],
            },
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )

    assert accepted.status_code == 303
    subset_button = re.search(
        r"<button(?P<attributes>[^>]*)>\s*Finish set with 1\s+image\s*</button>",
        subset_page.text,
        re.DOTALL,
    )
    assert subset_button is not None
    assert "disabled" not in subset_button.group("attributes")
    assert "1 optional slot" in subset_page.text
    assert completed.status_code == 303
    _, inspection_count, inspected_ids = asyncio.run(
        _review_inspection_state(context.settings, task_id=task_id)
    )
    assert inspection_count == len(context.asset_ids)
    assert set(inspected_ids) == set(context.asset_ids)


def test_browser_bulk_review_action_applies_repeated_selected_assets(tmp_path: Path) -> None:
    context = asyncio.run(_seed_review_api(_settings(tmp_path / "browser-bulk-submit.db")))
    release_id = asyncio.run(_release_id(context))
    task_id = asyncio.run(_create_task(context))
    app = create_app(context.settings)
    detail_action = f"/dashboard/review-tasks/{task_id}"
    bulk_action = f"{detail_action}/bulk-actions"

    with TestClient(
        app,
        base_url=ORIGIN,
        client=("192.0.2.97", 50000),
    ) as client:
        app.state.object_store = SameOriginReviewStore()
        _login(client, context.settings, context.users[AdminRole.OWNER])
        page = client.get(detail_action)
        bulk_form = _one_form(page.text, bulk_action)
        form_data: dict[str, str | list[str]] = {
            **bulk_form.fields,
            "asset_id": [str(asset_id) for asset_id in context.asset_ids],
            "action": "reject",
            "reason_code": "manual_reject",
            "note": "Excluded from the set; immutable raw masters retained.",
        }
        rejected = client.post(
            bulk_action,
            data=form_data,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        replay = client.post(
            bulk_action,
            data=form_data,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        summary = client.get(f"/api/v1/review-tasks/{task_id}")

    assert rejected.status_code == 303
    assert replay.status_code == 303
    assert rejected.headers["location"] == f"/dashboard/releases/{release_id}"
    assert summary.status_code == 200
    assert summary.json()["rejected_count"] == len(context.asset_ids)
    assert summary.json()["lock_version"] == 2


def test_browser_bulk_form_supports_multi_accept_and_mixed_x_add_remove_atomically(
    tmp_path: Path,
) -> None:
    context = asyncio.run(_seed_review_api(_settings(tmp_path / "browser-bulk-x.db")))
    asyncio.run(
        _set_release_final_set_goal(
            context,
            desired_accepted_count=len(context.asset_ids),
        )
    )
    task_id = asyncio.run(_create_task(context))
    app = create_app(context.settings)
    detail_action = f"/dashboard/review-tasks/{task_id}"
    bulk_action = f"{detail_action}/bulk-actions"
    first, second = context.asset_ids

    with TestClient(
        app,
        base_url=ORIGIN,
        client=("192.0.2.99", 50000),
    ) as client:
        app.state.object_store = SameOriginReviewStore()
        _login(client, context.settings, context.users[AdminRole.OWNER])

        page = client.get(detail_action)
        accepted = client.post(
            bulk_action,
            data=_rendered_bulk_action_fields(
                page.text,
                bulk_action,
                expected_lock_version=1,
                asset_ids=(first, second),
                action="accept",
            ),
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        accepted_summary = client.get(f"/api/v1/review-tasks/{task_id}")

        page = client.get(detail_action)
        seeded_x = client.post(
            bulk_action,
            data=_rendered_bulk_action_fields(
                page.text,
                bulk_action,
                expected_lock_version=2,
                asset_ids=(first,),
                action="x_add",
            ),
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        seeded_x_summary = client.get(f"/api/v1/review-tasks/{task_id}")

        page = client.get(detail_action)
        mixed_x_add = client.post(
            bulk_action,
            data=_rendered_bulk_action_fields(
                page.text,
                bulk_action,
                expected_lock_version=3,
                asset_ids=(first, second),
                action="x_add",
            ),
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        mixed_x_add_summary = client.get(f"/api/v1/review-tasks/{task_id}")

        page = client.get(detail_action)
        seeded_x_remove = client.post(
            bulk_action,
            data=_rendered_bulk_action_fields(
                page.text,
                bulk_action,
                expected_lock_version=4,
                asset_ids=(first,),
                action="x_remove",
            ),
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        seeded_x_remove_summary = client.get(f"/api/v1/review-tasks/{task_id}")

        page = client.get(detail_action)
        mixed_x_remove = client.post(
            bulk_action,
            data=_rendered_bulk_action_fields(
                page.text,
                bulk_action,
                expected_lock_version=5,
                asset_ids=(first, second),
                action="x_remove",
            ),
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        mixed_x_remove_summary = client.get(f"/api/v1/review-tasks/{task_id}")

        page = client.get(detail_action)
        invalid_member = UUID("20000000-0000-4000-8000-000000000099")
        invalid_batch = client.post(
            bulk_action,
            data=_rendered_bulk_action_fields(
                page.text,
                bulk_action,
                expected_lock_version=6,
                asset_ids=(first, invalid_member),
                action="x_add",
            ),
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        after_invalid_summary = client.get(f"/api/v1/review-tasks/{task_id}")

    assert accepted.status_code == 303
    assert accepted_summary.status_code == 200
    assert accepted_summary.json()["lock_version"] == 2
    assert accepted_summary.json()["accepted_count"] == 2
    assert {asset["decision"] for asset in accepted_summary.json()["assets"]} == {
        ReviewDecisionValue.ACCEPT.value
    }
    assert {asset["revision"] for asset in accepted_summary.json()["assets"]} == {1}

    assert seeded_x.status_code == 303
    assert seeded_x_summary.json()["lock_version"] == 3
    assert seeded_x_summary.json()["x_selected_count"] == 1
    assert {
        UUID(asset["asset_id"])
        for asset in seeded_x_summary.json()["assets"]
        if asset["selected_for_x"]
    } == {first}

    assert mixed_x_add.status_code == 303
    assert mixed_x_add_summary.json()["lock_version"] == 4
    assert mixed_x_add_summary.json()["x_selected_count"] == 2
    assert {
        UUID(asset["asset_id"])
        for asset in mixed_x_add_summary.json()["assets"]
        if asset["selected_for_x"]
    } == {first, second}

    assert seeded_x_remove.status_code == 303
    assert seeded_x_remove_summary.json()["lock_version"] == 5
    assert seeded_x_remove_summary.json()["x_selected_count"] == 1
    assert {
        UUID(asset["asset_id"])
        for asset in seeded_x_remove_summary.json()["assets"]
        if asset["selected_for_x"]
    } == {second}

    assert mixed_x_remove.status_code == 303
    assert mixed_x_remove_summary.json()["lock_version"] == 6
    assert mixed_x_remove_summary.json()["x_selected_count"] == 0
    assert not any(asset["selected_for_x"] for asset in mixed_x_remove_summary.json()["assets"])

    assert invalid_batch.status_code == 404
    assert after_invalid_summary.status_code == 200
    assert after_invalid_summary.json()["lock_version"] == 6
    assert after_invalid_summary.json()["accepted_count"] == 2
    assert after_invalid_summary.json()["x_selected_count"] == 0
    assert not any(asset["selected_for_x"] for asset in after_invalid_summary.json()["assets"])


def test_browser_review_decisions_lock_replay_actor_and_exact_completion(
    tmp_path: Path,
) -> None:
    context = asyncio.run(_seed_review_api(_settings(tmp_path / "browser-workflow.db")))
    release_id = asyncio.run(_release_id(context))
    task_id = asyncio.run(_create_task(context))
    app = create_app(context.settings)
    detail_action = f"/dashboard/review-tasks/{task_id}"
    decision_action = f"{detail_action}/decisions"
    complete_action = f"{detail_action}:complete"

    with TestClient(
        app,
        base_url=ORIGIN,
        client=("192.0.2.92", 50000),
    ) as client:
        app.state.object_store = SameOriginReviewStore()
        _login(
            client,
            context.settings,
            context.users[AdminRole.REVIEWER],
        )
        page = client.get(detail_action)

        assert page.status_code == 200
        assert "form-action 'self'" in page.headers["content-security-policy"]
        assert "script-src 'self'" in page.headers["content-security-policy"]
        assert '<script src="/static/dashboard.js" defer></script>' in page.text
        assert '<link rel="stylesheet" href="/static/dashboard_ux.css">' in page.text
        assert '<script src="/static/asset_viewer.js" defer></script>' in page.text
        image_sources = re.findall(r'<img[^>]+src="([^"]+)"', page.text)
        assert image_sources
        assert all(
            source.startswith("/dashboard/assets/")
            and "/previews/" in source
            and source.endswith(".jpg")
            for source in image_sources
        )

        decision_forms = _forms(page.text, decision_action)
        assert len(decision_forms) == 2
        assert {form.fields["expected_lock_version"] for form in decision_forms} == {"1"}
        first = {
            **decision_forms[0].fields,
            "decision": "accept",
            "reason_code": "manual_qc_pass",
            "note": "Accepted after full-resolution review.",
        }
        second_stale = {
            **decision_forms[1].fields,
            "decision": "reject",
            "reason_code": "manual_reject",
            "note": "",
        }
        early_complete_form = _one_form(page.text, complete_action)
        early_complete = client.post(
            complete_action,
            data=early_complete_form.fields,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        extra_actor = client.post(
            decision_action,
            data={
                **first,
                "decided_by_user_id": str(context.users[AdminRole.OWNER].id),
                "note": "do-not-reflect-this-value",
            },
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        invalid_reason = client.post(
            decision_action,
            data={
                **first,
                "reason_code": "NOT A MACHINE CODE",
                "note": "do-not-reflect-this-value",
            },
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        decision = client.post(
            decision_action,
            data=first,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        decision_replay = client.post(
            decision_action,
            data=first,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        stale = client.post(
            decision_action,
            data=second_stale,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        updated_page = client.get(detail_action)
        updated_first = _forms(updated_page.text, decision_action)[0]
        complete_form = _one_form(updated_page.text, complete_action)
        completed = client.post(
            complete_action,
            data=complete_form.fields,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        completed_replay = client.post(
            complete_action,
            data=complete_form.fields,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        final_page = client.get(detail_action)

    assert early_complete.status_code == 409
    assert extra_actor.status_code == 400
    _assert_safe_error(extra_actor.text)
    assert invalid_reason.status_code == 422
    _assert_safe_error(invalid_reason.text)
    assert decision.status_code == 303
    assert decision_replay.status_code == 303
    assert decision.headers["location"] == f"/dashboard/releases/{release_id}"
    assert decision_replay.headers["location"] == f"/dashboard/releases/{release_id}"
    assert stale.status_code == 409
    assert "changed before the form was submitted" in stale.text
    _assert_safe_error(stale.text)
    assert updated_first.fields["expected_lock_version"] == "2"
    assert updated_first.fields["idempotency_key"] != decision_forms[0].fields["idempotency_key"]
    assert "Current decision:" in updated_page.text
    assert "accept" in updated_page.text
    assert completed.status_code == 303
    assert completed_replay.status_code == 303
    assert final_page.status_code == 200
    assert "Review task completed" in final_page.text
    assert _forms(final_page.text, decision_action) == []
    state, actor = asyncio.run(
        _review_state_and_actor(
            context,
            task_id=task_id,
            asset_id=context.asset_ids[0],
        )
    )
    assert state == ReviewTaskState.COMPLETED
    assert actor == context.users[AdminRole.REVIEWER].id


def test_browser_review_cancel_redirects_and_replays(
    tmp_path: Path,
) -> None:
    context = asyncio.run(_seed_review_api(_settings(tmp_path / "browser-cancel.db")))
    release_id = asyncio.run(_release_id(context))
    task_id = asyncio.run(_create_task(context))
    app = create_app(context.settings)
    detail_action = f"/dashboard/review-tasks/{task_id}"
    cancel_action = f"{detail_action}:cancel"

    with TestClient(
        app,
        base_url=ORIGIN,
        client=("192.0.2.93", 50000),
    ) as client:
        app.state.object_store = SameOriginReviewStore()
        _login(
            client,
            context.settings,
            context.users[AdminRole.OWNER],
        )
        page = client.get(detail_action)
        form = _one_form(page.text, cancel_action)
        cancelled = client.post(
            cancel_action,
            data=form.fields,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        replay = client.post(
            cancel_action,
            data=form.fields,
            headers=_FORM_HEADERS,
            follow_redirects=False,
        )
        terminal = client.get(detail_action)

    assert cancelled.status_code == 303
    assert replay.status_code == 303
    assert cancelled.headers["location"] == f"/dashboard/releases/{release_id}"
    assert replay.headers["location"] == f"/dashboard/releases/{release_id}"
    assert "Review task cancelled" in terminal.text
    assert asyncio.run(_review_state_and_actor(context, task_id=task_id)) == (
        ReviewTaskState.CANCELLED,
        None,
    )
