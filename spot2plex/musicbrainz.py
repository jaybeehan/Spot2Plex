import requests
import time


class MusicBrainzClient:
    BASE = "https://musicbrainz.org/ws/2"

    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "Spot2Plex/2.10 ( https://github.com/jaybeehan/Spot2Plex )"
        self.session.headers["Accept"] = "application/json"
        self._last_request = 0

    def _get(self, path: str, **params) -> dict:
        params["fmt"] = "json"
        for attempt in range(3):
            now = time.time()
            wait = 2.0 - (now - self._last_request)
            if wait > 0:
                time.sleep(wait)
            resp = self.session.get(f"{self.BASE}{path}", params=params, timeout=15)
            self._last_request = time.time()
            if resp.status_code == 503:
                time.sleep(3 * (attempt + 1))
                continue
            resp.raise_for_status()
            return resp.json()
        resp.raise_for_status()
        return {}

    def search_artists(self, query: str, limit: int = 10) -> list[dict]:
        data = self._get("/artist", query=query, limit=limit)
        artists = []
        for a in data.get("artists", []):
            artists.append({
                "id": a["id"],
                "name": a["name"],
                "image": "",
                "followers": 0,
                "type": a.get("type", ""),
                "country": a.get("country", ""),
                "disambiguation": a.get("disambiguation", ""),
            })
        return artists

    def get_artist_albums(self, artist_id: str) -> list[dict]:
        albums = []
        offset = 0
        while offset < 300:
            data = self._get(
                "/release-group",
                artist=artist_id,
                limit=100,
                offset=offset,
            )
            for rg in data.get("release-groups", []):
                ptype = (rg.get("primary-type") or "").lower()
                if ptype not in ("album", "single", "ep"):
                    continue
                stypes = [s.lower() for s in rg.get("secondary-types", [])]
                if any(s in stypes for s in ("compilation", "live",
                       "bootleg", "demo", "dj-mix", "mixtape/street")):
                    continue
                albums.append({
                    "id": rg["id"],
                    "name": rg["title"],
                    "year": (rg.get("first-release-date") or "")[:4],
                    "total_tracks": 0,
                    "image": f"https://coverartarchive.org/release-group/{rg['id']}/front-250",
                    "type": (rg.get("primary-type") or "album").lower(),
                    "artists": "; ".join(
                        c["name"] for c in rg.get("artist-credit", [])
                        if isinstance(c, dict) and "name" in c
                    ),
                })
            total = data.get("release-group-count", 0)
            offset += 100
            if offset >= total:
                break
        seen = set()
        unique = []
        for a in albums:
            key = a["name"].lower()
            if key not in seen:
                seen.add(key)
                unique.append(a)
        unique.sort(key=lambda x: x["year"], reverse=True)
        return unique

    def get_album_tracks(self, release_group_id: str) -> list[dict]:
        data = self._get(
            f"/release-group/{release_group_id}",
            inc="releases",
        )
        releases = data.get("releases", [])
        if not releases:
            return []
        release_id = releases[0]["id"]
        for r in releases:
            if r.get("status") == "Official":
                release_id = r["id"]
                break

        rdata = self._get(
            f"/release/{release_id}",
            inc="recordings+artist-credits",
        )
        album_name = rdata.get("title", "")
        album_artists = "; ".join(
            c["name"] for c in rdata.get("artist-credit", [])
            if isinstance(c, dict) and "name" in c
        )
        tracks = []
        seen = set()
        for medium in rdata.get("media", []):
            for t in medium.get("tracks", []):
                rec = t.get("recording", {})
                rec_id = rec.get("id", t.get("id", ""))
                name = t.get("title", rec.get("title", ""))
                if name.lower() in seen:
                    continue
                seen.add(name.lower())
                track_artists = "; ".join(
                    c["name"] for c in (
                        rec.get("artist-credit") or
                        t.get("artist-credit") or
                        rdata.get("artist-credit", [])
                    )
                    if isinstance(c, dict) and "name" in c
                )
                duration = rec.get("length") or t.get("length") or 0
                tracks.append({
                    "spotify_uri": f"mb:{rec_id}",
                    "name": name,
                    "artist": track_artists,
                    "album": album_name,
                    "album_artist": album_artists,
                    "track_number": t.get("position", 0),
                    "duration_ms": duration,
                    "isrc": "",
                })
        return tracks
