import asyncio
import json
import xml.etree.ElementTree as ET
from dataclasses import asdict
from pathlib import Path

from app.animeunity.provider import AnimeUnityProvider
from app.animeunity.resolver import resolve_variants
from app.animeunity.search import _strip_dub_marker, search_titles
from app.animeunity.titles import get_season_episodes, get_title_details
from app.config import settings
from app.models import Variant

FIXTURES = Path(__file__).parent / "fixtures" / "animeunity"


def _fixture(name: str):
    text = (FIXTURES / name).read_text()
    return json.loads(text) if name.endswith(".json") else text


class FakeAnimeUnityClient:
    """Duck-typed stand-in for AnimeUnityClient — the animeunity.* modules only
    call get_json/get_text/get_cached/set_cached, never touch HTTP
    directly, so tests don't need a real client or network access."""

    def __init__(self, *, json_responses: dict | None = None, text_responses: dict | None = None) -> None:
        self._json_responses = json_responses or {}
        self._text_responses = text_responses or {}
        self._cache: dict[str, object] = {}
        self.get_text_calls: list[tuple[str, dict]] = []
        self.get_json_calls: list[tuple[str, dict]] = []

    async def get_json(self, path, *, params=None, headers=None):
        self.get_json_calls.append((path, dict(params or {})))
        response = self._json_responses[path]
        return response(params) if callable(response) else response

    async def get_text(self, path, *, params=None, headers=None):
        self.get_text_calls.append((path, dict(headers or {})))
        return self._text_responses[path]

    def get_cached(self, cache_key, playlist=False):
        return self._cache.get(cache_key)

    def set_cached(self, cache_key, payload, *, ttl, playlist=False):
        self._cache[cache_key] = payload


def test_search_titles_empty_query_short_circuits() -> None:
    client = FakeAnimeUnityClient()
    titles = asyncio.run(search_titles(client, "   "))
    assert titles == []
    assert client.get_json_calls == []


def test_search_titles_parses_api_search_fixture() -> None:
    # Real (trimmed) GET /api/search?q=naruto response from animeunity.cv.
    client = FakeAnimeUnityClient(json_responses={"/api/search": _fixture("search_naruto.json")})
    titles = asyncio.run(search_titles(client, "naruto"))
    assert client.get_json_calls == [("/api/search", {"q": "naruto"})]
    assert [(t.sc_id, t.slug, t.name, t.sc_type, t.year) for t in titles] == [
        (1469, "naruto", "Naruto", "tv", 2002),
        (6923, "naruto-movie-01-la-primavera-nel-paese-della-neve", "Naruto Movie 01: La primavera nel Paese della neve", "movie", 2004),
    ]
    assert {t.source for t in titles} == {"animeunity"}


def test_search_titles_strips_trailing_year_before_querying() -> None:
    # Radarr/Sonarr append the release year to search terms (e.g. "Title 2001"
    # or "Title (2001)"), but AnimeUnity's /livesearch returns zero matches
    # for those — it only matches the bare title.
    # Always empty, so every fallback probe (segments/words) also runs and
    # comes back empty — this test only cares what the *first* call sends.
    client = FakeAnimeUnityClient(json_responses={"/api/search": {"data": []}})
    for query in ["Lupin III Fuga da Alcatraz 2001", "Lupin III Fuga da Alcatraz (2001)"]:
        client.get_json_calls.clear()
        asyncio.run(search_titles(client, query))
        assert client.get_json_calls[0] == ("/api/search", {"q": "Lupin III Fuga da Alcatraz"})


def test_search_titles_falls_back_to_subtitle_segment() -> None:
    # AnimeUnity's /livesearch ranks by similarity rather than doing a plain
    # substring match: a franchise prefix tacked onto an otherwise-matching
    # subtitle can dilute the match below its threshold, even though the
    # subtitle alone finds it immediately. Confirmed against the live site
    # for "Lupin III - Il sigillo di sangue, la sirena dell'eternità".
    match = {
        "id": 6164,
        "slug": "lupin-iii-il-sigillo-di-sangue-la-sirena-delleternita-ita",
        "title": "Lupin III - Il sigillo di sangue: La sirena dell'eternità (ITA)",
        "type": "OVA",
        "year": 2011,
    }

    def respond(params):
        return {"data": [match] if params["q"] == "Il sigillo di sangue" else []}

    client = FakeAnimeUnityClient(json_responses={"/api/search": respond})
    titles = asyncio.run(search_titles(client, "Lupin III - Il sigillo di sangue, la sirena dell'eternità"))
    assert [call[1]["q"] for call in client.get_json_calls][:3] == [
        "Lupin III - Il sigillo di sangue, la sirena dell'eternità",
        "Lupin III",
        "Il sigillo di sangue",
    ]
    assert len(titles) == 1
    assert titles[0].sc_id == 6164


