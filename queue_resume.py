"""Private, paused queue checkpoints. No player, streaming or Jellyfin requests.

Register bp behind the application authentication and POST guard. Configure
QUEUE_RESUME_ACCESS as a local, trusted, request-scoped callback. It returns
{actor, profileIds} for local playback, plus serverId, expiresAt (epoch seconds)
and consents by participant for authenticated groups. The actor is the listener,
not the profile selected in Discovery. Return None on logout or uncertainty.
Private file access is intersected with the existing local profile snapshots.
Optional allowedFileIds restricts the snapshot further (an empty set denies all).
Optional rejected and consents follow playlist_profiles.profiles. For a strict
family queue set family=True and supply familyApproved {fileId: index stamp}
for the exact context. Never derive these values from the checkpoint request.

GET /api/playlists/resume before starting a queue. Retain the returned revision
with that queue. POST {action:"save",revision,queue:[{occurrenceId,fileId}],
currentId,positionMs} for normal indexed playback only. On 409 reload explicitly,
never replay an old write with a fresh revision. POST {action:"forget",revision}
on completion or clear. Do not send previews, imports, comparisons or output URLs.
"""
from contextlib import closing
import hashlib
import json
import re
import secrets
import sqlite3
import time

from flask import Blueprint, abort, current_app, jsonify, request

import library_ui
import performance
import pipeline
import playlist_catalog
import playlist_profiles

bp = Blueprint('queue_resume', __name__)
_COOKIE = 'supra_resume'
_TOKEN = re.compile('[a-f0-9]{64}')
_OCCURRENCE = re.compile('[A-Za-z0-9_-]{1,64}')
_FILE = re.compile('[a-f0-9]{32}')
_LIMIT = 500


def _digest(value):
    return hashlib.sha256(json.dumps(value, separators=(',', ':')).encode()).hexdigest()


def _scope(browser):
    provider = current_app.config.get('QUEUE_RESUME_ACCESS')
    scope = provider() if provider else None
    if not isinstance(scope, dict):
        abort(403)
    actor, ids = scope.get('actor'), scope.get('profileIds')
    if (not isinstance(actor, str) or not actor or not isinstance(ids, list)
            or not 1 <= len(ids) <= 12 or not all(isinstance(u, str) and u for u in ids)
            or len(set(ids)) != len(ids)):
        abort(403)
    server = scope.get('serverId')
    if ids != ['local']:
        expiry = scope.get('expiresAt')
        if (actor == 'local' or actor not in ids or not isinstance(server, str) or not server
                or type(expiry) not in (int, float) or not time.time() < expiry < float('inf')):
            abort(403)
    if len(ids) > 1 and any(set(scope.get('consents', {}).get(u, ())) != set(ids) for u in ids):
        abort(403)
    family = scope.get('family', False)
    if type(family) is not bool:
        abort(403)
    if 'allowedFileIds' in scope:
        allowed = scope['allowedFileIds']
        if not isinstance(allowed,(set,frozenset,list,tuple)) or not all(isinstance(f,str) for f in allowed):
            abort(403)
        scope = dict(scope,allowedFileIds=set(allowed))
    return scope, _digest([browser, server, actor, sorted(ids), family])


def _catalogue(scope, queue):
    # Resolve exact indexed sources, including deliberate duplicate occurrences.
    index = library_ui.data['files']
    tracks, stamps = {}, {}
    for fid in {entry['fileId'] for entry in queue}:
        if 'allowedFileIds' in scope and fid not in scope['allowedFileIds']:
            continue
        f = index.get(fid)
        if not f or f.get('id') != fid or not f.get('stamp'):
            continue
        if scope.get('family') and (f.get('explicit') is True or
                scope.get('familyApproved', {}).get(fid) != f['stamp']):
            continue
        # A checkpoint never authorizes playback. Resolve metadata and grants first.
        track = playlist_catalog._track(f,indexed=True)
        if track:
            track['album']=f.get('album') or ''
            track['codec']=f.get('codec') or f['rel'].rsplit('.',1)[-1].upper()
            tracks[fid] = track
            stamps[fid] = _digest(f['stamp'])
    try:
        profiles = playlist_profiles.profiles(scope['profileIds'], scope, list(tracks.values()), [])
    except (PermissionError, ValueError):
        abort(403)
    for profile in profiles.values():
        for fid in list(tracks):
            if fid not in profile['available'] or fid in profile['rejected']:
                del tracks[fid]
    if scope['profileIds'] != ['local'] and time.time() >= scope['expiresAt']:
        abort(403)
    return tracks, stamps


def _validate(body):
    if set(body) != {'action','revision','queue','currentId','positionMs'}:
        abort(400)
    queue = body['queue']
    if not isinstance(queue, list) or not 1 <= len(queue) <= _LIMIT:
        abort(400)
    seen = set()
    for entry in queue:
        if not isinstance(entry, dict) or set(entry) != {'occurrenceId','fileId'}:
            abort(400)
        oid, fid = entry['occurrenceId'], entry['fileId']
        if (not isinstance(oid, str) or not _OCCURRENCE.fullmatch(oid) or oid in seen
                or not isinstance(fid, str) or not _FILE.fullmatch(fid)):
            abort(400)
        seen.add(oid)
    if (not isinstance(body['currentId'], str) or body['currentId'] not in seen
            or type(body['positionMs']) is not int or body['positionMs'] < 0):
        abort(400)


