import requests
from dataclasses import dataclass


@dataclass
class SearchResult:
    title: str
    magnet_url: str
    download_url: str
    size: int
    seeders: int
    leechers: int
    categories: list
    indexer: str

    @property
    def is_lossless(self) -> bool:
        return any(c.get("id") == 3040 for c in self.categories)

    @property
    def is_mp3(self) -> bool:
        return any(c.get("id") == 3010 for c in self.categories)


AUDIO_CATEGORIES = [3000, 3010, 3040, 3050]


class ProwlarrClient:
    def __init__(self, url: str, api_key: str):
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.session = requests.Session()
        self.session.headers["X-Api-Key"] = api_key

    def search(self, query: str, categories: list[int] | None = None,
               limit: int = 20) -> list[SearchResult]:
        cats = categories or AUDIO_CATEGORIES
        params = {
            "query": query,
            "categories": cats,
            "type": "search",
            "limit": limit,
        }
        resp = self.session.get(f"{self.url}/api/v1/search", params=params)
        resp.raise_for_status()

        results = []
        for item in resp.json():
            magnet = item.get("magnetUrl") or ""
            download = item.get("downloadUrl") or ""
            if download.startswith("magnet:") and not magnet:
                magnet = download
                download = ""
            if not magnet and not download:
                continue
            results.append(SearchResult(
                title=item.get("title", ""),
                magnet_url=magnet,
                download_url=download,
                size=item.get("size", 0),
                seeders=item.get("seeders", 0),
                leechers=item.get("leechers", 0),
                categories=item.get("categories", []),
                indexer=item.get("indexer", ""),
            ))
        return results

    def search_album(self, artist: str, album: str,
                     quality: str = "any",
                     track_names: list[str] | None = None,
                     ) -> SearchResult | None:
        import re
        first_artist = re.split(r"[;,&]", artist)[0].strip()

        query = f"{first_artist} {album}"
        results = self.search(query)
        if not results:
            clean = re.sub(
                r"\s*[\(\[].*?[\)\]]", "", album).strip()
            if clean and clean != album:
                results = self.search(f"{first_artist} {clean}")
        if not results and first_artist != artist:
            results = self.search(f"{artist} {album}")
        if not results:
            results = self.search(album)

        if results:
            return _pick_best(results, quality)

        if track_names:
            for track in track_names[:3]:
                clean_track = re.sub(r"\s*[\(\[].*?[\)\]]", "", track).strip()
                results = self.search(f"{first_artist} {clean_track}")
                if results:
                    return _pick_best(results, quality)

        results = self.search(f"{first_artist} discography")
        if not results:
            results = self.search(first_artist)
        if results:
            return _pick_best(results, quality)

        return None


def _pick_best(results: list[SearchResult], quality: str) -> SearchResult | None:
    def score(r: SearchResult) -> tuple:
        q = 0
        if quality == "flac" and r.is_lossless:
            q = 2
        elif quality == "mp3" and r.is_mp3:
            q = 2
        elif r.is_lossless:
            q = 2
        elif r.is_mp3:
            q = 1
        return (q, r.seeders, -r.size)

    results.sort(key=score, reverse=True)
    return results[0] if results else None
