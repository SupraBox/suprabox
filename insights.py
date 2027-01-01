"""Aggregate the installed index. Never open media or fingerprint files here."""
from collections import Counter, defaultdict
import json
import logging
import threading

from flask import Blueprint, abort, jsonify, request
import catalog
import pipeline as m
import storage

bp=Blueprint('insights',__name__)
LIMIT=365
UNKNOWN='Non renseigné'
lock=threading.RLock()
_cached=None


def bitrate(rate):
    if not rate:
        return UNKNOWN
    for lower,upper in ((0,128),(128,160),(160,192),(192,256),(256,320)):
        if rate<upper:
            return f'{lower}–{upper-1} kb/s' if lower else '< 128 kb/s'
    return '≥ 320 kb/s'


def summarize(index,albums):
    current=dict(time=int(index['time']),artists=len({catalog.norm(a['artist']) for a in albums.values()}),
                 albums=len(albums),tracks=0,files=0,flacBytes=0,opusBytes=0,
                 pairedFlacBytes=0,pairedOpusBytes=0,health=None)
    counts={key:Counter() for key in ('genres','decades','formats','resolutions','bitrates')}
    filters={key:defaultdict(set) for key in counts}
    for aid,album in albums.items():
        def count(key,label):
            counts[key][label]+=1
            filters[key][label].add(aid)

        year=str(album.get('year') or '')
        count('decades',year[:3]+'0' if len(year)==4 and year.isdecimal() and int(year)>0 else UNKNOWN)
        rows=defaultdict(list)
        for f in album['files']:
            current['files']+=1
            codec=f['codec']
            count('formats',codec)
            if codec=='FLAC':
                current['flacBytes']+=f['stamp'][0]
                bits,rate=f.get('bits'),f.get('rate')
                count('resolutions',f'{bits} bits · {rate/1000:g} kHz' if bits and rate else UNKNOWN)
            elif codec=='Opus':
                current['opusBytes']+=f['stamp'][0]
                count('bitrates',bitrate(f.get('kbps')))
            # Same row key as the library, including cross-edition alignments.
            key=f.get('row') or (catalog.position(f) if f['n'] else f['id'])
            rows[key].append(f)
        current['tracks']+=len(rows)
        for files in rows.values():
            count('genres',next((f['genre'] for f in files if f.get('genre')),UNKNOWN))
            masters=[f for f in files if f['root']=='archive' and f['codec']=='FLAC']
            copies=[f for f in files if f['root']=='library' and f['codec']=='Opus']
            if len(masters)==len(copies)==1 and all(f.get('audio',{}).get('state')=='ok' for f in masters+copies):
                current['pairedFlacBytes']+=masters[0]['stamp'][0]
                current['pairedOpusBytes']+=copies[0]['stamp'][0]
    breakdowns={k:[dict(label=label,count=n) for label,n in sorted(c.items(),key=lambda x:(-x[1],x[0]))]
                for k,c in counts.items()}
    return current,breakdowns,filters


def read_json(path,default):
    try:
        return json.loads(path.read_text())
    except (OSError,ValueError):
        return default


def snapshot(index,albums):
    global _cached
    with lock:
        if _cached and _cached[0] is index and _cached[1] is albums and _cached[2]==m.STATE:
            return _cached[3]
        current,breakdowns,filters=summarize(index,albums)
        audit=read_json(m.STATE/'health.json',{})
        n=current['files']
        if (n and isinstance(audit,dict) and audit.get('indexed')==current['time'] and audit.get('files')==n
                and type(audit.get('flagged')) is int and 0<=audit['flagged']<=n):
            current['health']=100*(n-audit['flagged'])//n
            if type(audit.get('time')) in (int,float):
                current['time']=max(current['time'],int(audit['time']))
        result=current,breakdowns,filters
        _cached=index,albums,m.STATE,result
        return result


