import re
import requests
from urllib.parse import urlencode


class SpotifyClient:
    AUTH_URL = "https://accounts.spotify.com/authorize"
    TOKEN_URL = "https://accounts.spotify.com/api/token"
    API_URL = "https://api.spotify.com/v1"

    def __init__(self, client_id: str, client_secret: str, redirect_uri: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.access_token: str | None = None
        self.refresh_token: str | None = None

    def get_auth_url(self, state: str = "") -> str:
        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "scope": "playlist-read-private playlist-read-collaborative user-library-read",
        }
        if state:
            params["state"] = state
        return f"{self.AUTH_URL}?{urlencode(params)}"

    def exchange_code(self, code: str) -> dict:
        resp = requests.post(self.TOKEN_URL, data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
        }, auth=(self.client_id, self.client_secret))
        resp.raise_for_status()
        data = resp.json()
        self.access_token = data["access_token"]
        self.refresh_token = data.get("refresh_token")
        return data

    def refresh_access(self) -> dict:
        if not self.refresh_token:
            raise ValueError("no refresh token")
        resp = requests.post(self.TOKEN_URL, data={
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
        }, auth=(self.client_id, self.client_secret))
        resp.raise_for_status()
        data = resp.json()
        self.access_token = data["access_token"]
        if "refresh_token" in data:
            self.refresh_token = data["refresh_token"]
        return data

    def _get(self, path: str, **params) -> dict:
        headers = {"Authorization": f"Bearer {self.access_token}"}
        resp = requests.get(f"{self.API_URL}{path}", headers=headers, params=params)
        if resp.status_code == 401 and self.refresh_token:
            self.refresh_access()
            headers["Authorization"] = f"Bearer {self.access_token}"
            resp = requests.get(f"{self.API_URL}{path}", headers=headers, params=params)
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def parse_playlist_id(url_or_id: str) -> str | None:
        m = re.search(r"playlist[/:]([a-zA-Z0-9]+)", url_or_id)
        if m:
            return m.group(1)
        stripped = url_or_id.strip().split("?")[0].rstrip("/")
        if re.fullmatch(r"[a-zA-Z0-9]{15,}", stripped):
            return stripped
        return None

    def get_playlist_info(self, playlist_id: str) -> dict:
        return self._get(f"/playlists/{playlist_id}",
                         fields="id,name,description,owner,images,tracks(total)")

    def get_playlist_tracks(self, playlist_id: str) -> list[dict]:
        tracks = []
        offset = 0
        while True:
            data = self._get(f"/playlists/{playlist_id}/items",
                             limit=100, offset=offset)
            for item in data.get("items", []):
                track = item.get("track") or item.get("item")
                if not track or track.get("type") != "track":
                    continue
                artists = "; ".join(a["name"] for a in track.get("artists", []))
                album = track.get("album") or {}
                album_artists = "; ".join(
                    a["name"] for a in album.get("artists", []))
                tracks.append({
                    "spotify_uri": track.get("uri", ""),
                    "name": track.get("name", ""),
                    "artist": artists,
                    "album": album.get("name", "Unknown Album"),
                    "album_artist": album_artists or artists,
                    "isrc": (track.get("external_ids") or {}).get("isrc", ""),
                })
            if not data.get("next"):
                break
            offset += 100
        return tracks

    def get_liked_songs(self) -> list[dict]:
        tracks = []
        offset = 0
        while True:
            data = self._get("/me/tracks", limit=50, offset=offset)
            for item in data.get("items", []):
                track = item.get("track")
                if not track or track.get("type") != "track":
                    continue
                artists = "; ".join(a["name"] for a in track.get("artists", []))
                album = track.get("album") or {}
                album_artists = "; ".join(
                    a["name"] for a in album.get("artists", []))
                tracks.append({
                    "spotify_uri": track.get("uri", ""),
                    "name": track.get("name", ""),
                    "artist": artists,
                    "album": album.get("name", "Unknown Album"),
                    "album_artist": album_artists or artists,
                    "isrc": (track.get("external_ids") or {}).get("isrc", ""),
                })
            if not data.get("next"):
                break
            offset += 50
        return tracks

    def search_artists(self, query: str, limit: int = 10) -> list[dict]:
        data = self._get("/search", q=query, type="artist", limit=limit)
        artists = []
        for a in (data.get("artists") or {}).get("items", []):
            artists.append({
                "id": a["id"],
                "name": a["name"],
                "image": (a.get("images") or [{}])[0].get("url", ""),
                "followers": a.get("followers", {}).get("total", 0),
            })
        return artists

    def get_artist_albums(self, artist_id: str) -> list[dict]:
        albums = []
        offset = 0
        while True:
            data = self._get(f"/artists/{artist_id}/albums",
                             include_groups="album,single", limit=50, offset=offset)
            for a in data.get("items", []):
                albums.append({
                    "id": a["id"],
                    "name": a["name"],
                    "year": (a.get("release_date") or "")[:4],
                    "total_tracks": a.get("total_tracks", 0),
                    "image": (a.get("images") or [{}])[0].get("url", ""),
                    "type": a.get("album_type", "album"),
                    "artists": "; ".join(ar["name"] for ar in a.get("artists", [])),
                })
            if not data.get("next"):
                break
            offset += 50
        seen = set()
        unique = []
        for a in albums:
            key = a["name"].lower()
            if key not in seen:
                seen.add(key)
                unique.append(a)
        return unique

    def get_album_tracks(self, album_id: str) -> list[dict]:
        data = self._get(f"/albums/{album_id}")
        album_name = data.get("name", "")
        album_artists = "; ".join(a["name"] for a in data.get("artists", []))
        tracks = []
        for t in (data.get("tracks") or {}).get("items", []):
            artists = "; ".join(a["name"] for a in t.get("artists", []))
            tracks.append({
                "spotify_uri": t.get("uri", ""),
                "name": t.get("name", ""),
                "artist": artists,
                "album": album_name,
                "album_artist": album_artists,
                "track_number": t.get("track_number", 0),
                "duration_ms": t.get("duration_ms", 0),
                "isrc": (t.get("external_ids") or {}).get("isrc", ""),
            })
        return tracks

    def get_user_playlists(self) -> list[dict]:
        playlists = []
        offset = 0
        while True:
            data = self._get("/me/playlists", limit=50, offset=offset)
            for item in data.get("items", []):
                playlists.append({
                    "id": item["id"],
                    "name": item["name"],
                    "tracks": item.get("tracks", {}).get("total", 0),
                    "owner": item.get("owner", {}).get("display_name", ""),
                    "image": (item.get("images") or [{}])[0].get("url", ""),
                })
            if not data.get("next"):
                break
            offset += 50
        return playlists
