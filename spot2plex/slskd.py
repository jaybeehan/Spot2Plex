import time
import uuid
import requests

from .torbox import AUDIO_EXTENSIONS


class SlskdClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self._authenticate()

    def _authenticate(self):
        resp = self.session.post(
            f"{self.base_url}/api/v0/session",
            json={"username": "slskd", "password": "slskd"},
        )
        if resp.ok:
            token = resp.json().get("token", "")
            self.session.headers.update({"Authorization": f"Bearer {token}"})

    def _get(self, path: str, **params):
        resp = self.session.get(f"{self.base_url}/api/v0{path}", params=params)
        if resp.status_code == 401:
            self._authenticate()
            resp = self.session.get(f"{self.base_url}/api/v0{path}", params=params)
        resp.raise_for_status()
        return resp.json()

    def _post(self, path: str, json_data=None):
        resp = self.session.post(f"{self.base_url}/api/v0{path}", json=json_data)
        if resp.status_code == 401:
            self._authenticate()
            resp = self.session.post(f"{self.base_url}/api/v0{path}", json=json_data)
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def _delete(self, path: str):
        resp = self.session.delete(f"{self.base_url}/api/v0{path}")
        if resp.status_code == 401:
            self._authenticate()
            resp = self.session.delete(f"{self.base_url}/api/v0{path}")
        resp.raise_for_status()

    def is_connected(self) -> bool:
        try:
            info = self._get("/application")
            server = info.get("server", {})
            return server.get("isConnected", False) and server.get("isLoggedIn", False)
        except Exception:
            return False

    def search(self, query: str, timeout: int = 45) -> list[dict]:
        search_id = str(uuid.uuid4())
        self._post("/searches", json_data={
            "id": search_id,
            "searchText": query,
        })
        deadline = time.time() + timeout
        completed = False
        while time.time() < deadline:
            time.sleep(3)
            info = self._get(f"/searches/{search_id}")
            state = info.get("state", "")
            if "Completed" in state or "TimedOut" in state:
                completed = True
                break

        if not completed:
            time.sleep(5)

        responses = self._get(f"/searches/{search_id}/responses")
        self._delete(f"/searches/{search_id}")
        return responses

    @staticmethod
    def _track_keywords(track: str) -> list[str]:
        import re
        t = track.lower()
        t = re.sub(r"\s*[\-–—]\s*(live|acoustic|radio\s*(mix|edit)|club\s*mix|"
                   r"remaster(ed)?|bonus\s*track|single\s*version|deluxe|"
                   r"demo|remix|edit|mix|version|"
                   r"feat\.?[^)]*)\s*(/\s*\w+)*\s*$", "", t, flags=re.IGNORECASE)
        t = re.sub(r"\s*\([^)]*\)\s*", " ", t)
        t = re.sub(r"\s*\[[^\]]*\]\s*", " ", t)
        t = re.sub(r"[^\w\s]", "", t)
        stop = {"a", "an", "the", "of", "in", "on", "at", "to", "for", "and",
                "or", "is", "it", "my", "your"}
        words = [w for w in t.split() if len(w) > 1 and w not in stop]
        return words if words else t.split()

    @staticmethod
    def _name_matches(keywords: list[str], path_lower: str) -> bool:
        import re
        path_clean = re.sub(r"[^\w\s]", "", path_lower)
        if not keywords:
            return False
        matched = sum(1 for kw in keywords if kw in path_clean)
        if len(keywords) <= 2:
            return matched == len(keywords)
        return matched / len(keywords) >= 0.75

    def find_best_audio(self, responses: list[dict], artist: str = "",
                        track: str = "") -> tuple[str, dict] | None:
        candidates = []
        keywords = self._track_keywords(track)
        for resp in responses:
            username = resp.get("username", "")
            free = resp.get("freeUploadSlots", 0)
            speed = resp.get("uploadSpeed", 0)
            for f in resp.get("files", []):
                filename = f.get("filename", "")
                ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
                if ext not in AUDIO_EXTENSIONS:
                    continue
                name_lower = filename.lower().replace("\\", "/")
                if keywords and not self._name_matches(keywords, name_lower):
                    continue
                is_flac = ext == ".flac"
                size = f.get("size", 0)
                bit_depth = 0
                sample_rate = 0
                for attr in f.get("attributes", []):
                    if attr.get("type") == "BitDepth":
                        bit_depth = attr.get("value", 0)
                    elif attr.get("type") == "SampleRate":
                        sample_rate = attr.get("value", 0)
                candidates.append({
                    "username": username,
                    "filename": filename,
                    "size": size,
                    "ext": ext,
                    "is_flac": is_flac,
                    "bit_depth": bit_depth,
                    "sample_rate": sample_rate,
                    "free_slots": free,
                    "speed": speed,
                })

        if not candidates:
            return None

        def score(c):
            s = 0
            if c["is_flac"]:
                s += 10000
            if c["bit_depth"] >= 24:
                s += 1000
            if c["sample_rate"] >= 44100:
                s += 500
            s += min(c["size"] // 1_000_000, 500)
            if c["free_slots"] > 0:
                s += 2000
            s += min(c["speed"] // 100_000, 500)
            return s

        best = max(candidates, key=score)
        return best["username"], {
            "filename": best["filename"],
            "size": best["size"],
        }

    def download(self, username: str, file_info: dict):
        self._post("/transfers/downloads/batches", json_data={
            "username": username,
            "files": [file_info],
        })

    def get_downloads(self, username: str = "") -> list[dict]:
        if username:
            return self._get(f"/transfers/downloads/{username}")
        return self._get("/transfers/downloads")

    def wait_for_download(self, username: str, filename: str,
                          timeout: int = 600,
                          progress_cb=None) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                transfers = self._get(f"/transfers/downloads/{username}")
                if isinstance(transfers, dict):
                    transfers = transfers.get("directories", [])
                for d in transfers:
                    for f in d.get("files", []):
                        if f.get("filename") == filename:
                            state = f.get("state", "")
                            if progress_cb:
                                progress_cb(
                                    f.get("bytesTransferred", 0),
                                    f.get("size", 0),
                                    f.get("averageSpeed", 0),
                                )
                            if "Completed" in state and "Succeeded" in state:
                                return True
                            if "Errored" in state or "Cancelled" in state or "Rejected" in state:
                                return False
            except Exception:
                pass
            time.sleep(5)
        return False
