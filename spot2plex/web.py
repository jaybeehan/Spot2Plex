import hashlib
import io
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path

from flask import (Flask, redirect, render_template, request,
                   session, url_for, flash, jsonify)

from .config import Config
from .csv_parser import parse_csv, Track, group_by_album
from .db import TrackDB
from .prowlarr import ProwlarrClient
from .torbox import TorboxClient, TorboxError, TorboxLimitError, AUDIO_EXTENSIONS
from .organizer import organize_file, read_metadata
from .pencari import PencariClient
from .slskd import SlskdClient
from .spotify import SpotifyClient

def _hash_from_torrent(data: bytes) -> str | None:
    try:
        def _bdecode(buf, pos=0):
            ch = buf[pos:pos+1]
            if ch == b'd':
                d, pos = {}, pos + 1
                while buf[pos:pos+1] != b'e':
                    k, pos = _bdecode(buf, pos)
                    v, pos = _bdecode(buf, pos)
                    d[k] = v
                return d, pos + 1
            if ch == b'l':
                lst, pos = [], pos + 1
                while buf[pos:pos+1] != b'e':
                    v, pos = _bdecode(buf, pos)
                    lst.append(v)
                return lst, pos + 1
            if ch == b'i':
                end = buf.index(b'e', pos)
                return int(buf[pos+1:end]), end + 1
            if ch.isdigit() or ch == b'0':
                colon = buf.index(b':', pos)
                n = int(buf[pos:colon])
                s = colon + 1
                return buf[s:s+n], s + n
            raise ValueError(f"bad bencode at {pos}")

        meta, _ = _bdecode(data)
        info = meta[b'info']
        def _bencode(obj):
            if isinstance(obj, dict):
                items = sorted(obj.items())
                return b'd' + b''.join(_bencode(k) + _bencode(v) for k, v in items) + b'e'
            if isinstance(obj, list):
                return b'l' + b''.join(_bencode(i) for i in obj) + b'e'
            if isinstance(obj, int):
                return f'i{obj}e'.encode()
            if isinstance(obj, bytes):
                return f'{len(obj)}:'.encode() + obj
            return _bencode(str(obj).encode())

        return hashlib.sha1(_bencode(info)).hexdigest()
    except Exception:
        return None


_sync_status: dict = {"running": False, "message": "", "log": []}
_sync_cancel = threading.Event()
_torbox_status: dict = {"ready": 0, "downloading": 0, "stalled": 0,
                        "total": 0, "details": []}
_active_downloads: dict = {}
_sync_lock = threading.Lock()


