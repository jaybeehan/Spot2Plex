import argparse
import os
import sys
import tempfile
import time
from pathlib import Path

from .config import Config
from .csv_parser import parse_csv, group_by_album
from .db import TrackDB
from .prowlarr import ProwlarrClient
from .torbox import TorboxClient, TorboxError, AUDIO_EXTENSIONS
from .organizer import organize_file, scan_library


def cmd_sync(args, cfg: Config):
    db = TrackDB(os.path.join(cfg.data_dir, "spot2plex.db"))
    prowlarr = ProwlarrClient(cfg.prowlarr_url, cfg.prowlarr_api_key)
    torbox = TorboxClient(cfg.torbox_api_key)

    csv_path = args.csv
    print(f"Parsing {csv_path} ...")
    tracks = parse_csv(csv_path)
    if not tracks:
        print("No tracks found in CSV.")
        return

    print(f"Found {len(tracks)} tracks.")

    new_tracks = []
    for t in tracks:
        if not db.is_track_known(t.spotify_uri):
            db.add_track(t.spotify_uri, t.artist, t.name, t.album, t.isrc)
            new_tracks.append(t)

    if not new_tracks:
        print("All tracks already known — nothing new to download.")
        _process_completed(db, torbox, cfg)
        return

    print(f"{len(new_tracks)} new tracks to process.")
    albums = group_by_album(new_tracks)
    print(f"Grouped into {len(albums)} albums.\n")

    submitted = []
    for (artist, album), album_tracks in albums.items():
        status = db.get_album_status(artist, album)
        if status in ("submitted", "downloading", "done"):
            print(f"  [{status}] {artist} — {album}")
            if status in ("submitted", "downloading"):
                submitted.append((artist, album))
            continue

        print(f"  Searching: {artist} — {album}")
        result = prowlarr.search_album(artist, album, cfg.quality)
        if not result:
            print(f"    ✗ No results found")
            db.upsert_album(artist, album, status="not_found")
            continue

        print(f"    Found: {result.title} ({result.seeders} seeds, {result.size // 1_000_000}MB)")

        magnet = result.magnet_url
        if not magnet and result.download_url:
            print(f"    Downloading .torrent file ...")
            try:
                resp = prowlarr.session.get(result.download_url)
                resp.raise_for_status()
                data = torbox.add_torrent_file(resp.content)
            except Exception as e:
                print(f"    ✗ Failed to add torrent: {e}")
                db.upsert_album(artist, album, status="error")
                continue
        else:
            try:
                data = torbox.add_magnet(magnet)
            except TorboxError as e:
                print(f"    ✗ TorBox error: {e}")
                db.upsert_album(artist, album, status="error")
                continue

        torbox_id = data.get("torrent_id") or data.get("id")
        print(f"    → Submitted to TorBox (id={torbox_id})")
        db.upsert_album(artist, album, status="submitted",
                        torbox_id=torbox_id, magnet=magnet or "torrent_file")
        submitted.append((artist, album))
        time.sleep(1)

    if not submitted and not args.no_wait:
        _process_completed(db, torbox, cfg)
        return

    if args.no_wait:
        print(f"\n{len(submitted)} albums submitted. Run 'sync' again later to download.")
        return

    print(f"\nWaiting for {len(submitted)} albums to complete on TorBox ...")
    _wait_and_download(db, torbox, cfg, submitted, timeout=args.timeout)


