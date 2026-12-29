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
        import time
        cats = categories or AUDIO_CATEGORIES
        params = {
            "query": query,
            "categories": cats,
            "type": "search",
            "limit": limit,
        }
        resp = self.session.get(f"{self.url}/api/v1/search", params=params)
        resp.raise_for_status()
        time.sleep(2)

        results = []
        for item in resp.json():
            magnet = item.get("magnetUrl") or ""
            download = item.get("downloadUrl") or ""
            info_hash = item.get("infoHash") or ""
            if download.startswith("magnet:") and not magnet:
                magnet = download
                download = ""
            if magnet and not magnet.startswith("magnet:"):
                download = download or magnet
                magnet = ""
            if not magnet and info_hash:
                magnet = (
                    f"magnet:?xt=urn:btih:{info_hash}"
                    "&tr=udp://tracker.opentrackr.org:1337/announce"
                    "&tr=udp://open.stealth.si:80/announce"
                    "&tr=udp://tracker.openbittorrent.com:6969/announce"
                    "&tr=udp://exodus.desync.com:6969/announce"
                    "&tr=udp://tracker.torrent.eu.org:451/announce"
                )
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
                     ) -> list[SearchResult]:
        import re
        first_artist = re.split(r"[;,&]", artist)[0].strip()
        all_results = []
        seen = set()

        def _add(results):
            for r in results:
                key = r.magnet_url or r.download_url
                if key and key not in seen:
                    seen.add(key)
                    all_results.append(r)

        def _clean_album(name):
            clean = re.sub(r"\s*[\(\[].*?[\)\]]", "", name).strip()
            clean = re.sub(
                r"\s*[-–—:]\s*(Deluxe|Special|Expanded|Anniversary|Bonus"
                r"|Remaster(ed)?|Limited|Collector.s|Complete|Super Deluxe"
                r"|Premium|Standard|Original|20\d{2})\b.*$",
                "", clean, flags=re.IGNORECASE).strip()
            clean = re.sub(r"\s+(EP|LP)$", "", clean, flags=re.IGNORECASE).strip()
            return clean

        clean_album = _clean_album(album)
        _add(self.search(f"{first_artist} {clean_album}"))
        if not all_results and clean_album != album:
            _add(self.search(f"{first_artist} {album}"))
        if not all_results and first_artist != artist:
            _add(self.search(f"{artist} {clean_album}"))
        if not all_results:
            _add(self.search(clean_album))

        if not all_results and track_names:
            for track in track_names[:3]:
                clean_track = re.sub(r"\s*[\(\[].*?[\)\]]", "", track).strip()
                clean_track = re.sub(
                    r"\s*[-–—]\s*(feat|ft|with|featuring)\.?\s.*$",
                    "", clean_track, flags=re.IGNORECASE).strip()
                _add(self.search(f"{first_artist} {clean_track}"))
                if all_results:
                    break

        if not all_results:
            _add(self.search(f"{first_artist} discography"))
        if not all_results:
            _add(self.search(first_artist))

        return _sort_results(all_results, quality)


def _sort_results(results: list[SearchResult], quality: str) -> list[SearchResult]:
    def score(r: SearchResult) -> tuple:
        has_magnet = 1 if r.magnet_url else 0
        q = 0
        if quality == "flac" and r.is_lossless:
            q = 2
        elif quality == "mp3" and r.is_mp3:
            q = 2
        elif r.is_lossless:
            q = 2
        elif r.is_mp3:
            q = 1
        return (has_magnet, q, r.seeders, -r.size)

    results.sort(key=score, reverse=True)
    return results
