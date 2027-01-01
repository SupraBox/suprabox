"""Account-local recommendations and stateless radio pages. No model or network."""
from collections import Counter
import json
import math
from flask import Blueprint, abort, jsonify, request
import library_ui
import listen_history
import personal_access
import playlist_engine
import playlist_profiles
from source_selection import Sources, playback_sources

bp = Blueprint('music_radio',__name__)
try:
    from music_features import get_features
except ModuleNotFoundError as exc:
    if exc.name!='music_features':
        raise
    get_features = None


def number(value,low,high):
    return type(value) in (float,int) and low<=value<=high and math.isfinite(value)


def enrich(track):
    result = dict(track)
    if get_features:
        try:
            values = get_features(track['fileId']) or {}
        except (OSError,ValueError,LookupError):
            values = {}
        if number(values.get('confidence'),.5,1):
            if number(values.get('energy'),0,1):
                result['energy'] = 100*values['energy']
            if number(values.get('bpm'),20,350):
                result['bpm'] = values['bpm']
    return result


def inventory():
    index = library_ui.data['files']
    return {t['fileId']:dict(t,album=index[t['fileId']].get('album') or '',stamp=json.dumps(index[t['fileId']]['stamp']))
            for t in playlist_profiles.inventory() if t.get('playable') is True
            and index.get(t['fileId'],{}).get('stamp')}


def public(t):
    return {k:t.get(k) for k in ('fileId','recordingId','artist','title','album','durationMs')}


def choose(rows,events,seed,seen,count):
    groups = playlist_engine.version_groups(rows.values())
    used = {groups[k] for k in seen if k in groups}
    artists,genres,plays = Counter(),Counter(),Counter()
    skipped = set()
    for event in events:
        t = rows.get(event['file'])
        if not t or t['stamp']!=event['stamp']:
            continue
        key = groups[t['fileId']]
        if not event['qualified'] and event['reason']!='skip':
            continue
        if key in skipped or key in plays:
            continue
        if event['qualified']:
            plays[key] += 1
            artists[t['artist'].casefold()] += 1
            genres.update(t.get('genres',()))
        else:
            skipped.add(key)
            artists[t['artist'].casefold()] -= 1
    seed_artists = {t['artist'].casefold() for t in seed}
    styles = {g for t in seed for g in t.get('genres',())}
    anchor = enrich(seed[0]) if seed else None
    ranked = []
    for fid,t in rows.items():
        key = groups[fid]
        if key in used or key in skipped:
            continue
        artist = t['artist'].casefold()
        tags = set(t.get('genres',()))
        score = 0
        why = []
        if artist in seed_artists:
            score += 4
            why.append('Même artiste')
        if styles & tags:
            score += 3
            why.append('Genre de la radio')
        history = min(3,artists[artist])+min(2,max((genres[g] for g in tags),default=0))
        score += history
        if history>0:
            why.append('Proche de tes écoutes')
        if plays[key]:
            score -= 3
        ranked.append((score,fid,artist,why))
    ranked.sort(key=lambda r:(-r[0],r[1]))
    # Bound optional feature reads and retain enough distinct versions.
    candidates = {}
    for score,fid,artist,why in ranked:
        if groups[fid] in candidates:
            continue
        t = enrich(rows[fid]) if anchor else rows[fid]
        if anchor:
            for field,limit,label in [('energy',12,'Énergie proche'),('bpm',10,'Tempo proche')]:
                a,b = anchor.get(field),t.get(field)
                if a is not None and b is not None and abs(a-b)<=limit:
                    score += 1
                    why.append(label)
        candidates[groups[fid]] = (score,t,artist,why)
        if len(candidates)>=max(100,count*6):
            break
    recent = [rows[k]['artist'].casefold() for k in seen[-2:] if k in rows]
    if not recent and len(seed)==1 and anchor['fileId'] in seen:
        recent.append(anchor['artist'].casefold())
    result = []
    while candidates and len(result)<count:
        def priority(key):
            score,t,artist,_ = candidates[key]
            return (4*(artist in recent[-2:])-score,artist in recent[-2:],t['fileId'])
        _,t,artist,why = candidates.pop(min(candidates,key=priority))
        recent.append(artist)
        result.append(dict(public(t),reasons=why or ['Découverte dans ta bibliothèque']))
    return result


@bp.post('/api/music/recommendations')
@bp.post('/api/music/radio')
def page():
    personal_access.account()
    data = request.get_json()
    if not isinstance(data,dict):
        abort(400)
    count,seen = data.get('count',15),data.get('seen',[])
    if (type(count)!=int or not 1<=count<=50 or not isinstance(seen,list) or len(seen)>500
            or any(not isinstance(x,str) or len(x)>128 for x in seen)):
        abort(400)
    index = library_ui.data['files']
    rows = inventory()
    seed = []
    if request.path.endswith('/radio'):
        if sum(k in data for k in ('fileId','artist','zone'))!=1:
            abort(400)
        if 'zone' in data:
            import insights
            try:
                allowed=insights.zone_ids(data['zone'])
            except ValueError:
                abort(400)
            rows={fid:t for fid,t in rows.items() if fid in allowed}
        elif 'fileId' in data:
            fid = data['fileId']
            if not isinstance(fid,str) or fid not in index:
                abort(404)
            if fid not in rows:
                # The player may have started from a FLAC while the inventory
                # represents this recording by its library copy.
                variants = Sources.for_files(index, [fid]).select(fid)
                ids = {x['fileId'] for x in variants['sources'] if not x['reason']}
                matches = ids.intersection(rows)
                if fid not in ids or len(matches)!=1:
                    abort(404)
                fid = matches.pop()
            seed = [rows[fid]]
            if fid not in seen:
                seen = [fid,*seen]
        else:
            name = data['artist']
            if not isinstance(name,str) or not name.strip():
                abort(400)
            seed = [t for t in rows.values() if t['artist'].casefold()==name.strip().casefold()]
            if not seed:
                abort(404)
    tracks = choose(rows,listen_history.signals(),seed,seen,count)
    if index is not library_ui.data['files']:
        abort(409)
    playback_sources(tracks, index)
    return jsonify(tracks=tracks,seen=(seen+[t['fileId'] for t in tracks])[-500:],
                   exhausted=len(tracks)<count)