def history(current):
    data=read_json(m.STATE/'insights.json',[])
    if not isinstance(data,list):
        return []
    return [point for point in data[-LIMIT:] if isinstance(point,dict) and point.keys()==current.keys()
            and all(type(v) is int or (k=='health' and v is None) for k,v in point.items())]


def record(index,albums):
    """Called under the library operation lock after installation or a completed audit."""
    global _cached
    with lock:
        _cached=None
        if not index.get('time') or 'files' not in index or index.get('pending') or index.get('partial'):
            return
        try:
            current,_,_=snapshot(index,albums)
            previous=history(current)
            points={p['time']:p for p in previous}
            points[current['time']]=current
            series=[points[t] for t in sorted(points)[-LIMIT:]]
            if series!=previous:
                tmp=m.STATE/'insights.tmp'
                tmp.write_text(json.dumps(series))
                tmp.replace(m.STATE/'insights.json')
        except Exception:
            logging.exception('Historique des indicateurs indisponible')


def volumes():
    groups={}
    for name,path in catalog.ROOTS().items():
        try:
            key,_,values=storage.measure(path)
        except (OSError,ValueError):
            continue
        if key in groups:
            groups[key]['root']+=' + /'+name
        else:
            groups[key]=dict(root='/'+name,used=values['used'],total=values['total'])
    return list(groups.values())


def tempo_rows():
    import library_ui as lib
    import music_features
    from playlist_catalog import _copies
    albums = list(lib.albums.items())
    features = music_features.get_many(f['id'] for _, album in albums for f in album['files'])
    points = []
    total = 0
    for aid, album in albums:
        rows = defaultdict(list)
        for f in album['files']:
            key = f.get('row') or (catalog.position(f) if f['n'] else f['id'])
            rows[key].append(f)
        total += len(rows)
        for variants in rows.values():
            for f in sorted(variants, key=lambda x:x['codec']!='FLAC'):
                value = features[f['id']]
                if value['bpm'] is None or value['energy'] is None:
                    continue
                # Only extend a measurement to variants which the player considers interchangeable.
                ids = [g['id'] for g in variants] if _copies(variants) else [f['id']]
                points.append(dict(ids=ids,album=aid, artist=f.get('artist') or album['artist'],
                                   title=f.get('title',''), bpm=value['bpm'], energy=round(value['energy']*100)))
                break
    for key,axis in [('bpm','x'),('energy','y')]:
        counts=Counter(p[key] for p in points)
        before=0
        ranks={}
        for value,n in sorted(counts.items()):
            ranks[value]=(before+n/2)/len(points)
            before+=n
        for p in points:
            p[axis]=ranks[p[key]]
    return total,points


@bp.get('/collection/insights/tempo')
def tempo():
    total,points=tempo_rows()
    for p in points:
        del p['ids']
    return jsonify(total=total,points=points)


def zone_ids(zone):
    if (not isinstance(zone,dict) or set(zone)!={'x0','x1','y0','y1'}
            or any(type(v) not in (int,float) or not 0<=v<=1 for v in zone.values())
            or zone['x0']>=zone['x1'] or zone['y0']>=zone['y1']):
        raise ValueError('Zone musicale invalide.')
    _,points=tempo_rows()
    return {fid for p in points if zone['x0']<=p['x']<=zone['x1']
            and zone['y0']<=p['y']<=zone['y1'] for fid in p['ids']}


@bp.get('/collection/insights')
def overview():
    import library_ui as lib
    with lock:
        current,breakdowns,_=snapshot(lib.data,lib.albums)
        series=history(current)
    return jsonify(current=current,series=series,breakdowns=breakdowns,storage=volumes())


@bp.get('/collection/insights/albums')
def matching():
    import library_ui as lib
    _,_,filters=snapshot(lib.data,lib.albums)
    key=request.args.get('insight')
    label=request.args.get('label')
    if key not in filters or not label:
        abort(400)
    return jsonify(sorted(filters[key].get(label,())))
