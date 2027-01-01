"""Private paused playback checkpoints, separate from authentication sessions.

accounts._db opens pipeline.STATE/accounts.sqlite3 (0600, foreign keys on).
The full offline state backup includes the queue, unlike login sessions.
No secret export, credential, playback flag, path or track metadata is involved.
Callers outside Flask are trusted workers and must supply the authenticated
owner's uid. On resume, recheck file access and remain paused until user input.
"""
import json
import re

from flask import has_request_context

import accounts

_FILE_ID = re.compile(r'[0-9a-fA-F]{32}')


def _valid(files, index, position):
    return (type(files) is list and 1 <= len(files) <= 500
            and all(type(fid) is str and _FILE_ID.fullmatch(fid) for fid in files)
            and type(index) is int and 0 <= index < len(files)
            and type(position) is int and 0 <= position <= 2**53 - 1)


def _owner(db, uid):
    if type(uid) is not str or not uid:
        return False
    if has_request_context():
        user = accounts._user(db)
        return bool(user and user['id'] == uid)
    return db.execute('SELECT 1 FROM users WHERE id=? AND enabled=1', (uid,)).fetchone() is not None


def _exists(db):
    return db.execute("""SELECT 1 FROM sqlite_master
                         WHERE type='table' AND name='playback_queue'""").fetchone() is not None


def save(uid, files, index, position):
    """Atomically replace one queue. Index is zero-based, position in ms."""
    if type(files) is not list or len(files) > 500:
        raise ValueError('Invalid playback queue')
    files = files.copy()
    if not _valid(files, index, position):
        raise ValueError('Invalid playback queue')
    with accounts._db(True) as db:
        if not _owner(db, uid):
            raise PermissionError('Playback queue unavailable')
        db.execute("""CREATE TABLE IF NOT EXISTS playback_queue (
            uid TEXT PRIMARY KEY NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            files TEXT NOT NULL, track_index INTEGER NOT NULL, position_ms INTEGER NOT NULL)""")
        db.execute("""INSERT INTO playback_queue(uid,files,track_index,position_ms)
                      VALUES(?,?,?,?) ON CONFLICT(uid) DO UPDATE SET
                      files=excluded.files, track_index=excluded.track_index,
                      position_ms=excluded.position_ms""",
                   (uid, json.dumps(files, separators=(',', ':')), index, position))


def read(uid):
    """Never return a partial or malformed checkpoint."""
    with accounts._db() as db:
        db.execute('BEGIN')
        if not _owner(db, uid) or not _exists(db):
            return None
        row = db.execute("""SELECT files,track_index,position_ms FROM playback_queue
                            WHERE uid=? AND length(files)<=17501""", (uid,)).fetchone()
    if row is None:
        return None
    raw, index, position = row
    try:
        files = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if _valid(files, index, position):
        return dict(files=files, index=index, position=position)
    return None


def clear(uid):
    """Idempotent, including after account deletion."""
    with accounts._db(True) as db:
        if _owner(db, uid) and _exists(db):
            db.execute('DELETE FROM playback_queue WHERE uid=?', (uid,))
