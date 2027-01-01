"""Review physical editions independently from the logical MusicBrainz grouping."""
from collections import defaultdict, OrderedDict
from pathlib import Path
from statistics import mean
import json
import acoustic
import performance
import catalog as c
import pipeline as m
import trash


def editions(albums):
    for aid,album in albums.items():
        by_folder=defaultdict(list)
        for f in album['files']:
            by_folder[f['root'],str(Path(f['rel']).parent),f['codec'],f['release']].append(f)
        for (root,folder,codec,release),rows in by_folder.items():
            rows.sort(key=lambda f:(f['disc'],f['n'],f['rel']))
            yield dict(id=aid,root=root,folder=folder,codec=codec,release=release,
                       files=rows,rate=round(mean(f['kbps'] for f in rows)))


def related(a,b):
    x,y=a['files'][0],b['files'][0]
    return bool((x['release'] and x['release']==y['release']) or
                (x.get('groupId') and x['groupId']==y.get('groupId')) or
                (c.comparable(x['artist'])==c.comparable(y['artist']) and
                 c.comparable(x['album'])==c.comparable(y['album'])))


def plausible(a,b):
    x,y=a['files'],b['files']
    return len(x)==len(y) and all(abs(i-j)<=2 for i,j in zip(
        sorted(f['seconds'] for f in x),sorted(f['seconds'] for f in y)))


def compare(old,new):
    x,y=old['files'],new['files']
    pairs=c.align(x,y)
    lookup={f['id']:f for f in y}
    links=[(f,lookup[pairs[f['id']]]) for f in x if f['id'] in pairs]
    scores=[acoustic.check(i,j) for i,j in links]
    confirmed=sum(s=='ok' for s,_ in scores)
    total=max(len(x),len(y))
    same=confirmed==total
    if not related(old,new) and not same:
        return None
    better=(same and old['codec']==new['codec']=='Opus' and
            all(0<i['kbps']<j['kbps'] and i['channels']==j['channels'] and
                i['rate']<=j['rate'] and i['n']==j['n'] and i['disc']==j['disc']
                for i,j in links))
    return dict(artist=x[0]['artist'],album=x[0]['album'],oldId=old['id'],newId=new['id'],
                folder=old['folder'],otherFolder=new['folder'],codec=old['codec'],root=old['root'],
                oldRate=old['rate'],newRate=new['rate'],matched=len(links),total=total,
                confirmed=confirmed,better=better,tracks=len(x),version=trash.version(old),
                sameGroup=bool(x[0].get('groupId') and x[0]['groupId']==y[0].get('groupId')),
                release=old['release'],newRelease=new['release'],
                bytes=sum(f['stamp'][0] for f in x) if same else 0)


def complete_edition(edition):
    """Do not offer one disc, a fragment or duplicate track positions as an album."""
    rows=edition['files']
    discs={f['disc'] for f in rows}
    if any(f.get('discs',1)!=len(discs) for f in rows) or discs!=set(range(1,len(discs)+1)):
        return False
    for disc in discs:
        tracks=[f for f in rows if f['disc']==disc]
        if sorted(f['n'] for f in tracks)!=list(range(1,len(tracks)+1)):
            return False
        if any(f.get('total') and f['total']!=len(tracks) for f in tracks):
            return False
    return True


def removal(albums,hit,side):
    """Resolve the two physical versions again, even when both share one album ID."""
    m.require(side in ('A','B') and hit.get('removable') and hit['confirmed']==hit['total']>0,
              'Versions à vérifier. Relance le contrôle de santé.')
    versions={trash.version(e):e for e in editions(albums) if e['id'] in (hit['oldId'],hit['newId'])}
    a,b=versions.get(hit['version']),versions.get(hit['newVersion'])
    m.require(a and b and a['id']==hit['oldId'] and b['id']==hit['newId']
              and a['root']==b['root']==hit['root'] and a['folder']!=b['folder']
              and a['folder']==hit['folder'] and b['folder']==hit['otherFolder']
              and complete_edition(a) and complete_edition(b),'Les éditions ont changé.')
    selected,kept=(a,b) if side=='A' else (b,a)
    return selected,kept