def create_app(cfg: Config | None = None) -> Flask:
    app = Flask(__name__, template_folder=str(
        Path(__file__).parent / "templates"))
    app.secret_key = os.environ.get("FLASK_SECRET", secrets.token_hex(24))
    if cfg is None:
        cfg = Config()
    app.config["CFG"] = cfg

    db = TrackDB(os.path.join(cfg.data_dir, "spot2plex.db"))
    app.config["DB"] = db

    def _spotify() -> SpotifyClient:
        sp = SpotifyClient(cfg.spotify_client_id, cfg.spotify_client_secret,
                           cfg.spotify_redirect_uri)
        tokens = db.get_spotify_tokens()
        if tokens:
            sp.access_token = tokens.get("access_token")
            sp.refresh_token = tokens.get("refresh_token")
        return sp

    @app.route("/")
    def index():
        tokens = db.get_spotify_tokens()
        connected = bool(tokens and tokens.get("access_token"))
        playlists = db.get_playlists()
        stats = db.get_stats()
        from . import __version__
        return render_template("index.html",
                               connected=connected,
                               playlists=playlists,
                               stats=stats,
                               sync_status=_sync_status,
                               has_spotify=bool(cfg.spotify_client_id),
                               version=__version__)

    @app.route("/connect")
    def connect():
        sp = _spotify()
        state = secrets.token_urlsafe(16)
        session["oauth_state"] = state
        auth_url = sp.get_auth_url(state)
        return render_template("connect.html", auth_url=auth_url)

    @app.route("/callback")
    def callback():
        code = request.args.get("code")
        if not code:
            flash("Spotify authorization failed.", "error")
            return redirect(url_for("index"))
        sp = _spotify()
        try:
            data = sp.exchange_code(code)
            db.save_spotify_tokens(data["access_token"],
                                   data.get("refresh_token", ""))
            flash("Connected to Spotify!", "success")
        except Exception as e:
            flash(f"Spotify error: {e}", "error")
        return redirect(url_for("index"))

    @app.route("/manual-callback", methods=["POST"])
    def manual_callback():
        url = request.form.get("callback_url", "").strip()
        if not url:
            flash("Paste the full URL from your browser.", "error")
            return redirect(url_for("connect"))
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(url)
        code = parse_qs(parsed.query).get("code", [None])[0]
        if not code:
            flash("No authorization code found in that URL.", "error")
            return redirect(url_for("connect"))
        sp = _spotify()
        try:
            data = sp.exchange_code(code)
            db.save_spotify_tokens(data["access_token"],
                                   data.get("refresh_token", ""))
            flash("Connected to Spotify!", "success")
        except Exception as e:
            flash(f"Spotify error: {e}", "error")
        return redirect(url_for("index"))

    @app.route("/disconnect")
    def disconnect():
        db.clear_spotify_tokens()
        flash("Disconnected from Spotify.", "success")
        return redirect(url_for("index"))

    @app.route("/import-playlist", methods=["POST"])
    def import_playlist():
        url = request.form.get("playlist_url", "").strip()
        if not url:
            flash("Enter a Spotify playlist URL.", "error")
            return redirect(url_for("index"))

        sp = _spotify()
        if not sp.access_token:
            flash("Connect to Spotify first.", "error")
            return redirect(url_for("index"))

        pid = sp.parse_playlist_id(url)
        if not pid:
            flash("Could not parse playlist URL.", "error")
            return redirect(url_for("index"))

        try:
            info = sp.get_playlist_info(pid)
            tracks = sp.get_playlist_tracks(pid)
        except Exception as e:
            flash(f"Spotify API error: {e}", "error")
            return redirect(url_for("index"))

        name = info.get("name", "Unknown Playlist")
        new = 0
        for t in tracks:
            if not db.is_track_known(t["spotify_uri"]):
                db.add_track(t["spotify_uri"], t["artist"], t["name"],
                             t["album"], t.get("isrc", ""))
                new += 1

        db.upsert_playlist(pid, name, len(tracks))
        flash(f"Imported \"{name}\" — {len(tracks)} tracks ({new} new).", "success")
        return redirect(url_for("index"))

    @app.route("/import-liked", methods=["POST"])
    def import_liked():
        sp = _spotify()
        if not sp.access_token:
            flash("Connect to Spotify first.", "error")
            return redirect(url_for("index"))
        try:
            tracks = sp.get_liked_songs()
        except Exception as e:
            flash(f"Spotify error: {e}", "error")
            return redirect(url_for("index"))
        new = 0
        for t in tracks:
            if not db.is_track_known(t["spotify_uri"]):
                db.add_track(t["spotify_uri"], t["artist"], t["name"],
                             t["album"], t.get("isrc", ""))
                new += 1
        db.upsert_playlist("liked_songs", "Liked Songs", len(tracks))
        flash(f"Imported Liked Songs — {len(tracks)} tracks ({new} new).", "success")
        return redirect(url_for("index"))

    @app.route("/import-csv", methods=["POST"])
    def import_csv():
        f = request.files.get("csv_file")
        if not f or not f.filename:
            flash("Select a CSV file.", "error")
            return redirect(url_for("index"))

        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".csv",
                                          dir=cfg.data_dir)
        f.save(tmp.name)
        tmp.close()
        try:
            tracks = parse_csv(tmp.name)
        except Exception as e:
            flash(f"CSV parse error: {e}", "error")
            return redirect(url_for("index"))
        finally:
            os.unlink(tmp.name)

        if not tracks:
            flash("No tracks found in CSV.", "error")
            return redirect(url_for("index"))

        name = Path(f.filename).stem
        new = 0
        for t in tracks:
            if not db.is_track_known(t.spotify_uri):
                db.add_track(t.spotify_uri, t.artist, t.name, t.album, t.isrc)
                new += 1

        db.upsert_playlist(f"csv_{name}", name, len(tracks))
        flash(f"Imported \"{name}\" — {len(tracks)} tracks ({new} new).", "success")
        return redirect(url_for("index"))

    @app.route("/browse")
    def browse_playlists():
        sp = _spotify()
        if not sp.access_token:
            flash("Connect to Spotify first.", "error")
            return redirect(url_for("index"))
        try:
            playlists = sp.get_user_playlists()
        except Exception as e:
            flash(f"Spotify error: {e}", "error")
            return redirect(url_for("index"))
        return render_template("browse.html", playlists=playlists)

    @app.route("/import-browse/<playlist_id>")
    def import_browse(playlist_id):
        sp = _spotify()
        if not sp.access_token:
            flash("Connect to Spotify first.", "error")
            return redirect(url_for("index"))
        try:
            info = sp.get_playlist_info(playlist_id)
            tracks = sp.get_playlist_tracks(playlist_id)
        except Exception as e:
            flash(f"Spotify error: {e}", "error")
            return redirect(url_for("browse_playlists"))

        name = info.get("name", "Unknown Playlist")
        new = 0
        for t in tracks:
            if not db.is_track_known(t["spotify_uri"]):
                db.add_track(t["spotify_uri"], t["artist"], t["name"],
                             t["album"], t.get("isrc", ""))
                new += 1
        db.upsert_playlist(playlist_id, name, len(tracks))
        flash(f"Imported \"{name}\" — {len(tracks)} tracks ({new} new).", "success")
        return redirect(url_for("index"))

    @app.route("/sync", methods=["POST"])
    def start_sync():
        if _sync_status["running"]:
            flash("Sync already running.", "error")
            return redirect(url_for("index"))
        t = threading.Thread(target=_run_sync, args=(cfg, db), daemon=True)
        t.start()
        flash("Sync started.", "success")
        return redirect(url_for("index"))

    @app.route("/sync-status")
    def sync_status_json():
        return jsonify(_sync_status)

    @app.route("/sync/stop", methods=["POST"])
    def stop_sync():
        if not _sync_status["running"]:
            return jsonify(ok=False, error="No sync running")
        _sync_cancel.set()
        _log("Stop requested — finishing current step ...")
        return jsonify(ok=True)

    @app.route("/torbox-status")
    def torbox_status_json():
        return jsonify(_torbox_status)

    @app.route("/downloads-status")
    def downloads_status_json():
        items = []
        for d in _active_downloads.values():
            items.append(d)
        for t in _torbox_status.get("details", []):
            items.append({
                "name": t.get("name", ""),
                "source": "TorBox",
                "downloaded": int((t.get("progress", 0)) * t.get("size", 0)),
                "total": t.get("size", 0),
                "speed": t.get("speed", 0),
                "state": t.get("state", ""),
                "seeds": t.get("seeds", 0),
                "format": "",
            })
        return jsonify({"items": items})

    @app.route("/reset-errors", methods=["POST"])
    def reset_errors():
        n = db.reset_errors()
        flash(f"Reset {n} albums from error to pending.", "success")
        return redirect(url_for("index"))

    @app.route("/not-found")
    def not_found_page():
        from . import __version__
        rows = db.get_not_found_albums()
        albums = []
        for r in rows:
            tracks = db.get_pending_tracks(r["artist"], r["album"])
            if not tracks:
                db.upsert_album(r["artist"], r["album"], status="done")
                continue
            albums.append({
                "artist": r["artist"], "album": r["album"],
                "retries": r["retry_count"],
                "tracks": [{"name": t["track_name"],
                            "uri": t["spotify_uri"]} for t in tracks],
            })
        return render_template("not_found.html", albums=albums,
                               version=__version__)

    @app.route("/pending")
    def pending_page():
        from . import __version__
        tracks = db.get_all_pending_tracks()
        album_map = {}
        for t in tracks:
            key = (t["artist"], t["album"])
            if key not in album_map:
                album_map[key] = {"artist": t["artist"], "album": t["album"],
                                  "retries": 0, "tracks": []}
            album_map[key]["tracks"].append({
                "name": t["track_name"], "uri": t["spotify_uri"],
            })
        albums = sorted(album_map.values(), key=lambda a: a["artist"].lower())
        return render_template("not_found.html", albums=albums,
                               version=__version__, page_title="Pending")

    @app.route("/not-found/search")
    def not_found_search():
        q = request.args.get("q", "").strip()
        if not q:
            return jsonify({"pencari": [], "prowlarr": []})
        results = {"pencari": [], "prowlarr": []}
        if cfg.pencari_url:
            try:
                pencari_c = PencariClient(cfg.pencari_url)
                pres = pencari_c.search(q)
                for r in pres[:10]:
                    results["pencari"].append({
                        "name": r.get("name", ""),
                        "id": r.get("id", ""),
                        "description": r.get("description", ""),
                    })
            except Exception:
                pass
        try:
            prowlarr_c = ProwlarrClient(cfg.prowlarr_url, cfg.prowlarr_api_key)
            pres = prowlarr_c.search(q, limit=10)
            for r in pres[:10]:
                results["prowlarr"].append({
                    "title": r.title,
                    "size": r.size,
                    "seeders": r.seeders,
                    "indexer": r.indexer,
                    "magnet_url": r.magnet_url or "",
                    "download_url": r.download_url or "",
                })
        except Exception:
            pass
        if cfg.slskd_url:
            try:
                slskd = SlskdClient(cfg.slskd_url)
                responses = slskd.search(q)
                for resp in responses[:10]:
                    username = resp.get("username", "")
                    for f in resp.get("files", [])[:3]:
                        filename = f.get("filename", "")
                        ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
                        if ext in AUDIO_EXTENSIONS:
                            short = filename.replace("\\", "/").rsplit("/", 1)[-1]
                            results.setdefault("soulseek", []).append({
                                "name": short,
                                "username": username,
                                "filename": filename,
                                "size": f.get("size", 0),
                                "description": f"{ext[1:].upper()} · {f.get('size',0)//1_000_000} MB · from {username}",
                            })
            except Exception:
                pass
        return jsonify(results)

    _slskd_manual_status = {}

    @app.route("/not-found/submit-soulseek", methods=["POST"])
    def not_found_submit_soulseek():
        data = request.get_json()
        username = data.get("username", "")
        filename = data.get("filename", "")
        size = data.get("size", 0)
        artist = data.get("artist", "")
        album = data.get("album", "")
        if not username or not filename:
            return jsonify(ok=False, error="Missing username or filename"), 400
        slskd = SlskdClient(cfg.slskd_url)
        try:
            slskd.download(username, {"filename": filename, "size": size})
        except Exception as e:
            return jsonify(ok=False, error=str(e)[:100]), 500

        dl_id = hashlib.md5(f"{username}:{filename}".encode()).hexdigest()[:8]
        _slskd_manual_status[dl_id] = {"state": "downloading"}

        def _wait():
            ok = slskd.wait_for_download(username, filename, timeout=600)
            if ok:
                tracks = db.get_pending_tracks(artist, album)
                for t in tracks:
                    db.mark_track_downloaded(t["spotify_uri"], "")
                if db.count_pending_for_album(artist, album) == 0:
                    db.upsert_album(artist, album, status="done")
                _slskd_manual_status[dl_id] = {"state": "done"}
            else:
                _slskd_manual_status[dl_id] = {"state": "error"}

        threading.Thread(target=_wait, daemon=True).start()
        return jsonify(ok=True, id=dl_id)

    @app.route("/not-found/soulseek-status/<dl_id>")
    def not_found_soulseek_status(dl_id):
        status = _slskd_manual_status.get(dl_id)
        if not status:
            return jsonify(state="unknown"), 404
        return jsonify(**status)

    @app.route("/not-found/submit-magnet", methods=["POST"])
    def not_found_submit_magnet():
        data = request.get_json()
        artist = data.get("artist", "")
        album = data.get("album", "")
        magnet = data.get("magnet", "").strip()
        if not magnet.startswith("magnet:"):
            return jsonify(ok=False, error="Not a magnet link"), 400
        torbox = TorboxClient(cfg.torbox_api_key)
        try:
            result = torbox.add_magnet(magnet)
            torbox_id = (result.get("torrent_id") or result.get("id")
                         or result.get("torrent_db_id"))
            db.upsert_album(artist, album, status="submitted",
                            torbox_id=torbox_id, retry_count=0)
            return jsonify(ok=True)
        except Exception as e:
            return jsonify(ok=False, error=str(e)), 500

    @app.route("/not-found/submit-pencari", methods=["POST"])
    def not_found_submit_pencari():
        data = request.get_json()
        artist = data.get("artist", "")
        album = data.get("album", "")
        pencari_id = data.get("id", "")
        if not pencari_id:
            return jsonify(ok=False, error="No track ID"), 400
        pencari = PencariClient(cfg.pencari_url)
        try:
            stream_url = pencari.get_stream_url(pencari_id)
            if not stream_url:
                return jsonify(ok=False, error="No stream URL"), 400
            desc = data.get("description", "")
            ext = ".flac"
            if "MP3" in desc:
                ext = ".mp3"
            elif "M4A" in desc:
                ext = ".m4a"
            if artist and album:
                tracks = db.get_pending_tracks(artist, album)
                if not tracks:
                    tracks = [dict(r) for r in db.conn.execute(
                        "SELECT * FROM tracks WHERE artist=? AND album=?",
                        (artist, album),
                    ).fetchall()]
                if tracks:
                    t = tracks[0]
                    track_name = t.get("track_name", album)
                    with tempfile.TemporaryDirectory() as tmpdir:
                        dest = os.path.join(tmpdir, f"{track_name}{ext}")
                        pencari.download(stream_url, dest)
                        final = organize_file(dest, cfg.music_dir,
                                              fallback_artist=artist,
                                              fallback_album=album)
                        db.mark_track_downloaded(t["spotify_uri"], final)
                    if db.count_pending_for_album(artist, album) == 0:
                        db.upsert_album(artist, album, status="done")
                    return jsonify(ok=True)
                return jsonify(ok=False, error="No tracks found"), 400
            name = data.get("name", "download")
            with tempfile.TemporaryDirectory() as tmpdir:
                dest = os.path.join(tmpdir, f"{name}{ext}")
                pencari.download(stream_url, dest)
                organize_file(dest, cfg.music_dir)
            return jsonify(ok=True)
        except Exception as e:
            return jsonify(ok=False, error=str(e)[:100]), 500

    @app.route("/not-found/submit-prowlarr", methods=["POST"])
    def not_found_submit_prowlarr():
        data = request.get_json()
        artist = data.get("artist", "")
        album = data.get("album", "")
        magnet_url = data.get("magnet_url", "")
        download_url = data.get("download_url", "")
        torbox = TorboxClient(cfg.torbox_api_key)
        prowlarr = ProwlarrClient(cfg.prowlarr_url, cfg.prowlarr_api_key)
        try:
            result_data = None
            magnet = magnet_url
            if not magnet and download_url:
                if download_url.startswith("magnet:"):
                    magnet = download_url
                else:
                    resp = prowlarr.session.get(download_url,
                                                allow_redirects=False, timeout=30)
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("Location", "")
                        if loc.startswith("magnet:"):
                            magnet = loc
                        else:
                            resp = prowlarr.session.get(loc, timeout=30)
                            content = resp.content
                            text = content[:200].decode("utf-8", errors="ignore")
                            if text.strip().startswith("magnet:"):
                                magnet = text.strip()
                            else:
                                h = _hash_from_torrent(content)
                                if h:
                                    magnet = f"magnet:?xt=urn:btih:{h}"
                    else:
                        content = resp.content
                        text = content[:200].decode("utf-8", errors="ignore")
                        if text.strip().startswith("magnet:"):
                            magnet = text.strip()
                        else:
                            h = _hash_from_torrent(content)
                            if h:
                                magnet = f"magnet:?xt=urn:btih:{h}"
            if magnet and magnet.startswith("magnet:"):
                result_data = torbox.add_magnet(magnet)
            if result_data is None:
                return jsonify(ok=False, error="Could not get magnet"), 400
            torbox_id = (result_data.get("torrent_id") or result_data.get("id")
                         or result_data.get("torrent_db_id"))
            if artist and album:
                db.upsert_album(artist, album, status="submitted",
                                torbox_id=torbox_id, retry_count=0)
            return jsonify(ok=True)
        except Exception as e:
            return jsonify(ok=False, error=str(e)[:100]), 500

    @app.route("/not-found/dismiss", methods=["POST"])
    def not_found_dismiss():
        data = request.get_json()
        artist = data.get("artist", "")
        album = data.get("album", "")
        db.upsert_album(artist, album, status="dismissed")
        tracks = db.get_pending_tracks(artist, album)
        for t in tracks:
            db.mark_track_downloaded(t["spotify_uri"], "dismissed")
        return jsonify(ok=True)

    @app.route("/not-found/mark-done", methods=["POST"])
    def not_found_mark_done():
        data = request.get_json()
        artist = data.get("artist", "")
        album = data.get("album", "")
        db.upsert_album(artist, album, status="done")
        tracks = db.get_pending_tracks(artist, album)
        for t in tracks:
            db.mark_track_downloaded(t["spotify_uri"], "manual")
        return jsonify(ok=True, marked=len(tracks))

    @app.route("/reset-not-found", methods=["POST"])
    def reset_not_found():
        n = db.reset_not_found()
        flash(f"Reset {n} albums from not-found to pending.", "success")
        return redirect(url_for("index"))

    @app.route("/reset-downloaded", methods=["POST"])
    def reset_downloaded():
        n = db.reset_downloaded()
        flash(f"Reset {n} downloaded albums to pending.", "success")
        return redirect(url_for("index"))

    @app.route("/delete-playlist/<playlist_id>", methods=["POST"])
    def delete_playlist(playlist_id):
        db.delete_playlist(playlist_id)
        flash("Playlist removed.", "success")
        return redirect(url_for("index"))

    @app.route("/clean-torbox", methods=["POST"])
    def clean_torbox():
        torbox = TorboxClient(cfg.torbox_api_key)
        try:
            torrents = torbox.list_torrents()
        except Exception as e:
            flash(f"Error listing torrents: {e}", "error")
            return redirect(url_for("index"))
        keep_states = {"downloading", "checkingdl", "metadl", "allocating"}
        deleted = 0
        for t in torrents:
            state = (t.get("download_state") or "").lower().replace(" ", "")
            progress = t.get("progress", 0)
            seeds = t.get("seeds", 0)
            if state in keep_states and seeds > 0 and progress > 0:
                continue
            try:
                torbox.delete_torrent(t["id"])
                deleted += 1
            except Exception:
                pass
        flash(f"Cleaned {deleted} torrents from TorBox ({len(torrents) - deleted} remaining).", "success")
        return redirect(url_for("index"))

    _yt_status = {}

    @app.route("/api/tracks")
    def api_tracks():
        rows = db.conn.execute(
            "SELECT artist, track_name, album, status, file_path "
            "FROM tracks ORDER BY artist, album, track_name"
        ).fetchall()
        return jsonify([dict(r) for r in rows])

    @app.route("/api/tracks/search")
    def api_tracks_search():
        q = request.args.get("q", "").strip().lower()
        if not q:
            return jsonify([])
        keywords = q.split()
        rows = db.conn.execute(
            "SELECT spotify_uri, artist, track_name, album, file_path "
            "FROM tracks WHERE status='downloaded'"
        ).fetchall()
        results = []
        for r in rows:
            haystack = f"{r['artist']} {r['track_name']} {r['album']}".lower()
            if all(kw in haystack for kw in keywords):
                results.append(dict(r))
        results.sort(key=lambda t: (t["artist"], t["track_name"]))
        return jsonify(results[:20])

    @app.route("/api/tracks/flag-wrong", methods=["POST"])
    def api_tracks_flag_wrong():
        data = request.get_json()
        uri = data.get("spotify_uri", "")
        if not uri:
            return jsonify(ok=False, error="No track specified"), 400
        row = db.conn.execute(
            "SELECT artist, album, file_path FROM tracks WHERE spotify_uri=?",
            (uri,),
        ).fetchone()
        if not row:
            return jsonify(ok=False, error="Track not found"), 404
        file_path = row["file_path"] or ""
        if file_path and file_path != "manual":
            full_path = os.path.join(cfg.music_dir, file_path) if not os.path.isabs(file_path) else file_path
            try:
                if os.path.isfile(full_path):
                    os.remove(full_path)
            except Exception:
                pass
        db.mark_track_status(uri, "pending")
        db.upsert_album(row["artist"], row["album"], status="not_found")
        return jsonify(ok=True)

    @app.route("/youtube-dl/pending-tracks")
    def yt_pending_tracks():
        tracks = db.get_all_pending_tracks()
        tracks.sort(key=lambda t: (t["artist"], t["track_name"]))
        return jsonify([{"spotify_uri": t["spotify_uri"], "artist": t["artist"],
                         "track_name": t["track_name"], "album": t["album"]}
                        for t in tracks])

    @app.route("/youtube-dl", methods=["POST"])
    def youtube_dl():
        data = request.get_json()
        url = (data.get("url") or "").strip()
        track_uri = (data.get("track_uri") or "").strip()
        if not url:
            return jsonify(ok=False, error="No URL provided"), 400

        dl_id = hashlib.md5(url.encode()).hexdigest()[:8]
        _yt_status[dl_id] = {"state": "downloading", "url": url, "error": ""}

        def _run():
            import subprocess
            with tempfile.TemporaryDirectory() as tmpdir:
                out_template = os.path.join(tmpdir, "%(title)s.%(ext)s")
                cmd = [
                    "yt-dlp", "-x",
                    "--audio-format", "flac",
                    "--audio-quality", "0",
                    "--embed-metadata",
                    "--no-playlist",
                    "-o", out_template,
                    url,
                ]
                try:
                    subprocess.run(cmd, check=True, capture_output=True,
                                   text=True, timeout=300)
                except subprocess.CalledProcessError as e:
                    err = e.stderr or str(e)
                    for line in err.splitlines():
                        if line.startswith("ERROR:"):
                            err = line.split(":", 2)[-1].strip()
                            break
                    _yt_status[dl_id] = {"state": "error", "url": url,
                                         "error": err[:200]}
                    return
                except subprocess.TimeoutExpired:
                    _yt_status[dl_id] = {"state": "error", "url": url,
                                         "error": "Download timed out (5 min)"}
                    return
                files = [f for f in os.listdir(tmpdir)
                         if f.endswith(('.flac', '.mp3', '.m4a', '.opus',
                                        '.ogg', '.wav'))]
                if not files:
                    _yt_status[dl_id] = {"state": "error", "url": url,
                                         "error": "No audio file produced"}
                    return
                src = os.path.join(tmpdir, files[0])
                final = organize_file(src, cfg.music_dir)
                if track_uri:
                    db.mark_track_downloaded(track_uri, final)
                    row = db.conn.execute(
                        "SELECT artist, album FROM tracks WHERE spotify_uri=?",
                        (track_uri,),
                    ).fetchone()
                    if row and db.count_pending_for_album(row["artist"], row["album"]) == 0:
                        db.upsert_album(row["artist"], row["album"], status="done")
                _yt_status[dl_id] = {"state": "done", "url": url,
                                     "file": os.path.basename(final), "error": ""}

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        return jsonify(ok=True, id=dl_id)

    @app.route("/youtube-dl/status/<dl_id>")
    def youtube_dl_status(dl_id):
        status = _yt_status.get(dl_id)
        if not status:
            return jsonify(state="unknown"), 404
        return jsonify(status)

    @app.route("/import-local/search")
    def import_local_search():
        q = request.args.get("q", "").strip().lower()
        if not q:
            return jsonify(ok=False, error="No query"), 400
        import_root = Path(cfg.import_dir)
        if not import_root.is_dir():
            return jsonify(ok=False, error="Import directory not mounted"), 404
        audio_exts = {'.flac', '.mp3', '.m4a', '.opus', '.ogg', '.aac',
                      '.wav', '.wma', '.alac', '.ape'}
        keywords = q.split()
        results = []
        try:
            for f in import_root.rglob("*"):
                if not f.is_file() or f.suffix.lower() not in audio_exts:
                    continue
                rel = str(f.relative_to(import_root))
                path_lower = rel.lower()
                if all(kw in path_lower for kw in keywords):
                    results.append({"name": f.name, "path": rel,
                                    "size": f.stat().st_size,
                                    "folder": str(f.parent.relative_to(import_root))})
                    if len(results) >= 50:
                        break
        except PermissionError:
            return jsonify(ok=False, error="Permission denied"), 403
        return jsonify(ok=True, files=results)

    _import_status = {"state": "idle", "total": 0, "done": 0, "errors": [],
                      "imported": []}

    @app.route("/import-local/start", methods=["POST"])
    def import_local_start():
        if _import_status["state"] == "running":
            return jsonify(ok=False, error="Import already running"), 409
        data = request.get_json()
        file_paths = data.get("files", [])
        track_uri = (data.get("track_uri") or "").strip()
        if not file_paths:
            return jsonify(ok=False, error="No files selected"), 400

        import_root = Path(cfg.import_dir)
        _import_status.update(state="running", total=len(file_paths), done=0,
                              errors=[], imported=[])

        def _run():
            import shutil as _shutil
            for fp in file_paths:
                src = (import_root / fp).resolve()
                if not str(src).startswith(str(import_root.resolve())):
                    _import_status["errors"].append(f"Invalid: {fp}")
                    _import_status["done"] += 1
                    continue
                if not src.is_file():
                    _import_status["errors"].append(f"Missing: {fp}")
                    _import_status["done"] += 1
                    continue
                try:
                    with tempfile.NamedTemporaryFile(
                        suffix=src.suffix, delete=False
                    ) as tmp:
                        _shutil.copy2(str(src), tmp.name)
                        tmp_path = tmp.name
                    final = organize_file(tmp_path, cfg.music_dir)
                    _import_status["imported"].append(os.path.basename(final))
                    if track_uri:
                        db.mark_track_downloaded(track_uri, final)
                except Exception as e:
                    _import_status["errors"].append(f"{src.name}: {str(e)[:80]}")
                    try:
                        os.unlink(tmp_path)
                    except Exception:
                        pass
                _import_status["done"] += 1
            _import_status["state"] = "done"

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        return jsonify(ok=True)

    @app.route("/import-local/status")
    def import_local_status():
        return jsonify(_import_status)

    @app.route("/review")
    def review():
        from . import __version__
        candidates = db.get_review_candidates()
        albums = {}
        for c in candidates:
            key = (c["artist"], c["album"])
            if key not in albums:
                tracks = db.get_pending_tracks(c["artist"], c["album"])
                if not tracks:
                    rows = db.conn.execute(
                        "SELECT track_name FROM tracks WHERE artist=? AND album=?",
                        (c["artist"], c["album"]),
                    ).fetchall()
                    tracks = [dict(r) for r in rows]
                track_names = [t.get("track_name", "") for t in tracks]
                albums[key] = {"artist": c["artist"], "album": c["album"],
                               "candidates": [], "tracks": track_names}
            albums[key]["candidates"].append(c)
        for a in albums.values():
            a["candidates"] = a["candidates"][:3]
        return render_template("review.html",
                               albums=list(albums.values()),
                               version=__version__)

    @app.route("/review/accept/<int:candidate_id>", methods=["POST"])
    def review_accept(candidate_id):
        row = db.conn.execute(
            "SELECT * FROM review_candidates WHERE id=?",
            (candidate_id,),
        ).fetchone()
        if not row:
            return jsonify(ok=False, error="not found"), 404
        row = dict(row)
        magnet = row.get("magnet_url") or ""
        download = row.get("download_url") or ""
        if download.startswith("magnet:") and not magnet:
            magnet = download
            download = ""
        torbox = TorboxClient(cfg.torbox_api_key)
        prowlarr = ProwlarrClient(cfg.prowlarr_url, cfg.prowlarr_api_key)
        data = None
        try:
            if magnet.startswith("magnet:"):
                data = torbox.add_magnet(magnet)
            elif download:
                resp = prowlarr.session.get(download, allow_redirects=False,
                                            timeout=30)
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location", "")
                    if loc.startswith("magnet:"):
                        data = torbox.add_magnet(loc)
                    else:
                        resp = prowlarr.session.get(loc, timeout=30)
                        resp.raise_for_status()
                        content = resp.content
                        text = content[:200].decode("utf-8", errors="ignore").strip()
                        if text.startswith("magnet:"):
                            data = torbox.add_magnet(text)
                        else:
                            h = _hash_from_torrent(content)
                            if h:
                                data = torbox.add_magnet(f"magnet:?xt=urn:btih:{h}")
                            elif resp.ok:
                                data = torbox.add_torrent_file(content)
                else:
                    content = resp.content
                    text = content[:200].decode("utf-8", errors="ignore").strip()
                    if text.startswith("magnet:"):
                        data = torbox.add_magnet(text)
                    else:
                        h = _hash_from_torrent(content)
                        if h:
                            data = torbox.add_magnet(f"magnet:?xt=urn:btih:{h}")
                        elif resp.ok:
                            data = torbox.add_torrent_file(content)
        except Exception as e:
            return jsonify(ok=False, error=str(e)), 500
        if data is None:
            return jsonify(ok=False, error="could not submit"), 400
        torbox_id = (data.get("torrent_id") or data.get("id")
                     or data.get("torrent_db_id"))
        db.upsert_album(row["artist"], row["album"], status="submitted",
                        torbox_id=torbox_id, retry_count=0)
        db.clear_review_candidates(row["artist"], row["album"])
        return jsonify(ok=True, artist=row["artist"], album=row["album"])

    @app.route("/review/skip/<int:candidate_id>", methods=["POST"])
    def review_skip(candidate_id):
        db.dismiss_review_candidate(candidate_id)
        return jsonify(ok=True)

    @app.route("/review/skip-album", methods=["POST"])
    def review_skip_album():
        artist = request.json.get("artist", "")
        album = request.json.get("album", "")
        if artist and album:
            db.dismiss_review_album(artist, album)
        return jsonify(ok=True)

    @app.route("/review/search", methods=["POST"])
    def review_search_now():
        fresh = request.json.get("fresh", False) if request.is_json else False
        if fresh:
            db.delete_pending_review_candidates()
        threading.Thread(target=_search_review_candidates,
                         args=(cfg, db), daemon=True).start()
        return jsonify(ok=True, message="Search started")

    @app.route("/review/auto-accept", methods=["POST"])
    def review_auto_accept():
        threading.Thread(target=_auto_accept_worker,
                         args=(cfg, db), daemon=True).start()
        return jsonify(ok=True, message="Auto-accept started")

    def _auto_accept_worker(cfg, db):
        torbox = TorboxClient(cfg.torbox_api_key)
        _auto_accept_candidates(cfg, db, torbox)

    # -- Explore artist --

    @app.route("/explore")
    def explore():
        from . import __version__
        from .musicbrainz import MusicBrainzClient
        q = request.args.get("q", "").strip()
        artists = []
        search_error = ""
        source = ""
        if q:
            mb = MusicBrainzClient()
            try:
                artists = mb.search_artists(q)
                source = "mb"
            except Exception:
                tokens = db.get_spotify_tokens()
                if tokens:
                    sp = _spotify()
                    sp.access_token = tokens["access_token"]
                    sp.refresh_token = tokens["refresh_token"]
                    try:
                        artists = sp.search_artists(q)
                        db.save_spotify_tokens(sp.access_token, sp.refresh_token)
                        source = "spotify"
                    except Exception:
                        search_error = "Search is temporarily unavailable. Try again shortly."
                else:
                    search_error = "MusicBrainz is temporarily unavailable. Try again shortly."
        return render_template("explore.html", query=q, artists=artists,
                               search_error=search_error, source=source,
                               version=__version__)

    @app.route("/explore/artist/<artist_id>")
    def explore_artist(artist_id):
        from . import __version__
        from .musicbrainz import MusicBrainzClient
        artist_name = request.args.get("name", "")
        is_mb_id = len(artist_id) == 36 and "-" in artist_id
        albums = None
        source = ""
        if is_mb_id:
            mb = MusicBrainzClient()
            try:
                albums = mb.get_artist_albums(artist_id)
                source = "mb"
            except Exception:
                pass
        if albums is None:
            tokens = db.get_spotify_tokens()
            if tokens:
                sp = _spotify()
                sp.access_token = tokens["access_token"]
                sp.refresh_token = tokens["refresh_token"]
                try:
                    if is_mb_id and artist_name:
                        results = sp.search_artists(artist_name, limit=1)
                        if results:
                            albums = sp.get_artist_albums(results[0]["id"])
                    else:
                        albums = sp.get_artist_albums(artist_id)
                    db.save_spotify_tokens(sp.access_token, sp.refresh_token)
                    source = "spotify"
                except Exception as e:
                    _log(f"Explore: Spotify fallback failed for {artist_id}: {e}")
        if albums is None:
            flash("Could not load artist. MusicBrainz and Spotify are both unavailable.", "error")
            return redirect(url_for("explore"))
        return render_template("explore_artist.html", albums=albums,
                               artist_id=artist_id, source=source,
                               artist_name=artist_name, version=__version__)

    @app.route("/explore/album/<album_id>")
    def explore_album(album_id):
        is_mb_id = len(album_id) == 36 and "-" in album_id
        tracks = None
        if is_mb_id:
            from .musicbrainz import MusicBrainzClient
            mb = MusicBrainzClient()
            try:
                tracks = mb.get_album_tracks(album_id)
            except Exception:
                pass
        if tracks is None and not is_mb_id:
            sp = _spotify()
            tokens = db.get_spotify_tokens()
            if tokens:
                sp.access_token = tokens["access_token"]
                sp.refresh_token = tokens["refresh_token"]
                try:
                    tracks = sp.get_album_tracks(album_id)
                    db.save_spotify_tokens(sp.access_token, sp.refresh_token)
                except Exception:
                    pass
        if tracks is None:
            album_name = request.args.get("album", "")
            artist_name = request.args.get("artist", "")
            if album_name and artist_name:
                tokens = db.get_spotify_tokens()
                if tokens:
                    sp = _spotify()
                    sp.access_token = tokens["access_token"]
                    sp.refresh_token = tokens["refresh_token"]
                    try:
                        data = sp._get("/search", q=f"album:{album_name} artist:{artist_name}",
                                       type="album", limit=1)
                        items = (data.get("albums") or {}).get("items", [])
                        if items:
                            tracks = sp.get_album_tracks(items[0]["id"])
                            db.save_spotify_tokens(sp.access_token, sp.refresh_token)
                    except Exception:
                        pass
        if tracks is None:
            return jsonify(error="Could not load tracks. Try again shortly."), 503
        return jsonify(tracks=tracks)

    @app.route("/explore/add-tracks", methods=["POST"])
    def explore_add_tracks():
        tracks = request.json.get("tracks", [])
        added = 0
        for t in tracks:
            uri = t.get("spotify_uri", "")
            if not uri or db.is_track_known(uri):
                continue
            db.add_track(uri, t["artist"], t["name"], t["album"],
                         t.get("isrc", ""))
            added += 1
        return jsonify(ok=True, added=added)

    sync_interval = int(os.environ.get("SYNC_INTERVAL", "3600"))
    if sync_interval > 0:
        def _auto_sync():
            time.sleep(60)
            while True:
                if not _sync_status["running"]:
                    _run_sync(cfg, db)
                time.sleep(sync_interval)
        t = threading.Thread(target=_auto_sync, daemon=True)
        t.start()

    return app


