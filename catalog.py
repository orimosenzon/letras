"""Song discovery and external links. Only YouTube videos enter the Letras player."""
import json
import re
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from transcriber import _short_cache


_LIMIT = 25
_LABS = "https://labs.api.listenbrainz.org/"
_LOOKUP_ERRORS = (OSError, HTTPException, ValueError)


def _request(url, batch=None):
    headers = {"User-Agent": "Letras/1.0 (https://github.com/orimosenzon/letras)"}
    body = None
    if batch is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(batch).encode()
    with urlopen(Request(url, data=body, headers=headers), timeout=6) as response:
        return json.load(response)


def _rows(data):
    if not isinstance(data, list):
        raise ValueError("Unexpected catalog response")
    return [row for row in data if isinstance(row, dict)]


def _text(value):
    return value.strip() if isinstance(value, str) else ""


@_short_cache(128, 300, bool)
def _apple_tracks(query):
    params = urlencode(dict(term=query, media="music", entity="song", country="il", limit=_LIMIT))
    data = _request("https://itunes.apple.com/search?" + params)
    rows = _rows(data.get("results") if isinstance(data, dict) else None)
    tracks, seen = [], set()
    for row in rows:
        track_id = row.get("trackId")
        title, artist = _text(row.get("trackName")), _text(row.get("artistName"))
        if (row.get("kind") != "song" or row.get("isStreamable") is False or not title or
                not artist or type(track_id) is not int or track_id <= 0 or track_id in seen):
            continue
        seen.add(track_id)
        ms = row.get("trackTimeMillis")
        tracks.append(dict(title=title, artist=artist, album=_text(row.get("collectionName")),
                           duration=round(ms / 1000) if type(ms) is int and ms > 0 else None,
                           url=f"https://music.apple.com/il/song/{track_id}"))
    return tracks


def _recordings(query):
    """MusicBrainz can supply candidates even when Apple's search is unavailable."""
    rows = _rows(_request(_LABS + "recording-search/json", [{"query": query}]))
    tracks = []
    for row in rows[:_LIMIT]:
        title, artist = _text(row.get("recording_name")), _text(row.get("artist_credit_name"))
        if title and artist:
            tracks.append(dict(title=title, artist=artist, album=_text(row.get("release_name"))))
    return tracks


@_short_cache(128, 300, bool)
def _spotify_tracks(query):
    # Apple's localized search covers Hebrew titles and transliterated artist names.
    # ListenBrainz supplies Spotify IDs in one batch, sometimes several per recording.
    try:
        tracks = _apple_tracks(query)
    except _LOOKUP_ERRORS:
        tracks = []
    matches = _match_spotify(tracks)
    return matches or _match_spotify(_recordings(query))


def _match_spotify(tracks):
    if not tracks:
        return []

    fields = ("artist_name", "track_name", "release_name")
    candidates = {(t["artist"], t["title"], t["album"]): t for t in tracks}
    payload = [dict(zip(fields, key)) for key in candidates]
    rows = _rows(_request(_LABS + "spotify-id-from-metadata/json", payload))
    matches = {}
    for row in rows:
        ids = row.get("spotify_track_ids")
        if not isinstance(ids, list):
            continue
        for ident in ids:
            if isinstance(ident, str) and re.fullmatch(r"[A-Za-z0-9]{22}", ident):
                matches[tuple(_text(row.get(f)) for f in fields)] = ident
                break

    # Retain relevance order even if the batch response skips or reorders tracks.
    results, seen = [], set()
    for key, track in candidates.items():
        ident = matches.get(key)
        if ident and ident not in seen:
            seen.add(ident)
            results.append(dict(track, url=f"https://open.spotify.com/track/{ident}"))
    return results


def search_catalog(query, source):
    try:
        results = _spotify_tracks(query) if source == "spotify" else _apple_tracks(query)
        return {"results": results, "next": None}
    except _LOOKUP_ERRORS:
        name = "Spotify" if source == "spotify" else "Apple Music"
        return {"error": f"Couldn't load matches. Try again or search directly on {name}."}