def collection(albums,progress):
    sets=list(editions(albums))
    result=[]
    counted=set()
    for i,a in enumerate(sets):
        progress(f'Doublons · édition {i+1} / {len(sets)}')
        for b in sets[i+1:]:
            if a['root']!=b['root'] or not (related(a,b) or plausible(a,b)):
                continue
            old,new=sorted((a,b),key=lambda e:(e['codec']=='FLAC',e['rate'],e['folder']))
            hit=compare(old,new)
            if hit:
                hit.update(newVersion=trash.version(new),newCodec=new['codec'],newTracks=len(new['files']),
                           newArtist=new['files'][0]['artist'],newAlbum=new['files'][0]['album'],
                           oldSize=sum(f['stamp'][0] for f in old['files']),
                           newSize=sum(f['stamp'][0] for f in new['files']),
                           removable=hit['confirmed']==hit['total'] and old['folder']!=new['folder']
                           and complete_edition(old) and complete_edition(new))
                if hit['version'] in counted:
                    hit['bytes']=0
                elif hit['bytes']:
                    counted.add(hit['version'])
                result.append(hit)
    return result


def guidance(hit,album,rows):
    """Advisory only. Repair re-reads both sets of files before staging."""
    release=hit['release']
    if len({f['release'] for f in album['files']})!=1:
        return 'choose'
    if not release or not all(f['release']==release for f in album['files']+rows):
        return 'compare'
    masters=[f for f in album['files'] if f['root']=='archive' and f['codec']=='FLAC']
    incoming={c.position(f):f for f in rows}
    missing=False
    if not complete_edition(dict(files=rows)):
        return 'compare'
    for existing in (masters,[f for f in album['files'] if f['root']=='library']):
        positions={c.position(f) for f in existing}
        if len(positions)!=len(existing) or not positions<=incoming.keys():
            return 'choose'
        for f in existing:
            other=incoming[c.position(f)]
            if any(f.get(k) and other.get(k) and f[k]!=other[k] for k in ('recording','discs','total')):
                return 'compare'
        if existing and positions!=incoming.keys():
            missing=True
    if missing and masters:
        return 'complete'
    if hit['confirmed']==hit['total']:
        return 'keep'
    return 'repair' if masters else 'compare'


def detect(stage,albums,progress,codec='Opus'):
    if codec=='Opus' and any(stage.glob('*.mp3')):
        codec='MP3'
    suffix='.'+codec.lower()
    rows=[c.read(p,'stage',p.name,c.stamp(p)) for p in sorted(stage.iterdir()) if p.suffix.lower()==suffix]
    m.require(rows,'Préparation audio absente')
    new=next(editions({'stage':dict(files=rows)}))
    candidates=[a for a in editions(albums) if a['root']=='library' and
                (related(a,new) or plausible(a,new))]
    if not candidates:
        return []
    for i,f in enumerate(rows):
        progress(phase=f'Comparaison acoustique · {i+1}/{len(rows)}')
        try:
            f['fp']=acoustic.calculate(stage/f['rel'],codec)
        except Exception:
            pass  # Missing evidence must never authorize automatic replacement.
    hits=[]
    for old in candidates:
        for f in old['files']:
            c.checked(f)
        hit=compare(old,new)
        if hit:
            hit['guidance']=guidance(hit,albums[old['id']],rows)
            hit['replaceable']=(codec==old['codec']=='Opus' and hit['confirmed']==hit['total']
                                and related_ids(hit) and hit['guidance']=='keep')
            hits.append(hit)
    return sorted(hits,key=lambda h:h['version'])


def token(hits):
    return c.key(json.dumps(hits,sort_keys=True))


def decision(hits,mode,complete):
    if not hits:
        return 'publish'
    if mode=='keep':
        return 'keep'
    if mode=='better' and complete and len(hits)==1:
        h=hits[0]
        if h['better'] and h['replaceable'] and related_ids(h):
            return 'replace'
    return 'review'


def related_ids(h):
    return bool(h['release'] and h['release']==h['newRelease'])


def retire(hit,albums,progress):
    old=next(a for a in editions(albums) if trash.version(a)==hit['version'])
    m.require(hit['replaceable'] and old['root']=='library' and old['codec']=='Opus',
              'Remplacement non vérifié')
    return trash.put(albums[old['id']],dict(version=trash.version(albums[old['id']]),
                     files=[f['id'] for f in old['files']]),progress)


