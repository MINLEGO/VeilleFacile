import time

import httpx
import pytest
from fastapi.testclient import TestClient

from veillefacile.app import create_app
from veillefacile.errors import QuotaError, UpstreamError
from veillefacile.ingestion import translatable
from veillefacile.settings import Settings

from .conftest import AUTH
from .test_capture import post
from .test_edit import patch
from .test_openrouter import app_with


def translate(client, sid, **kw):
    return client.post(f"/api/sources/{sid}/translation", **kw)


def stored(client, sid):
    return client.get(f"/api/sources/{sid}").json()["translation"]


def wait_for_translation(client, sid):
    for _ in range(100):
        if (t := stored(client, sid)) is not None:
            return t
        time.sleep(0.02)
    raise AssertionError("no translation after 2 s")


@pytest.fixture
def auto(client, settings, fakes):
    """An app with AUTO_TRANSLATE on; depends on `client` for a clean table."""
    with TestClient(create_app(Settings(**{**settings.__dict__, "auto_translate": True}), **fakes),
                    headers=AUTH) as c:
        yield c


def test_translatable_drops_only_the_keywords_section():
    assert translatable("## What it is\na\n## Keywords\nx, y") == "## What it is\na"
    assert translatable("## Keywords\r\nx\r\n## Key points\r\n- b") == "## Key points\r\n- b"
    assert translatable("free text about Keywords") == "free text about Keywords"
    assert translatable("## Keywords\nx") == ""


def test_post_generates_once_and_only_the_detail_exposes_it(client, fakes):
    created = post(client).json()
    sid = created["id"]
    assert "translation" not in created and stored(client, sid) is None
    r = translate(client, sid)
    assert r.status_code == 200 and r.json()["translation"].startswith("FR ")
    assert "## Keywords" not in fakes["llm"].translated[0]
    assert translate(client, sid).json()["translation"] == r.json()["translation"]
    assert len(fakes["llm"].translated) == 1
    assert r.json()["updated_at"] == created["updated_at"]
    assert "translation" not in client.get("/api/sources").json()["results"][0]
    assert "translation" not in patch(client, sid, title="New").json()


def test_translation_is_dropped_only_when_the_summary_changes(client):
    sid = post(client, summary="## What it is\none").json()["id"]
    translate(client, sid)
    patch(client, sid, title="Other", add_keywords=["k"], summary="## What it is\none")
    post(client, summary="## What it is\none")  # same Capture again
    assert stored(client, sid) is not None
    patch(client, sid, summary="## What it is\ntwo")
    assert stored(client, sid) is None
    translate(client, sid)
    post(client, summary="## What it is\nthree")
    assert stored(client, sid) is None


def test_manual_correction(client):
    sid = post(client).json()["id"]
    patch(client, sid, translation="  corrigé  ")
    assert stored(client, sid) == "corrigé"
    patch(client, sid, summary="## What it is\nnew", translation="les deux")
    assert stored(client, sid) == "les deux"
    patch(client, sid, translation="  ")
    assert stored(client, sid) is None


def test_post_errors(client, fakes):
    assert translate(client, 999).status_code == 404
    sid = post(client, summary="## Keywords\nx").json()["id"]
    assert translate(client, sid).status_code == 422
    patch(client, sid, summary="text")
    for error, status in ((UpstreamError("boom"), 502), (QuotaError(5), 503)):
        fakes["llm"].translate_fail = error
        assert translate(client, sid).status_code == status
        assert stored(client, sid) is None


@pytest.mark.parametrize("during,status,expected", [
    ({"summary": "changed"}, 409, None),  # the old summary's translation is not stored
    ({"translation": "à la main"}, 200, "à la main"),  # a manual correction wins
])
def test_edit_during_generation(client, fakes, settings, during, status, expected):
    sid = post(client).json()["id"]
    repo = client.app.state.repo
    fakes["llm"].on_translate = lambda: repo.update(sid, dict(during))
    assert translate(client, sid).status_code == status
    assert stored(client, sid) == expected


def test_read_key_reads_but_cannot_generate(client, settings, fakes):
    sid = post(client).json()["id"]
    translate(client, sid)
    app = create_app(Settings(**{**settings.__dict__, "read_api_key": "ro"}), **fakes)
    with TestClient(app, headers={"Authorization": "Bearer ro"}) as ro:
        assert stored(ro, sid) is not None
        assert translate(ro, sid).status_code == 403


def test_auto_translate_is_off_by_default(client, fakes):
    post(client)
    assert fakes["llm"].translated == []


def test_auto_translate_triggers(auto, fakes):
    llm = fakes["llm"]
    sid = post(auto, summary="## What it is\none").json()["id"]
    assert wait_for_translation(auto, sid).endswith("one")
    patch(auto, sid, title="Only the title")
    patch(auto, sid, summary="## What it is\ntwo")
    assert wait_for_translation(auto, sid).endswith("two") and len(llm.translated) == 2
    patch(auto, sid, summary="## What it is\nthree", translation="à la main")
    assert stored(auto, sid) == "à la main" and len(llm.translated) == 2
    patch(auto, sid, translation="")  # erasing alone must not regenerate
    time.sleep(0.2)
    assert stored(auto, sid) is None and len(llm.translated) == 2


def test_auto_translate_failure_keeps_the_source_and_recapture_retries(auto, fakes, caplog):
    fakes["llm"].translate_fail = QuotaError(5)
    r = post(auto)
    assert r.status_code == 201
    for _ in range(100):
        if "automatic translation" in caplog.text:
            break
        time.sleep(0.02)
    assert "automatic translation" in caplog.text and stored(auto, r.json()["id"]) is None
    fakes["llm"].translate_fail = None
    post(auto)
    assert wait_for_translation(auto, r.json()["id"])


@pytest.mark.parametrize("value,expected", [("true", True), (" TRUE ", True), ("1", False), ("", False)])
def test_auto_translate_env(monkeypatch, value, expected):
    for name, v in {"API_KEY": "k", "DATABASE_URL": "d", "AUTO_TRANSLATE": value}.items():
        monkeypatch.setenv(name, v)
    assert Settings.from_env().auto_translate is expected


@pytest.mark.parametrize("out,status", [
    ("## De quoi il s'agit\nUne chose.", 200),
    ("Une chose.", 502),  # a section is missing
    ("  ", 502),
])
def test_openrouter_translation_is_checked(client, settings, out, status):
    sid = post(client, summary="## What it is\nA thing.\n## Keywords\nx").json()["id"]

    def handler(req):
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": out}}]})

    with app_with(settings, handler) as c:
        assert translate(c, sid).status_code == status
    assert (stored(client, sid) is not None) == (status == 200)