def _log(msg: str):
    _sync_status["message"] = msg
    _sync_status["log"].append(msg)
    if len(_sync_status["log"]) > 200:
        _sync_status["log"] = _sync_status["log"][-100:]
    print(msg)


def _refresh_playlists(cfg: Config, db: TrackDB):
    if not cfg.spotify_client_id:
        return
    tokens = db.get_spotify_tokens()
    if not tokens or not tokens.get("refresh_token"):
        return
    sp = SpotifyClient(cfg.spotify_client_id, cfg.spotify_client_secret,
                       cfg.spotify_redirect_uri)
    sp.access_token = tokens["access_token"]
    sp.refresh_token = tokens["refresh_token"]

    playlists = db.get_playlists()
    total_new = 0
    for pl in playlists:
        pid = pl["id"]
        try:
            if pid == "liked_songs":
                tracks = sp.get_liked_songs()
            elif pid.startswith("csv_"):
                continue
            else:
                tracks = sp.get_playlist_tracks(pid)
        except Exception as e:
            _log(f"  Could not refresh playlist {pl['name']}: {e}")
            continue
        new = 0
        for t in tracks:
            if not db.is_track_known(t["spotify_uri"]):
                db.add_track(t["spotify_uri"], t["artist"], t["name"],
                             t["album"], t.get("isrc", ""))
                new += 1
        if new:
            _log(f"  Playlist \"{pl['name']}\": {new} new tracks")
            total_new += new
        db.upsert_playlist(pid, pl["name"], len(tracks))

    db.save_spotify_tokens(sp.access_token, sp.refresh_token)
    if total_new:
        _log(f"Playlist refresh: {total_new} new tracks added.")


