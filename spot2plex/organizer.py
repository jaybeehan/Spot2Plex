import re
import shutil
from pathlib import Path

import mutagen
from mutagen.easyid3 import EasyID3
from mutagen.flac import FLAC
from mutagen.mp4 import MP4
from mutagen.oggvorbis import OggVorbis
from mutagen.oggopus import OggOpus


SAFE_CHARS = re.compile(r'[<>:"/\\|?*]')


def _sanitize(name: str) -> str:
    name = SAFE_CHARS.sub("_", name).strip(". ")
    return name or "Unknown"


def read_metadata(filepath: str) -> dict:
    path = Path(filepath)
    ext = path.suffix.lower()
    artist = album = title = track_num = ""

    try:
        if ext == ".mp3":
            tags = EasyID3(filepath)
            artist = "; ".join(tags.get("artist", []))
            album = "; ".join(tags.get("album", []))
            title = "; ".join(tags.get("title", []))
            track_num = "; ".join(tags.get("tracknumber", []))
        elif ext == ".flac":
            tags = FLAC(filepath)
            artist = "; ".join(tags.get("artist", []))
            album = "; ".join(tags.get("album", []))
            title = "; ".join(tags.get("title", []))
            track_num = "; ".join(tags.get("tracknumber", []))
        elif ext == ".m4a":
            tags = MP4(filepath)
            artist = "; ".join(tags.get("\xa9ART", []))
            album = "; ".join(tags.get("\xa9alb", []))
            title = "; ".join(tags.get("\xa9nam", []))
            nums = tags.get("trkn", [(0, 0)])
            track_num = str(nums[0][0]) if nums else ""
        elif ext == ".ogg":
            tags = OggVorbis(filepath)
            artist = "; ".join(tags.get("artist", []))
            album = "; ".join(tags.get("album", []))
            title = "; ".join(tags.get("title", []))
            track_num = "; ".join(tags.get("tracknumber", []))
        elif ext == ".opus":
            tags = OggOpus(filepath)
            artist = "; ".join(tags.get("artist", []))
            album = "; ".join(tags.get("album", []))
            title = "; ".join(tags.get("title", []))
            track_num = "; ".join(tags.get("tracknumber", []))
        else:
            tags = mutagen.File(filepath, easy=True)
            if tags:
                artist = "; ".join(tags.get("artist", []))
                album = "; ".join(tags.get("album", []))
                title = "; ".join(tags.get("title", []))
                track_num = "; ".join(tags.get("tracknumber", []))
    except Exception:
        pass

    return {
        "artist": artist or "Unknown Artist",
        "album": album or "Unknown Album",
        "title": title or path.stem,
        "track_number": track_num,
    }


def organize_file(src: str, music_dir: str, fallback_artist: str = "",
                   fallback_album: str = "") -> str:
    meta = read_metadata(src)
    artist = meta["artist"] if meta["artist"] != "Unknown Artist" else (fallback_artist or "Unknown Artist")
    album = meta["album"] if meta["album"] != "Unknown Album" else (fallback_album or "Unknown Album")
    title = meta["title"]
    track_num = meta["track_number"].split("/")[0].zfill(2) if meta["track_number"] else ""

    ext = Path(src).suffix
    if track_num:
        filename = f"{track_num} - {_sanitize(title)}{ext}"
    else:
        filename = f"{_sanitize(title)}{ext}"

    dest_dir = Path(music_dir) / _sanitize(artist) / _sanitize(album)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / filename

    if dest.exists():
        return str(dest)

    shutil.move(src, dest)
    return str(dest)


def scan_library(music_dir: str) -> list[dict]:
    results = []
    root = Path(music_dir)
    for path in root.rglob("*"):
        if path.is_file() and path.suffix.lower() in {
            ".mp3", ".flac", ".ogg", ".opus", ".m4a", ".aac",
            ".wav", ".wma", ".alac", ".ape", ".wv",
        }:
            meta = read_metadata(str(path))
            meta["file_path"] = str(path)
            results.append(meta)
    return results
