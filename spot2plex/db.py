import sqlite3
from pathlib import Path


class TrackDB:
    def __init__(self, db_path: str):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_tables()

    def _init_tables(self):
        self.conn.executescript("""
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
        self.conn.commit()
        try:
            self.conn.execute("SELECT retry_count FROM albums LIMIT 1")
        except sqlite3.OperationalError:
            self.conn.execute("ALTER TABLE albums ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
            self.conn.commit()
        self.conn.execute("UPDATE tracks SET status='downloaded' WHERE status='done'")
        self.conn.commit()

    def is_track_known(self, spotify_uri: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM tracks WHERE spotify_uri = ?", (spotify_uri,)
        ).fetchone()
        return row is not None

    def add_track(self, spotify_uri: str, artist: str, track_name: str,
                  album: str, isrc: str = ""):
        self.conn.execute(
            """INSERT OR IGNORE INTO tracks
               (spotify_uri, artist, track_name, album, isrc, status)
               VALUES (?, ?, ?, ?, ?, 'pending')""",
            (spotify_uri, artist, track_name, album, isrc),
        )
        self.conn.commit()

    def mark_track_downloaded(self, spotify_uri: str, file_path: str):
        self.conn.execute(
            """UPDATE tracks SET status='downloaded', file_path=?,
               updated_at=CURRENT_TIMESTAMP WHERE spotify_uri=?""",
            (file_path, spotify_uri),
        )
        self.conn.commit()

    def get_album_status(self, artist: str, album: str) -> str | None:
        row = self.conn.execute(
            "SELECT status FROM albums WHERE artist=? AND album=?",
            (artist, album),
        ).fetchone()
        return row["status"] if row else None

    def upsert_album(self, artist: str, album: str, **kwargs):
        existing = self.conn.execute(
            "SELECT id FROM albums WHERE artist=? AND album=?",
            (artist, album),
        ).fetchone()
        if existing:
            sets = ", ".join(f"{k}=?" for k in kwargs)
            vals = list(kwargs.values()) + [artist, album]
            self.conn.execute(
                f"UPDATE albums SET {sets}, updated_at=CURRENT_TIMESTAMP "
                f"WHERE artist=? AND album=?",
                vals,
            )
        else:
            cols = "artist, album" + ("," + ",".join(kwargs) if kwargs else "")
            phs = "?, ?" + (",?" * len(kwargs))
            vals = [artist, album] + list(kwargs.values())
            self.conn.execute(f"INSERT INTO albums ({cols}) VALUES ({phs})", vals)
        self.conn.commit()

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
        self.conn.execute(
            "INSERT OR REPLACE INTO manual_files VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)",
            (file_path, artist, track_name, album),
        )
        self.conn.commit()

    def is_manual_file(self, file_path: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM manual_files WHERE file_path=?", (file_path,)
        ).fetchone()
        return row is not None

    # -- playlists --

    def upsert_playlist(self, pid: str, name: str, track_count: int):
        self.conn.execute(
            """INSERT INTO playlists (id, name, track_count)
               VALUES (?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 name=excluded.name, track_count=excluded.track_count""",
            (pid, name, track_count),
        )
        self.conn.commit()

    def get_playlists(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM playlists ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def delete_playlist(self, pid: str):
        self.conn.execute("DELETE FROM playlists WHERE id=?", (pid,))
        self.conn.commit()

    # -- kv (spotify tokens, etc.) --

    def save_spotify_tokens(self, access_token: str, refresh_token: str):
        for k, v in [("spotify_access", access_token),
                     ("spotify_refresh", refresh_token)]:
            self.conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (k, v),
            )
        self.conn.commit()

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
        self.conn.execute("DELETE FROM kv WHERE key LIKE 'spotify_%'")
        self.conn.commit()

    # -- review candidates --

    def add_review_candidate(self, artist: str, album: str, title: str,
                             magnet_url: str = "", download_url: str = "",
                             size: int = 0, seeders: int = 0, indexer: str = ""):
        self.conn.execute(
            """INSERT OR IGNORE INTO review_candidates
               (artist, album, title, magnet_url, download_url, size, seeders, indexer)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (artist, album, title, magnet_url, download_url, size, seeders, indexer),
        )
        self.conn.commit()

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
        self.conn.execute(
            "UPDATE review_candidates SET status='skipped' WHERE id=?",
            (candidate_id,),
        )
        self.conn.commit()

    def dismiss_review_album(self, artist: str, album: str):
        self.conn.execute(
            "UPDATE review_candidates SET status='skipped' WHERE artist=? AND album=?",
            (artist, album),
        )
        self.conn.commit()

    def clear_review_candidates(self, artist: str, album: str):
        self.conn.execute(
            "DELETE FROM review_candidates WHERE artist=? AND album=?",
            (artist, album),
        )
        self.conn.commit()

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
        cur = self.conn.execute(
            "UPDATE albums SET status='pending', updated_at=CURRENT_TIMESTAMP "
            "WHERE status='error'"
        )
        self.conn.commit()
        return cur.rowcount

    def reset_not_found(self) -> int:
        cur = self.conn.execute(
            "UPDATE albums SET status='pending', updated_at=CURRENT_TIMESTAMP "
            "WHERE status IN ('not_found','no_link')"
        )
        self.conn.commit()
        return cur.rowcount

    def reset_downloaded(self) -> int:
        self.conn.execute(
            "UPDATE tracks SET status='pending', file_path=NULL, "
            "updated_at=CURRENT_TIMESTAMP WHERE status='downloaded'"
        )
        cur = self.conn.execute(
            "UPDATE albums SET status='pending', updated_at=CURRENT_TIMESTAMP "
            "WHERE status='done'"
        )
        self.conn.commit()
        return cur.rowcount

    def close(self):
        self.conn.close()
