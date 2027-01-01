"""Read-only planner shared by the offline fixtures and the owner transport."""
from pathlib import PurePosixPath
from uuid import UUID
from collections import defaultdict
from math import isfinite


def uid(value):
    parsed = UUID(value)
    if not parsed.int:
        raise ValueError()
    return parsed.hex


def pages(get, path, user, **params):
    rows = []
    total = None
    while True:
        page = get(path, userId=user, startIndex=len(rows), limit=200,
                   enableUserData=False, enableImages=False, **params)
        count = page['TotalRecordCount']
        if type(count) is not int or not 0 <= count <= 200000 or total not in (None, count):
            raise ValueError()
        total = count
        rows.extend(page['Items'])
        if len(rows) == total:
            return rows
        if not page['Items'] or len(rows) > total:
            raise ValueError()


def index(get, user, kind):
    items = pages(get, '/Items', user, recursive=True, includeItemTypes=kind,
                  fields='Path,ProviderIds', enableTotalRecordCount=True)
    by_id = {}
    for item in items:
        key = uid(item['Id'])
        if key in by_id or item['Type'] != kind:
            raise ValueError()
        by_id[key] = item
    return by_id


def resolve(track, files, root, paths, recordings, albums):
    local = files.get(track['fileId'])
    if not local or local['root'] != 'library':
        return None, 'missing-file'
    rel = PurePosixPath(local['rel'])
    if rel.is_absolute() or '..' in rel.parts or not rel.parts:
        raise ValueError()
    ids = {uid(x) for x in (local.get('recording'), track.get('recordingId')) if x}
    if len(ids) > 1:
        return None, 'recording-conflict'
    recording = next(iter(ids), None)
    candidates = paths.get(str(root / rel), [])
    if not candidates:
        # Never substitute a different known path or infer an edition from a title.
        if not recording or not local.get('release') or not local.get('n'):
            return None, 'missing'
        candidates = [i for i in recordings.get(recording, []) if not i.get('Path')
                      and i.get('AlbumId') and albums.get(uid(i['AlbumId'])) == uid(local['release'])
                      and i.get('IndexNumber') == local['n']
                      and i.get('ParentIndexNumber') == local['disc']]
    if len(candidates) != 1:
        return None, 'ambiguous' if candidates else 'missing'
    item = candidates[0]
    providers=item.get('ProviderIds') or {}
    remote=providers.get('MusicBrainzRecording')
    slot=providers.get('MusicBrainzTrack')
    if remote and slot and local.get('trackid') and uid(slot)!=uid(local['trackid']):
        return None, 'edition-conflict'
    if not remote and slot and (not local.get('trackid') or uid(slot)!=uid(local['trackid'])):
        remote=slot
    if recording and remote and uid(remote) != recording:
        return None, 'recording-conflict'
    if local.get('release') and item.get('AlbumId'):
        release = albums.get(uid(item['AlbumId']))
        if release and release != uid(local['release']):
            return None, 'edition-conflict'
    duration = item.get('RunTimeTicks')
    times = (track['durationMs'], local['seconds']*1000)
    if (type(duration) is not int or duration <= 0 or
            any(not isfinite(ms) or ms <= 0 or abs(duration/10000 - ms) > 2000 for ms in times)):
        return None, 'duration-conflict'
    return uid(item['Id']), 'matched'


def match_tracks(draft, get, files, root, owner, audio):
    """Compare visible files without needing access to any remote playlist."""
    root = PurePosixPath(root)
    if not root.is_absolute() or '..' in root.parts:
        raise ValueError()
    matches = []
    paths, recordings = defaultdict(list), defaultdict(list)
    for item in audio.values():
        paths[item.get('Path')].append(item)
        providers=item.get('ProviderIds') or {}
        rec=providers.get('MusicBrainzRecording') or providers.get('MusicBrainzTrack')
        if rec:
            recordings[uid(rec)].append(item)
    albums = {}
    for key, album in index(get, owner, 'MusicAlbum').items():
        release = (album.get('ProviderIds') or {}).get('MusicBrainzAlbum')
        if release:
            albums[key] = uid(release)
    ids, seen = [], set()
    for track in draft['tracks']:
        key, status = resolve(track, files, root, paths, recordings, albums)
        if key in seen:
            status = 'duplicate'
        elif key:
            ids.append(key)
            seen.add(key)
        matches.append(status)
    return ids, matches