def _run_sync(cfg: Config, db: TrackDB):
    with _sync_lock:
        _sync_cancel.clear()
        _sync_status["running"] = True
        _sync_status["log"] = []
        _sync_status["message"] = "Starting sync ..."

    try:
        _log("Refreshing Spotify playlists ...")
        _refresh_playlists(cfg, db)

        prowlarr = ProwlarrClient(cfg.prowlarr_url, cfg.prowlarr_api_key)
        torbox = TorboxClient(cfg.torbox_api_key)

        pending = db.get_all_pending_tracks()

        if not pending:
            _log("Nothing to sync — all tracks are downloaded or submitted.")
            _check_and_download(db, torbox, cfg)
            return

        _log(f"Processing {len(pending)} pending tracks ...")

        albums: dict[tuple, list] = {}
        for t in pending:
            key = (t["artist"], t["album"])
            albums.setdefault(key, []).append(t)

        _log(f"Grouped into {len(albums)} albums.")

        pencari = None
        if cfg.pencari_url:
            try:
                pencari = PencariClient(cfg.pencari_url)
                pencari.search("test")
            except Exception:
                pencari = None

        if pencari:
            _pencari_bulk_download(pencari, db, cfg, albums)

        if cfg.slskd_url:
            _log("Searching Soulseek for remaining not-found tracks ...")
            _slskd_fallback(cfg, db)

        submitted = []
        max_submit = int(os.environ.get("MAX_SUBMIT_PER_SYNC", "20"))
        new_submissions = 0

        torbox_full = False
        for (artist, album), tracks in albums.items():
            if _sync_cancel.is_set():
                _log("Sync stopped by user.")
                break
            if torbox_full:
                break
            if torbox.calls_remaining() < 5:
                _log("TorBox API budget low — pausing submissions")
                break
            status = db.get_album_status(artist, album)
            if status in ("submitted", "downloading", "done"):
                if status in ("submitted", "downloading"):
                    submitted.append((artist, album))
                continue
            if status in ("not_found", "no_link"):
                continue
            if new_submissions >= max_submit:
                continue

            track_names = [t["track_name"] for t in tracks]
            _log(f"Searching: {artist} — {album}")
            try:
                results = prowlarr.search_album(
                    artist, album, cfg.quality,
                    track_names=track_names)
            except Exception as e:
                _log(f"  Search error: {e}")
                continue

            if not results:
                _log(f"  No results found")
                db.upsert_album(artist, album, status="not_found")
                continue

            data = None
            for result in results[:5]:
                _log(f"  Found: {result.title} ({result.seeders} seeds, "
                     f"{result.size // 1_000_000}MB)")

                magnet = result.magnet_url or ""
                dl_url = result.download_url or ""
                if dl_url.startswith("magnet:") and not magnet:
                    magnet = dl_url
                    dl_url = ""
                try:
                    if magnet.startswith("magnet:"):
                        _log(f"  Using magnet link")
                        data = torbox.add_magnet(magnet)
                    elif dl_url and dl_url.startswith("http"):
                        _log(f"  Downloading torrent via Prowlarr ...")
                        try:
                            resp = prowlarr.session.get(
                                dl_url, allow_redirects=False)
                            if resp.status_code in (301, 302, 303, 307, 308):
                                loc = resp.headers.get("Location", "")
                                if loc.startswith("magnet:"):
                                    _log(f"  Redirect to magnet, using it")
                                    data = torbox.add_magnet(loc)
                                else:
                                    resp = prowlarr.session.get(
                                        loc, allow_redirects=True)
                                    resp.raise_for_status()
                                    try:
                                        data = torbox.add_torrent_file(resp.content)
                                    except Exception:
                                        h = _hash_from_torrent(resp.content)
                                        if h:
                                            _log(f"  Extracted hash from torrent")
                                            data = torbox.add_magnet(
                                                f"magnet:?xt=urn:btih:{h}")
                            else:
                                content = resp.content
                                text = content[:200].decode(
                                    "utf-8", errors="ignore").strip()
                                if text.startswith("magnet:"):
                                    data = torbox.add_magnet(text)
                                elif len(content) > 50:
                                    h = _hash_from_torrent(content)
                                    if h:
                                        _log(f"  Extracted hash from torrent")
                                        data = torbox.add_magnet(
                                            f"magnet:?xt=urn:btih:{h}")
                                    elif resp.ok:
                                        try:
                                            data = torbox.add_torrent_file(content)
                                        except Exception:
                                            pass
                        except Exception as e:
                            _log(f"  Prowlarr download failed: {e}")
                except TorboxLimitError:
                    _log(f"  TorBox is full — stopping submissions this cycle")
                    torbox_full = True
                    break
                except Exception as e:
                    _log(f"  TorBox error: {e}")
                if data is not None:
                    break
                _log(f"  No usable link, trying next result ...")

            if data is None:
                import re
                first_artist = re.split(r"[;,&]", artist)[0].strip()
                for tq in [f"{first_artist} {album}", first_artist]:
                    _log(f"  Trying TorBox search: {tq}")
                    try:
                        tb_results = torbox.search(tq)
                        for tbr in (tb_results or [])[:3]:
                            tb_magnet = tbr.get("magnet") or tbr.get("magnet_url") or ""
                            tb_hash = tbr.get("hash") or tbr.get("info_hash") or ""
                            if not tb_magnet and tb_hash:
                                tb_magnet = f"magnet:?xt=urn:btih:{tb_hash}"
                            if tb_magnet:
                                _log(f"  Found via TorBox: {tbr.get('name','?')}")
                                data = torbox.add_magnet(tb_magnet)
                                break
                    except TorboxLimitError:
                        _log(f"  TorBox is full — stopping submissions this cycle")
                        torbox_full = True
                        break
                    except Exception as e:
                        _log(f"  TorBox search error: {e}")
                    if data is not None:
                        break

            if data is None:
                _log(f"  No usable download link from any source")
                db.upsert_album(artist, album, status="no_link")
                continue

            torbox_id = (data.get("torrent_id") or data.get("id")
                         or data.get("torrent_db_id"))
            if data.get("already_queued"):
                _log(f"  Already in TorBox")
            else:
                _log(f"  Submitted to TorBox (id={torbox_id})")
            if not torbox_id:
                try:
                    tlist = torbox.list_torrents()
                    needle = _normalize(f"{artist} {album}")
                    needle_words = set(needle.split())
                    for t in (tlist or []):
                        tname = _normalize(t.get("name", ""))
                        if needle in tname or tname in needle:
                            torbox_id = t.get("id")
                            break
                        tname_words = set(tname.split())
                        if needle_words and tname_words:
                            overlap = len(needle_words & tname_words)
                            if overlap / len(needle_words) >= 0.6:
                                torbox_id = t.get("id")
                                break
                    if torbox_id:
                        _log(f"  Matched TorBox id={torbox_id}")
                except Exception:
                    pass
            db.upsert_album(artist, album, status="submitted",
                            torbox_id=torbox_id, magnet=magnet or "torrent_file")
            submitted.append((artist, album))
            new_submissions += 1
            time.sleep(2)

        if new_submissions:
            _log(f"Submitted {new_submissions} new albums this cycle "
                 f"(max {max_submit})")
        if submitted and not _sync_cancel.is_set():
            _log(f"\nWaiting for {len(submitted)} albums on TorBox ...")
            _wait_and_download(db, torbox, cfg, submitted)

        if cfg.pencari_url and not _sync_cancel.is_set():
            _log("Searching PencariMusic for not-found tracks ...")
            _pencari_fallback(cfg, db)

        if not _sync_cancel.is_set():
            _check_and_download(db, torbox, cfg)
            _retry_stalled(db, torbox, prowlarr, cfg)

        if not _sync_cancel.is_set():
            _log("Searching for review candidates ...")
            _search_review_candidates(cfg, db)
            _log("Review search done.")
            _auto_accept_candidates(cfg, db, torbox)
            _log("Auto-accept pass done.")

        if _sync_cancel.is_set():
            _log("Sync stopped.")
        else:
            _log("Sync complete.")

    except Exception as e:
        _log(f"Sync failed: {e}")
    finally:
        _sync_status["running"] = False