def _wait_and_download(db: TrackDB, torbox: TorboxClient, cfg: Config,
                       albums: list[tuple[str, str]], timeout: int = 1800):
    deadline = time.time() + timeout
    pending = dict(albums)

    while pending and time.time() < deadline:
        for (artist, album) in list(pending):
            row = db.conn.execute(
                "SELECT torbox_id FROM albums WHERE artist=? AND album=?",
                (artist, album),
            ).fetchone()
            if not row or not row["torbox_id"]:
                del pending[(artist, album)]
                continue
            tid = row["torbox_id"]
            try:
                info = torbox.get_torrent(tid)
            except Exception as e:
                print(f"  Error checking {artist} — {album}: {e}")
                continue

            state = (info.get("download_state") or "").lower()
            if state in ("completed", "done", "uploading", "seeding"):
                print(f"  ✓ Ready: {artist} — {album}")
                _download_album(db, torbox, cfg, artist, album, info)
                del pending[(artist, album)]
            elif state in ("error", "failed", "dead"):
                print(f"  ✗ Failed: {artist} — {album} ({state})")
                db.upsert_album(artist, album, status="error")
                del pending[(artist, album)]
            else:
                progress = info.get("progress", 0)
                print(f"  … {artist} — {album}: {state} ({progress:.0%})")

        if pending:
            time.sleep(30)

    if pending:
        print(f"\n{len(pending)} albums still downloading — run 'sync' again later.")


def _process_completed(db: TrackDB, torbox: TorboxClient, cfg: Config):
    pending = db.get_pending_albums()
    if not pending:
        return
    print(f"\nChecking {len(pending)} pending albums on TorBox ...")
    for row in pending:
        tid = row.get("torbox_id")
        if not tid:
            continue
        try:
            info = torbox.get_torrent(tid)
        except Exception as e:
            print(f"  Error: {e}")
            continue
        state = (info.get("download_state") or "").lower()
        if state in ("completed", "done", "uploading", "seeding"):
            print(f"  ✓ Downloading: {row['artist']} — {row['album']}")
            _download_album(db, torbox, cfg, row["artist"], row["album"], info)


def _download_album(db: TrackDB, torbox: TorboxClient, cfg: Config,
                    artist: str, album: str, torrent_info: dict):
    tid = torrent_info.get("id")
    audio = torbox.audio_files(torrent_info)
    if not audio:
        print(f"    No audio files found in torrent")
        db.upsert_album(artist, album, status="done")
        return

    db.upsert_album(artist, album, status="downloading")
    tmpdir = tempfile.mkdtemp(prefix="spot2plex_")
    downloaded_paths = []

    for f in audio:
        fid = f.get("id", 0)
        fname = f.get("short_name") or f.get("name", "unknown")
        fname = Path(fname).name
        dest = os.path.join(tmpdir, fname)

        try:
            url = torbox.get_download_link(tid, fid)
            print(f"    ↓ {fname}")
            torbox.download_file(url, dest)
            downloaded_paths.append(dest)
        except Exception as e:
            print(f"    ✗ Failed to download {fname}: {e}")

    for src in downloaded_paths:
        final = organize_file(src, cfg.music_dir,
                              fallback_artist=artist, fallback_album=album)
        print(f"    → {final}")

    pending_tracks = db.get_pending_tracks(artist, album)
    for t in pending_tracks:
        db.mark_track_downloaded(t["spotify_uri"], "")

    db.upsert_album(artist, album, status="done")

    try:
        for leftover in Path(tmpdir).iterdir():
            leftover.unlink()
        Path(tmpdir).rmdir()
    except OSError:
        pass

    print(f"    ✓ Done: {artist} — {album}")


def cmd_status(args, cfg: Config):
    db = TrackDB(os.path.join(cfg.data_dir, "spot2plex.db"))
    tracks = db.get_all_tracks()
    if not tracks:
        print("No tracks in database.")
        return

    by_status = {}
    for t in tracks:
        by_status.setdefault(t["status"], []).append(t)

    for status, items in sorted(by_status.items()):
        print(f"\n{status.upper()} ({len(items)}):")
        for t in items[:20]:
            print(f"  {t['artist']} — {t['track_name']} [{t['album']}]")
        if len(items) > 20:
            print(f"  ... and {len(items) - 20} more")

    pending = db.get_pending_albums()
    if pending:
        print(f"\nPending albums on TorBox ({len(pending)}):")
        for a in pending:
            print(f"  {a['artist']} — {a['album']} (torbox_id={a['torbox_id']}, status={a['status']})")