def destination(job):
    """Use a separate directory even when display labels coincide."""
    roots=['archive','library'] if m.TARGET=='direct' else ['archive']
    name=job['album']
    for candidate in (name, name+' ['+job['release'][:8]+']', name+' ['+job['id'][:12]+']'):
        rel=Path(job['artist'])/candidate
        paths=[c.resolve(root,str(rel)) for root in roots]
        m.require(all(not p.parent.exists() or p.parent.is_dir() for p in paths),
                  'Dossier artiste indisponible.')
        if all(not p.exists() and not m.case_conflict(p) for p in paths):
            return candidate
    raise ValueError('Aucune destination libre pour cette édition')


def audit(job,lib,mode,update):
    if not lib.data['time'] or lib.data.get('partial'):
        update(phase='Premier index de la bibliothèque')
        lib.refresh()
    hits=detect(m.bulk()/'work'/job['id']/'opus',lib.albums,update)
    return hits,decision(hits,mode,not lib.data.get('partial') and not lib.data.get('pending')
                         and not lib.plan)


def repeated_tracks(albums, pairs, progress):
    """Report repeated recordings, including compilations, without suggesting removal."""
    covered={frozenset((p['oldId'],p['newId'])) for p in pairs
             if p.get('total') and p['confirmed']==p['total'] and p['oldId']!=p['newId']}
    buckets=defaultdict(list)
    result=[]
    for i,(aid,album) in enumerate(albums.items()):
        progress(f'Pistes communes · album {i+1} / {len(albums)}')
        for f in album['files']:
            if not f.get('fp'):
                continue
            seconds=int(f['seconds'])
            for offset in range(-2,3):
                for other,g in buckets[f['root'],seconds+offset]:
                    if abs(f['seconds']-g['seconds'])>2 or frozenset((aid,other)) in covered:
                        continue
                    status,score=acoustic.check(f,g)
                    if status=='ok':
                        result.append(dict(oldId=other,newId=aid,first=g['rel'],second=f['rel'],
                                           score=score,root=f['root']))
                        break
                else:
                    continue
                break
            buckets[f['root'],seconds].append((aid,f))
    return result


def review_audio(hit):
    """Same release, fully paired but not fully confirmed. Manual review only."""
    return bool(hit.get('release') and hit['release']==hit['newRelease']
                and hit['root']=='library' and hit['codec']=='Opus'
                and hit['tracks']==hit['total']==hit['matched']
                and 0<hit['confirmed']<hit['total'] and not hit.get('replaceable'))


def voluntary_target(hit, albums):
    """Only one physical Opus set. A bonus disc may be all that remains."""
    same=hit['release']==hit['newRelease']
    eligible=(0<hit['tracks']<hit['total'] and hit['confirmed']==hit['tracks']) if same else hit['sameGroup']
    m.require(hit['root']=='library' and hit['codec']=='Opus' and (eligible or review_audio(hit))
              and hit['release'] and hit['newRelease'],
              'Vérifie les éditions et les correspondances des anciens Opus.')
    album=albums.get(hit['oldId'])
    m.require(album,'Album absent. Relance la comparaison.')
    old=[e for e in editions({hit['oldId']:album}) if e['root']=='library' and e['codec']=='Opus']
    m.require(len(old)==1 and old[0]['folder']==hit['folder'] and trash.version(old[0])==hit['version'],
              'Édition ambiguë ou modifiée. Relance la comparaison.')
    if review_audio(hit):
        m.require(complete_edition(old[0]) and len(old[0]['files'])==hit['tracks']
                  and not any(f['codec']=='FLAC' for f in album['files']),
                  'Un seul album Opus complet sans FLAC existant est requis.')
    return old[0]


# Only HTTP previews under lib.operations reuse Opus packet identities. Neither
# matching decisions nor approvals are cached. Publication always recalculates.
_preview_keys=OrderedDict()


def _preview_fp(path, digest, stamp):
    # Stage hashes were checked by matches(). Existing Opus have no trusted
    # whole-file hash in the queue, so read them even on a cache hit.
    identity=(acoustic.VERSION,digest or m.digest(path))
    key=_preview_keys.get(identity)
    hit=bool(key and acoustic.cache(key).is_file())
    performance.cache('edition_opus',hit)
    if not hit:
        key=acoustic.calculate(path,'Opus')
    if c.stamp(path)!=stamp:
        return None
    _preview_keys[identity]=key
    _preview_keys.move_to_end(identity)
    if len(_preview_keys)>1024:
        _preview_keys.popitem(last=False)
    return key


