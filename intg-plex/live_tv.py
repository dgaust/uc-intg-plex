"""
Plex Live TV: the server's DVR channels and what is on each of them now.

Listing channels never tunes one, so it neither takes a tuner nor interrupts anybody
watching. Playing one is left to the player: see :func:`play`. The response shapes were taken from PMS 1.43.6.

:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from plexapi.client import PlexClient
from plexapi.server import PlexServer as PlexApiServer

DVRS_PATH = "/livetv/dvrs"
# The whole guide is one request; the root menu's check must not hold up the libraries for long.
GUIDE_TIMEOUT = 15
DVR_TIMEOUT = 5
# Plex's numbers for the kinds of programme a guide holds: movies and episodes.
AIRING_TYPES = "1,4"

_CHANNEL_PATH = re.compile(r"/livetv/dvrs/[0-9]+/channels/(?:[A-Za-z0-9_.~-]|%[0-9A-F]{2})+")

# An episode the guide has only a number for.
_NUMBERED_EPISODE = re.compile(r"(?:episode|ep\.?)\s*#?\d+", re.IGNORECASE)


@dataclass(frozen=True)
class Channel:
    """One channel of a DVR."""

    dvr: str
    id: str
    number: str
    title: str
    thumb: str | None

    @property
    def path(self) -> str:
        """The channel's address on the server; Plex tunes it with a POST to ``<path>/tune``."""
        return f"{DVRS_PATH}/{quote(self.dvr, safe='')}/channels/{quote(self.id, safe='')}"

    @property
    def label(self) -> str:
        """Number and name, as Plex's own guide shows them."""
        return f"{self.number} {self.title}".strip()


def is_channel_path(media_id: str) -> bool:
    """Whether a browse ID is a channel's path, and nothing but that."""
    return _CHANNEL_PATH.fullmatch(media_id) is not None


def play(client: PlexClient, plex: PlexApiServer, path: str) -> None:
    """
    Ask the player to tune a channel and play it.

    The player tunes, not this integration: Plex ties the tuned stream to the playback
    session that asked for it. A channel is not a library item, so there is no play queue.
    Players that don't know this kind of key ignore the command or answer with an error.
    """
    client.sendCommand(
        "playback/playMedia",
        key=path,
        type="video",
        machineIdentifier=plex.machineIdentifier,
        offset=0,
    )


@dataclass(frozen=True)
class Programme:
    """What a channel is showing; ``detail`` is the other half of a series' show and episode."""

    title: str
    detail: str | None = None


def _container(plex: PlexApiServer, path: str, timeout: int, params: dict | None = None) -> dict[str, Any]:
    """GET a Live TV page as JSON. The token travels in the headers, so errors can't log it."""
    response = plex._session.get(
        plex.url(path, includeToken=False),
        headers=plex._headers(Accept="application/json"),
        params=params,
        timeout=timeout,
    )
    response.raise_for_status()
    return response.json().get("MediaContainer") or {}


def dvrs(plex: PlexApiServer) -> list[dict[str, Any]]:
    """The DVRs set up on the server; empty when it has no Live TV."""
    return _container(plex, DVRS_PATH, DVR_TIMEOUT).get("Dvr") or []


def channels(plex: PlexApiServer, dvr: dict[str, Any]) -> list[Channel]:
    """The channels of one DVR in Plex's order."""
    lineup = _container(plex, f"/{dvr['epgIdentifier']}/lineups/dvr/channels", GUIDE_TIMEOUT)
    return [
        Channel(
            dvr=str(dvr["key"]),
            id=str(channel["id"]),
            number=str(channel.get("vcn") or ""),
            title=channel.get("title") or channel.get("callSign") or "",
            thumb=channel.get("thumb"),
        )
        for channel in lineup.get("Channel") or []
        if channel.get("id")
    ]


def on_now(plex: PlexApiServer, dvr: dict[str, Any], now: float | None = None) -> dict[str, Programme]:
    """What is on each channel now, by channel id."""
    at = int(time.time() if now is None else now)
    grid = _container(
        plex,
        f"/{dvr['epgIdentifier']}/grid",
        GUIDE_TIMEOUT,
        {"type": AIRING_TYPES, "beginsAt<": at, "endsAt>": at},
    )
    programmes: dict[str, Programme] = {}
    for item in grid.get("Metadata") or []:
        # A programme can air more than once; only the airing under way counts.
        for airing in item.get("Media") or []:
            channel = airing.get("channelIdentifier")
            if channel and int(airing.get("beginsAt") or 0) <= at < int(airing.get("endsAt") or 0):
                programmes[str(channel)] = _programme(item)
    return programmes


def _programme(item: dict[str, Any]) -> Programme:
    show, title = item.get("grandparentTitle"), item.get("title") or ""
    if show and title and show != title:
        # "Episode 67" alone says nothing, so there the show leads.
        return Programme(show, title) if _NUMBERED_EPISODE.fullmatch(title) else Programme(title, show)
    # A movie, or a show whose episode the guide doesn't name (news, sport).
    return Programme(show or title)
