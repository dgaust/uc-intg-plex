"""
Plex media browser and search implementation.

Implements the UC Remote Two media browsing / searching API against a Plex server.

Browse hierarchy:
  ROOT
  ├─ On Deck                          (media_type="on_deck")
  ├─ Live TV (if set up)              (media_type="live_tv")
  │   └─ Channel                      (media_type="channel",        media_id=<channel path>, can_play=True)
  ├─ Discover                         (media_type="hubs",           media_id="/hubs")
  ├─ Up Next (while playing)          (media_type="hubs",           media_id=<postplay path>)
  │   └─ Hub (a row of items)         (media_type="hub",            media_id=<path>#<hub id>)
  ├─ Playlists                        (media_type="playlists")
  │   └─ Playlist                     (media_type="playlist",       media_id=<rating_key>, can_play=True)
  └─ Libraries                        (media_type="library_root")
     ├─ Movies                         (media_type="movie_library", media_id=<section_key>)
     │   ├─ All Movies                 (media_type="movies",         media_id=<section_key>)
     │   ├─ Recently Added            (media_type="movies_recent",  media_id=<section_key>)
     │   │   └─ Movie                 (can_play=True)
     │   └─ Collections               (media_type="collections",    media_id=<section_key>)
     │       └─ Collection            (media_type="collection",     media_id=<rating_key>)
     ├─ TV Shows                       (media_type="show_library",   media_id=<section_key>)
     │   ├─ All Shows                  (media_type="shows",          media_id=<section_key>)
     │   └─ Recently Added            (media_type="shows_recent",   media_id=<section_key>)
     │       └─ Show                  (media_type="show",            media_id=<rating_key>)
     │           ├─ Season            (media_type="season",          media_id=<rating_key>)
     │           │   └─ Episode       (can_play=True)
     │           └─ More Like This    (media_type="hubs",            media_id=<related path>)
     └─ Music                          (media_type="music_library",  media_id=<section_key>)
         ├─ All Artists               (media_type="artists",        media_id=<section_key>)
         └─ Recently Added            (media_type="music_recent",   media_id=<section_key>)
             └─ Artist                (media_type="artist",          media_id=<rating_key>)
                 └─ Album             (media_type="album",           media_id=<rating_key>)
                     └─ Track         (can_play=True)

:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import logging
from typing import TYPE_CHECKING, Any

from plexapi.library import Hub, LibrarySection, MovieSection, MusicSection, ShowSection
from plexapi.server import PlexServer as PlexApiServer
from ucapi import (
    BrowseMediaItem,
    BrowseOptions,
    BrowseResults,
    MediaClass,
    MediaContentType,
    Pagination,
    SearchOptions,
    SearchResults,
)

import live_tv

if TYPE_CHECKING:
    from plex import PlexServer

_LOG = logging.getLogger(__name__)

# Map library section TYPE to a media_type identifier used in browse IDs
_SECTION_TYPE_MAP = {
    "movie": "movie_library",
    "show": "show_library",
    "artist": "music_library",
}

# Default page size if not configured
DEFAULT_PAGE_SIZE = 20

# The Remote's limit for an item's title or subtitle.
MAX_TEXT = 255

# Where Plex lists its home rows ("hubs"), and what joins a hub's list to its identifier.
HOME_HUBS_PATH = "/hubs"
HUB_SEPARATOR = "#"
UNPLAYABLE_HUB_TYPES = ("photo", "clip")


def _pagination(items_returned: int, total: int | None, page: int, _limit: int) -> Pagination:
    """Build the pagination block for a browse response."""
    return Pagination(limit=items_returned, page=page, count=total)


def _thumb_url(server: "PlexServer", path: str | None) -> str | None:
    """Build an authenticated Plex thumbnail URL, or None if no path."""
    if not path:
        return None
    return server.build_image_url(path, 480)


def _episode_thumb(server: "PlexServer", item: Any) -> str | None:
    """Return the correct thumbnail for an episode, respecting tv_selection config."""
    return _item_thumb(server, item)


def _item_thumb(server: "PlexServer", item: Any) -> str | None:
    """Use the same artwork preferences for browse/search and now playing."""
    return _thumb_url(server, server.get_artwork_url(item))


def _make_item(
    media_id: str,
    title: str,
    *,
    subtitle: str | None = None,
    media_class: str | None = None,
    media_type: str | None = None,
    can_browse: bool = False,
    can_play: bool = False,
    can_search: bool = False,
    thumbnail: str | None = None,
    artist: str | None = None,
    album: str | None = None,
    duration: int | None = None,
    children: list[BrowseMediaItem] | None = None,
) -> BrowseMediaItem:
    """Build a BrowseMediaItem dataclass instance."""
    return BrowseMediaItem(
        media_id=media_id,
        title=title,
        subtitle=subtitle,
        media_class=media_class or "",
        media_type=media_type or "",
        can_browse=can_browse,
        can_play=can_play,
        can_search=can_search,
        thumbnail=thumbnail,
        artist=artist,
        album=album,
        duration=duration,
        items=children,
    )


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


async def browse(server: "PlexServer", options: BrowseOptions) -> BrowseResults:
    """
    Handle a browse_media request.

    :param server: Connected PlexServer device instance
    :param options: Typed browse options from the remote
    :return: BrowseResults dataclass
    """
    media_id: str | None = options.media_id
    media_type: str | None = options.media_type
    paging = options.paging
    limit: int = int(
        (paging.limit if paging and paging.limit else None) or server.device_config.page_size or DEFAULT_PAGE_SIZE
    )
    page: int = int((paging.page if paging and paging.page else None) or 1)

    plex = server._plex
    if plex is None:
        _LOG.warning("browse_media called but Plex server is not connected")
        return _empty_response()

    try:
        return await server.run_blocking(
            lambda: _browse_sync(server, plex, media_id, media_type, page, limit),
        )
    except Exception as ex:
        _LOG.error(
            "Error browsing media (media_id=%s media_type=%s): %s",
            media_id,
            media_type,
            ex,
            exc_info=True,
        )
        return _empty_response()


async def search(server: "PlexServer", options: SearchOptions) -> SearchResults:
    """
    Handle a search_media request.

    :param server: Connected PlexServer device instance
    :param options: Typed search options from the remote
    :return: SearchResults dataclass
    """
    query: str = (options.query or "").strip()
    media_id: str | None = options.media_id
    media_type: str | None = options.media_type
    paging = options.paging
    limit: int = int(
        (paging.limit if paging and paging.limit else None) or server.device_config.page_size or DEFAULT_PAGE_SIZE
    )
    page: int = int((paging.page if paging and paging.page else None) or 1)

    if not query:
        return SearchResults(media=[], pagination=Pagination(limit=0, page=1, count=0))

    plex = server._plex
    if plex is None:
        return SearchResults(media=[], pagination=Pagination(limit=0, page=1, count=0))

    try:
        return await server.run_blocking(
            lambda: _search_sync(server, plex, query, media_id, media_type, page, limit),
        )
    except Exception as ex:
        _LOG.error("Error searching media (query=%s): %s", query, ex, exc_info=True)
        return SearchResults(media=[], pagination=Pagination(limit=0, page=1, count=0))


# ---------------------------------------------------------------------------
# Synchronous helpers (run in executor)
# ---------------------------------------------------------------------------


def _empty_response() -> BrowseResults:
    return BrowseResults(
        media=_make_item("root", "Plex", media_class=MediaClass.DIRECTORY, can_browse=True),
        pagination=Pagination(limit=0, page=1, count=None),
    )


def _browse_sync(
    server: "PlexServer", plex: PlexApiServer, media_id: str | None, media_type: str | None, page: int, limit: int
) -> BrowseResults:
    """Synchronous browse logic (runs in thread pool)."""

    sort = server.device_config.sort_order or "titleSort:asc"

    # ── ROOT: list all libraries ────────────────────────────────────────────
    if not media_id or media_type in (None, "root", "library_root"):
        return _browse_root(server, plex)

    # ── On Deck ─────────────────────────────────────────────────────────────
    if media_type == "on_deck":
        return _browse_on_deck(server, plex, page, limit)

    # ── Plex's rows: home (Discover), post-play (Up Next), related ──────────
    if media_type == "hubs":
        return _browse_hubs(plex, media_id)

    if media_type == "hub":
        return _browse_hub(server, plex, media_id, page, limit)

    # ── Playlists and collections ───────────────────────────────────────────
    if media_type == "playlists":
        return _browse_playlists(server, plex, page, limit)

    if media_type == "collections":
        return _browse_collections(server, plex, media_id, page, limit)

    if media_type in ("playlist", "collection"):
        return _browse_container(server, plex, media_id, page, limit)

    # ── Live TV channels ────────────────────────────────────────────────────
    if media_type == "live_tv":
        return _browse_live_tv(server, plex, page, limit)

    # ── Library-level views ─────────────────────────────────────────────────
    if media_type in ("movie_library", "show_library", "music_library"):
        return _browse_library(server, plex, media_id, media_type)

    # ── All Movies ──────────────────────────────────────────────────────────
    if media_type == "movies":
        return _browse_movies(server, plex, media_id, sort, page, limit)

    if media_type == "movies_recent":
        return _browse_movies_recent(server, plex, media_id, page, limit)

    # ── All Shows ───────────────────────────────────────────────────────────
    if media_type == "shows":
        return _browse_shows(server, plex, media_id, sort, page, limit)

    if media_type == "shows_recent":
        return _browse_shows_recent(server, plex, media_id, page, limit)

    # ── Show → Seasons ───────────────────────────────────────────────────────
    if media_type == "show":
        return _browse_seasons(server, plex, media_id)

    # ── Season → Episodes ────────────────────────────────────────────────────
    if media_type == "season":
        return _browse_episodes(server, plex, media_id)

    # ── All Artists ─────────────────────────────────────────────────────────
    if media_type == "artists":
        return _browse_artists(server, plex, media_id, sort, page, limit)

    if media_type == "music_recent":
        return _browse_music_recent(server, plex, media_id, page, limit)

    # ── Artist → Albums ─────────────────────────────────────────────────────
    if media_type == "artist":
        return _browse_albums(server, plex, media_id)

    # ── Album → Tracks ──────────────────────────────────────────────────────
    if media_type == "album":
        return _browse_tracks(server, plex, media_id)

    _LOG.warning("Unknown media_type for browse: %s (media_id=%s)", media_type, media_id)
    return _browse_root(server, plex)


def _browse_on_deck(server: "PlexServer", plex: PlexApiServer, page: int, limit: int) -> BrowseResults:
    """Return all On Deck items (in-progress content) across all libraries."""
    all_items = plex.continueWatching()
    start = (page - 1) * limit
    items = all_items[start : start + limit]

    children = []
    for item in items:
        item_type = getattr(item, "type", "")
        if item_type == "episode":
            show_title = getattr(item, "grandparentTitle", None)
            season_num = getattr(item, "parentIndex", None)
            ep_num = getattr(item, "index", None)
            subtitle = f"S{season_num:02d}E{ep_num:02d}" if season_num and ep_num else None
            children.append(
                _make_item(
                    str(item.ratingKey),
                    item.title,
                    subtitle=subtitle,
                    artist=show_title,
                    media_class=MediaClass.EPISODE,
                    media_type=MediaContentType.EPISODE,
                    can_play=True,
                    thumbnail=_episode_thumb(server, item),
                    duration=int(item.duration / 1000) if getattr(item, "duration", None) else None,
                )
            )
        elif item_type == "movie":
            children.append(
                _make_item(
                    str(item.ratingKey),
                    item.title,
                    subtitle=str(item.year) if getattr(item, "year", None) else None,
                    media_class=MediaClass.MOVIE,
                    media_type=MediaContentType.MOVIE,
                    can_play=True,
                    thumbnail=_item_thumb(server, item),
                    duration=int(item.duration / 1000) if getattr(item, "duration", None) else None,
                )
            )
        else:
            children.append(
                _make_item(
                    str(item.ratingKey),
                    item.title,
                    media_class=MediaClass.DIRECTORY,
                    media_type=item_type,
                    can_play=True,
                    thumbnail=_thumb_url(server, getattr(item, "thumb", None)),
                )
            )

    parent = _make_item(
        "on_deck",
        "On Deck",
        media_class=MediaClass.DIRECTORY,
        media_type="on_deck",
        can_browse=True,
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), len(all_items), page, limit),
    )


def _browse_root(server: "PlexServer", plex: PlexApiServer) -> BrowseResults:
    """Return top-level library sections."""
    sections = plex.library.sections()
    children: list[BrowseMediaItem] = [
        _make_item(
            "on_deck",
            "On Deck",
            media_class=MediaClass.DIRECTORY,
            media_type="on_deck",
            can_browse=True,
        ),
    ]
    if _has_live_tv(plex):
        children.append(
            _make_item(
                "live_tv",
                "Live TV",
                media_class=MediaClass.DIRECTORY,
                media_type="live_tv",
                can_browse=True,
            )
        )
    children.append(
        _make_item(
            HOME_HUBS_PATH,
            "Discover",
            media_class=MediaClass.DIRECTORY,
            media_type="hubs",
            can_browse=True,
        )
    )
    # What Plex suggests after the item playing now (next episode, similar titles).
    session = getattr(server, "_session", None)
    rating_key = getattr(session, "ratingKey", None)
    if rating_key and not getattr(session, "live", False):
        children.append(
            _make_item(
                f"/hubs/metadata/{rating_key}/postplay",
                "Up Next",
                media_class=MediaClass.DIRECTORY,
                media_type="hubs",
                can_browse=True,
            )
        )
    children.append(
        _make_item(
            "playlists",
            "Playlists",
            media_class=MediaClass.PLAYLIST,
            media_type="playlists",
            can_browse=True,
        )
    )
    for section in sections:
        mt = _SECTION_TYPE_MAP.get(section.type)
        if mt is None:
            continue
        children.append(
            _make_item(
                str(section.key),
                section.title,
                media_class=MediaClass.DIRECTORY,
                media_type=mt,
                can_browse=True,
                can_search=True,
                thumbnail=_thumb_url(server, getattr(section, "thumb", None)),
            )
        )

    root = _make_item(
        "root",
        "Plex",
        media_class=MediaClass.DIRECTORY,
        can_browse=True,
        children=children,
    )
    total = len(children)
    return BrowseResults(
        media=root,
        pagination=_pagination(total, total, 1, total or 1),
    )


def _browse_library(server: "PlexServer", plex: PlexApiServer, section_key: str, media_type: str) -> BrowseResults:
    """Return sub-categories for a library section (All Items / Recently Added)."""
    section = plex.library.sectionByID(int(section_key))

    if media_type == "movie_library":
        sub_all = _make_item(
            section_key,
            "All Movies",
            media_type="movies",
            media_class=MediaClass.MOVIE,
            can_browse=True,
            can_search=True,
        )
        sub_rec = _make_item(
            section_key,
            "Recently Added",
            media_type="movies_recent",
            media_class=MediaClass.MOVIE,
            can_browse=True,
        )
    elif media_type == "show_library":
        sub_all = _make_item(
            section_key,
            "All Shows",
            media_type="shows",
            media_class=MediaClass.TV_SHOW,
            can_browse=True,
            can_search=True,
        )
        sub_rec = _make_item(
            section_key,
            "Recently Added",
            media_type="shows_recent",
            media_class=MediaClass.TV_SHOW,
            can_browse=True,
        )
    else:  # music_library
        sub_all = _make_item(
            section_key,
            "All Artists",
            media_type="artists",
            media_class=MediaClass.ARTIST,
            can_browse=True,
            can_search=True,
        )
        sub_rec = _make_item(
            section_key,
            "Recently Added",
            media_type="music_recent",
            media_class=MediaClass.ALBUM,
            can_browse=True,
        )

    sub_col = _make_item(
        section_key,
        "Collections",
        media_type="collections",
        media_class=MediaClass.DIRECTORY,
        can_browse=True,
    )

    thumb = _thumb_url(server, getattr(section, "thumb", None))
    children = [sub_all, sub_rec, sub_col]
    parent = _make_item(
        section_key,
        section.title,
        media_class=MediaClass.DIRECTORY,
        media_type=media_type,
        thumbnail=thumb,
        can_browse=True,
        can_search=True,
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), len(children), 1, len(children)),
    )


def _browse_movies(
    server: "PlexServer", plex: PlexApiServer, section_key: str, sort: str, page: int, limit: int
) -> BrowseResults:
    section: MovieSection = plex.library.sectionByID(int(section_key))
    start = (page - 1) * limit
    movies = section.search(
        libtype="movie",
        sort=sort,
        container_start=start,
        container_size=limit,
        maxresults=limit,
    )
    total = len(section.search(libtype="movie"))  # total count

    children = [
        _make_item(
            str(m.ratingKey),
            m.title,
            subtitle=str(m.year) if getattr(m, "year", None) else None,
            media_class=MediaClass.MOVIE,
            media_type=MediaContentType.MOVIE,
            can_play=True,
            thumbnail=_item_thumb(server, m),
            duration=int(getattr(m, "duration", 0) / 1000) if getattr(m, "duration", None) else None,
        )
        for m in movies
    ]
    parent = _make_item(
        section_key,
        section.title,
        media_class=MediaClass.DIRECTORY,
        can_browse=True,
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), total, page, limit),
    )


def _browse_movies_recent(
    server: "PlexServer", plex: PlexApiServer, section_key: str, page: int, limit: int
) -> BrowseResults:
    section: MovieSection = plex.library.sectionByID(int(section_key))
    all_recent = section.recentlyAdded(maxresults=100, libtype="movie")
    start = (page - 1) * limit
    movies = all_recent[start : start + limit]

    children = [
        _make_item(
            str(m.ratingKey),
            m.title,
            subtitle=str(m.year) if getattr(m, "year", None) else None,
            media_class=MediaClass.MOVIE,
            media_type=MediaContentType.MOVIE,
            can_play=True,
            thumbnail=_thumb_url(server, getattr(m, "thumb", None)),
            duration=int(getattr(m, "duration", 0) / 1000) if getattr(m, "duration", None) else None,
        )
        for m in movies
    ]
    parent = _make_item(
        section_key,
        "Recently Added",
        media_class=MediaClass.DIRECTORY,
        can_browse=True,
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), len(all_recent), page, limit),
    )


def _browse_shows(
    server: "PlexServer", plex: PlexApiServer, section_key: str, sort: str, page: int, limit: int
) -> BrowseResults:
    section: ShowSection = plex.library.sectionByID(int(section_key))
    start = (page - 1) * limit
    shows = section.search(
        libtype="show",
        sort=sort,
        container_start=start,
        container_size=limit,
        maxresults=limit,
    )
    total = len(section.search(libtype="show"))

    children = [
        _make_item(
            str(s.ratingKey),
            s.title,
            media_class=MediaClass.TV_SHOW,
            media_type="show",
            can_browse=True,
            thumbnail=_thumb_url(server, getattr(s, "thumb", None)),
        )
        for s in shows
    ]
    parent = _make_item(
        section_key,
        section.title,
        media_class=MediaClass.DIRECTORY,
        can_browse=True,
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), total, page, limit),
    )


def _browse_shows_recent(
    server: "PlexServer", plex: PlexApiServer, section_key: str, page: int, limit: int
) -> BrowseResults:
    section: ShowSection = plex.library.sectionByID(int(section_key))
    all_recent = section.recentlyAdded(maxresults=100, libtype="episode")
    # Group by show to avoid duplicates
    seen: set[str] = set()
    unique_shows: list = []
    for ep in all_recent:
        show_key = str(getattr(ep, "grandparentRatingKey", ""))
        if show_key and show_key not in seen:
            seen.add(show_key)
            unique_shows.append(ep)

    start = (page - 1) * limit
    page_shows = unique_shows[start : start + limit]

    children = [
        _make_item(
            str(getattr(ep, "grandparentRatingKey", ep.ratingKey)),
            getattr(ep, "grandparentTitle", ep.title),
            media_class=MediaClass.TV_SHOW,
            media_type="show",
            can_browse=True,
            thumbnail=_thumb_url(server, getattr(ep, "grandparentThumb", None)),
        )
        for ep in page_shows
    ]
    parent = _make_item(
        section_key,
        "Recently Added",
        media_class=MediaClass.DIRECTORY,
        can_browse=True,
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), len(unique_shows), page, limit),
    )


def _browse_seasons(server: "PlexServer", plex: PlexApiServer, show_rating_key: str) -> BrowseResults:
    show = plex.fetchItem(int(show_rating_key))
    seasons = show.seasons()

    children = [
        _make_item(
            str(s.ratingKey),
            s.title,
            media_class=MediaClass.SEASON,
            media_type=MediaContentType.SEASON,
            can_browse=True,
            thumbnail=_thumb_url(server, getattr(s, "thumb", None)),
        )
        for s in seasons
    ]
    children.append(
        _make_item(
            f"/library/metadata/{show_rating_key}/related",
            "More Like This",
            media_class=MediaClass.DIRECTORY,
            media_type="hubs",
            can_browse=True,
        )
    )
    parent = _make_item(
        show_rating_key,
        show.title,
        media_class=MediaClass.TV_SHOW,
        can_browse=True,
        thumbnail=_thumb_url(server, getattr(show, "thumb", None)),
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), len(children), 1, len(children) or 1),
    )


def _browse_episodes(server: "PlexServer", plex: PlexApiServer, season_rating_key: str) -> BrowseResults:
    season = plex.fetchItem(int(season_rating_key))
    episodes = season.episodes()

    children = [
        _make_item(
            str(ep.ratingKey),
            f"{ep.index}. {ep.title}" if ep.index else ep.title,
            subtitle=getattr(ep, "grandparentTitle", None),
            media_class=MediaClass.EPISODE,
            media_type=MediaContentType.EPISODE,
            can_play=True,
            thumbnail=_episode_thumb(server, ep),
            duration=int(getattr(ep, "duration", 0) / 1000) if getattr(ep, "duration", None) else None,
        )
        for ep in episodes
    ]
    parent = _make_item(
        season_rating_key,
        season.title,
        media_class=MediaClass.SEASON,
        can_browse=True,
        thumbnail=_thumb_url(server, getattr(season, "thumb", None)),
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), len(children), 1, len(children) or 1),
    )


def _browse_artists(
    server: "PlexServer", plex: PlexApiServer, section_key: str, sort: str, page: int, limit: int
) -> BrowseResults:
    section: MusicSection = plex.library.sectionByID(int(section_key))
    start = (page - 1) * limit
    artists = section.search(
        libtype="artist",
        sort=sort,
        container_start=start,
        container_size=limit,
        maxresults=limit,
    )
    total = len(section.search(libtype="artist"))

    children = [
        _make_item(
            str(a.ratingKey),
            a.title,
            media_class=MediaClass.ARTIST,
            media_type=MediaContentType.ARTIST,
            can_browse=True,
            thumbnail=_thumb_url(server, getattr(a, "thumb", None)),
        )
        for a in artists
    ]
    parent = _make_item(
        section_key,
        section.title,
        media_class=MediaClass.DIRECTORY,
        can_browse=True,
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), total, page, limit),
    )


def _browse_music_recent(
    server: "PlexServer", plex: PlexApiServer, section_key: str, page: int, limit: int
) -> BrowseResults:
    section: MusicSection = plex.library.sectionByID(int(section_key))
    all_recent = section.recentlyAdded(maxresults=100, libtype="album")
    start = (page - 1) * limit
    albums = all_recent[start : start + limit]

    children = [
        _make_item(
            str(a.ratingKey),
            a.title,
            media_class=MediaClass.ALBUM,
            media_type=MediaContentType.ALBUM,
            artist=getattr(a, "parentTitle", None),
            can_browse=True,
            thumbnail=_thumb_url(server, getattr(a, "thumb", None)),
        )
        for a in albums
    ]
    parent = _make_item(
        section_key,
        "Recently Added",
        media_class=MediaClass.DIRECTORY,
        can_browse=True,
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), len(all_recent), page, limit),
    )


def _browse_albums(server: "PlexServer", plex: PlexApiServer, artist_rating_key: str) -> BrowseResults:
    artist = plex.fetchItem(int(artist_rating_key))
    albums = artist.albums()

    children = [
        _make_item(
            str(a.ratingKey),
            a.title,
            media_class=MediaClass.ALBUM,
            media_type=MediaContentType.ALBUM,
            can_browse=True,
            thumbnail=_thumb_url(server, getattr(a, "thumb", None)),
        )
        for a in albums
    ]
    parent = _make_item(
        artist_rating_key,
        artist.title,
        media_class=MediaClass.ARTIST,
        can_browse=True,
        thumbnail=_thumb_url(server, getattr(artist, "thumb", None)),
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), len(children), 1, len(children) or 1),
    )


def _browse_tracks(server: "PlexServer", plex: PlexApiServer, album_rating_key: str) -> BrowseResults:
    album = plex.fetchItem(int(album_rating_key))
    tracks = album.tracks()

    children = [
        _make_item(
            str(t.ratingKey),
            f"{t.index}. {t.title}" if t.index else t.title,
            subtitle=getattr(t, "parentTitle", None),
            media_class=MediaClass.TRACK,
            media_type=MediaContentType.TRACK,
            can_play=True,
            artist=getattr(t, "grandparentTitle", None),
            album=getattr(t, "parentTitle", None),
            duration=int(getattr(t, "duration", 0) / 1000) if getattr(t, "duration", None) else None,
            thumbnail=_thumb_url(server, getattr(t, "thumb", None) or getattr(album, "thumb", None)),
        )
        for t in tracks
    ]
    parent = _make_item(
        album_rating_key,
        album.title,
        media_class=MediaClass.ALBUM,
        can_browse=True,
        thumbnail=_thumb_url(server, getattr(album, "thumb", None)),
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), len(children), 1, len(children) or 1),
    )


def _hubs_title(path: str) -> str:
    """Name a list of hubs after where it came from."""
    if path == HOME_HUBS_PATH:
        return "Discover"
    if path.endswith("/postplay"):
        return "Up Next"
    return "More Like This"


def _browse_hubs(plex, path: str) -> BrowseResults:
    """
    List Plex's rows (hubs) at a path as folders: the home screen, post-play or related.

    A hub is addressed by the list it came from plus its identifier rather than by its
    own key, because some hubs (post-play in particular) carry their items inline and
    have no key of their own. Empty rows are left out, and so are rows of photos or
    extras (trailers and the like), which can't be played from here.
    """
    hubs = [hub for hub in plex.fetchItems(path, cls=Hub) if hub.size and hub.type not in UNPLAYABLE_HUB_TYPES]
    children = [
        _make_item(
            f"{path}{HUB_SEPARATOR}{hub.hubIdentifier}",
            hub.title,
            media_class=MediaClass.DIRECTORY,
            media_type="hub",
            can_browse=True,
        )
        for hub in hubs
    ]
    parent = _make_item(
        path,
        _hubs_title(path),
        media_class=MediaClass.DIRECTORY,
        media_type="hubs",
        can_browse=True,
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), len(children), 1, len(children) or 1),
    )


def _browse_hub(server, plex, media_id: str, page: int, limit: int) -> BrowseResults:
    """List the items in one of Plex's rows."""
    path, _, identifier = media_id.rpartition(HUB_SEPARATOR)
    hub = next(
        (h for h in plex.fetchItems(path, cls=Hub) if h.hubIdentifier == identifier),
        None,
    )
    return _item_list(
        server,
        media_id,
        hub.title if hub else _hubs_title(path),
        hub.items() if hub else [],
        page,
        limit,
        media_type="hub",
    )


