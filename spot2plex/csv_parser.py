import csv
from dataclasses import dataclass, field


@dataclass
class Track:
    spotify_uri: str
    name: str
    artist: str
    album: str
    album_artist: str = ""
    isrc: str = ""


EXPORTIFY_COLUMNS = {
    "Track URI": "spotify_uri",
    "Track Name": "name",
    "Artist Name(s)": "artist",
    "Album Name": "album",
    "Album Artist Name(s)": "album_artist",
    "ISRC": "isrc",
}

SIMPLE_COLUMNS = {
    "artist": "artist",
    "track": "name",
    "track_name": "name",
    "song": "name",
    "album": "album",
    "uri": "spotify_uri",
    "isrc": "isrc",
}


def _detect_format(headers: list[str]) -> dict[str, str]:
    lower = [h.strip().lower() for h in headers]
    if "track uri" in lower and "track name" in lower:
        return {h.strip(): EXPORTIFY_COLUMNS.get(h.strip(), "") for h in headers}
    mapping = {}
    for h in headers:
        key = h.strip().lower().replace(" ", "_")
        if key in SIMPLE_COLUMNS:
            mapping[h.strip()] = SIMPLE_COLUMNS[key]
    return mapping


def parse_csv(filepath: str) -> list[Track]:
    tracks = []
    with open(filepath, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return tracks
        col_map = _detect_format(reader.fieldnames)

        for i, row in enumerate(reader):
            fields = {}
            for csv_col, attr in col_map.items():
                if attr:
                    fields[attr] = row.get(csv_col, "").strip()

            name = fields.get("name", "")
            artist = fields.get("artist", "")
            if not name or not artist:
                continue

            uri = fields.get("spotify_uri", f"local:{artist}:{name}:{i}")
            tracks.append(Track(
                spotify_uri=uri,
                name=name,
                artist=artist,
                album=fields.get("album", "Unknown Album"),
                album_artist=fields.get("album_artist", artist),
                isrc=fields.get("isrc", ""),
            ))
    return tracks


def group_by_album(tracks: list[Track]) -> dict[tuple[str, str], list[Track]]:
    groups: dict[tuple[str, str], list[Track]] = {}
    for t in tracks:
        key = (t.album_artist or t.artist, t.album)
        groups.setdefault(key, []).append(t)
    return groups
