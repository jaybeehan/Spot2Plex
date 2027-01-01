import json
import threading
import time
import uuid
import requests

from .torbox import AUDIO_EXTENSIONS


class SlskdClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self._token = None
        self._authenticate()

    def _authenticate(self):
        resp = self.session.post(
            f"{self.base_url}/api/v0/session",
            json={"username": "slskd", "password": "slskd"},
        )
        if resp.ok:
            self._token = resp.json().get("token", "")

    def _get(self, path: str, **params):
        resp = self.session.get(f"{self.base_url}/api/v0{path}", params=params)
        resp.raise_for_status()
        return resp.json()

    def _post(self, path: str, json_data=None):
        resp = self.session.post(f"{self.base_url}/api/v0{path}", json=json_data)
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def _delete(self, path: str):
        resp = self.session.delete(f"{self.base_url}/api/v0{path}")
        resp.raise_for_status()

    def search(self, query: str, timeout: int = 30) -> list[dict]:
        try:
            return self._search_ws(query, timeout)
        except Exception:
            return self._search_rest(query, timeout)

    def _search_ws(self, query: str, timeout: int = 30) -> list[dict]:
        import websocket
        search_id = str(uuid.uuid4())
        ws_url = self.base_url.replace("http://", "ws://").replace("https://", "wss://")
        ws_url = f"{ws_url}/hub?access_token={self._token}"

        responses = []
        done = threading.Event()
        record_separator = "\x1e"

        ws = websocket.create_connection(ws_url, timeout=5)
        ws.send(json.dumps({"protocol": "json", "version": 1}) + record_separator)
        handshake = ws.recv()
        if "{}" not in handshake:
            ws.close()
            raise RuntimeError("SignalR handshake failed")

        search_msg = {
            "type": 1,
            "target": "search",
            "arguments": [{"searchText": query, "id": search_id}],
        }
        ws.send(json.dumps(search_msg) + record_separator)

        deadline = time.time() + timeout + 5

        def _reader():
            while time.time() < deadline and not done.is_set():
                try:
                    ws.settimeout(2)
                    raw = ws.recv()
                    for part in raw.split(record_separator):
                        part = part.strip()
                        if not part:
                            continue
                        try:
                            msg = json.loads(part)
                        except json.JSONDecodeError:
                            continue
                        if msg.get("type") == 6:
                            ws.send(json.dumps({"type": 6}) + record_separator)
                        elif msg.get("type") == 1:
                            target = msg.get("target", "")
                            args = msg.get("arguments", [])
                            if "Response" in target and args:
                                resp_data = args[0] if isinstance(args[0], dict) else {}
                                if resp_data:
                                    responses.append(resp_data)
                except Exception:
                    continue
            done.set()

        reader = threading.Thread(target=_reader, daemon=True)
        reader.start()
        reader.join(timeout=timeout + 5)
        done.set()
        try:
            ws.close()
        except Exception:
            pass
        return responses

    def _search_rest(self, query: str, timeout: int = 30) -> list[dict]:
        search_id = str(uuid.uuid4())
        self._post("/searches", json_data={
            "id": search_id,
            "searchText": query,
            "searchTimeout": timeout,
        })
        deadline = time.time() + timeout + 5
        while time.time() < deadline:
            time.sleep(3)
            info = self._get(f"/searches/{search_id}")
            state = info.get("state", "")
            if "Completed" in state or "TimedOut" in state:
                break

        responses = self._get(f"/searches/{search_id}/responses")
        self._delete(f"/searches/{search_id}")
        return responses

    def find_best_audio(self, responses: list[dict], artist: str = "",
                        track: str = "") -> tuple[str, dict] | None:
        candidates = []
        needle_track = track.lower()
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
                if needle_track and needle_track not in name_lower:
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