def snapshot(get, owner, playlist, name):
    path = '/Playlists/' + playlist
    meta = get(path)
    # Reject contradictory privacy or owner fields even when OpenAccess is false.
    if (meta.get('IsPublic', False) is not False or meta.get('Users', []) != []
            or ('OwnerUserId' in meta and uid(meta['OwnerUserId']) != owner)):
        raise ValueError()
    if meta['OpenAccess'] is not False or meta['Shares'] != [] or get(path+'/Users') != []:
        raise ValueError()
    entries = pages(get, path+'/Items', owner)
    ids = [uid(i['Id']) for i in entries]
    if ids != [uid(x) for x in meta['ItemIds']]:
        raise ValueError()
    keys = [i['PlaylistItemId'] for i in entries]
    if len(set(keys)) != len(keys) or not all(isinstance(k, str) and k for k in keys):
        raise ValueError()
    return dict(owner=owner, playlist=playlist, name=name, ids=ids,
                entries=keys, public=False, shares=[])


def preview(draft, *, get, files, root, owner, actor, allowed, consents,
            capabilities, baseline=None, restore=None):
    """Return a private, local review only. Never return input reasons or profile IDs."""
    def stop(reason):
        return dict(action='blocked', reason=reason)
    try:
        owner = uid(owner)
        profiles = draft['profileIds']
        if (not isinstance(profiles, list) or not profiles or owner != uid(actor)
                or owner not in allowed or not set(profiles) <= set(consents.get(owner, ()))
                or not set(profiles) <= set(allowed) | {'local'}):
            return stop('consent-or-owner')
        if not {'private', 'read-back', 'owner-session'} <= set(capabilities):
            return stop('unsupported')
        name = draft.get('title',draft['name']).strip()
        root = PurePosixPath(root)
        if not name or not name.isprintable() or not root.is_absolute() or '..' in root.parts:
            return stop('invalid-input')
        if baseline is not None and baseline['owner'] != owner:
            return stop('wrong-owner')
        playlists = index(get, owner, 'Playlist')
        target = uid(baseline['playlist']) if baseline is not None else None
        before = None
        if target:
            if target not in playlists:
                return stop('missing-playlist')
            before = snapshot(get, owner, target, playlists[target]['Name'])
            if before != baseline:
                return stop('manual-change')
        if restore is not None:
            if (not target or restore['owner'] != owner or restore['playlist'] != target
                    or restore['public'] is not False or restore['shares'] != []):
                return stop('unsafe-restore')
            name = restore['name']
        if any(k != target and i['Name'].strip().casefold() == name.casefold()
               for k, i in playlists.items()):
            return stop('name-conflict')
        audio = index(get, owner, 'Audio')
        matches = []
        if restore is not None:
            ids = [uid(x) for x in restore['ids']]
        else:
            ids, matches = match_tracks(draft, get, files, root, owner, audio)
            if any(x not in ('matched','duplicate') for x in matches):
                return dict(action='blocked', reason='unresolved', matches=matches)
        if not ids or not set(ids) <= audio.keys():
            return stop('empty-or-inaccessible')
        action = 'create' if not target else 'restore' if restore is not None else 'update'
        if before and before['ids'] == ids and before['name'] == name:
            action = 'unchanged'
        return dict(action=action, matches=matches, before=before,
                    reviewRequired=action != 'unchanged', warnings=len(draft['warnings']),
                    proposed=dict(name=name, ids=ids, public=False, shares=[]))
    except (ValueError, KeyError, TypeError, AttributeError, OSError, OverflowError):
        return stop('unverified')
