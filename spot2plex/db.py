import sqlite3
import threading
from pathlib import Path


class TrackDB:
    def __init__(self, db_path: str):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._init_tables()

    def _get_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            self._local.conn = conn
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        return self._get_conn()

    def _write(self, sql: str, params=()) -> sqlite3.Cursor:
        with self._lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def _write_many(self, statements: list[tuple[str, tuple]]):
        with self._lock:
            conn = self.conn
            for sql, params in statements:
                conn.execute(sql, params)
            conn.commit()

    def _init_tables(self):
        conn = self._get_conn()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tracks (
                spotify_uri TEXT PRIMARY KEY,
                artist      TEXT NOT NULL,
                track_name  TEXT NOT NULL,
                album       TEXT NOT NULL,
                isrc        TEXT,
                file_path   TEXT,
                status      TEXT NOT NULL DEFAULT 'pending',
                torbox_id   INTEGER,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS albums (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                artist      TEXT NOT NULL,
                album       TEXT NOT NULL,
                torbox_id   INTEGER,
                magnet      TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                status      TEXT NOT NULL DEFAULT 'pending',
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(artist, album)
            );

            CREATE TABLE IF NOT EXISTS manual_files (
                file_path   TEXT PRIMARY KEY,
                artist      TEXT,
                track_name  TEXT,
                album       TEXT,
                added_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS playlists (
                id          TEXT PRIMARY KEY,
                name        TEXT NOT NULL,
                track_count INTEGER DEFAULT 0,
                last_synced TIMESTAMP,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS kv (
                key   TEXT PRIMARY KEY,
                value TEXT
            );

            CREATE TABLE IF NOT EXISTS review_candidates (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                artist      TEXT NOT NULL,
                album       TEXT NOT NULL,
                title       TEXT NOT NULL,
                magnet_url  TEXT,
                download_url TEXT,
                size        INTEGER DEFAULT 0,
                seeders     INTEGER DEFAULT 0,
                indexer     TEXT,
                status      TEXT NOT NULL DEFAULT 'pending',
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(artist, album, title)
            );
        """)
        conn.commit()
        try:
            conn.execute("SELECT retry_count FROM albums LIMIT 1")
        except sqlite3.OperationalError:
            conn.execute("ALTER TABLE albums ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
            conn.commit()
        self._write("UPDATE tracks SET status='downloaded' WHERE status='done'")

    def is_track_known(self, spotify_uri: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM tracks WHERE spotify_uri = ?", (spotify_uri,)
        ).fetchone()
        return row is not None

    def add_track(self, spotify_uri: str, artist: str, track_name: str,
                  album: str, isrc: str = ""):
        self._write(
            """INSERT OR IGNORE INTO tracks
               (spotify_uri, artist, track_name, album, isrc, status)
               VALUES (?, ?, ?, ?, ?, 'pending')""",
            (spotify_uri, artist, track_name, album, isrc),
        )

    def mark_track_downloaded(self, spotify_uri: str, file_path: str):
        self._write(
            """UPDATE tracks SET status='downloaded', file_path=?,
               updated_at=CURRENT_TIMESTAMP WHERE spotify_uri=?""",
            (file_path, spotify_uri),
        )

    def get_album_status(self, artist: str, album: str) -> str | None:
        row = self.conn.execute(
            "SELECT status FROM albums WHERE artist=? AND album=?",
            (artist, album),
        ).fetchone()
        return row["status"] if row else None

    def upsert_album(self, artist: str, album: str, **kwargs):
        with self._lock:
            conn = self.conn
            existing = conn.execute(
                "SELECT id FROM albums WHERE artist=? AND album=?",
                (artist, album),
            ).fetchone()
            if existing:
                sets = ", ".join(f"{k}=?" for k in kwargs)
                vals = list(kwargs.values()) + [artist, album]
                conn.execute(
                    f"UPDATE albums SET {sets}, updated_at=CURRENT_TIMESTAMP "
                    f"WHERE artist=? AND album=?",
                    vals,
                )
            else:
                cols = "artist, album" + ("," + ",".join(kwargs) if kwargs else "")
                phs = "?, ?" + (",?" * len(kwargs))
                vals = [artist, album] + list(kwargs.values())
                conn.execute(f"INSERT INTO albums ({cols}) VALUES ({phs})", vals)
            conn.commit()

    def get_pending_albums(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM albums WHERE status IN ('submitted', 'downloading')"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_pending_tracks(self, artist: str, album: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM tracks WHERE artist=? AND album=? AND status='pending'",
            (artist, album),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_all_tracks(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM tracks").fetchall()]

    def add_manual_file(self, file_path: str, artist: str, track_name: str,
                        album: str):
        self._write(
            "INSERT OR REPLACE INTO manual_files VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)",
            (file_path, artist, track_name, album),
        )

    def is_manual_file(self, file_path: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM manual_files WHERE file_path=?", (file_path,)
        ).fetchone()
        return row is not None

    # -- playlists --

    def upsert_playlist(self, pid: str, name: str, track_count: int):
        self._write(
            """INSERT INTO playlists (id, name, track_count, last_synced)
               VALUES (?, ?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(id) DO UPDATE SET
                 name=excluded.name, track_count=excluded.track_count,
                 last_synced=CURRENT_TIMESTAMP""",
            (pid, name, track_count),
        )

    def get_playlists(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM playlists ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def delete_playlist(self, pid: str):
        self._write("DELETE FROM playlists WHERE id=?", (pid,))

    # -- kv (spotify tokens, etc.) --

    def save_spotify_tokens(self, access_token: str, refresh_token: str):
        self._write_many([
            ("INSERT INTO kv (key, value) VALUES (?, ?) "
             "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
             ("spotify_access", access_token)),
            ("INSERT INTO kv (key, value) VALUES (?, ?) "
             "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
             ("spotify_refresh", refresh_token)),
        ])

    def get_spotify_tokens(self) -> dict | None:
        rows = self.conn.execute(
            "SELECT key, value FROM kv WHERE key IN ('spotify_access', 'spotify_refresh')"
        ).fetchall()
        if not rows:
            return None
        d = {r["key"]: r["value"] for r in rows}
        return {"access_token": d.get("spotify_access", ""),
                "refresh_token": d.get("spotify_refresh", "")}

    def clear_spotify_tokens(self):
        self._write("DELETE FROM kv WHERE key LIKE 'spotify_%'")

    # -- review candidates --

    def add_review_candidate(self, artist: str, album: str, title: str,
                             magnet_url: str = "", download_url: str = "",
                             size: int = 0, seeders: int = 0, indexer: str = ""):
        self._write(
            """INSERT OR IGNORE INTO review_candidates
               (artist, album, title, magnet_url, download_url, size, seeders, indexer)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (artist, album, title, magnet_url, download_url, size, seeders, indexer),
        )

    def get_review_candidates(self) -> list[dict]:
        rows = self.conn.execute(
            """SELECT rc.* FROM review_candidates rc
               JOIN albums a ON rc.artist = a.artist AND rc.album = a.album
               WHERE rc.status = 'pending'
               AND a.status IN ('not_found', 'no_link')
               AND rc.seeders > 0
               ORDER BY rc.artist, rc.album, rc.seeders DESC"""
        ).fetchall()
        return [dict(r) for r in rows]

    def get_review_albums_count(self) -> int:
        row = self.conn.execute(
            """SELECT COUNT(DISTINCT rc.artist || '|||' || rc.album) c
               FROM review_candidates rc
               JOIN albums a ON rc.artist = a.artist AND rc.album = a.album
               WHERE rc.status = 'pending'
               AND a.status IN ('not_found', 'no_link')
               AND rc.seeders > 0"""
        ).fetchone()
        return row["c"] if row else 0

    def dismiss_review_candidate(self, candidate_id: int):
        self._write(
            "UPDATE review_candidates SET status='skipped' WHERE id=?",
            (candidate_id,),
        )

    def dismiss_review_album(self, artist: str, album: str):
        self._write(
            "UPDATE review_candidates SET status='skipped' WHERE artist=? AND album=?",
            (artist, album),
        )

    def clear_review_candidates(self, artist: str, album: str):
        self._write(
            "DELETE FROM review_candidates WHERE artist=? AND album=?",
            (artist, album),
        )

    # -- track queries used by sync --

    def get_all_pending_tracks(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM tracks WHERE status='pending'"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_not_found_albums(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM albums WHERE status IN ('not_found','no_link') ORDER BY artist"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_stalled_albums(self, stall_hours: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM albums WHERE status IN ('submitted','downloading') "
            "AND updated_at < datetime('now', ?)",
            (f"-{stall_hours} hours",),
        ).fetchall()
        return [dict(r) for r in rows]

    def count_pending_for_album(self, artist: str, album: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) c FROM tracks WHERE artist=? AND album=? AND status='pending'",
            (artist, album),
        ).fetchone()
        return row["c"] if row else 0

    def get_existing_review_keys(self) -> set[str]:
        rows = self.conn.execute(
            "SELECT artist || '|||' || album AS k FROM review_candidates WHERE status='pending'"
        ).fetchall()
        return {r["k"] for r in rows}

    def delete_pending_review_candidates(self):
        self._write("DELETE FROM review_candidates WHERE status='pending'")

    def mark_track_status(self, spotify_uri: str, status: str):
        self._write(
            "UPDATE tracks SET status=?, updated_at=CURRENT_TIMESTAMP WHERE spotify_uri=?",
            (status, spotify_uri),
        )

    # -- stats --

    def get_stats(self) -> dict:
        def _count(status):
            r = self.conn.execute(
                "SELECT COUNT(*) c FROM tracks WHERE status=?", (status,)
            ).fetchone()
            return r["c"] if r else 0

        album_submitted = self.conn.execute(
            "SELECT COUNT(*) c FROM albums WHERE status IN ('submitted','downloading')"
        ).fetchone()

        return {
            "downloaded": _count("downloaded"),
            "pending": _count("pending"),
            "submitted": album_submitted["c"] if album_submitted else 0,
            "not_found": self.conn.execute(
                "SELECT COUNT(*) c FROM albums WHERE status IN ('not_found','no_link')"
            ).fetchone()["c"],
            "errors": self.conn.execute(
                "SELECT COUNT(*) c FROM albums WHERE status='error'"
            ).fetchone()["c"],
            "review": self.get_review_albums_count(),
        }

    def reset_errors(self) -> int:
        with self._lock:
            cur = self.conn.execute(
                "UPDATE albums SET status='pending', updated_at=CURRENT_TIMESTAMP "
                "WHERE status='error'"
            )
            self.conn.commit()
            return cur.rowcount

    def reset_not_found(self) -> int:
        with self._lock:
            cur = self.conn.execute(
                "UPDATE albums SET status='pending', updated_at=CURRENT_TIMESTAMP "
                "WHERE status IN ('not_found','no_link','dismissed')"
            )
            self.conn.commit()
            return cur.rowcount

    def reset_downloaded(self) -> int:
        with self._lock:
            conn = self.conn
            conn.execute(
                "UPDATE tracks SET status='pending', file_path=NULL, "
                "updated_at=CURRENT_TIMESTAMP WHERE status='downloaded'"
            )
            cur = conn.execute(
                "UPDATE albums SET status='pending', updated_at=CURRENT_TIMESTAMP "
                "WHERE status='done'"
            )
            conn.commit()
            return cur.rowcount

    def close(self):
        conn = getattr(self._local, "conn", None)
        if conn:
            conn.close()
            self._local.conn = None
