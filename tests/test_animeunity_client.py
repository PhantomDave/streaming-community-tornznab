import asyncio
import os
import tempfile

import httpx
import pytest

from app.animeunity.client import AnimeUnityClient
from app.config import Settings
from app.db import Database


def _make_client(handler) -> AnimeUnityClient:
    settings = Settings(animeunity_base_url="https://www.animeunity.so")
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db = Database(db_path)
    client = AnimeUnityClient(settings, db)
    # Swap in a MockTransport so requests never hit the network, while still
    # exercising the real _request/_is_same_origin header-scoping logic.
    client._client = httpx.AsyncClient(
        base_url=settings.animeunity_base_url,
        transport=httpx.MockTransport(handler),
    )
    return client


def test_same_origin_requests_get_animeunity_api_headers() -> None:
    seen_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers)
        return httpx.Response(200, json={"ok": True})

    client = _make_client(handler)
    result = asyncio.run(client.get_json("/api/search", params={"q": "naruto"}))
    assert result == {"ok": True}
    # The new Laravel/Inertia GET API needs no CSRF token, so no homepage priming.
    assert len(seen_headers) == 1
    headers = seen_headers[0]
    assert "X-CSRF-TOKEN" not in headers
    assert headers["X-Requested-With"] == "XMLHttpRequest"
    assert headers["Accept"] == "application/json"


def test_cross_origin_requests_do_not_get_animeunity_api_headers() -> None:
    seen_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers)
        return httpx.Response(200, text="#EXTM3U\n")

    client = _make_client(handler)
    # A cross-domain vixcloud/CDN fetch, as resolve_variants_from_embed makes.
    result = asyncio.run(client.get_text("https://vixcloud.co/embed/223701", headers={"Referer": "https://www.animeunity.so/"}))
    assert result == "#EXTM3U\n"
    assert len(seen_headers) == 1
    headers = seen_headers[0]
    assert "X-CSRF-TOKEN" not in headers
    assert "X-Requested-With" not in headers
    assert headers.get("Accept") != "application/json"
    # Caller-supplied headers must still pass through untouched.
    assert headers["Referer"] == "https://www.animeunity.so/"


def test_ping_checks_the_search_api() -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json={"data": [], "count": 0, "hasMore": False})

    asyncio.run(_make_client(handler).ping())
    assert [(url.path, url.params.get("q")) for url in seen] == [("/api/search", "a")]


def test_ping_fails_when_search_api_has_no_data() -> None:
    # e.g. the domain now serves something else that still answers 200.
    client = _make_client(lambda request: httpx.Response(200, json={"message": "nope"}))
    with pytest.raises(RuntimeError, match="data"):
        asyncio.run(client.ping())