def _wait_and_download(db: TrackDB, torbox: TorboxClient, cfg: Config,
                       albums: list[tuple[str, str]], timeout: int = 1800):
    deadline = time.time() + timeout
    pending = {a: True for a in albums}
    logged_stalled = set()

    torrent_list = None
    try:
        torrent_list = torbox.list_torrents()
    except Exception as e:
        _log(f"  Could not list TorBox torrents: {e}")

    while pending and time.time() < deadline:
        try:
            torrent_list = torbox.list_torrents()
            torrent_by_id = {t.get("id"): t for t in torrent_list} if torrent_list else {}
        except Exception:
            torrent_by_id = {}

        details = []
        ready = downloading = stalled = 0
        for (artist, album) in list(pending):
            row = db.conn.execute(
                "SELECT torbox_id FROM albums WHERE artist=? AND album=?",
                (artist, album),
            ).fetchone()
            tid = row["torbox_id"] if row and row["torbox_id"] else None

            if not tid and torrent_list:
                needle = _normalize(f"{artist} {album}")
                needle_words = set(needle.split())
                best_score = 0
                best_t = None
                for t in torrent_list:
                    tname = _normalize(t.get("name", ""))
                    if needle in tname or tname in needle:
                        best_t = t
                        break
                    tname_words = set(tname.split())
                    if needle_words and tname_words:
                        overlap = len(needle_words & tname_words)
                        score = overlap / len(needle_words)
                        if score > best_score and score >= 0.6:
                            best_score = score
                            best_t = t
                if best_t:
                    tid = best_t.get("id")
                    db.upsert_album(artist, album, torbox_id=tid)
                    _log(f"  Matched TorBox torrent for {artist} — {album} (id={tid})")

            if not tid:
                del pending[(artist, album)]
                continue

            info = torrent_by_id.get(tid)
            if not info:
                try:
                    info = torbox.get_torrent(tid)
                except Exception as e:
                    _log(f"  Error checking {artist} — {album}: {e}")
                    if "404" in str(e) or "Not Found" in str(e):
                        db.upsert_album(artist, album, status="pending",
                                        torbox_id=None)
                        _log(f"    Cleared stale TorBox ID — will re-search")
                    del pending[(artist, album)]
                    continue

            state = (info.get("download_state") or "").lower()
            label = f"{artist} — {album}"
            size = info.get("size", 0)
            if state in ("completed", "done", "uploading", "seeding",
                         "cached"):
                ready += 1
                _log(f"  Ready: {label}")
                _download_album(db, torbox, cfg, artist, album, info)
                del pending[(artist, album)]
            elif state in ("error", "failed", "dead"):
                _log(f"  Failed: {label} ({state})")
                db.upsert_album(artist, album, status="error")
                del pending[(artist, album)]
            else:
                progress = info.get("progress", 0)
                seeds = info.get("seeds", 0)
                speed = info.get("download_speed", 0)
                key = (artist, album)
                if seeds == 0 and speed == 0:
                    stalled += 1
                    details.append({"name": label, "state": "stalled",
                                    "progress": progress, "size": size})
                    if key not in logged_stalled:
                        _log(f"  {label}: stalled (no seeds) ({progress:.0%})")
                        logged_stalled.add(key)
                else:
                    downloading += 1
                    details.append({"name": label, "state": "downloading",
                                    "progress": progress, "seeds": seeds,
                                    "speed": speed, "size": size})
                    if key in logged_stalled or speed > 0:
                        logged_stalled.discard(key)
                        _log(f"  {label}: {state} ({progress:.0%})")

        _torbox_status.update(ready=ready, downloading=downloading,
                              stalled=stalled, total=len(pending),
                              details=details)

        if pending:
            time.sleep(30)

    if pending:
        stalled_count = len(logged_stalled & set(pending.keys()))
        active = len(pending) - stalled_count
        msg = f"{len(pending)} albums still in progress"
        if stalled_count:
            msg += f" ({stalled_count} stalled)"
        _log(msg + " — sync again later.")