def _browse_playlists(server, plex, page: int, limit: int) -> BrowseResults:
    return _item_list(
        server,
        "playlists",
        "Playlists",
        plex.playlists(),
        page,
        limit,
        media_type="playlists",
    )


def _has_live_tv(plex: PlexApiServer) -> bool:
    """Whether to offer Live TV. A failed check only hides it, never the libraries."""
    try:
        return bool(live_tv.dvrs(plex))
    except Exception as ex:
        _LOG.debug("Live TV unavailable: %s", ex)
        return False


def _browse_live_tv(server: "PlexServer", plex: PlexApiServer, page: int, limit: int) -> BrowseResults:
    """
    List the DVR's channels with what is on now.

    A channel has no library key, so its ID is its path on the server. Picking one works
    only if the Plex app on the TV can tune a channel it is sent.
    """
    all_channels: list[live_tv.Channel] = []
    programmes: dict[tuple[str, str], live_tv.Programme] = {}
    for dvr in live_tv.dvrs(plex):
        all_channels.extend(live_tv.channels(plex, dvr))
        try:
            programmes.update(
                {(str(dvr["key"]), key): programme for key, programme in live_tv.on_now(plex, dvr).items()}
            )
        except Exception as ex:
            _LOG.warning("Live TV guide unavailable, listing channels without programmes: %s", ex)

    start = (page - 1) * limit
    children = []
    for channel in all_channels[start : start + limit]:
        # The title is the larger line on the Remote. A series shows its episode over the
        # show's name, anything else its own name over the channel's.
        programme = programmes.get((channel.dvr, channel.id))
        title, subtitle = channel.label, None
        if programme and programme.title:
            title, subtitle = programme.title, programme.show or channel.label
        children.append(
            _make_item(
                channel.path,
                title[:MAX_TEXT],
                subtitle=subtitle[:MAX_TEXT] if subtitle else None,
                media_class=MediaClass.CHANNEL,
                media_type=MediaContentType.CHANNEL,
                can_play=True,
                thumbnail=_thumb_url(server, channel.thumb),
            )
        )
    parent = _make_item(
        "live_tv",
        "Live TV",
        media_class=MediaClass.DIRECTORY,
        media_type="live_tv",
        can_browse=True,
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), len(all_channels), page, limit),
    )


