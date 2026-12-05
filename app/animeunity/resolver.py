from __future__ import annotations

import html
import json
import logging
import re
from dataclasses import asdict, replace

from app.animeunity.client import AnimeUnityClient
from app.config import settings
from app.models import Variant
from app.vixcloud import resolve_variants_from_embed

logger = logging.getLogger(__name__)

# Inertia page object of /anime/{id}-{slug}/{video}; props.embedUrl is the
# signed vixcloud embed for that video.
_DATA_PAGE_PATTERN = re.compile(r'data-page="([^"]+)"')


async def resolve_variants(
    client: AnimeUnityClient,
    *,
    id: int,
    slug: str,
    season: int | None,
    episode_id: int | None,
) -> list[Variant]:
    cache_key = f"animeunity:playlist:{id}:{slug}:{season or 0}:{episode_id or 0}"
    cached = client.get_cached(cache_key, playlist=True)
    if isinstance(cached, list) and cached:
        logger.debug("Playlist cache hit for %s (%d variant(s))", cache_key, len(cached))
        return [Variant(**entry) for entry in cached if isinstance(entry, dict)]
    if not episode_id:
        return []

    logger.info("Resolving stream for animeunity id=%s slug=%s episode_id=%s", id, slug, episode_id)
    # One video per language (ita dub / jpn sub) — this API, not the
    # playlist, is the only place the language is recorded: vixcloud muxes
    # the audio with no LANGUAGE tag, so both would otherwise read as ITA.
    videos = await client.get_json(f"/api/episodes/{episode_id}/downloads")
    variants: list[Variant] = []
    for video in videos:
        page = await client.get_text(f"/anime/{id}-{slug}/{video['id']}")
        embed_url = json.loads(html.unescape(_DATA_PAGE_PATTERN.search(page).group(1)))["props"]["embedUrl"]
        # vixcloud.cc answers 403 to an embed request without this Referer.
        embed_html = await client.get_text(embed_url, headers={"Referer": settings.animeunity_base_url.rstrip("/") + "/"})
        found = await resolve_variants_from_embed(client, embed_html=embed_html, embed_url=embed_url)
        variants.extend(replace(variant, audio=video["language"].upper()) for variant in found)
    logger.info(
        "Resolved %d variant(s) for animeunity id=%s slug=%s: %s",
        len(variants),
        id,
        slug,
        [v.resolution for v in variants],
    )
    client.set_cached(
        cache_key,
        [asdict(variant) for variant in variants],
        ttl=settings.playlist_cache_ttl,
        playlist=True,
    )
    return variants