def edition_preview(job, albums, *, reuse=False):
    hits=job.get('duplicates',[])
    m.require(m.TARGET=='direct' and len(hits)==1,'Une seule édition cible est nécessaire.')
    hit=hits[0]
    old=voluntary_target(hit,albums)
    with performance.measure('disk'):
        path=m.publication_path(job)
        m.require(str(path)!=old['folder'] and all(not c.resolve(root,str(path)).exists()
                  for root in ('archive','library')), 'Destination occupée. Relance l’analyse.')
        work=m.bulk()/'work'/job['id']
        staged={p:c.stamp(p) for p in (work/'opus').glob('*.opus')}
        m.require(all(m.matches(work/ext,job,ext) for ext in ('opus','flac'))
                  and all(p.name in job['hashes'] for p in staged) and len(staged)==job['count'],
                  'Préparation modifiée. Relance l’analyse.')

        def read_audio(f,p,digest=None):
            try:
                key=_preview_fp(p,digest,f['stamp']) if reuse else acoustic.calculate(p,'Opus')
            except (ValueError,OSError,RuntimeError):
                key=None
            m.require(c.stamp(p)==f['stamp'],'Piste modifiée pendant la comparaison.')
            return dict(f,fp=key)

        before=[read_audio(f,c.checked(f)) for f in old['files']]
        after=[read_audio(c.read(p,'stage',p.name,stamp),p,job['hashes'][p.name])
               for p,stamp in staged.items()]
    after.sort(key=c.position)
    m.require(complete_edition(dict(files=after)) and all(f['release']==hit['newRelease'] for f in after)
              and all(f['release']==hit['release'] for f in before),'Édition ou pistes à vérifier.')
    links=c.align(before,after)
    lookup={f['id']:f for f in after}
    discrepancy=review_audio(hit)
    if discrepancy:
        m.require(job.get('delivery','opus')=='opus' and job['release']==hit['release']
                  and len(before)==len(after)==len(links)==job['count']
                  and len(set(links.values()))==len(after)
                  and all(c.position(f)==c.position(lookup[links[f['id']]]) for f in before),
                  'Les deux albums doivent être complets et appariés piste par piste dans le même ordre.')
    def track(f):
        return dict(kbps=f['kbps'],position=f"{f['disc']}-{f['n']:02}",title=f['title'],seconds=round(f['seconds'],1))
    rows=[]
    for f in before:
        g=lookup.pop(links.get(f['id']),None)
        state,score=acoustic.check(f,g) if g else ('removed',None)
        row=dict(old=track(f),new=track(g) if g else None,state=state,score=score)
        if g and state!='ok':
            row.update(existingId=f['id'],stagedName=g['rel'])
        rows.append(row)
    rows.extend(dict(old=None,new=track(g),state='added') for g in lookup.values())
    plan=dict(rows=rows,source=old['folder'],destination=str(path),oldCount=len(before),newCount=len(after),
              incomplete=not complete_edition(old),days=trash.days,
              backupBytes=sum(f['stamp'][0] for f in before),
              unconfirmed=sum(r['old'] is not None and r['state']!='ok' for r in rows))
    if discrepancy:
        m.require(plan['unconfirmed']==len(before)-hit['confirmed'],
                  'Résultat acoustique modifié. Actualise la comparaison.')
        plan['audioReview']=True
    elif hit['release']==hit['newRelease']:
        m.require(0<len(before)<len(after) and not plan['unconfirmed'],
                  'Chaque ancien Opus doit avoir un équivalent audio confirmé dans l’édition complète.')
    plan['signature']=c.key(json.dumps([job['id'],job['stamp'],job['hashes'],hits,plan],sort_keys=True))
    return plan


def retire_voluntary(hit, albums, progress):
    old=voluntary_target(hit,albums)
    album=albums[old['id']]
    return trash.put(album,dict(version=trash.version(album),files=[f['id'] for f in old['files']]),progress)