def test_search_titles_falls_back_to_distinctive_word() -> None:
    # Some AnimeUnity entries are catalogued under an English/romaji title
    # that shares no literal phrase with the Italian title Radarr/Sonarr
    # sends (e.g. "Il ritorno di Pycal" vs. AnimeUnity's "Return of Pycal") —
    # only the proper noun "Pycal" survives translation and actually matches.
    match = {
        "id": 6948,
        "slug": "lupin-iii-return-of-pycal-ita",
        "title": "Lupin III: Return of Pycal (ITA)",
        "type": "OVA",
        "year": 2002,
    }

    def respond(params):
        return {"data": [match] if params["q"] == "Pycal" else []}

    client = FakeAnimeUnityClient(json_responses={"/api/search": respond})
    titles = asyncio.run(search_titles(client, "Lupin III - Il ritorno di Pycal"))
    sent = [call[1]["q"] for call in client.get_json_calls]
    assert sent[0] == "Lupin III - Il ritorno di Pycal"
    assert "Pycal" in sent
    assert len(titles) == 1
    assert titles[0].sc_id == 6948


def test_search_titles_merges_fallback_results_across_candidates() -> None:
    # Different fallback candidates can each turn up a different real title;
    # all of them should end up in the merged result set (deduped by id) so
    # Radarr/Sonarr's own matching can pick the right one.
    record_a = {"id": 1, "slug": "a", "title": "Alpha Show", "type": "TV", "year": 2001}
    record_b = {"id": 2, "slug": "b", "title": "Beta Show", "type": "TV", "year": 2002}

    def respond(params):
        if params["q"] == "Alpha":
            return {"data": [record_a]}
        if params["q"] == "Beta":
            return {"data": [record_b, record_a]}
        return {"data": []}

    client = FakeAnimeUnityClient(json_responses={"/api/search": respond})
    titles = asyncio.run(search_titles(client, "Alpha - Beta"))
    assert {t.sc_id for t in titles} == {1, 2}


def test_search_titles_survives_one_failing_fallback_candidate() -> None:
    # Fallback candidates are probed concurrently; one raising (e.g. a
    # transient network error) shouldn't discard results already found from
    # the candidates that did succeed.
    record = {"id": 2, "slug": "b", "title": "Beta Show", "type": "TV", "year": 2002}

    def respond(params):
        if params["q"] == "Alpha":
            raise RuntimeError("boom")
        if params["q"] == "Beta":
            return {"data": [record]}
        return {"data": []}

    client = FakeAnimeUnityClient(json_responses={"/api/search": respond})
    titles = asyncio.run(search_titles(client, "Alpha - Beta"))
    assert {t.sc_id for t in titles} == {2}


def test_search_titles_strips_dub_marker_from_title() -> None:
    # AnimeUnity catalogs the dubbed cut of every title as a separate record
    # whose title_eng carries a literal "(ITA)" suffix baked in by the source
    # (e.g. "Your Name (ITA)"). Left in place, that suffix breaks Radarr/
    # Sonarr title matching against the real movie/show title.
    client = FakeAnimeUnityClient(
        json_responses={
            "/api/search": {
                "data": [
                    {"id": 1, "slug": "your-name", "title": "Your Name", "type": "Movie", "year": 2016},
                    {"id": 2, "slug": "your-name-ita", "title": "Your Name (ITA)", "type": "Movie", "year": 2016},
                    {"id": 3, "slug": "your-name-sequel-ita", "title": "Your Name Sequel (ita)", "type": "TV", "year": 1999},
                ]
            }
        }
    )
    titles = asyncio.run(search_titles(client, "your name"))
    assert [title.name for title in titles] == ["Your Name", "Your Name", "Your Name Sequel"]


def test_strip_dub_marker_is_unconditional() -> None:
    # Regression guard: test_search_titles_strips_dub_marker_from_title above
    # can only observe stripping on records that also pass the relevance
    # filter (query-unrelated records get dropped before the assertion can
    # see them), so it can no longer prove stripping itself doesn't depend on
    # relevance. Exercise the pure function directly instead.
    assert _strip_dub_marker("One Piece (ITA)") == "One Piece"
    assert _strip_dub_marker("One Piece (ita)") == "One Piece"
    assert _strip_dub_marker("One Piece") == "One Piece"


def test_search_titles_drops_matches_with_no_word_overlap() -> None:
    # /livesearch also matches synopsis text, so a multi-word query where the
    # exact phrase has no hits can return titles that share nothing with the
    # query but a common filler word (here "vita" = "life" in "Vita da Slime").
    client = FakeAnimeUnityClient(
        json_responses={
            "/api/search": {
                "data": [
                    {"id": 2021, "slug": "gravitation", "title": "Gravitation", "type": "TV", "year": 2000},
                    {
                        "id": 279,
                        "slug": "that-time-i-got-reincarnated-as-a-slime",
                        "title": "That Time I Got Reincarnated as a Slime",
                        "type": "TV",
                        "year": 2018,
                    },
                ]
            }
        }
    )
    titles = asyncio.run(search_titles(client, "Vita da Slime"))
    assert [title.slug for title in titles] == ["that-time-i-got-reincarnated-as-a-slime"]


