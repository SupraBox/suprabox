"""Private, opt-in snapshots. Never send listening history to discovery providers."""
import jelly_config as jc
import personal_access as privacy
import math
import re
import time
from collections import Counter
from datetime import date, timedelta
from flask import abort, request, jsonify
import requests
import catalog
import community as c

norm = catalog.comparable


def profiles():
    owner = privacy.owner()
    users = jc.connection()['users']
    names = {'local':'Bibliothèque'}
    if owner and owner.get('actor') in users:
        names[owner['actor']] = users[owner['actor']]
    return names


def current():
    uid = request.args.get('profile', 'local')
    if uid != 'local' and uid not in profiles():
        abort(404)
    privacy.account()
    return uid


def prefix(uid, *, account_key=None):
    key = account_key if account_key is not None else privacy.account()
    return 'account:'+key+':'+('' if uid == 'local' else 'user:'+uid+':')


def stats(uid):
    return c.get(prefix(uid)+'listening') or {}


def fetch(uid):
    cfg = jc.connection()
    yield from fetch_for_owner(uid,privacy.owner(),cfg)


def fetch_for_owner(uid,owner,cfg,*,audio_only=False):
    if (not jc.enabled() or uid not in cfg['users'] or not owner or uid!=owner.get('actor')
            or not owner.get('token') or owner['token']==cfg['key'] or not owner.get('url')):
        raise ValueError()
    url = owner['url'].rstrip('/')+'/Items'
    headers = jc.headers({'key':owner['token']})
    device = owner['deviceId']
    if not re.fullmatch(r'[a-zA-Z0-9._-]{1,128}',device):
        raise ValueError()
    headers['Authorization'] = headers['Authorization'].replace('DeviceId="suprabox"',f'DeviceId="{device}"',1)
    with requests.Session() as client:
        client.trust_env = False
        yield from _items(client,url,headers,uid,audio_only=audio_only)


def _items(client,url,headers,uid,*,audio_only=False):
    for kind in (('Audio',) if audio_only else ('Audio', 'MusicAlbum', 'MusicArtist')):
        start = 0
        seen = set()
        while True:
            res = jc.measured_request(client.get, url, headers=headers, allow_redirects=False, timeout=(5, 25),
                params=dict(UserId=uid, Recursive='true', IncludeItemTypes=kind,
                            Fields='Genres,Path,ProviderIds' if kind=='Audio' else 'Genres', EnableUserData='true', EnableImages='false',
                            SortBy='SortName', StartIndex=start, Limit=500))
            if res.status_code != 200:
                raise ValueError()
            page = res.json()
            items = page['Items']
            for row in items:
                if row['Id'] in seen:
                    raise ValueError()
                seen.add(row['Id'])
                yield kind, row
            start += len(items)
            if start >= page['TotalRecordCount']:
                break
            if not items:
                raise ValueError()


def summarize(items):
    artists, genres, listens = Counter(), Counter(), Counter()
    favorites, recent, albums, styles = [], [], {}, {}
    total = 0
    for kind, item in items:
        data = item.get('UserData') or {}
        favorite = bool(data.get('IsFavorite'))
        title = item.get('Name') or ''
        artist = title if kind == 'MusicArtist' else (item.get('AlbumArtist') or
            (item.get('Artists') or [''])[0] or (item.get('AlbumArtists') or [{}])[0].get('Name',''))
        album = title if kind == 'MusicAlbum' else item.get('Album','')
        name = norm(artist)
        if not name:
            continue
        plays = max(0, int(data.get('PlayCount') or 0)) if kind == 'Audio' else 0
        last = data.get('LastPlayedDate') or ''
        tags = item.get('Genres') or []
        styles.setdefault(name,set()).update(tags)
        total += plays
        weight = plays + 8*favorite
        if weight:
            artists[artist] += weight
            listens[artist] += plays
            for tag in tags:
                genres[tag] += weight
        entry = dict(artist=artist,title=title,kind=kind,plays=plays,last=last)
        if favorite:
            favorites.append(entry)
        if kind == 'Audio' and last:
            recent.append(entry)
        if album:
            key = name+'/'+norm(album)
            rec = albums.setdefault(key,dict(last='',plays=0,favorite=False))
            rec['plays'] += plays
            rec['favorite'] |= favorite
            rec['last'] = max(rec['last'],last)
    return dict(total=total,updated=int(time.time()),artists=artists.most_common(),
                listens=dict(listens),genres=genres.most_common(),favorites=favorites,
                styles={k:sorted(v) for k,v in styles.items()},albums=albums,
                recent=sorted(recent,key=lambda x:x['last'],reverse=True))


def sync():
    uid = current()
    if uid == 'local':
        abort(400)
    body = request.get_json()
    if not isinstance(body,dict):
        abort(400)
    if body.get('clear') is True:
        c.store_many({prefix(uid)+k:None for k in ('listening','playlistTracks')})
        return '',204
    if not jc.enabled():
        return 'Module Jellyfin désactivé.',409
    try:
        from playlist_profiles import capture
        cfg = jc.connection()
        rows = list(fetch(uid))
        snapshot = summarize(rows)
        signals = capture(rows,cfg,snapshot['updated'])
    except (requests.RequestException,ValueError,TypeError,KeyError,AttributeError):
        return 'Jellyfin indisponible ou profil inaccessible. Dernier profil conservé.',502
    c.store_many({prefix(uid)+'listening':snapshot,prefix(uid)+'playlistTracks':signals})
    return '',204


def scorer(uid,level):
    data = stats(uid)
    artists = {norm(k):w for k,w in data.get('artists',[])}
    genres = dict(data.get('genres',[]))
    top_genres = list(genres)[:5]
    maximum = max(artists.values(),default=1)
    def score(row):
        artist = norm(row['artist'])
        info = data.get('albums',{}).get(artist+'/'+norm(row['title']),{})
        row.update(last=info.get('last',''),favorite=bool(info.get('favorite')))
        familiar = bool(row.get('known') or artists.get(artist))
        points = 12
        reasons = []
        if artist in artists:
            points += round(35*math.log1p(artists[artist])/math.log1p(maximum))
            reasons.append('Artiste écouté ou favori')
        if familiar:
            points += round(25*(1-level))
            reasons.append('Artiste familier')
        else:
            points += round(30*level)
            reasons.append('Nouvel artiste')
        if row.get('similar'):
            points += 18 + (8 if norm(row['similar']) in artists else 0)
            reasons.append('Proche de '+row['similar'])
        styles = data.get('styles',{}).get(artist,[])
        match = next((g for g in top_genres if g in styles),None)
        if match:
            points += 12
            reasons.append(match+' dans ton top genres')
        if row['favorite'] or row.get('pref')=='favorite':
            points += 22
            reasons.append('Favori')
        if row.get('pref')=='later':
            points += 10
            reasons.append('Dans ta liste')
        if row.get('rank'):
            points += max(0,12-row['rank']//10)
            reasons.append(row.get('provider','Classement')+' nº '+str(row['rank']))
        if row.get('ignore') or row.get('pref')=='ignored':
            points,reasons = 0,['Ignoré']
        row.update(affinity=min(points,100),why=' · '.join(reasons))
        return row
    return score


def friday(today):
    return today-timedelta(days=(today.weekday()-4)%7)
