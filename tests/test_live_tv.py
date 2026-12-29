"""The Live TV channel list. Responses follow the JSON of a real server (PMS 1.43.6)."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from test_now_playing import device  # also puts intg-plex on the import path

import browser
import live_tv

EPG = "tv.plex.providers.epg.xmltv:18"
NOW = 1000
LOGO = "https://art.test/logo.png?v=1"


def airing(channel, begins, ends):
    return {"channelIdentifier": channel, "beginsAt": begins, "endsAt": ends}


PAGES = {
    "/livetv/dvrs": {"Dvr": [{"key": "18", "epgIdentifier": EPG}]},
    f"/{EPG}/lineups/dvr/channels": {
        "Channel": [
            {"id": "C2.146.test", "vcn": "2", "title": "Brit Com", "callSign": "Brit Com", "thumb": LOGO},
            {"id": "a/b c", "vcn": "102", "callSign": "Seven"},
            {"id": "news", "vcn": "112", "title": "News"},
            {"title": "No id"},
        ]
    },
    f"/{EPG}/grid": {
        "Metadata": [
            {
                "title": "The Last Dig",
                "grandparentTitle": "Detectorists",
                # The same programme again later: only the airing under way counts.
                "Media": [airing("C2.146.test", 900, 1100), airing("news", 1100, 1200)],
            },
            {"title": "Ended", "Media": [airing("a/b c", 800, 1000)]},
            {"title": "Film", "Media": [airing("a/b c", 1000, 1200)]},
        ]
    },
}


class LiveTvTests(unittest.TestCase):
    def setUp(self):
        self.server = device()
        self.plex = self.server._plex
        self.plex._showSecrets = False
        self.pages = dict(PAGES)
        self.plex._session = SimpleNamespace(get=Mock(side_effect=self.get))
        patcher = patch.object(live_tv.time, "time", return_value=NOW)
        patcher.start()
        self.addCleanup(patcher.stop)

    def get(self, url, **_kwargs):
        response = requests.Response()
        page = self.pages.get(url.removeprefix("http://localhost:32400"))
        response.status_code, response.url = (200, url) if page is not None else (500, url)
        response.json = lambda **_: {"MediaContainer": page}
        return response

    def browse(self, page=1, limit=20):
        return browser._browse_sync(self.server, self.plex, "live_tv", "live_tv", page, limit)

    def root_titles(self):
        self.plex.library = SimpleNamespace(sections=lambda: [])
        return [item.title for item in browser._browse_root(self.server, self.plex).media.items]

    def test_series_show_episode_over_show_and_movies_name_over_channel(self):
        result = self.browse()
        self.assertEqual(
            [(i.title, i.subtitle, i.media_type) for i in result.media.items],
            [
                ("The Last Dig", "Detectorists", "channel"),
                ("Film", "102 Seven", "channel"),
                ("112 News", None, "channel"),
            ],
        )
        self.assertIn("art.test", result.media.items[0].thumbnail)
        self.assertIsNone(result.media.items[1].thumbnail)

    def test_show_without_an_episode_name_keeps_the_channel(self):
        for title in ("ABC News", "", None):
            item = {"title": title, "grandparentTitle": "ABC News", "Media": [airing("news", 900, 1100)]}
            self.pages[f"/{EPG}/grid"] = {"Metadata": [item]}
            last = self.browse().media.items[2]
            self.assertEqual((last.title, last.subtitle), ("ABC News", "112 News"))

    def test_show_leads_when_the_episode_only_has_a_number(self):
        for title, expected in (
            ("Episode 67", ("Tipping Point", "Episode 67")),
            ("Ep. 4", ("Tipping Point", "Ep. 4")),
            ("Episode 4: The Return", ("Episode 4: The Return", "Tipping Point")),
        ):
            item = {"title": title, "grandparentTitle": "Tipping Point", "Media": [airing("news", 900, 1100)]}
            self.pages[f"/{EPG}/grid"] = {"Metadata": [item]}
            last = self.browse().media.items[2]
            self.assertEqual((last.title, last.subtitle), expected)

    def test_channels_can_be_picked_by_an_id_that_play_accepts(self):
        for item in self.browse().media.items:
            self.assertEqual((item.can_play, item.can_browse), (True, False))
            self.assertTrue(live_tv.is_channel_path(item.media_id))

    def test_channel_id_is_its_escaped_path_on_the_server(self):
        self.assertEqual(
            [i.media_id for i in self.browse().media.items][:2],
            ["/livetv/dvrs/18/channels/C2.146.test", "/livetv/dvrs/18/channels/a%2Fb%20c"],
        )

    def test_pages(self):
        result = self.browse(page=2, limit=2)
        self.assertEqual([i.title for i in result.media.items], ["112 News"])
        self.assertEqual(result.pagination.count, 3)

    def test_channels_survive_a_missing_guide(self):
        del self.pages[f"/{EPG}/grid"]
        with self.assertLogs(browser._LOG, "WARNING") as logs:
            result = self.browse()
        self.assertEqual(
            [(i.title, i.subtitle) for i in result.media.items],
            [("2 Brit Com", None), ("102 Seven", None), ("112 News", None)],
        )
        self.assertNotIn("test-token", "".join(logs.output))

    def test_only_reads_and_keeps_the_token_out_of_the_url(self):
        self.browse()
        for call in self.plex._session.get.call_args_list:
            self.assertNotIn("test-token", call.args[0])
            self.assertEqual(call.kwargs["headers"]["X-Plex-Token"], "test-token")
            self.assertNotIn("/tune", call.args[0])

    def test_root_offers_live_tv_only_when_it_is_set_up(self):
        self.assertEqual(self.root_titles(), ["On Deck", "Live TV", "Discover", "Playlists"])
        self.pages["/livetv/dvrs"] = {}
        self.assertNotIn("Live TV", self.root_titles())
        del self.pages["/livetv/dvrs"]
        self.assertEqual(self.root_titles(), ["On Deck", "Discover", "Playlists"])


if __name__ == "__main__":
    unittest.main()