def test_search_titles_filters_short_titles_that_are_also_italian_function_words() -> None:
    # "Chi" ("who") and "Non" ("not") read like filler words but are also real,
    # short anime titles (Chi's Sweet Home, Non Non Biyori). If they were
    # stopwords, _significant_words("Chi") would come back empty and the
    # relevance filter would fail open (keep everything) for exactly this
    # kind of short/generic query — reintroducing the substring-noise bug.
    client = FakeAnimeUnityClient(
        json_responses={
            "/api/search": {
                "data": [
                    {"id": 1, "slug": "chis-sweet-home", "title": "Chi's Sweet Home", "type": "TV", "year": 2008},
                    {"id": 2, "slug": "machikado-mazoku", "title": "Machikado Mazoku", "type": "TV", "year": 2019},
                ]
            }
        }
    )
    titles = asyncio.run(search_titles(client, "Chi"))
    assert [title.slug for title in titles] == ["chis-sweet-home"]


def test_search_titles_drops_everything_when_the_sole_match_is_irrelevant() -> None:
    # A single raw match sharing no word with the query is dropped just like
    # any other irrelevant match, even though that empties the whole result
    # set. An earlier version special-cased "the filter dropped 100%" as a
    # signal to fall back to unfiltered results — but a single false-positive
    # match (the exact noise _is_relevant exists to catch, e.g. "vita" inside
    # "graVITAtion") *also* drops 100% of a one-record response, so that
    # special case would have resurfaced pure noise instead of catching it.
    client = FakeAnimeUnityClient(
        json_responses={
            "/api/search": {
                "data": [
                    {"id": 1, "slug": "unrelated-title", "title": "Unrelated Title", "type": "TV", "year": 2020},
                ]
            }
        }
    )
    titles = asyncio.run(search_titles(client, "Something Else Entirely"))
    assert titles == []


def test_get_title_details_caches_first_episodes_page() -> None:
    page = _fixture("episodes_naruto_start1.json")
    client = FakeAnimeUnityClient(json_responses={"/api/anime/1469/episodes": page})
    assert asyncio.run(get_title_details(client, 1469, "naruto")) == page
    assert client.get_cached("animeunity:title:1469:naruto") == page


def test_get_season_episodes_pages_with_start_until_total() -> None:
    # Real (trimmed) /api/anime/1469/episodes pages: the API returns tabs of
    # 120 episodes (tab_size) out of `total`, selected by ?start=N.
    pages = {1: _fixture("episodes_naruto_start1.json"), 121: _fixture("episodes_naruto_start121.json")}
    client = FakeAnimeUnityClient(json_responses={"/api/anime/1469/episodes": lambda params: pages[params["start"]]})
    episodes = asyncio.run(get_season_episodes(client, 1469, "naruto", season=1))
    assert [call[1] for call in client.get_json_calls] == [{"start": 1}, {"start": 121}]
    assert [(e.id, e.number) for e in episodes] == [(24782, 1), (24783, 2), (24902, 121), (24903, 122)]


def test_get_season_episodes_returns_empty_when_no_episodes() -> None:
    client = FakeAnimeUnityClient(json_responses={"/api/anime/1/episodes": {"episodes": [], "start": 1, "tab_size": 120, "total": 0}})
    episodes = asyncio.run(get_season_episodes(client, 1, "x", season=1))
    assert episodes == []


def test_resolve_variants_returns_empty_without_episode_id() -> None:
    client = FakeAnimeUnityClient()
    variants = asyncio.run(resolve_variants(client, id=1469, slug="naruto", season=None, episode_id=None))
    assert variants == []


def test_resolve_variants_uses_cache(monkeypatch) -> None:
    client = FakeAnimeUnityClient()
    cached_variant = Variant(resolution=1080, bandwidth=1000, url="https://cdn.example/v.m3u8")
    client.set_cached("animeunity:playlist:1469:naruto:0:28546", [asdict(cached_variant)], ttl=1, playlist=True)

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("should not fetch when cache hit")

    monkeypatch.setattr("app.animeunity.resolver.resolve_variants_from_embed", fail_if_called)
    variants = asyncio.run(resolve_variants(client, id=1469, slug="naruto", season=None, episode_id=28546))
    assert variants == [cached_variant]