def _check_and_download(db: TrackDB, torbox: TorboxClient, cfg: Config):
    if torbox.calls_remaining() < 3:
        _log("TorBox API budget low — skipping download check")
        return
    pending = db.get_pending_albums()
    if not pending:
        return
    _log(f"Checking {len(pending)} pending albums on TorBox ...")

    torrent_list = None
    torrent_by_id = {}
    try:
        torrent_list = torbox.list_torrents()
        if torrent_list:
            _log(f"  TorBox has {len(torrent_list)} torrents")
            torrent_by_id = {t.get("id"): t for t in torrent_list}
    except Exception:
        pass

    ready = 0
    downloading = 0
    stalled = 0
    no_tid = 0
    details = []

    for row in pending:
        tid = row.get("torbox_id")
        if not tid and torrent_list:
            needle = _normalize(f"{row['artist']} {row['album']}")
            needle_words = set(needle.split())
            best_score = 0
            best_tid = None
            for t in torrent_list:
                tname = _normalize(t.get("name", ""))
                if needle in tname or tname in needle:
                    best_tid = t.get("id")
                    break
                tname_words = set(tname.split())
                if needle_words and tname_words:
                    overlap = len(needle_words & tname_words)
                    score = overlap / len(needle_words)
                    if score > best_score and score >= 0.6:
                        best_score = score
                        best_tid = t.get("id")
            if best_tid:
                tid = best_tid
                db.upsert_album(row["artist"], row["album"],
                                torbox_id=tid)
        if not tid:
            no_tid += 1
            continue
        info = torrent_by_id.get(tid)
        if not info:
            try:
                info = torbox.get_torrent(tid)
            except Exception:
                db.upsert_album(row["artist"], row["album"], torbox_id=None)
                no_tid += 1
                continue
        state = (info.get("download_state") or "").lower()
        progress = info.get("progress", 0)
        seeds = info.get("seeds", 0)
        speed = info.get("download_speed", 0)
        label = f"{row['artist']} — {row['album']}"

        size = info.get("size", 0)
        if state in ("completed", "done", "uploading", "seeding",
                      "cached") or progress >= 0.99:
            ready += 1
            details.append({"name": label, "state": "ready",
                            "progress": 1.0, "size": size})
            _log(f"  Downloading: {label}")
            _download_album(db, torbox, cfg, row["artist"], row["album"], info)
        elif progress < 0.01 and seeds == 0:
            stalled += 1
            details.append({"name": label, "state": "stalled",
                            "progress": progress, "size": size})
        else:
            downloading += 1
            details.append({"name": label, "state": "downloading",
                            "progress": progress, "seeds": seeds,
                            "speed": speed, "size": size})

    max_stalled = int(os.environ.get("MAX_STALLED", "4"))
    if stalled > max_stalled:
        _log(f"  {stalled} stalled torrents (max {max_stalled}) — cleaning up ...")
        removed = 0
        for d in details:
            if d["state"] != "stalled" or removed >= stalled - max_stalled:
                break
            for row in pending:
                if f"{row['artist']} — {row['album']}" == d["name"]:
                    tid = row.get("torbox_id")
                    if tid:
                        try:
                            torbox.delete_torrent(tid)
                        except Exception:
                            pass
                    retries = row.get("retry_count", 0) + 1
                    if retries >= 3:
                        db.upsert_album(row["artist"], row["album"],
                                        status="not_found", torbox_id=None,
                                        retry_count=retries)
                    else:
                        db.upsert_album(row["artist"], row["album"],
                                        status="pending", torbox_id=None,
                                        retry_count=retries)
                    removed += 1
                    break
        _log(f"  Removed {removed} stalled torrents")

    if no_tid:
        _log(f"  {no_tid} albums have no TorBox ID — resetting to pending for re-search")
        for row in pending:
            tid = row.get("torbox_id")
            if not tid:
                retries = row.get("retry_count", 0) + 1
                if retries >= 3:
                    db.upsert_album(row["artist"], row["album"],
                                    status="not_found", torbox_id=None,
                                    retry_count=retries)
                else:
                    db.upsert_album(row["artist"], row["album"],
                                    status="pending", torbox_id=None,
                                    retry_count=retries)
    _torbox_status.update(ready=ready, downloading=downloading,
                          stalled=stalled, total=len(pending),
                          details=details)


