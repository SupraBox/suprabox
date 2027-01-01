"""Read-only TV projection. The pairing layer supplies the authenticated owner UID."""
import math
import os
from pathlib import Path
import re
import sqlite3
import time

import mutagen
from PIL import Image

import browser_remote as remote
import catalog
import dlna
import library_ui
import listen_lyrics
import playback


def _hdmi(uid, relay=None):
    """Project only a recent, authorized HDMI session on the paired relay."""
    if relay is not None and not relay:
        return None
    now = time.monotonic()
    with dlna.lock:
        rows = [(handle, s) for handle,s in dlna.sessions.items()
                if (s['device'].get('owner') == uid if relay is None else s['device'].get('relay') == relay)
                and s['device'].get('receiver') == '0'*32
                and s['until'] > now and not s.get('revoked')]
        if not rows:
            return None
        # A stale or unauthorized HDMI projection must never expose an old browser room.
        if len(rows) != 1:
            return False
        handle, parent = rows[0]
        uid = parent['device']['owner']
        s = parent.get('upcoming')
        if not s or s.get('revoked') or s['until'] <= now or not s.get('projection'):
            s = parent
        if not s.get('projection') or not 0 <= now-s['projection'][0] < 12:
            return False
        stamp,position,playing = s['projection']
        sid,allowed = s.get('display_sid'),s.get('allowed')
        device_id = s['device']['id']
        fid = s['key']
        pending = s.get('upcoming')
        next_id = pending['key'] if pending and not pending.get('revoked') else None
    if not dlna.module_policy.enabled('dlna'):
        return False
    try:
        if allowed:
            if not allowed(device_id,fid):
                return False
            if next_id and not allowed(device_id,next_id):
                next_id = None
        elif not sid or sid not in remote._sessions(uid):
            return False
    except sqlite3.Error:
        return False
    ids = (fid,next_id) if next_id else (fid,)
    return ('hdmi',handle,uid,ids),position,stamp,playing


def _live(uid, relay=None):
    # Pairing alone is never consent to show a browser room on a TV.
    if not isinstance(uid,str) or not uid:
        return None
    return _hdmi(uid, relay) or None


def _file(fid):
    f = library_ui.data.get('files', {}).get(fid)
    if not f or f.get('id') != fid or f.get('root') not in ('archive', 'library'):
        return None
    rel = f.get('rel')
    if not isinstance(rel, str) or Path(rel).is_absolute() or '..' in Path(rel).parts:
        return None
    try:
        path = catalog.checked(f)
        if path.suffix.lower() in playback.TYPES and os.access(path, os.R_OK):
            return f, path
    except (OSError, KeyError, ValueError, RuntimeError):
        pass
    return None


def _text(value, limit=240):
    if not isinstance(value, str):
        return ''
    # Tags and timed text are untrusted. Suppress paths, URLs and control characters.
    if re.search(r'(?:^|\s)(?:/|[.]{1,2}/|~/)|\\|://|\S+/\S+/', value):
        return ''
    return ''.join(c for c in value if c.isprintable()).strip()[:limit]


def _track(f):
    return dict(title=_text(f.get('title')), artist=_text(f.get('trackArtist') or f.get('artist')),
                album=_text(f.get('album')))


def _quality(f):
    result = {}
    if f.get('codec') in ('FLAC', 'Opus', 'MP3'):
        result['codec'] = f['codec']
    for key in ('bits', 'rate', 'channels', 'kbps'):
        if type(f.get(key)) is int and f[key] > 0:
            result[key] = f[key]
    return result or None


def _lyrics(path):
    response, status, _ = listen_lyrics.response(path)
    if status != 200:
        return []
    return [dict(ms=line['ms'], text=_text(line['text'], 2048))
            for line in response.get_json()['lines']]


def _album_art(key, track):
    """Match the web album card, never accept a cover ID from the TV."""
    # catalog.groups copies file records. Compare identity and the indexed stamp.
    def contains(card, row):
        return any(f['id'] == row['id'] and f['stamp'] == row['stamp'] for f in card['files'])

    cards = library_ui.albums
    card = cards.get(catalog.key(track['release'])) if track.get('release') else None
    if not card or not contains(card, track):
        # Untagged or associated editions need the card containing this exact file.
        card = next((a for a in cards.values() if contains(a, track)), None)
    if not card:
        return None
    fid = card.get('cover')
    if not fid or fid == track['id']:
        return None
    ref = library_ui.data['files'].get(fid)
    if not ref or not contains(card, ref):
        return None
    if key[0] == 'hdmi':
        with dlna.lock:
            session = dlna.sessions.get(key[1])
            if not session:
                return None
            allowed, device = session.get('allowed'), session['device']['id']
        try:
            if allowed and not allowed(device, fid):
                return None
        except sqlite3.Error:
            return None
    return _file(fid)


def _read(uid, artwork, relay=None):
    live = _live(uid, relay)
    if not live:
        return None
    key = live[0]
    ids = key[-1]
    current = _file(ids[0])
    if not current:
        return None
    f, path = current
    if artwork:
        reference = _album_art(key, f)
        errors = (ValueError, RuntimeError, OSError, AttributeError, mutagen.MutagenError, Image.DecompressionBombError)
        if reference:
            try:
                result, _ = catalog.cached_thumbnail(reference[0])
            except errors:
                reference = None
        if not reference:
            try:
                result = catalog.thumbnail(f)
            except errors:
                return None
    else:
        following = _file(ids[1]) if len(ids) == 2 else None
        with playback._wave_lock:
            peaks = list(playback._waves.get((key[2], path, tuple(f['stamp'])), ()))
        seconds = f.get('seconds')
        duration = (round(seconds * 1000) if type(seconds) in (float, int)
                    and math.isfinite(seconds) and 0 < seconds <= 86400 else None)
        result = dict(track=_track(f), next=_track(following[0]) if following else None,
                      durationMs=duration, quality=_quality(f), waveform=peaks, lyrics=_lyrics(path))
    # A track change, logout or expiry during disk I/O invalidates the entire result.
    latest = _live(uid, relay)
    if not latest or latest[0] != key or _file(ids[0]) != current:
        return None
    if artwork:
        if reference and _album_art(key, f) != reference:
            return None
        return result
    if following and _file(ids[1]) != following:
        result['next'] = None
    _, position, stamp, playing = latest
    if playing:
        position += max(0, int((time.monotonic() - stamp) * 1000))
    result.update(active=True, playing=playing, state='playing' if playing else 'paused',
                  positionMs=min(position, duration) if duration is not None else position)
    if key[0]=='hdmi':
        result['output']='HDMI'
    return result


def snapshot(uid, relay=None):
    """JSON-ready state for a validated pairing, within a Flask application context."""
    return _read(uid, False, relay) or dict(active=False, playing=False, state='idle', track=None,
                                    next=None, durationMs=None, positionMs=0, quality=None,
                                    waveform=[], lyrics=[])


def cover(uid, relay=None):
    """JPEG bytes for the current album or track only, or None."""
    return _read(uid, True, relay)
