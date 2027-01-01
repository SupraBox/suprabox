"""MusicBrainz candidates and track comparisons. Remote data never authorizes a write."""
import re
import requests
from flask import Blueprint, request, jsonify
import catalog
import community
import library_ui as lib
import pipeline as m

bp=Blueprint('editions',__name__)
BASE='https://musicbrainz.org/ws/2/release'
LIMIT=50


def remote(path='',**params):
    m.require_musicbrainz()
    return community.remote('mb',BASE+path,params=dict(params,fmt='json'))


def describe(r):
    media=r.get('media',[])
    labels=r.get('label-info',[])
    def join(values):
        return ' · '.join(dict.fromkeys(x for x in values if x))
    return dict(id=r['id'],title=r['title'],comment=r.get('disambiguation',''),
                date=r.get('date',''),country=r.get('country',''),barcode=r.get('barcode',''),
                label=join((x.get('label') or {}).get('name') for x in labels),
                catalog=join(x.get('catalog-number') for x in labels),
                format=join(x.get('format') for x in media),
                tracks=r.get('track-count') or sum(x.get('track-count') or len(x.get('tracks',[])) for x in media),
                discs=len(media),artist=''.join(a.get('name','')+a.get('joinphrase','') for a in r.get('artist-credit',[])))


def candidates(album,term,offset,regions=''):
    groups={f['groupId'] for f in album['files'] if f.get('groupId')}
    params=dict(limit=LIMIT,offset=offset)
    if not term and len(groups)==1:
        group=next(iter(groups))
        if regions and catalog.mbid(group):
            params['query']='rgid:'+catalog.mbid(group)
        elif not regions:
            params.update({'release-group':group,'inc':'media labels artist-credits'})
        else:
            raise ValueError('Identifiant de groupe incorrect')
    else:
        def quoted(s):
            return '"'+re.sub(r'([\\"])',r'\\\1',s)+'"'
        params['query']=('release:'+quoted(term or album['album'])+' AND artist:'+quoted(album['artist']))
    if regions:
        # Filter in MusicBrainz search so counts and offsets apply to the selected territories.
        params['query']+=' AND ('+' OR '.join('country:'+code for code in regions.split(','))+')'
    data=remote(**params)
    rows=[describe(r) for r in data['releases']]
    total=data.get('release-count',data.get('count',len(rows)))
    return dict(rows=rows,offset=offset,total=total)


def compare(album,rid):
    data=remote('/'+rid,inc='recordings labels artist-credits')
    m.require(data['id']==rid,'Parution inattendue.')
    result=describe(data)
    local={}
    for f in album['files']:
        if (f['root'],f['codec']) in (('archive','FLAC'),('library','Opus')):
            local.setdefault((f['disc'],f['n']),{}).setdefault(f['codec'],[]).append(f)
    tracks={}
    for medium in data['media']:
        for t in medium.get('tracks',[]):
            rec=t.get('recording') or {}
            ms=t.get('length') or rec.get('length')
            m.require((medium['position'],t['position']) not in tracks,'Position en double.')
            tracks[medium['position'],t['position']]=dict(title=t.get('title') or rec.get('title',''),
                seconds=ms/1000 if ms else None,recording=rec.get('id'))
    m.require(tracks,'Aucune piste disponible pour cette parution.')
    rows=[]
    scores={}
    for pos in sorted(local.keys()|tracks.keys()):
        track=tracks.get(pos)
        row=dict(disc=pos[0],n=pos[1],track=track,sources={})
        for fmt,files in local.get(pos,{}).items():
            f=files[0]
            points=scores.setdefault(fmt,[])
            delta=round(f['seconds']-track['seconds'],2) if track and track['seconds'] else None
            same=bool(track and f.get('recording') and f['recording']==track['recording'])
            title=bool(track and catalog.comparable(f['title'])==catalog.comparable(track['title']))
            score=0
            if len(files)==1 and track:
                score=40*title+40*(delta is not None and abs(delta)<=2)+20*same
            points.extend([score]+[0]*(len(files)-1))
            row['sources'][fmt]=dict(title=f['title'],seconds=f['seconds'],delta=delta,
                sameTitle=title,titleStyle=title and f["title"]!=track["title"],sameRecording=same,ambiguous=len(files)>1)
        rows.append(row)
    result.update(rows=rows,scores={fmt:round(sum(points)/(len(points)+sum(fmt not in x['sources'] for x in rows if x['track'])))
                                   for fmt,points in scores.items()})
    return result


@bp.get('/collection/editions/album/<aid>')
def editions(aid):
    album=lib.albums.get(aid)
    if not album:
        return jsonify(error='Album absent. Actualise la bibliothèque.'),404
    if not m.musicbrainz_enabled():
        return jsonify(error='MusicBrainz désactivé. Active le module pour comparer les éditions.'),409
    rid=request.args.get('release','')
    term=request.args.get('q','').strip()
    offset=request.args.get('offset',0,type=int)
    regions=request.args.get('regions','')
    if regions and not re.fullmatch(r'[A-Z]{2}(?:,[A-Z]{2}){0,2}',regions):
        return jsonify(error='Région invalide.'),400
    if (rid and not catalog.mbid(rid)) or len(term)>180 or not 0<=offset<=10000:
        return jsonify(error='Recherche ou identifiant invalide.'),400
    try:
        return jsonify(compare(album,catalog.mbid(rid)) if rid else candidates(album,term,offset,regions))
    except (requests.RequestException,KeyError,ValueError,TypeError):
        return jsonify(error='Parution indisponible. Vérifie la référence ou réessaie plus tard.'),502
