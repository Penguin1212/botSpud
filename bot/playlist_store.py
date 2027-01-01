import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

DB_PATH = os.getenv("PLAYLISTS_DB_PATH", "/app/data/playlists.db")
_db_lock = threading.Lock()


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def init_playlist_db() -> None:
    with _db_lock, _db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS playlists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                name TEXT NOT NULL COLLATE NOCASE,
                owner_id INTEGER NOT NULL,
                owner_name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(guild_id, name)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS playlist_tracks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                playlist_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                title TEXT NOT NULL,
                webpage_url TEXT NOT NULL,
                duration INTEGER,
                thumbnail TEXT,
                added_by TEXT NOT NULL,
                added_at TEXT NOT NULL,
                FOREIGN KEY (playlist_id) REFERENCES playlists(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS session_recaps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                tracks_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )


def create_playlist(
    guild_id: int,
    name: str,
    owner_id: int,
    owner_name: str,
) -> dict[str, Any]:
    clean = name.strip()
    if not clean:
        raise ValueError("Playlist name cannot be empty.")
    if len(clean) > 50:
        raise ValueError("Playlist name must be 50 characters or fewer.")

    now = _utc_now()
    with _db_lock, _db() as conn:
        try:
            cur = conn.execute(
                """
                INSERT INTO playlists (guild_id, name, owner_id, owner_name, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (guild_id, clean, owner_id, owner_name, now, now),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"A playlist named **{clean}** already exists.") from exc
        row = conn.execute(
            "SELECT * FROM playlists WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return dict(row)


def list_playlists(guild_id: int) -> list[dict[str, Any]]:
    with _db_lock, _db() as conn:
        rows = conn.execute(
            """
            SELECT p.*,
                   COUNT(t.id) AS track_count,
                   COALESCE(SUM(t.duration), 0) AS total_duration
            FROM playlists p
            LEFT JOIN playlist_tracks t ON t.playlist_id = p.id
            WHERE p.guild_id = ?
            GROUP BY p.id
            ORDER BY p.updated_at DESC, p.name ASC
            """,
            (guild_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_playlist(guild_id: int, name: str) -> dict[str, Any] | None:
    with _db_lock, _db() as conn:
        row = conn.execute(
            "SELECT * FROM playlists WHERE guild_id = ? AND name = ? COLLATE NOCASE",
            (guild_id, name.strip()),
        ).fetchone()
        return dict(row) if row else None


def get_playlist_tracks(playlist_id: int) -> list[dict[str, Any]]:
    with _db_lock, _db() as conn:
        rows = conn.execute(
            """
            SELECT * FROM playlist_tracks
            WHERE playlist_id = ?
            ORDER BY position ASC
            """,
            (playlist_id,),
        ).fetchall()
        return [dict(r) for r in rows]

def add_track_to_playlist(
    playlist_id: int,
    *,
    title: str,
    webpage_url: str,
    duration: int | None,
    thumbnail: str | None,
    added_by: str,
) -> int:
    now = _utc_now()
    with _db_lock, _db() as conn:
        next_pos = (
            conn.execute(
                "SELECT COALESCE(MAX(position), 0) + 1 FROM playlist_tracks WHERE playlist_id = ?",
                (playlist_id,),
            ).fetchone()[0]
        )
        conn.execute(
            """
            INSERT INTO playlist_tracks
                (playlist_id, position, title, webpage_url, duration, thumbnail, added_by, added_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (playlist_id, next_pos, title, webpage_url, duration, thumbnail, added_by, now),
        )
        conn.execute(
            "UPDATE playlists SET updated_at = ? WHERE id = ?",
            (now, playlist_id),
        )
        return int(next_pos)

def add_tracks_to_playlist_batch(
    playlist_id: int,
    tracks: list[dict[str, Any]],
    added_by: str,
) -> tuple[int, int]:
    """Inserts multiple tracks in one SQLite transaction. Returns (first_pos, last_pos)."""
    if not tracks:
        return 0, 0
    now = _utc_now()
    with _db_lock, _db() as conn:
        start_pos = int(
            conn.execute(
                "SELECT COALESCE(MAX(position), 0) + 1 FROM playlist_tracks WHERE playlist_id = ?",
                (playlist_id,),
            ).fetchone()[0]
        )
        rows = [
            (
                playlist_id,
                start_pos + idx,
                t["title"],
                t["webpage_url"],
                t.get("duration"),
                t.get("thumbnail"),
                added_by,
                now,
            )
            for idx, t in enumerate(tracks)
        ]
        conn.executemany(
            """
            INSERT INTO playlist_tracks
                (playlist_id, position, title, webpage_url, duration, thumbnail, added_by, added_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.execute(
            "UPDATE playlists SET updated_at = ? WHERE id = ?",
            (now, playlist_id),
        )
        return start_pos, start_pos + len(tracks) - 1


def remove_track_from_playlist(playlist_id: int, position: int) -> dict[str, Any] | None:
    with _db_lock, _db() as conn:
        row = conn.execute(
            "SELECT * FROM playlist_tracks WHERE playlist_id = ? AND position = ?",
            (playlist_id, position),
        ).fetchone()
        if not row:
            return None
        removed = dict(row)
        conn.execute("DELETE FROM playlist_tracks WHERE id = ?", (row["id"],))
        conn.execute(
            """
            UPDATE playlist_tracks
            SET position = position - 1
            WHERE playlist_id = ? AND position > ?
            """,
            (playlist_id, position),
        )
        conn.execute(
            "UPDATE playlists SET updated_at = ? WHERE id = ?",
            (_utc_now(), playlist_id),
        )
        return removed


def rename_playlist(guild_id: int, old_name: str, new_name: str) -> dict[str, Any] | None:
    clean_new = new_name.strip()
    if not clean_new:
        raise ValueError("New playlist name cannot be empty.")
    if len(clean_new) > 50:
        raise ValueError("Playlist name must be 50 characters or fewer.")

    with _db_lock, _db() as conn:
        row = conn.execute(
            "SELECT * FROM playlists WHERE guild_id = ? AND name = ? COLLATE NOCASE",
            (guild_id, old_name.strip()),
        ).fetchone()
        if not row:
            return None
        try:
            conn.execute(
                "UPDATE playlists SET name = ?, updated_at = ? WHERE id = ?",
                (clean_new, _utc_now(), row["id"]),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"A playlist named **{clean_new}** already exists.") from exc
        updated = conn.execute(
            "SELECT * FROM playlists WHERE id = ?", (row["id"],)
        ).fetchone()
        return dict(updated)


def delete_playlist(guild_id: int, name: str) -> bool:
    with _db_lock, _db() as conn:
        cur = conn.execute(
            "DELETE FROM playlists WHERE guild_id = ? AND name = ? COLLATE NOCASE",
            (guild_id, name.strip()),
        )
        return cur.rowcount > 0


def autocomplete_playlist_names(guild_id: int, current: str) -> list[str]:
    pattern = f"%{current.strip()}%"
    with _db_lock, _db() as conn:
        rows = conn.execute(
            """
            SELECT name FROM playlists
            WHERE guild_id = ? AND name LIKE ? COLLATE NOCASE
            ORDER BY updated_at DESC, name ASC
            LIMIT 25
            """,
            (guild_id, pattern),
        ).fetchall()
        return [r["name"] for r in rows]


def save_session_recap(guild_id: int, tracks: list[dict[str, Any]]) -> int:
    with _db_lock, _db() as conn:
        cur = conn.execute(
            """
            INSERT INTO session_recaps (guild_id, tracks_json, created_at)
            VALUES (?, ?, ?)
            """,
            (guild_id, json.dumps(tracks), _utc_now()),
        )
        return int(cur.lastrowid)


def get_session_recap(recap_id: int) -> dict[str, Any] | None:
    with _db_lock, _db() as conn:
        row = conn.execute(
            "SELECT * FROM session_recaps WHERE id = ?", (recap_id,)
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        data["tracks"] = json.loads(data["tracks_json"])
        return data


def create_playlist_from_recap(
    guild_id: int,
    recap_id: int,
    *,
    name: str,
    mode: str,
    owner_id: int,
    owner_name: str,
) -> tuple[dict[str, Any], int]:
    clean = name.strip()
    if not clean:
        raise ValueError("Playlist name cannot be empty.")
    if len(clean) > 50:
        raise ValueError("Playlist name must be 50 characters or fewer.")

    now = _utc_now()
    with _db_lock, _db() as conn:
        recap = conn.execute(
            "SELECT * FROM session_recaps WHERE id = ? AND guild_id = ?",
            (recap_id, guild_id),
        ).fetchone()
        if not recap:
            raise ValueError("That session recap could not be found.")

        all_tracks = json.loads(recap["tracks_json"])
        if mode == "played":
            selected = [t for t in all_tracks if t.get("status") == "played"]
        else:
            selected = [t for t in all_tracks if t.get("status") != "failed"]

        if not selected:
            raise ValueError("There are no matching songs in that recap to save.")

        try:
            cur = conn.execute(
                """
                INSERT INTO playlists (guild_id, name, owner_id, owner_name, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (guild_id, clean, owner_id, owner_name, now, now),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"A playlist named **{clean}** already exists.") from exc

        playlist_id = int(cur.lastrowid)
        for pos, item in enumerate(selected, start=1):
            conn.execute(
                """
                INSERT INTO playlist_tracks
                    (playlist_id, position, title, webpage_url, duration, thumbnail, added_by, added_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    playlist_id,
                    pos,
                    item["title"],
                    item["webpage_url"],
                    item.get("duration"),
                    item.get("thumbnail"),
                    item.get("requested_by") or owner_name,
                    now,
                ),
            )

        playlist = dict(
            conn.execute("SELECT * FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
        )
        return playlist, len(selected)

def list_session_recaps(
    guild_id: int,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    safe_limit = max(1, min(500, int(limit)))
    with _db_lock, _db() as conn:
        rows = conn.execute(
            """
            SELECT id, guild_id, tracks_json, created_at
            FROM session_recaps
            WHERE guild_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (guild_id, safe_limit),
        ).fetchall()
    results: list[dict[str, Any]] = []
    for row in rows:
        data = dict(row)
        try:
            parsed = json.loads(data["tracks_json"])
            data["tracks"] = parsed if isinstance(parsed, list) else []
        except (TypeError, json.JSONDecodeError):
            data["tracks"] = []
        results.append(data)
    return results