def test_resolve_variants_resolves_every_video_of_the_episode(monkeypatch) -> None:
    # /api/episodes/{id}/downloads lists one video per language; each video's
    # page (/anime/{id}-{slug}/{video}) carries the signed vixcloud embedUrl
    # in its Inertia data-page props. vixcloud's playlists carry muxed audio
    # with no language tag, so the language must come from the API.
    page = _fixture("episode_page_naruto_28546.html")
    embed_url = "https://vixcloud.cc/embed/223701?token=27d7ca8d7b7ebb64e05daae5c2a8483e&expires=1801688400&canPlayFHD=1&skin=animeunity2"
    client = FakeAnimeUnityClient(
        json_responses={"/api/episodes/24782/downloads": _fixture("downloads_naruto_ep1.json")},
        text_responses={"/anime/1469-naruto/28317": page, "/anime/1469-naruto/28546": page, embed_url: "<html>embed</html>"},
    )

    async def fake_resolve_from_embed(passed_client, *, embed_html, embed_url):
        assert embed_html == "<html>embed</html>"
        return [Variant(resolution=1080, bandwidth=2000, url=embed_url)]

    monkeypatch.setattr("app.animeunity.resolver.resolve_variants_from_embed", fake_resolve_from_embed)
    monkeypatch.setattr(settings, "animeunity_base_url", "https://www.animeunity.so")
    variants = asyncio.run(resolve_variants(client, id=1469, slug="naruto", season=None, episode_id=24782))
    assert [(v.audio, v.url) for v in variants] == [("ITA", embed_url), ("JPN", embed_url)]
    # vixcloud.cc answers 403 to an embed request without an AnimeUnity Referer.
    assert (embed_url, {"Referer": "https://www.animeunity.so/"}) in client.get_text_calls
    assert client.get_cached("animeunity:playlist:1469:naruto:0:24782", playlist=True) is not None


def test_animeunity_provider_delegates_to_module_functions() -> None:
    client = FakeAnimeUnityClient(
        json_responses={
            "/api/search": {"data": [{"id": 1, "slug": "naruto", "title": "Naruto", "type": "tv"}]},
        }
    )
    provider = AnimeUnityProvider(client)
    assert provider.source == "animeunity"
    titles = asyncio.run(provider.search_titles("naruto"))
    assert len(titles) == 1
    assert titles[0].source == "animeunity"


def test_tvsearch_builds_episodic_release_for_multi_episode_ova(monkeypatch, tmp_path) -> None:
    # Real /api/search?q=flcl record (trimmed): AnimeUnity types FLCL as
    # "ova" with 6 episodes. Anything but "movie" is episodic, so tvsearch
    # S01E01 must yield an episode release under TV/Anime, not be dropped.
    from fastapi.testclient import TestClient

    from app.db import Database
    from app.deps import get_db, get_provider_registry
    from app.main import app
    from app.provider import ProviderRegistry

    embed_url = "https://vixcloud.cc/embed/223701?token=27d7ca8d7b7ebb64e05daae5c2a8483e&expires=1801688400&canPlayFHD=1&skin=animeunity2"
    client = FakeAnimeUnityClient(
        json_responses={
            "/api/search": {"data": [{"id": 6239, "slug": "flcl", "title": "FLCL", "type": "ova", "year": 2000, "total_episodes": 6}]},
            "/api/anime/6239/episodes": {"episodes": [{"id": 70001, "number": "1"}], "start": 1, "tab_size": 120, "total": 6},
            "/api/episodes/70001/downloads": [{"id": 80001, "language": "jpn"}],
        },
        text_responses={"/anime/6239-flcl/80001": _fixture("episode_page_naruto_28546.html"), embed_url: "<html>embed</html>"},
    )

    async def fake_resolve_from_embed(passed_client, *, embed_html, embed_url):
        return [Variant(resolution=1080, bandwidth=4_500_000, url="https://vixcloud.cc/playlist/1.m3u8", codecs="avc1.640028")]

    monkeypatch.setattr("app.animeunity.resolver.resolve_variants_from_embed", fake_resolve_from_embed)
    monkeypatch.setattr(settings, "animeunity_base_url", "https://animeunity.cv")
    app.dependency_overrides[get_db] = lambda: Database(str(tmp_path / "torznab.db"))
    app.dependency_overrides[get_provider_registry] = lambda: ProviderRegistry({"animeunity": AnimeUnityProvider(client)})
    try:
        with TestClient(app) as http:
            response = http.get(
                "/torznab/api",
                params={"t": "tvsearch", "q": "FLCL", "season": 1, "ep": 1, "apikey": settings.torznab_api_key},
            )
    finally:
        app.dependency_overrides.clear()

    items = ET.fromstring(response.text).findall("./channel/item")
    assert [item.findtext("title") for item in items] == ["FLCL.S01E01.1080p.WEB-DL.H264.SUB-ITA-SC"]
    category = items[0].find("{http://torznab.com/schemas/2015/feed}attr[@name='category']")
    assert category.get("value") == "5070"
