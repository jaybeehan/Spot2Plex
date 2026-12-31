import re
import requests


class PencariClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()

    def search(self, query: str) -> list[dict]:
        safe_q = requests.utils.quote(query)
        url = f"{self.base_url}/music/catalog/movie/pm_music_search/search={safe_q}.json"
        resp = self.session.get(url, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        results = []
        for m in data.get("metas", []):
            desc = m.get("description", "")
            size_mb = 0
            match = re.search(r"(\d+)\s*MB", desc)
            if match:
                size_mb = int(match.group(1))
            results.append({
                "id": m.get("id", ""),
                "name": m.get("name", ""),
                "description": desc,
                "size_mb": size_mb,
            })
        return results

    def get_stream_url(self, item_id: str) -> str | None:
        url = f"{self.base_url}/music/stream/movie/{item_id}.json"
        resp = self.session.get(url, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        streams = data.get("streams", [])
        if streams:
            return streams[0].get("url")
        return None

    def download(self, stream_url: str, dest: str, progress_cb=None):
        resp = self.session.get(stream_url, stream=True, timeout=120)
        resp.raise_for_status()
        total = int(resp.headers.get("content-length", 0))
        downloaded = 0
        t0 = __import__("time").time()
        with open(dest, "wb") as f:
            for chunk in resp.iter_content(8192):
                f.write(chunk)
                downloaded += len(chunk)
                if progress_cb:
                    elapsed = __import__("time").time() - t0
                    speed = downloaded / elapsed if elapsed > 0 else 0
                    progress_cb(downloaded, total, speed)