def cmd_scan(args, cfg: Config):
    db = TrackDB(os.path.join(cfg.data_dir, "spot2plex.db"))
    scan_dir = args.directory or cfg.music_dir
    print(f"Scanning {scan_dir} ...")
    files = scan_library(scan_dir)
    added = 0
    for f in files:
        if not db.is_manual_file(f["file_path"]):
            db.add_manual_file(f["file_path"], f["artist"], f["title"], f["album"])
            added += 1
    print(f"Found {len(files)} audio files, {added} new entries added to DB.")


def cmd_add(args, cfg: Config):
    db = TrackDB(os.path.join(cfg.data_dir, "spot2plex.db"))
    prowlarr = ProwlarrClient(cfg.prowlarr_url, cfg.prowlarr_api_key)
    torbox = TorboxClient(cfg.torbox_api_key)

    artist = args.artist
    album = args.album or "Unknown Album"
    track = args.track or ""

    query = f"{artist} {album}" if album != "Unknown Album" else f"{artist} {track}"
    print(f"Searching: {query}")
    result = prowlarr.search_album(artist, album if album != "Unknown Album" else track,
                                   cfg.quality)
    if not result:
        print("No results found.")
        return

    print(f"Found: {result.title} ({result.seeders} seeds)")

    magnet = result.magnet_url
    if not magnet and result.download_url:
        resp = prowlarr.session.get(result.download_url)
        resp.raise_for_status()
        data = torbox.add_torrent_file(resp.content)
    else:
        data = torbox.add_magnet(magnet)

    torbox_id = data.get("torrent_id") or data.get("id")
    print(f"Submitted to TorBox (id={torbox_id})")
    db.upsert_album(artist, album, status="submitted", torbox_id=torbox_id)

    if not args.no_wait:
        print("Waiting for download ...")
        try:
            info = torbox.wait_for_torrent(torbox_id, timeout=args.timeout)
            _download_album(db, torbox, cfg, artist, album, info)
        except TorboxError as e:
            print(f"Error: {e}")


def main():
    parser = argparse.ArgumentParser(
        prog="spot2plex",
        description="Sync Spotify playlists to Plex via TorBox + Prowlarr",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="Sync a Spotify CSV to your music library")
    p_sync.add_argument("csv", help="Path to Exportify CSV (or simple artist/track/album CSV)")
    p_sync.add_argument("--no-wait", action="store_true",
                        help="Submit to TorBox and exit without waiting")
    p_sync.add_argument("--timeout", type=int, default=1800,
                        help="Max seconds to wait for downloads (default: 1800)")

    p_status = sub.add_parser("status", help="Show sync status")

    p_scan = sub.add_parser("scan", help="Scan music dir into DB (for dedup)")
    p_scan.add_argument("directory", nargs="?", help="Directory to scan (default: MUSIC_DIR)")

    p_add = sub.add_parser("add", help="Manually search and download an album")
    p_add.add_argument("artist", help="Artist name")
    p_add.add_argument("--track", help="Track name (used if no album given)")
    p_add.add_argument("--album", help="Album name")
    p_add.add_argument("--no-wait", action="store_true")
    p_add.add_argument("--timeout", type=int, default=600)

    p_web = sub.add_parser("web", help="Start the web UI")
    p_web.add_argument("--host", default="0.0.0.0")
    p_web.add_argument("--port", type=int, default=5000)

    args = parser.parse_args()

    try:
        cfg = Config()
    except KeyError as e:
        print(f"Missing environment variable: {e}", file=sys.stderr)
        print("Copy .env.example to .env and fill in your keys.", file=sys.stderr)
        sys.exit(1)

    if args.command == "web":
        from .web import create_app
        app = create_app(cfg)
        print(f"Spot2Plex web UI: http://{args.host}:{args.port}")
        app.run(host=args.host, port=args.port)
        return

    commands = {
        "sync": cmd_sync,
        "status": cmd_status,
        "scan": cmd_scan,
        "add": cmd_add,
    }
    commands[args.command](args, cfg)


if __name__ == "__main__":
    main()