def _retry_stalled(db: TrackDB, torbox: TorboxClient,
                   prowlarr: ProwlarrClient, cfg: Config):
    if torbox.calls_remaining() < 3:
        _log("TorBox API budget low — skipping stall check")
        return
    stall_hours = int(os.environ.get("STALL_HOURS", "2"))
    max_retry = int(os.environ.get("STALL_MAX_RETRY", "100"))
    rows = db.get_stalled_albums(stall_hours)
    if not rows:
        return

    _log(f"\nRetrying up to {max_retry} of {len(rows)} stalled albums (>{stall_hours}h) ...")
    torrent_by_id = {}
    try:
        tlist = torbox.list_torrents()
        if tlist:
            torrent_by_id = {t.get("id"): t for t in tlist}
    except Exception:
        pass

    retried = 0
    for row in rows:
        if retried >= max_retry:
            break
        row = dict(row)
        tid = row.get("torbox_id")
        if tid:
            try:
                info = torrent_by_id.get(tid) or torbox.get_torrent(tid)
                progress = info.get("progress", 0)
                seeds = info.get("seeds", 0)
                state = (info.get("download_state") or "").lower()
                if state in ("completed", "done", "uploading", "seeding",
                             "cached"):
                    _log(f"  Ready: {row['artist']} — {row['album']}")
                    _download_album(db, torbox, cfg, row["artist"],
                                    row["album"], info)
                    continue
                if progress > 0.1 and seeds > 0:
                    _log(f"  {row['artist']} — {row['album']}: {progress:.0%} ({seeds} seeds), keeping")
                    continue
                _log(f"  Stalled: {row['artist']} — {row['album']} ({progress:.0%}, {seeds} seeds) — deleting")
            except Exception:
                pass
            try:
                torbox.delete_torrent(tid)
            except Exception:
                pass

        retries = row.get("retry_count", 0) + 1
        if retries >= 3:
            _log(f"  Giving up: {row['artist']} — {row['album']} (retried {retries}x)")
            db.upsert_album(row["artist"], row["album"], status="not_found",
                            torbox_id=None, retry_count=retries)
        else:
            _log(f"  Re-searching: {row['artist']} — {row['album']} (retry {retries})")
            db.upsert_album(row["artist"], row["album"], status="pending",
                            torbox_id=None, retry_count=retries)
        retried += 1


def _search_review_candidates(cfg: Config, db: TrackDB):
    import re
    prowlarr = ProwlarrClient(cfg.prowlarr_url, cfg.prowlarr_api_key)
    torbox = TorboxClient(cfg.torbox_api_key)
    rows = db.get_not_found_albums()
    if not rows:
        return
    existing = db.get_existing_review_keys()

    auto_accepted = 0
    queued = 0
    searched = 0
    for row in rows:
        row = dict(row)
        key = f"{row['artist']}|||{row['album']}"
        if key in existing:
            continue
        first_artist = re.split(r"[;,&]", row["artist"])[0].strip()
        queries = [
            f"{first_artist} {row['album']}",
            row["album"],
        ]
        best_candidates = []
        for q in queries:
            try:
                results = prowlarr.search(q, limit=10)
            except Exception:
                continue
            if results:
                best_candidates = results[:5]
                break

        if not best_candidates:
            searched += 1
            continue

        norm_artist = _normalize(first_artist)
        norm_album = _normalize(row["album"])
        artist_words = set(norm_artist.split())
        album_words = set(norm_album.split())

        accepted_one = False
        for r in best_candidates:
            if (r.seeders or 0) <= 0:
                continue
            norm_title = _normalize(r.title)
            title_words = set(norm_title.split())
            if artist_words.issubset(title_words) and album_words.issubset(title_words):
                magnet = r.magnet_url or ""
                dl_url = r.download_url or ""
                if dl_url.startswith("magnet:") and not magnet:
                    magnet = dl_url
                if magnet.startswith("magnet:"):
                    try:
                        data = torbox.add_magnet(magnet)
                        torbox_id = (data.get("torrent_id") or data.get("id")
                                     or data.get("torrent_db_id"))
                        db.upsert_album(row["artist"], row["album"],
                                        status="submitted",
                                        torbox_id=torbox_id, retry_count=0)
                        auto_accepted += 1
                        accepted_one = True
                        _log(f"  Auto-accepted: {r.title} "
                             f"({r.seeders} seeds)")
                        time.sleep(2)
                        break
                    except Exception:
                        pass

        if not accepted_one:
            worth_review = []
            for r in best_candidates[:5]:
                if (r.seeders or 0) <= 0:
                    continue
                nt = _normalize(r.title)
                tw = set(nt.split())
                am = len(artist_words & tw) / max(len(artist_words), 1)
                if am >= 0.3:
                    worth_review.append(r)
            for r in worth_review[:3]:
                db.add_review_candidate(
                    artist=row["artist"], album=row["album"],
                    title=r.title, magnet_url=r.magnet_url,
                    download_url=r.download_url, size=r.size,
                    seeders=r.seeders, indexer=r.indexer,
                )
            if worth_review:
                queued += 1

        searched += 1

    if auto_accepted:
        _log(f"Auto-accepted {auto_accepted} albums from review search.")
    if queued:
        _log(f"Queued {queued} ambiguous albums for manual review.")


def _auto_accept_candidates(cfg: Config, db: TrackDB, torbox: TorboxClient):
    import re
    prowlarr = ProwlarrClient(cfg.prowlarr_url, cfg.prowlarr_api_key)
    candidates = db.get_review_candidates()
    if not candidates:
        return
    accepted = 0
    skipped = 0
    dismissed = 0
    albums_cands = {}
    for c in candidates:
        key = (c["artist"], c["album"])
        albums_cands.setdefault(key, []).append(c)

    for key, cands in albums_cands.items():
        if torbox.calls_remaining() < 5:
            break
        first_artist = _normalize(
            re.split(r"[;,&]", key[0])[0].strip())
        norm_album = _normalize(key[1])
        artist_words = set(first_artist.split())
        album_words = set(norm_album.split())

        did_accept = False
        any_plausible = False
        for c in cands:
            norm_title = _normalize(c["title"])
            title_words = set(norm_title.split())
            a_overlap = len(artist_words & title_words) / max(len(artist_words), 1)
            al_overlap = len(album_words & title_words) / max(len(album_words), 1)
            if a_overlap < 0.3 or al_overlap < 0.3:
                db.dismiss_review_candidate(c["id"])
                dismissed += 1
                continue
            any_plausible = True
            if (c.get("seeders") or 0) <= 0:
                continue
            if not (artist_words.issubset(title_words) and album_words.issubset(title_words)):
                continue
            magnet = c.get("magnet_url") or ""
            dl_url = c.get("download_url") or ""
            if dl_url.startswith("magnet:") and not magnet:
                magnet = dl_url
            data = None
            try:
                if magnet.startswith("magnet:"):
                    data = torbox.add_magnet(magnet)
                elif dl_url and dl_url.startswith("http"):
                    resp = prowlarr.session.get(dl_url, allow_redirects=False,
                                                 timeout=30)
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("Location", "")
                        if loc.startswith("magnet:"):
                            data = torbox.add_magnet(loc)
                        else:
                            resp = prowlarr.session.get(loc, allow_redirects=True)
                            resp.raise_for_status()
                            h = _hash_from_torrent(resp.content)
                            if h:
                                data = torbox.add_magnet(
                                    f"magnet:?xt=urn:btih:{h}")
                            else:
                                data = torbox.add_torrent_file(resp.content)
                    else:
                        content = resp.content
                        text = content[:200].decode("utf-8", errors="ignore")
                        if text.strip().startswith("magnet:"):
                            data = torbox.add_magnet(text.strip())
                        elif len(content) > 50:
                            h = _hash_from_torrent(content)
                            if h:
                                data = torbox.add_magnet(
                                    f"magnet:?xt=urn:btih:{h}")
                            elif resp.ok:
                                data = torbox.add_torrent_file(content)
            except Exception:
                continue
            if data:
                torbox_id = (data.get("torrent_id") or data.get("id")
                             or data.get("torrent_db_id"))
                db.upsert_album(key[0], key[1],
                                status="submitted",
                                torbox_id=torbox_id, retry_count=0)
                db.clear_review_candidates(key[0], key[1])
                accepted += 1
                did_accept = True
                time.sleep(2)
                break
        if not did_accept:
            if not any_plausible:
                db.dismiss_review_album(key[0], key[1])
            skipped += 1
    if accepted or dismissed:
        _log(f"Auto-accept: {accepted} submitted, "
             f"{dismissed} wrong matches dismissed, "
             f"{skipped} remain for review.")


_PENCARI_WORKERS = 15


