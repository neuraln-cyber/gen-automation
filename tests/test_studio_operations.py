"""Operations must not generate work from a page view or a draft save."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from gen_automation.integrations.salad.models import (
    SaladContainerGroupInstance,
    SaladContainerGroupInstanceState,
)
from gen_automation.services.studio import observe_worker, slow_pull

BASE = "/dashboard/studio"


def test_studio_empty_and_private(client: TestClient) -> None:
    page = client.get(BASE)
    assert page.status_code == 200
    assert "data-ops" in page.text
    assert client.post(BASE + "/activity", json={}).json()["signal"] == "No connected image worker."
    for target in ["statistics", "transfers", "favorites"]:
        assert client.get(BASE + "/" + target).json() == []
    assert client.get(BASE + "/live").json()["rows"] == []
    assert client.post(
        BASE + "/videos", json={"q": "100%", "start": "2026-01-01T00:00:00Z"}
    ).json() == {"items": [], "more": False}
    assert client.post(BASE + "/videos", json={"page": -1}).status_code == 422


def test_studio_private_copy_does_not_replace_or_submit(client: TestClient) -> None:
    path = BASE + "/library"
    draft = {"kind": "draft", "name": "First", "payload": {"title": "Private draft", "batches": []}}
    saved = client.post(path, json=draft)
    assert saved.status_code == 200
    key = saved.json()["id"]
    assert client.post(path, json={**draft, "payload": {}}).status_code == 409
    assert client.get(path).json()["items"] == [dict(id=key, kind="draft", name="First")]
    assert client.get(path + "/" + key).json() == draft["payload"]
    assert client.delete(path + "/" + key).status_code == 200
    assert client.get(path + "/" + key).status_code == 404
    assert client.get(BASE + "/live").json()["rows"] == []


def test_slow_download_requires_sustained_current_instance_observations() -> None:
    now = datetime.now(UTC)
    image = SaladContainerGroupInstance(
        "instance",
        "machine",
        SaladContainerGroupInstanceState.DOWNLOADING,
        now,
        1,
        False,
        False,
        0.12,
    )
    obs = observe_worker(None, (image,), now)
    for elapsed in (60, 120, 479, 480):
        when = now + timedelta(seconds=elapsed)
        obs = observe_worker(obs, (image,), when)
        assert slow_pull(obs, when) == (elapsed == 480)
    assert not slow_pull(obs, when + timedelta(seconds=100))
    for other in (
        replace(image, id="new"),
        replace(image, pulling_progress=0.99),
        replace(image, pulling_progress=None),
        replace(image, pulling_progress=0.65),
        replace(image, state=SaladContainerGroupInstanceState.RUNNING, ready=True),
    ):
        assert not slow_pull(observe_worker(obs, (other,), when), when)
    assert not slow_pull(observe_worker(obs, (), when), when)
    assert not slow_pull(observe_worker(obs, (image, image), when), when)