def _browse_collections(server, plex, section_key: str, page: int, limit: int) -> BrowseResults:
    section: LibrarySection = plex.library.sectionByID(int(section_key))
    return _item_list(
        server,
        section_key,
        "Collections",
        section.collections(),
        page,
        limit,
        media_type="collections",
    )


def _browse_container(server, plex, rating_key: str, page: int, limit: int) -> BrowseResults:
    """List what's in a playlist or a collection."""
    container = plex.fetchItem(int(rating_key))
    return _item_list(
        server,
        rating_key,
        container.title,
        container.items(),
        page,
        limit,
        media_type=getattr(container, "type", None),
        thumbnail=_thumb_url(server, getattr(container, "thumb", None)),
    )


def _item_list(
    server,
    media_id: str,
    title: str,
    all_items: list,
    page: int,
    limit: int,
    *,
    media_type: str | None = None,
    thumbnail: str | None = None,
) -> BrowseResults:
    """One page of mixed Plex items, each shown according to its own type."""
    start = (page - 1) * limit
    children = [_media_item(server, item) for item in all_items[start : start + limit]]
    parent = _make_item(
        media_id,
        title,
        media_class=MediaClass.DIRECTORY,
        media_type=media_type,
        can_browse=True,
        thumbnail=thumbnail,
        children=children,
    )
    return BrowseResults(
        media=parent,
        pagination=_pagination(len(children), len(all_items), page, limit),
    )


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


