from __future__ import annotations

import httpx
from pathlib import Path

from preprocessor.store_api import (
    _clear_thread_auth_cache_for_tests,
    _user_error,
    find_event_id_by_slug,
    get_uploaded_photo_ids,
    get_photo_upload_statuses,
    list_admin_events,
    list_events,
    upload_status_has_kind,
    upload_photo,
    upload_bib_tags,
)


def test_list_events() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/events"
        return httpx.Response(200, json=[{"id": 1, "slug": "race-a"}])

    transport = httpx.MockTransport(handler)

    original_client = httpx.Client

    class _Client(httpx.Client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    httpx.Client = _Client  # type: ignore[assignment]
    try:
        events = list_events("http://local", "token")
    finally:
        httpx.Client = original_client  # type: ignore[assignment]

    assert events == [{"id": 1, "slug": "race-a"}]


def test_find_event_id_by_slug() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/admin/login":
            return httpx.Response(200, json={"access_token": "acc", "refresh_token": "ref"})
        assert request.headers.get("Authorization") == "Bearer acc"
        return httpx.Response(200, json=[{"id": 10, "slug": "spring-run"}, {"id": 11, "slug": "night-race"}])

    transport = httpx.MockTransport(handler)
    original_client = httpx.Client

    class _Client(httpx.Client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    httpx.Client = _Client  # type: ignore[assignment]
    try:
        event_id = find_event_id_by_slug("http://local", "token", "night-race")
    finally:
        httpx.Client = original_client  # type: ignore[assignment]

    assert event_id == 11


def test_upload_bib_tags() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/admin/login":
            return httpx.Response(200, json={"access_token": "acc", "refresh_token": "ref"})
        assert request.url.path == "/api/admin/events/11/tags/bibs"
        assert request.headers.get("Authorization") == "Bearer acc"
        payload = request.read().decode("utf-8")
        assert "IMG_001" in payload
        return httpx.Response(200, json={"added": 2})

    transport = httpx.MockTransport(handler)
    original_client = httpx.Client

    class _Client(httpx.Client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    httpx.Client = _Client  # type: ignore[assignment]
    try:
        out = upload_bib_tags(
            "http://local",
            "token",
            event_id=11,
            tags=[
                {"photo_id": "IMG_001", "bib": "465", "confidence": 0.99},
                {"photo_id": "IMG_002", "bib": "469", "confidence": 0.92},
            ],
        )
    finally:
        httpx.Client = original_client  # type: ignore[assignment]

    assert out["added"] == 2


def test_user_error_includes_400_detail() -> None:
    request = httpx.Request("POST", "http://local/api/admin/events/11/tags/bibs")
    response = httpx.Response(
        400,
        json={"detail": "Bib tag upload contains photo_id values not found in this event: DSC_001"},
        request=request,
    )
    exc = httpx.HTTPStatusError("bad request", request=request, response=response)

    message = _user_error(exc)

    assert "Bad request" in message
    assert "DSC_001" in message
    assert "not found in this event" in message


# ── list_admin_events ─────────────────────────────────────────────────────────

def _mock_client(handler):
    """Return a patched httpx.Client class that routes through *handler*."""
    transport = httpx.MockTransport(handler)

    class _Client(httpx.Client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    return _Client


def test_list_admin_events() -> None:
    """list_admin_events logs in and sends bearer auth to admin endpoint."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/admin/login":
            return httpx.Response(200, json={"access_token": "acc", "refresh_token": "ref"})
        assert request.url.path == "/api/admin/events"
        assert request.headers.get("Authorization") == "Bearer acc"
        return httpx.Response(200, json=[{"id": 1, "slug": "race-a"}, {"id": 2, "slug": "race-b"}])

    original = httpx.Client
    httpx.Client = _mock_client(handler)  # type: ignore[assignment]
    try:
        events = list_admin_events("http://local", "secret")
    finally:
        httpx.Client = original  # type: ignore[assignment]

    assert [e["slug"] for e in events] == ["race-a", "race-b"]


def test_find_event_id_by_slug_uses_admin_endpoint_first() -> None:
    """find_event_id_by_slug uses the admin endpoint (which includes archived events)."""
    paths_called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths_called.append(request.url.path)
        if request.url.path == "/api/admin/login":
            return httpx.Response(200, json={"access_token": "acc", "refresh_token": "ref"})
        return httpx.Response(200, json=[{"id": 7, "slug": "spring-run"}])

    original = httpx.Client
    httpx.Client = _mock_client(handler)  # type: ignore[assignment]
    try:
        event_id = find_event_id_by_slug("http://local", "token", "spring-run")
    finally:
        httpx.Client = original  # type: ignore[assignment]

    assert event_id == 7
    # Admin endpoint was tried first and succeeded — public endpoint not needed
    assert "/api/admin/events" in paths_called
    assert paths_called[0] == "/api/admin/login"
    assert paths_called[1] == "/api/admin/events"


def test_find_event_id_by_slug_falls_back_to_public() -> None:
    """When the admin endpoint fails (e.g. non-admin token), public list is tried."""
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        if request.url.path == "/api/admin/login":
            return httpx.Response(404, text="legacy")
        if request.url.path == "/api/admin/events":
            return httpx.Response(403, text="Forbidden")
        # public /api/events fallback
        return httpx.Response(200, json=[{"id": 5, "slug": "night-race"}])

    original = httpx.Client
    httpx.Client = _mock_client(handler)  # type: ignore[assignment]
    try:
        event_id = find_event_id_by_slug("http://local", "token", "night-race")
    finally:
        httpx.Client = original  # type: ignore[assignment]

    assert event_id == 5
    assert call_count["n"] == 3  # login, admin, public


def test_find_event_id_by_slug_returns_none_when_both_fail() -> None:
    """Returns None when both admin and public endpoints fail."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/admin/login":
            return httpx.Response(404, text="legacy")
        return httpx.Response(500, text="error")

    original = httpx.Client
    httpx.Client = _mock_client(handler)  # type: ignore[assignment]
    try:
        event_id = find_event_id_by_slug("http://local", "token", "no-event")
    finally:
        httpx.Client = original  # type: ignore[assignment]

    assert event_id is None


# ── get_uploaded_photo_ids ────────────────────────────────────────────────────

def test_get_uploaded_photo_ids() -> None:
    """Returns the set of photo_ids from the admin photo_ids endpoint with bearer auth."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/admin/login":
            return httpx.Response(200, json={"access_token": "acc", "refresh_token": "ref"})
        assert request.url.path == "/api/admin/events/42/photo_ids"
        assert request.headers.get("Authorization") == "Bearer acc"
        return httpx.Response(200, json={"photo_ids": ["img001", "img002", "img003"]})

    original = httpx.Client
    httpx.Client = _mock_client(handler)  # type: ignore[assignment]
    try:
        ids = get_uploaded_photo_ids("http://local", "tok", 42)
    finally:
        httpx.Client = original  # type: ignore[assignment]

    assert ids == {"img001", "img002", "img003"}


def test_get_uploaded_photo_ids_returns_empty_on_error() -> None:
    """Returns an empty set when the endpoint is unreachable or returns an error."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/admin/login":
            return httpx.Response(200, json={"access_token": "acc", "refresh_token": "ref"})
        return httpx.Response(404, text="Not found")

    original = httpx.Client
    httpx.Client = _mock_client(handler)  # type: ignore[assignment]
    try:
        ids = get_uploaded_photo_ids("http://local", "tok", 99)
    finally:
        httpx.Client = original  # type: ignore[assignment]

    assert ids == set()


def test_get_uploaded_photo_ids_returns_empty_on_connect_error() -> None:
    """Returns an empty set on network-level errors (never raises)."""
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable")

    original = httpx.Client
    httpx.Client = _mock_client(handler)  # type: ignore[assignment]
    try:
        ids = get_uploaded_photo_ids("http://local", "tok", 1)
    finally:
        httpx.Client = original  # type: ignore[assignment]

    assert ids == set()


def test_get_photo_upload_statuses() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/admin/login":
            return httpx.Response(200, json={"access_token": "acc", "refresh_token": "ref"})
        assert request.url.path == "/api/admin/events/42/photos/upload_status"
        assert request.url.params.get_list("photo_ids") == ["img001", "img002"]
        return httpx.Response(
            200,
            json={
                "photos": [
                    {
                        "photo_id": "img001",
                        "record_exists": True,
                        "proof_file_exists": True,
                        "original_file_exists": True,
                        "state": "READY",
                    },
                    {
                        "photo_id": "img002",
                        "record_exists": True,
                        "proof_file_exists": True,
                        "original_file_exists": False,
                        "state": "MISSING",
                    },
                ]
            },
        )

    original = httpx.Client
    httpx.Client = _mock_client(handler)  # type: ignore[assignment]
    try:
        statuses = get_photo_upload_statuses("http://local", "tok", 42, ["img001", "img002"])
    finally:
        httpx.Client = original  # type: ignore[assignment]

    assert upload_status_has_kind(statuses["img001"], "proof") is True
    assert upload_status_has_kind(statuses["img001"], "original") is True
    assert upload_status_has_kind(statuses["img002"], "proof") is True
    assert upload_status_has_kind(statuses["img002"], "original") is False


def test_list_admin_events_uses_refresh_after_unauthorised() -> None:
    """When first admin request gets 401, client refreshes and retries once."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/api/admin/login":
            return httpx.Response(200, json={"access_token": "stale", "refresh_token": "ref"})
        if request.url.path == "/api/admin/refresh":
            return httpx.Response(200, json={"access_token": "fresh", "refresh_token": "ref2"})
        if request.url.path == "/api/admin/events" and request.headers.get("Authorization") == "Bearer stale":
            return httpx.Response(401, text="expired")
        if request.url.path == "/api/admin/events" and request.headers.get("Authorization") == "Bearer fresh":
            return httpx.Response(200, json=[{"id": 1, "slug": "race-a"}])
        return httpx.Response(500, text="unexpected")

    original = httpx.Client
    httpx.Client = _mock_client(handler)  # type: ignore[assignment]
    try:
        events = list_admin_events("http://local", "secret")
    finally:
        httpx.Client = original  # type: ignore[assignment]

    assert events == [{"id": 1, "slug": "race-a"}]
    assert calls == ["/api/admin/login", "/api/admin/events", "/api/admin/refresh", "/api/admin/events"]


def test_test_connection_uses_session_endpoint_when_available() -> None:
    from preprocessor.store_api import test_connection

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/admin/login":
            return httpx.Response(200, json={"access_token": "acc", "refresh_token": "ref"})
        if request.url.path == "/api/admin/session":
            assert request.headers.get("Authorization") == "Bearer acc"
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(500, text="unexpected")

    original = httpx.Client
    httpx.Client = _mock_client(handler)  # type: ignore[assignment]
    try:
        result = test_connection("http://local", "secret")
    finally:
        httpx.Client = original  # type: ignore[assignment]

    assert result.ok is True


def test_test_connection_falls_back_to_legacy_stats() -> None:
    from preprocessor.store_api import test_connection

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/admin/login":
            return httpx.Response(404, text="legacy")
        if request.url.path == "/api/admin/stats":
            assert request.headers.get("X-Admin-Token") == "secret"
            return httpx.Response(200, json={"total_events": 1, "total_photos": 100})
        return httpx.Response(500, text="unexpected")

    original = httpx.Client
    httpx.Client = _mock_client(handler)  # type: ignore[assignment]
    try:
        result = test_connection("http://local", "secret")
    finally:
        httpx.Client = original  # type: ignore[assignment]

    assert result.ok is True


def test_upload_photo_retries_on_429(tmp_path: Path) -> None:
    _clear_thread_auth_cache_for_tests()
    calls = {"login": 0, "upload": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/admin/login":
            calls["login"] += 1
            return httpx.Response(200, json={"access_token": "acc", "refresh_token": "ref"})

        if request.url.path == "/api/admin/events/1/photos":
            calls["upload"] += 1
            if calls["upload"] < 3:
                return httpx.Response(429, headers={"Retry-After": "0"}, text="rate")
            return httpx.Response(200, json={"photo_id": "img001", "kind": "proof"})

        return httpx.Response(500, text="unexpected")

    original = httpx.Client
    httpx.Client = _mock_client(handler)  # type: ignore[assignment]
    try:
        f = tmp_path / "img001.jpg"
        f.write_bytes(b"\xff\xd8\xff\xe0test")
        out = upload_photo("http://local", "secret", 1, "img001", "proof", f)
    finally:
        httpx.Client = original  # type: ignore[assignment]

    assert out["photo_id"] == "img001"
    assert calls["upload"] == 3


def test_upload_photo_reuses_thread_cached_auth(tmp_path: Path) -> None:
    _clear_thread_auth_cache_for_tests()
    calls = {"login": 0, "upload": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/admin/login":
            calls["login"] += 1
            return httpx.Response(200, json={"access_token": "acc", "refresh_token": "ref"})

        if request.url.path == "/api/admin/events/1/photos":
            calls["upload"] += 1
            return httpx.Response(200, json={"photo_id": "img001", "kind": "proof"})

        return httpx.Response(500, text="unexpected")

    original = httpx.Client
    httpx.Client = _mock_client(handler)  # type: ignore[assignment]
    try:
        f = tmp_path / "img001.jpg"
        f.write_bytes(b"\xff\xd8\xff\xe0test")
        upload_photo("http://local", "secret", 1, "img001", "proof", f)
        upload_photo("http://local", "secret", 1, "img001", "proof", f)
    finally:
        httpx.Client = original  # type: ignore[assignment]

    assert calls["upload"] == 2
    assert calls["login"] == 1
