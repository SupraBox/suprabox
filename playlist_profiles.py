"""Private, per-item signals from personal Jellyfin refreshes."""
import os
import re
import threading
from datetime import date
import unicodedata
import time
from datetime import datetime
from pathlib import PurePosixPath
import catalog
import performance
import community
import personal
import jelly_config


def played_at(value):
    if not isinstance(value,str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z','+00:00'))
        return dt.timestamp() if dt.tzinfo else None
    except (ValueError,OverflowError,OSError):
        return None


def capture(rows, cfg, now):
    root = PurePosixPath(os.getenv('JELLYFIN_MUSIC_PATH', '/data/music'))
    files = {}
    for kind, item in rows:
        if kind != 'Audio' or not item.get('Id') or not item.get('Path'):
            continue
        path = PurePosixPath(item['Path'])
        if not path.is_absolute() or '..' in path.parts or not path.is_relative_to(root):
            continue
        fid = catalog.key('library/'+str(path.relative_to(root)))
        if fid in files:
            files[fid] = None  # ambiguous path
            continue
        data = item.get('UserData') or {}
        ids=item.get('ProviderIds') or {}
        files[fid] = dict(itemId=item['Id'], lastPlayed=played_at(data.get('LastPlayedDate')),
                          plays=max(0,int(data.get('PlayCount') or 0)),
                          favorite=data.get('IsFavorite') is True, rejected=data.get('Likes') is False,
                          recording=ids.get('MusicBrainzRecording'),
                          slot=ids.get('MusicBrainzTrack'), release=ids.get('MusicBrainzAlbum'),
                          duration=(item.get('RunTimeTicks') or 0)//10000)
    return dict(schema=2,server=cfg['url'], updated=now, files=files)


def matches(row, t):
    if not row or not row.get('itemId'):
        return False
    if row.get('recording') and t.get('recordingId') and row['recording'] != t['recordingId']:
        return False
    if row.get('release') and t.get('releaseId') and row['release']!=t['releaseId']:
        return False
    if row.get('slot'):
        allowed={t.get('releaseTrackId')}
        if not row.get('recording'):
            allowed.add(t.get('recordingId'))  # legacy Track-only response
        if allowed-{None,''} and row['slot'] not in allowed:
            return False
    if row.get('duration') and abs(row['duration']-t['durationMs'])>2000:
        return False
    return not t.get('jellyfinId') or t['jellyfinId']==row['itemId']


def analyze(file_ids):
    """Explicit background job for the audio worker. Never called by Flask."""
    import library_ui
    import playlist_audio
    for fid in set(file_ids):
        f = library_ui.data['files'].get(fid)
        if not f:
            continue
        path = catalog.checked(f)
        features = playlist_audio.features(path)
        catalog.checked(f)
        community.store('playlistAudio:'+fid,dict(stamp=f['stamp'],features=features))
        invalidate_inventory()


def family_genres(values, declared=None):
    result=set()
    for value in values:
        text=unicodedata.normalize('NFKD',value.casefold())
        text=''.join(c for c in text if not unicodedata.combining(c))
        for part in re.split(r'[,;/|]',text):
            g=' '.join(part.replace('-',' ').split())
            if not g:
                continue
            result.add(g)
            if declared is not None:
                declared.add(g)
            for base in ('rap','rock','metal','pop','house','chanson','folk','trap','drill','grunge'):
                if base in g.split():
                    result.add(base)
            if 'hip hop' in g or g=='hiphop':
                result.add('hip-hop')
            if g in ('electronic','electronica','electronique','edm','french touch','electro house','electro pop'):
                result.add('electro')
            if g in ('rock alternatif','alternative rock','rock alternatif francais'):
                result.add('alternative rock')
    return result


def styles(values):
    labels = {'classical':'Musique classique', 'classique':'Musique classique',
              'musique classique':'Musique classique', 'baroque':'Baroque',
              'opera':'Opéra', 'chamber music':'Musique de chambre',
              'hip hop':'Hip-hop', 'hip-hop':'Hip-hop', 'r&b':'R&B', 'edm':'EDM'}
    result = set()
    for genre in values:
        for part in re.split(r'[/;|]', genre):
            key = ' '.join(part.split()).casefold()
            if (not key or len(key) > 64 or not key.isprintable() or
                    key in {'unknown','inconnu','other','autre','misc','none'}):
                continue
            result.add(labels.get(key, key.capitalize()))
    if result & {'Baroque','Musique de chambre','Opéra','Romantisme','Symphonie'}:
        result.add('Musique classique')
    return result


_index_lock = threading.Lock()
_generation = 0
_cached = None


def invalidate_inventory():
    global _generation, _cached
    with _index_lock:
        _generation += 1
        _cached = None


def inventory_key():
    import library_ui
    import playlist_audio
    db = playlist_audio._database()
    versions = []
    with performance.measure('disk'):
        for path in (db,db.with_name(db.name+'-wal')):
            try:
                st = path.stat()
                versions.append((st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns))
            except FileNotFoundError:
                versions.append(None)
            except OSError:
                # A temporary error must not poison the cache or starve async callers.
                versions.append(('inaccessible',int(time.monotonic()//10)))
    return (library_ui.state['revision'],id(library_ui.albums),id(library_ui.data['files']),
            db,tuple(versions),_generation,date.today().year)


def inventory(*,indexed=False):
    """Only share unpersonalized metadata. No grants, notes or profile snapshots."""
    global _cached
    if not indexed:
        return _build(False)
    with _index_lock:
        key = inventory_key()
        # A transient SQLite read failure can look like an empty analysis.
        # Periodically refresh even if no filesystem change was observable.
        hit = _cached is not None and _cached[0]==key and time.monotonic()<_cached[2]
        performance.cache('playlist_inventory',hit)
        if hit:
            return _cached[1]
        rows = _build(True)
        after = inventory_key()
        if key[:3]!=after[:3]:
            raise ValueError('Bibliothèque modifiée. Actualise les suggestions.')
        if key==after:
            _cached = key,rows,time.monotonic()+300
        return rows


def _build(indexed):
    import playlist_catalog
    import library_ui
    import playlist_audio
    tracks = []
    if indexed:
        items = playlist_catalog.tracks(indexed=True)
    else:
        with performance.measure('disk'):
            items = playlist_catalog.tracks()
    index = library_ui.data['files']
    measures = playlist_audio.cached_many(index[t['fileId']] for t in items if t['fileId'] in index)
    for source in items:
        t = dict(source)
        if t.get('playable') is not True:
            continue
        audio = measures.get(t['fileId']) or t.get('features') or {}
        f = library_ui.data['files'].get(t['fileId'])
        if f and f.get('added'):
            t['added'] = f['added']
        cached = community.get('playlistAudio:'+t['fileId'])
        if f and cached and cached['stamp']==f['stamp']:
            audio = cached['features'] or audio
        t['bpm'] = t.get('bpm') or audio.get('bpm')
        if t.get('energy') is None:
            t['energy'] = audio.get('energy')
        genres = {g.strip().casefold() for g in t.get('genres') or []}
        t['styles'] = styles(genres)
        # Preserve the distinction between an explicit genre and a derived
        # family (e.g. "pop rock" also contributes both "pop" and "rock").
        t['declaredGenres'] = set()
        genres |= family_genres(genres,t['declaredGenres'])
        traits = set(t.get('traits') or []) | set(audio.get('traits') or [])
        for genre, base, trait in [('trap','hip-hop','trap'), ('drill','hip-hop','drill'),
                                   ('indie rock','rock','indie'), ('alternative rock','rock','alternative'),
                                   ('grunge','rock','grunge'), ('heavy metal','metal','heavy')]:
            if genre in genres:
                genres.add(base)
                traits.add(trait)
        t['genres'] = genres | {'electro' if g=='électro' else 'hip-hop' if g=='hip hop' else g for g in genres}
        t['traits'] = traits
        tracks.append(t)
    return tracks


class StaleProfile(ValueError):
    pass


def snapshots(ids, access):
    now = time.time()
    cfg = jelly_config.connection() if any(uid!='local' for uid in ids) else None
    result = {}
    for uid in ids:
        if uid not in access['profileIds'] or (uid!='local' and uid not in cfg['users']):
            raise PermissionError
        if len(ids)>1 and set(access.get('consents',{}).get(uid,())) != set(ids):
            raise PermissionError
        snapshot = access.get('rotationSignals',{}).get(uid)
        if snapshot is None:
            snapshot = community.get(personal.prefix(uid,account_key=access.get('accountKey'))+'playlistTracks')
        if uid!='local' and (not snapshot or not cfg['key'] or not cfg['url'] or snapshot.get('server')!=cfg['url']
                or not 0 <= time.time()-snapshot.get('updated',0) <= 86400):
            raise StaleProfile('Actualise les écoutes du profil dans Découverte.')
        result[uid] = snapshot
    return result


def profiles(ids, access, tracks, examples):
    now = time.time()
    result = {}
    for uid,data in snapshots(ids,access).items():
        snapshot = data or {}
        p = dict(available=set(), favorites=set(), rejected=set(), plays={}, recent=set(), consent=ids,
                 examples=examples.get(uid,[]) if isinstance(examples,dict) else examples)
        p['rejected'].update(access.get('rejected',{}).get(uid,()))
        for t in tracks:
            fid = t['fileId']
            row = snapshot.get('files',{}).get(fid)
            if uid!='local' and not matches(row,t):
                continue
            if row and row['rejected']:
                p['rejected'].add(fid)
            if uid not in t.get('profileIds',ids) or uid not in t.get('availableTo',ids):
                continue
            p['available'].add(fid)
            if row:
                p['plays'][fid] = row['plays']
                if row.get('lastPlayed') and 0 <= now-row['lastPlayed'] < 7*86400:
                    p['recent'].add(fid)
                if row['favorite']:
                    p['favorites'].add(fid)
        result[uid] = p
    return result