def _checkpoint(scope, body, previous):
    _validate(body)
    tracks, stamps = _catalogue(scope, body['queue'])
    old = {e['occurrenceId']:e for e in previous['queue']} if previous else {}
    entries = []
    for item in body['queue']:
        fid, oid = item['fileId'], item['occurrenceId']
        if fid not in tracks:
            abort(409)
        entry = dict(item, stamp=stamps[fid])
        if oid in old and old[oid] != entry:
            abort(409)
        if oid == body['currentId'] and body['positionMs'] >= tracks[fid]['durationMs']:
            abort(400)
        entries.append(entry)
    return dict(queue=entries,currentId=body['currentId'],positionMs=body['positionMs'])


def _restore(scope, saved, revision):
    result = dict(revision=revision, paused=True, queue=[], currentId=None,
                  positionMs=0, unavailable=0, suggestedId=None)
    if not saved:
        return result
    tracks, stamps = _catalogue(scope, saved['queue'])
    # Only a restore returns metadata to a client. Recheck each permitted source
    # once here, including missing files, symlinks, changed stamps and read rights.
    with performance.measure('disk'):
        for fid in list(tracks):
            f = library_ui.data['files'].get(fid)
            if not f or _digest(f.get('stamp'))!=stamps[fid] or not playlist_catalog.readable(f):
                del tracks[fid]
    if scope['profileIds'] != ['local'] and time.time() >= scope['expiresAt']:
        abort(403)
    after_current = False
    for entry in saved['queue']:
        fid, oid = entry['fileId'], entry['occurrenceId']
        current = oid == saved['currentId']
        after_current |= current
        if fid not in tracks or stamps[fid] != entry['stamp']:
            result['unavailable'] += 1
            continue
        track = tracks[fid]
        result['queue'].append(dict(occurrenceId=oid,fileId=fid,title=track['title'],
                                    artist=track['artist'],album=track['album'],codec=track['codec'],durationMs=track['durationMs']))
        if current:
            result.update(currentId=oid,positionMs=min(saved['positionMs'],track['durationMs']-1))
        elif after_current and not result['currentId'] and not result['suggestedId']:
            result['suggestedId'] = oid
    return result


def _reload(body):
    """Read-only tab reload. No persistent checkpoint or browser cookie required."""
    scope, _ = _scope('')
    variants = body.pop('variants', [])
    if not isinstance(variants,list) or len(variants)>_LIMIT or not all(isinstance(v,str) for v in variants):
        abort(400)
    _validate(body)
    if body['revision'] is not None:
        abort(400)
    index = library_ui.data['files']
    entries = [dict(row, stamp=_digest(index.get(row['fileId'], {}).get('stamp')))
               for row in body['queue']]
    result = _restore(scope, dict(body, queue=entries), None)
    if variants and scope['profileIds']==['local'] and set(scope)=={'actor','profileIds'}:
        # Only the unrestricted local catalogue permits alternate sources.
        from source_selection import playback_sources
        requested=set(variants)
        playback_sources([t for t in result['queue'] if t['occurrenceId'] in requested],index)
    if index is not library_ui.data['files']:
        abort(409)
    response = jsonify(result)
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@bp.route('/api/playlists/resume',methods=['GET','POST'])
def resume():
    if request.method == 'POST':
        request.max_content_length = 128*1024
        body = request.get_json()
        if not isinstance(body,dict):
            abort(400)
        if body.get('action') == 'reload':
            return _reload(body)
    browser = request.cookies.get(_COOKIE,'')
    fresh = not _TOKEN.fullmatch(browser)
    if fresh:
        if request.method == 'POST':
            abort(409)
        browser = secrets.token_hex(32)
    scope, key = _scope(browser)
    folder = pipeline.STATE/'queue-resume'
    folder.mkdir(mode=0o700,exist_ok=True)
    with closing(sqlite3.connect(folder/'private.sqlite')) as db, db:
        with performance.measure('sqlite'):
            db.execute('CREATE TABLE IF NOT EXISTS checkpoints (scope TEXT PRIMARY KEY, rev TEXT, body TEXT)')
            query = 'SELECT rev,body FROM checkpoints WHERE scope=?'
            row = db.execute(query,(key,)).fetchone()
            if row is None:
                db.execute('INSERT OR IGNORE INTO checkpoints VALUES (?,?,NULL)',(key,secrets.token_hex(32)))
                db.commit()
                row = db.execute(query,(key,)).fetchone()
            revision, raw = row
        saved = json.loads(raw) if raw else None
        if request.method == 'POST':
            if body.get('revision') != revision:
                abort(409)
            if body.get('action') == 'save':
                saved = _checkpoint(scope,body,saved)
            elif body.get('action') == 'forget' and set(body)=={'action','revision'}:
                saved = None
            else:
                abort(400)
            new = secrets.token_hex(32)
            with performance.measure('sqlite'), db:
                if not db.execute('UPDATE checkpoints SET rev=?,body=? WHERE scope=? AND rev=?',
                                  (new,json.dumps(saved) if saved else None,key,revision)).rowcount:
                    abort(409)
            result = dict(revision=new,paused=True)
        else:
            result = _restore(scope,saved,revision)
            with performance.measure('sqlite'):
                if db.execute('SELECT rev FROM checkpoints WHERE scope=?',(key,)).fetchone()[0] != revision:
                    abort(409)
    response = jsonify(result)
    response.headers['Cache-Control'] = 'private, no-store'
    if fresh:
        response.set_cookie(_COOKIE,browser,httponly=True,secure=request.is_secure,
                            samesite='Strict',path='/api/playlists/resume',max_age=31536000)
    return response