def _pencari_download_track(pencari: "PencariClient", db: TrackDB,
                            cfg: Config, artist: str, album: str,
                            t: dict) -> str:
    import re
    first_artist = re.split(r"[;,&]", artist)[0].strip()
    track_name = t["track_name"]
    query = f"{first_artist} {track_name}"
    try:
        results = pencari.search(query)
    except Exception:
        return "error"

    norm_artist = _normalize(first_artist)
    norm_track = _normalize(track_name)
    best = None
    for r in results[:10]:
        norm_name = _normalize(r["name"])
        if norm_artist in norm_name and norm_track in norm_name:
            best = r
            break
        parts = norm_name.split()
        artist_words = set(norm_artist.split())
        track_words = set(norm_track.split())
        if artist_words.issubset(set(parts)) and track_words.issubset(set(parts)):
            best = r
            break
    if not best or not best.get("id"):
        return "no_match"

    try:
        stream_url = pencari.get_stream_url(best["id"])
    except Exception:
        return "error"
    if not stream_url:
        return "no_match"

    ext = ".flac"
    if "MP3" in best.get("description", ""):
        ext = ".mp3"
    elif "M4A" in best.get("description", ""):
        ext = ".m4a"

    with tempfile.TemporaryDirectory() as tmpdir:
        fname = f"{track_name}{ext}"
        dest = os.path.join(tmpdir, fname)
        dl_key = f"{first_artist} - {track_name}"
        try:
            _log(f"  PencariMusic: downloading {dl_key}")
            _active_downloads[dl_key] = {
                "name": dl_key, "source": "PencariMusic",
                "downloaded": 0, "total": 0, "speed": 0,
                "format": ext.lstrip(".").upper(),
            }
            def _progress(downloaded, total, speed):
                _active_downloads[dl_key] = {
                    "name": dl_key, "source": "PencariMusic",
                    "downloaded": downloaded, "total": total,
                    "speed": speed,
                    "format": ext.lstrip(".").upper(),
                }
            t0 = time.time()
            pencari.download(stream_url, dest, progress_cb=_progress)
            elapsed = time.time() - t0
            size_bytes = os.path.getsize(dest)
            _active_downloads.pop(dl_key, None)
            if elapsed > 0:
                speed = size_bytes / elapsed
                if speed >= 1_000_000:
                    _log(f"    {size_bytes // 1_000_000}MB in {elapsed:.1f}s ({speed / 1_000_000:.1f} MB/s)")
                else:
                    _log(f"    {size_bytes // 1_000}KB in {elapsed:.1f}s ({speed / 1_000:.0f} KB/s)")
            final = organize_file(dest, cfg.music_dir,
                                  fallback_artist=artist,
                                  fallback_album=album)
            db.mark_track_downloaded(t["spotify_uri"], final)
            return "ok"
        except Exception as e:
            _active_downloads.pop(dl_key, None)
            _log(f"  PencariMusic download error: {e}")
            return "error"


def _pencari_bulk_download(pencari: "PencariClient", db: TrackDB,
                           cfg: Config, albums: dict):
    from concurrent.futures import ThreadPoolExecutor, as_completed

    all_tasks = []
    for (artist, album), tracks in albums.items():
        tracks = [dict(t) if not isinstance(t, dict) else t for t in tracks]
        pending = [t for t in tracks if t.get("status", "pending") in ("pending", "submitted")]
        for t in pending:
            all_tasks.append((artist, album, t))

    if not all_tasks:
        return

    _log(f"PencariMusic: searching {len(all_tasks)} tracks across "
         f"{len(set((a,b) for a,b,_ in all_tasks))} albums ...")

    completed_albums = set()
    track_counts = {}
    stats = {"ok": 0, "no_match": 0, "error": 0}

    with ThreadPoolExecutor(max_workers=_PENCARI_WORKERS) as pool:
        futures = {
            pool.submit(_pencari_download_track, pencari, db, cfg,
                        artist, album, t): (artist, album, t)
            for artist, album, t in all_tasks
        }
        for f in as_completed(futures):
            artist, album, t = futures[f]
            result = f.result()
            stats[result] = stats.get(result, 0) + 1
            if result == "ok":
                key = (artist, album)
                track_counts[key] = track_counts.get(key, 0) + 1

    for (artist, album) in set((a, b) for a, b, _ in all_tasks):
        if db.count_pending_for_album(artist, album) == 0:
            db.upsert_album(artist, album, status="done")
            _log(f"  Completed via PencariMusic: {artist} — {album}")
            completed_albums.add((artist, album))

    _log(f"PencariMusic: {stats['ok']} downloaded, "
         f"{stats['no_match']} not found, "
         f"{stats['error']} errors "
         f"(out of {len(all_tasks)} searched). "
         f"{len(completed_albums)} albums completed.")


def _pencari_fallback(cfg: Config, db: TrackDB):
    pencari = PencariClient(cfg.pencari_url)
    rows = db.get_not_found_albums()
    if not rows:
        _log("  No not-found albums to search.")
        return

    albums = {}
    for row in rows:
        artist, album = row["artist"], row["album"]
        tracks = db.get_pending_tracks(artist, album)
        if tracks:
            albums[(artist, album)] = tracks

    if albums:
        _log(f"PencariMusic fallback: searching {len(albums)} not-found albums ...")
        _pencari_bulk_download(pencari, db, cfg, albums)


def _slskd_fallback(cfg: Config, db: TrackDB):
    import re as _re
    slskd = SlskdClient(cfg.slskd_url)
    tracks = db.get_all_pending_tracks()
    if not tracks:
        _log("  No pending tracks to search on Soulseek.")
        return

    max_tracks = int(os.environ.get("SLSKD_MAX_TRACKS", "100"))
    downloaded = 0
    searched = 0
    for t in tracks:
        if searched >= max_tracks:
            break
        artist = t["artist"]
        album = t["album"]
        track_name = t["track_name"]
        first_artist = _re.split(r"[;,&]", artist)[0].strip()
        query = f"{first_artist} {track_name}"
        _log(f"  Soulseek: {first_artist} — {track_name}")
        searched += 1
        try:
            responses = slskd.search(query)
            result = slskd.find_best_audio(responses, first_artist, track_name)
            if not result:
                _log(f"    Not found on Soulseek")
                continue
            username, file_info = result
            filename = file_info["filename"]
            ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
            short_name = filename.split(chr(92))[-1]
            dl_key = f"{first_artist} - {track_name}"
            _log(f"    Found: {short_name} from {username}")
            _active_downloads[dl_key] = {
                "name": dl_key, "source": "Soulseek",
                "downloaded": 0, "total": file_info.get("size", 0),
                "speed": 0, "format": ext.lstrip(".").upper(),
            }
            slskd.download(username, file_info)
            def _slskd_progress(dl_bytes, total, speed, _k=dl_key, _e=ext):
                _active_downloads[_k] = {
                    "name": _k, "source": "Soulseek",
                    "downloaded": dl_bytes, "total": total,
                    "speed": speed, "format": _e.lstrip(".").upper(),
                }
            ok = slskd.wait_for_download(
                username, filename, timeout=600,
                progress_cb=_slskd_progress,
            )
            _active_downloads.pop(dl_key, None)
            if ok:
                _log(f"    Downloaded via Soulseek")
                db.mark_track_downloaded(t["spotify_uri"], "")
                if db.count_pending_for_album(artist, album) == 0:
                    db.upsert_album(artist, album, status="done")
                downloaded += 1
            else:
                _log(f"    Download failed/timed out")
        except Exception as e:
            _active_downloads.pop(f"{first_artist} - {track_name}", None)
            _log(f"    Soulseek error: {e}")
        time.sleep(2)

    _log(f"Soulseek: {downloaded}/{searched} tracks downloaded")


def _normalize(s: str) -> str:
    import re
    s = s.lower().strip()
    s = re.sub(r"\(.*?\)|\[.*?\]", "", s)
    s = re.sub(r"\s*-\s*(single version|(\d{4}\s+)?remaster(ed)?(\s+\d{4})?"
               r"|deluxe(?: edition)?|bonus track|live|mono|stereo"
               r"|radio edit|album version|original mix|feat\.?.*)", "", s)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return " ".join(s.split())



def _download_album(db: TrackDB, torbox: TorboxClient, cfg: Config,
                    artist: str, album: str, torrent_info: dict):
    tid = torrent_info.get("id")
    audio = torbox.audio_files(torrent_info)
    if not audio:
        _log(f"    No audio files in torrent")
        db.upsert_album(artist, album, status="done")
        return

    wanted_tracks = db.get_pending_tracks(artist, album)
    wanted_names = {_normalize(t["track_name"]): t for t in wanted_tracks}

    db.upsert_album(artist, album, status="downloading")
    tmpdir = tempfile.mkdtemp(prefix="spot2plex_")
    kept = 0
    matched_uris = set()

    for f in audio:
        fid = f.get("id", 0)
        fname = Path(f.get("short_name") or f.get("name", "unknown")).name
        fname_stem = Path(fname).stem
        norm_fname = _normalize(fname_stem)
        matched_track = None
        for norm_name, track_info in wanted_names.items():
            if norm_fname == norm_name or norm_fname in norm_name or norm_name in norm_fname:
                matched_track = track_info
                break
        if not matched_track:
            _log(f"    Skip: {fname_stem}")
            continue
        dest = os.path.join(tmpdir, fname)
        try:
            url = torbox.get_download_link(tid, fid)
            _log(f"    Downloading: {fname_stem}")
            torbox.download_file(url, dest)
            final = organize_file(dest, cfg.music_dir,
                                  fallback_artist=artist,
                                  fallback_album=album)
            db.mark_track_downloaded(matched_track["spotify_uri"], final)
            matched_uris.add(matched_track["spotify_uri"])
            _log(f"    Kept: {fname_stem}")
            kept += 1
        except Exception as e:
            _log(f"    Failed: {fname}: {e}")

    _log(f"    {kept}/{len(audio)} tracks matched")
    if db.count_pending_for_album(artist, album) == 0:
        db.upsert_album(artist, album, status="done")
    else:
        remaining = len(wanted_tracks) - len(matched_uris)
        _log(f"    {remaining} tracks still pending for {artist} — {album}")
        db.upsert_album(artist, album, status="done")

    if tid:
        try:
            torbox.delete_torrent(tid)
        except Exception:
            pass

    try:
        for leftover in Path(tmpdir).iterdir():
            leftover.unlink()
        Path(tmpdir).rmdir()
    except OSError:
        pass

    _log(f"  Done: {artist} — {album}")
