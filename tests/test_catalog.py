"""Offline coverage of the catalog search endpoint."""
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from app import app


TRACK = dict(kind="song", trackName="שיר", artistName="Artist", collectionName="Record",
             trackId=123, trackTimeMillis=245200, trackViewUrl="https://example.org/ignore")
MATCH = dict(track_name="שיר", artist_name="Artist", release_name="Record")
SPOTIFY_ID = "1ypKRIPxUO01d6dQ6v6KrG"


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def search(self, q, source, **params):
        return self.client.get("/api/search", query_string=dict(q=q, source=source, **params))

    @patch("app.search_songs")
    @patch("catalog._request")
    def test_routing_and_validation(self, request, youtube):
        youtube.return_value = {"results": [], "next": None}
        self.client.get("/api/search?q=example")
        youtube.assert_called_once_with("example", None)
        self.assertEqual(self.search("test", "unknown").status_code, 400)
        self.assertEqual(self.search("x" * 301, "apple").status_code, 400)
        self.assertEqual(self.search(" ", "apple").json["results"], [])
        self.assertEqual(self.search("test", "spotify", offset=20).json["results"], [])
        request.assert_not_called()
        youtube.assert_called_once()

    @patch("catalog._request")
    def test_shared_search_and_ordered_spotify_matches(self, request):
        query = "שיר & Artist"
        request.side_effect = [
            {"results": [TRACK, TRACK, None, dict(TRACK, trackId=2, kind="music-video"),
                         dict(TRACK, trackId=3, isStreamable=False),
                         dict(TRACK, trackId=4, trackName="Live"),
                         dict(TRACK, trackId=5, trackName="Remix")]},
            [dict(MATCH, track_name="Remix", spotify_track_ids=["B" * 22]),
             dict(MATCH, track_name="Live", spotify_track_ids=["invalid"]),
             dict(MATCH, spotify_track_ids=["../bad", SPOTIFY_ID])],
        ]
        apple = self.search(query, "apple").json["results"]
        self.assertEqual(len(apple), 3)
        self.assertEqual(apple[0]["duration"], 245)
        self.assertEqual(apple[0]["url"], "https://music.apple.com/il/song/123")
        params = parse_qs(urlsplit(request.call_args.args[0]).query)
        self.assertEqual(params["term"], [query])
        spotify = self.search(query, "spotify").json["results"]
        self.assertEqual(request.call_args.args[1][0], MATCH)
        self.assertEqual([r["title"] for r in spotify], ["שיר", "Remix"])
        self.assertEqual(spotify[0]["url"], "https://open.spotify.com/track/" + SPOTIFY_ID)
        self.assertEqual(self.search(query, "apple").json["results"], apple)
        self.assertEqual(self.search(query, "spotify").json["results"], spotify)
        self.assertEqual(request.call_count, 2)

    @patch("catalog._request")
    def test_spotify_fallback_without_apple(self, request):
        request.side_effect = [
            TimeoutError(),
            [dict(recording_name="שיר", artist_credit_name="Artist", release_name="Record")],
            [dict(MATCH, spotify_track_ids=[SPOTIFY_ID])],
        ]
        track = self.search("fallback", "spotify").json["results"][0]
        self.assertEqual(track["url"], "https://open.spotify.com/track/" + SPOTIFY_ID)

    @patch("catalog._request")
    def test_no_invented_links_or_cached_failures(self, request):
        request.side_effect = [{"results": [TRACK]}, TimeoutError(), [dict(MATCH, spotify_track_ids=[])],
                               [], {"unexpected": True}, {"results": []}]
        self.assertEqual(self.search("outage", "spotify").status_code, 503)
        self.assertEqual(self.search("outage", "spotify").json["results"], [])
        self.assertEqual(self.search("empty", "apple").status_code, 503)
        self.assertEqual(self.search("empty", "apple").json["results"], [])