def _search_sync(
    server: "PlexServer",
    plex: PlexApiServer,
    query: str,
    media_id: str | None,
    _media_type: str | None,
    page: int,
    limit: int,
) -> SearchResults:
    """Synchronous search logic (runs in thread pool)."""
    results: list[BrowseMediaItem] = []

    # If media_id points to a specific section, scope the search there
    if media_id and media_id != "root":
        try:
            section: LibrarySection = plex.library.sectionByID(int(media_id))
            raw = section.search(title=query, maxresults=200)
        except Exception:
            raw = plex.library.search(title=query, maxresults=200)
    else:
        raw = plex.library.search(title=query, maxresults=200)

    for item in raw:
        results.append(_media_item(server, item))

    total = len(results)
    start = (page - 1) * limit
    page_results = results[start : start + limit]

    return SearchResults(
        media=page_results,
        pagination=_pagination(len(page_results), total, page, limit),
    )


def _media_item(server: "PlexServer", item: Any) -> BrowseMediaItem:
    """Build a browse entry for any Plex item, from its own type."""
    media_class, item_media_type, can_play, can_browse = _classify_item(item)
    return _make_item(
        str(item.ratingKey),
        item.title,
        subtitle=_search_subtitle(item, item_media_type),
        media_class=media_class,
        media_type=item_media_type,
        can_play=can_play,
        can_browse=can_browse,
        thumbnail=_item_thumb(server, item),
        artist=getattr(item, "grandparentTitle", None) or getattr(item, "parentTitle", None),
        album=getattr(item, "parentTitle", None) if item_media_type == "track" else None,
        duration=int(getattr(item, "duration", 0) / 1000) if getattr(item, "duration", None) else None,
    )


