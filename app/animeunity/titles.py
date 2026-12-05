from __future__ import annotations

import logging
from dataclasses import asdict

from app.animeunity.client import AnimeUnityClient
from app.config import settings
from app.models import Episode

logger = logging.getLogger(__name__)


async def get_title_details(client: AnimeUnityClient, id: int, slug: str) -> dict:
    cache_key = f"animeunity:title:{id}:{slug}"
    cached = client.get_cached(cache_key)
    if cached is not None:
        logger.debug("Title cache hit for %s", cache_key)
        return cached
    payload = await client.get_json(f"/api/anime/{id}/episodes")
    client.set_cached(cache_key, payload, ttl=settings.title_cache_ttl)
    return payload


async def get_season_episodes(client: AnimeUnityClient, id: int, slug: str, season: int) -> list[Episode]:
    # AnimeUnity has no server-side season concept: /api/anime/{id}/episodes
    # returns one flat episode list, and multi-season anime is usually split across
    # separate AnimeUnity IDs/slugs entirely rather than modeled as seasons
    # of one ID. `season` is accepted for interface parity with other
    # providers but otherwise ignored — we always fetch this ID's full,
    # flat episode range.
    cache_key = f"animeunity:season:{id}:{slug}:{season}"
    cached = client.get_cached(cache_key)
    if isinstance(cached, list):
        logger.debug("Season cache hit for %s", cache_key)
        return [Episode(**entry) for entry in cached if isinstance(entry, dict)]

    # The API serves `tab_size` (120) episodes per call out of `total`,
    # selected by ?start=N (verified live; Naruto: start=1, start=121).
    episodes: list[Episode] = []
    start = 1
    while True:
        payload = await client.get_json(f"/api/anime/{id}/episodes", params={"start": start})
        page = _extract_episodes(payload)
        episodes.extend(page)
        start += payload.get("tab_size") or len(page)
        if not page or start > (payload.get("total") or 0):
            break
    logger.info("AnimeUnity title %s/%s has %d episode(s)", id, slug, len(episodes))
    client.set_cached(cache_key, [asdict(episode) for episode in episodes], ttl=settings.title_cache_ttl)
    return episodes


def _extract_episodes(payload: dict) -> list[Episode]:
    items = payload.get("episodes", []) if isinstance(payload, dict) else []
    episodes: list[Episode] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        episode_id = item.get("id")
        # AnimeUnity returns "number" as a string (e.g. "1"), unlike SC's int.
        try:
            number = int(item.get("number"))
        except (TypeError, ValueError):
            continue
        name = item.get("title") or item.get("name") or ""
        if isinstance(episode_id, int):
            episodes.append(Episode(id=episode_id, number=number, name=name))
    return episodes
