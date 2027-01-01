import collections
import time
import requests


BASE = "https://api.torbox.app/v1/api"
MAX_REQUESTS_PER_HOUR = 55

AUDIO_EXTENSIONS = {
    ".mp3", ".flac", ".ogg", ".opus", ".m4a", ".aac",
    ".wav", ".wma", ".alac", ".ape", ".wv",
}


class TorboxError(Exception):
    pass


class TorboxLimitError(TorboxError):
    pass


_call_times: collections.deque = collections.deque()


class TorboxClient:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {api_key}"

    @staticmethod
    def _track_call():
        now = time.time()
        while _call_times and _call_times[0] < now - 3600:
            _call_times.popleft()
        _call_times.append(now)

    @staticmethod
    def calls_remaining() -> int:
        now = time.time()
        while _call_times and _call_times[0] < now - 3600:
            _call_times.popleft()
        return MAX_REQUESTS_PER_HOUR - len(_call_times)

    def check_budget(self, needed: int = 1):
        if self.calls_remaining() < needed:
            raise TorboxLimitError(
                f"Rate budget: {len(_call_times)}/{MAX_REQUESTS_PER_HOUR} "
                f"calls used in the last hour")

    def _get(self, path: str, **params) -> dict:
        self._track_call()
        resp = self.session.get(f"{BASE}{path}", params=params)
        resp.raise_for_status()
        body = resp.json()
        if not body.get("success"):
            raise TorboxError(body.get("detail", "unknown error"))
        return body.get("data")

    def _post(self, path: str, **kwargs) -> dict:
        self._track_call()
        resp = self.session.post(f"{BASE}{path}", **kwargs)
        try:
            body = resp.json()
        except Exception:
            resp.raise_for_status()
            raise TorboxError(f"non-JSON response: {resp.text[:200]}")
        if not resp.ok or not body.get("success"):
            detail = body.get("detail") or body.get("error") or resp.text[:200]
            if "already" in str(detail).lower():
                return body.get("data") or {"already_queued": True}
            if "maximum" in str(detail).lower() or "limit" in str(detail).lower():
                raise TorboxLimitError(f"{resp.status_code}: {detail}")
            raise TorboxError(f"{resp.status_code}: {detail}")
        return body.get("data")

    def add_magnet(self, magnet: str) -> dict:
        return self._post(
            "/torrents/createtorrent",
            data={"magnet": magnet},
        )

    def add_torrent_file(self, torrent_bytes: bytes, filename: str = "file.torrent") -> dict:
        return self._post(
            "/torrents/createtorrent",
            files={"file": (filename, torrent_bytes)},
        )

    def check_cached(self, hashes: list[str]) -> dict:
        return self._get("/torrents/checkcached", hash=hashes, format="object")

    def list_torrents(self, limit: int = 1000) -> list[dict]:
        data = self._get("/torrents/mylist", limit=limit, files="true")
        if isinstance(data, list):
            return data
        return data.get("torrents", []) if data else []

    def get_torrent(self, torrent_id: int) -> dict:
        return self._get("/torrents/myitem", id=torrent_id, files="true")

    def get_download_link(self, torrent_id: int, file_id: int = 0) -> str:
        data = self._get(
            "/torrents/requestdl",
            token=self.api_key,
            torrent_id=torrent_id,
            file_id=file_id,
        )
        if isinstance(data, str):
            return data
        return data.get("download_url", data) if isinstance(data, dict) else str(data)

    def search(self, query: str) -> list[dict]:
        try:
            data = self._get("/torrents/search", query=query)
        except Exception:
            return []
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("torrents", [])
        return []

    def delete_torrent(self, torrent_id: int):
        self._post(
            "/torrents/controltorrent",
            json={"torrent_id": torrent_id, "operation": "delete"},
        )

    def download_file(self, url: str, dest_path: str):
        resp = requests.get(url, stream=True)
        resp.raise_for_status()
        with open(dest_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)

    def wait_for_torrent(self, torrent_id: int, timeout: int = 600,
                         poll_interval: int = 15) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            info = self.get_torrent(torrent_id)
            state = (info.get("download_state") or "").lower()
            if state in ("completed", "done", "uploading", "seeding"):
                return info
            if state in ("error", "failed", "dead"):
                raise TorboxError(f"torrent {torrent_id} failed: {state}")
            progress = info.get("progress", 0)
            print(f"  torrent {torrent_id}: {state} ({progress:.0%})")
            time.sleep(poll_interval)
        raise TorboxError(f"torrent {torrent_id} timed out after {timeout}s")

    def audio_files(self, torrent_info: dict) -> list[dict]:
        files = torrent_info.get("files") or []
        out = []
        for f in files:
            name = f.get("name", f.get("short_name", ""))
            ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext in AUDIO_EXTENSIONS:
                out.append(f)
        return out