def _classify_item(item: Any) -> tuple[str, str, bool, bool]:
    """Return (media_class, media_type, can_play, can_browse) for a plexapi item."""
    t = getattr(item, "type", "")
    match t:
        case "movie":
            return "movie", "movie", True, False
        case "show":
            return "tv_show", "show", False, True
        case "season":
            return "season", "season", False, True
        case "episode":
            return "episode", "episode", True, False
        case "artist":
            return "artist", "artist", False, True
        case "album":
            return "album", "album", False, True
        case "track":
            return "track", "track", True, False
        case "playlist":
            return "playlist", "playlist", True, True
        case "collection":
            return "directory", "collection", False, True
        case _:
            # Nothing to open it with (e.g. a photo or clip in a hub): show it, no more.
            return "directory", t or "directory", False, False


def _search_subtitle(item: Any, media_type: str) -> str | None:
    """Return a contextual subtitle string for a search result item."""
    match media_type:
        case "movie":
            year = getattr(item, "year", None)
            return str(year) if year else None
        case "episode":
            return getattr(item, "grandparentTitle", None)
        case "track":
            return getattr(item, "parentTitle", None)
        case "album":
            year = getattr(item, "year", None)
            return str(year) if year else None
        case "playlist" | "collection":
            count = getattr(item, "leafCount", None) or getattr(item, "childCount", None)
            return f"{count} items" if count else None
        case _:
            return None
