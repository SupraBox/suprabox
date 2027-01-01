"""Local album inventory. No external lookup during indexing."""
import acoustic
from functools import lru_cache
from library_editions import describe, duration_possible
import base64
import collections
from contextlib import closing,contextmanager
from contextvars import ContextVar
import sqlite3
import stat
import threading
import hashlib
import io
import json
import os
import re
import time
import unicodedata
import uuid
from pathlib import Path
import mutagen
from mutagen.flac import Picture
from PIL import Image, ImageOps
import pipeline as m

EXT={'.opus','.mp3','.flac','.m4a','.mp4','.ogg','.oga','.wav','.aiff','.aif','.wma','.ape','.wv'}
def ROOTS():
    return {'archive':m.ARCHIVE,'library':m.LIBRARY}


def bitrate_codec(codec):
    name=codec.strip().lower()
    if 'aac' in name or name.startswith('mp4a.40.'):
        return 'AAC'
    if name.startswith(('wma','windows media audio')):
        return 'WMA'
    return {'opus':'Opus','vorbis':'Vorbis','mp3':'MP3'}.get(name)


def classify(items,limits):
    counts=collections.Counter()
    low={}
    for f in items:
        f['flags']=quality_flags(f,limits)
        counts.update(f['flags'])
        if 'low' in f['flags']:
            codec=bitrate_codec(f['codec'])
            low[codec]=min(low.get(codec,f['kbps']),f['kbps'])
    return dict(flags=dict(counts),lowRates=low)


def quality_flags(f,limits=None):
    if limits is None:
        import preferences
        limits=preferences.bitrate_limits()
    flags=[]
    codec=f['codec'].lower()
    if 0<(f.get('kbps') or 0)<limits.get(bitrate_codec(codec),0):
        flags.append('low')
    if 0<(f['rate'] or 0)<44100:
        flags.append('rate')
    if codec=='flac' and 0<(f['bits'] or 0)<16:
        flags.append('bits')
    if f['channels']==1:
        flags.append('mono')
    return flags



def key(s):
    return hashlib.sha256(s.encode()).hexdigest()[:32]


def norm(s):
    return ' '.join(unicodedata.normalize('NFKC',s).casefold().split())


def number(s):
    return int(s) if s.isdecimal() and len(s)<6 else 0


def mbid(s):
    try:
        return str(uuid.UUID(s))
    except ValueError:
        return ''


def stamp(p):
    st=p.stat()
    return [st.st_size,st.st_mtime_ns,st.st_ino,st.st_ctime_ns]


def resolve(root,rel):
    base=ROOTS()[root]
    path=base/rel
    m.require(path.is_relative_to(base) and path.resolve()==path and not base.is_symlink(),
              'Chemin modifié ou lien symbolique')
    return path


def checked(f):
    path=resolve(f['root'],f['rel'])
    m.require(path.is_file() and stamp(path)==f['stamp'],'Fichier modifié. Actualise la bibliothèque.')
    return path


def picture(a):
    pics=getattr(a,'pictures',[])
    if not pics and a.tags:
        if hasattr(a.tags,'getall'):
            pics=a.tags.getall('APIC')
        elif a.get('covr'):
            return bytes(a['covr'][0])
        else:
            pics=[Picture(base64.b64decode(x)) for x in a.get('metadata_block_picture',[])]
    if pics:
        return next((p.data for p in pics if p.type==3),pics[0].data)


def _image_stamp(st):
    return st.st_dev,st.st_size,st.st_mtime_ns,st.st_ino,st.st_ctime_ns


def _sidecar(path):
    for name in ('cover.jpg','folder.jpg','front.jpg','cover.png','Folder.jpg'):
        img=path.parent/name
        try:
            st=img.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_size<16000000:
            return img,_image_stamp(st)
    raise ValueError('Aucune image')


def thumbnail(f):
    path=checked(f)
    data=_embedded_thumbnail(path,tuple(f['stamp']))
    if data:
        return data
    return _external_thumbnail(*_sidecar(path))


# One reconstructible SQLite file, no media paths, no writes on hits. Retire
# oldest insertions in batches. The page ceiling also limits free pages.
_COVER_COUNT=4096
_COVER_BYTES=128*1024**2
_cover_locks=[threading.Lock() for _ in range(32)]


def _cover_db():
    path=m.STATE/'cover-cache-v1.sqlite3'
    if path.resolve()!=path or (path.exists() and (not path.is_file() or path.stat().st_nlink!=1)):
        raise ValueError('Cache de pochettes indisponible')
    return path


def _stored_cover(key):
    try:
        path=_cover_db()
        if path.is_file():
            with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.05)) as db:
                row=db.execute('SELECT external,digest,jpeg FROM covers WHERE source=?',(key,)).fetchone()
                if row and isinstance(row[2],bytes) and hashlib.sha256(row[2]).hexdigest()==row[1]:
                    return row
    except (OSError,ValueError,sqlite3.Error):
        pass


def _store_cover(key,external,digest,data):
    if len(data)>512*1024:
        return
    try:
        with closing(sqlite3.connect(_cover_db(),timeout=.1)) as db,db:
            unit=db.execute('PRAGMA page_size').fetchone()[0]
            pages=_COVER_BYTES//unit
            db.execute(f'PRAGMA max_page_count={pages}')
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS covers (source TEXT UNIQUE, external TEXT, digest TEXT, jpeg BLOB)')
            count=db.execute('SELECT count(*) FROM covers').fetchone()[0]
            used=db.execute('PRAGMA page_count').fetchone()[0]-db.execute('PRAGMA freelist_count').fetchone()[0]
            if count>=_COVER_COUNT or used+len(data)//unit+4>=pages*.95:
                db.execute('DELETE FROM covers WHERE rowid IN (SELECT rowid FROM covers ORDER BY rowid LIMIT ?)',
                           (max(1,count//16),))
            db.execute('INSERT OR REPLACE INTO covers VALUES (?,?,?,?)',(key,external,digest,data))
    except (OSError,ValueError,sqlite3.Error):
        # A read-only or full state volume must not disable live cover reads.
        pass


def cached_thumbnail(f):
    """Return JPEG and strong validator after checking the live source."""
    import performance
    with performance.measure('disk'):
        path=checked(f)
        stamp_key=tuple(f['stamp'])
        key=hashlib.sha256(json.dumps([str(path),stamp_key]).encode()).hexdigest()
    with _cover_locks[int(key[:2],16)%len(_cover_locks)]:
        with performance.measure('sqlite'):
            hit=_stored_cover(key)
        with performance.measure('disk'):
            if hit:
                external,digest,data=hit
                if external is not None and external!=json.dumps(_sidecar_key(path)):
                    hit=None
            performance.cache('covers',bool(hit))
            if not hit:
                data=_embedded_thumbnail(path,stamp_key)
                external=None
                if not data:
                    img,signature=_sidecar(path)
                    data=_external_thumbnail(img,signature)
                    external=json.dumps([img.name,signature])
                    m.require(external==json.dumps(_sidecar_key(path)),'Pochette modifiée')
                digest=hashlib.sha256(data).hexdigest()
            m.require(checked(f)==path,'Source modifiée')
        if not hit:
            with performance.measure('sqlite'):
                _store_cover(key,external,digest,data)
        return data,digest


def _sidecar_key(path):
    img,signature=_sidecar(path)
    return [img.name,signature]


@lru_cache(maxsize=256)
def _embedded_thumbnail(path,signature):
    data=picture(mutagen.File(path))
    return _resize_thumbnail(data) if data else None


@lru_cache(maxsize=64)
def _external_thumbnail(path,signature):
    # Refuse a link or replacement introduced after choosing the sidecar.
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as stream:
        m.require(_image_stamp(os.fstat(stream.fileno()))==signature,'Pochette modifiée')
        data=stream.read(signature[1])
    return _resize_thumbnail(data)


def _resize_thumbnail(data):
    m.require(data,'Aucune image')
    with Image.open(io.BytesIO(data)) as im:
        m.require(im.width*im.height<=40000000,'Image trop grande')
        im.thumbnail((380,380))
        out=io.BytesIO()
        ImageOps.exif_transpose(im).convert('RGB').save(out,'JPEG',quality=84)
        return out.getvalue()


def tags(p):
    a=mutagen.File(p)
    result={}
    for k,v in (a.tags or {}).items():
        if k.lower() in ('metadata_block_picture','covr','coverart') or k.startswith('APIC'):
            continue
        def display(x):
            if isinstance(x,bytes):
                return x.decode('utf8','replace')[:1024] if len(x)<4096 else f'{len(x)} octets'
            return str(x)[:32000]
        result[k]=[display(x) for x in (v if isinstance(v,list) else [v])]
    return result


def read(p,root,rel,sig):
    a=mutagen.File(p,easy=True)
    m.require(a is not None and a.info.length>0,'Audio illisible')
    info=a.info
    def get(*keys):
        for k in keys:
            try:
                v=a.get(k)
                if v:
                    return str(v[0]).strip()
            except (KeyError,TypeError):
                pass
        return ''
    original=get('originaldate','originalyear','TDOR','TORY')[:4]
    explicit=get('explicit','itunesadvisory').casefold()
    n,_,total=get('tracknumber','TRCK').partition('/')
    disc,_,discs=get('discnumber','TPOS').partition('/')
    codec={'OggOpus':'Opus','FLAC':'FLAC','OggVorbis':'Vorbis','EasyMP3':'MP3'}.get(
        type(a).__name__,getattr(info,'codec_description',None) or p.suffix[1:].upper())
    bitrate=getattr(info,'bitrate',0) or 0
    if not bitrate:
        overhead=sum(len(x) for x in get_values(a,'metadata_block_picture'))
        bitrate=max(0,(sig[0]-overhead)*8/info.length)
    return dict(id=key(root+'/'+rel),root=root,rel=rel,stamp=sig,codec=codec,
        rate=getattr(info,'sample_rate',48000 if codec=='Opus' else 0),
        bits=getattr(info,'bits_per_sample',0) if codec not in ('MP3','Opus','Vorbis') else 0,
        channels=getattr(info,'channels',0),kbps=round(bitrate/1000),seconds=round(info.length,3),
        artist=get('albumartist','album artist','TPE2','artist','TPE1') or p.parent.parent.name or 'Inconnu',
        album=get('album','TALB') or p.parent.name,title=get('title','TIT2') or p.stem,
        genre=get('genre','TCON').split(';',1)[0].strip(),
        genres=[v.strip() for raw in get_values(a,'genre') for v in str(raw).split(';') if v.strip()],
        trackArtist=get('artist','TPE1'),originalYear=number(original) if len(original)==4 and number(original)>=1000 else None,
        explicit=True if explicit in ('1','true','yes','explicit') else None,
        year=get('date','year','TDRC')[:4],disc=number(disc) or 1,discs=number(get('disctotal','totaldiscs') or discs) or 1,
        n=number(n),total=number(get('tracktotal','totaltracks') or total),
        artistId=mbid(get('musicbrainz_albumartistid','musicbrainz_artistid')),
        groupId=mbid(get('musicbrainz_releasegroupid')),
        release=mbid(get('musicbrainz_albumid')),recording=mbid(get('musicbrainz_trackid')),
        trackid=mbid(get('musicbrainz_releasetrackid')),gain=bool(get('replaygain_track_gain','r128_track_gain')))


def get_values(a,k):
    try:
        return a.get(k,[])
    except (KeyError,TypeError):
        return []


def generic_title(text):
    return bool(re.fullmatch(r'(?:track|piste|untitled|sans titre|audio)(?:[\s._#-]*\d+)?',text.strip(),re.I))


def comparable(text):
    # Only for display matching. Leave the actual tags and release IDs intact.
    text=unicodedata.normalize('NFKD',norm(text))
    text=re.sub(r'\s*(?:[(\[]|[-–—] )(?:\d{4} )?remaster(?:ed)?(?: \d{4})?[)\]]?$', '',text)
    return ''.join(c for c in text if c.isalnum())


def align(left,right,*,by_position=False):
    """Match unambiguous recordings first, then titles with compatible durations."""
    if by_position:
        # Compare at the advertised position even if another track sounds identical.
        a=collections.Counter(map(position,left))
        b=collections.Counter(map(position,right))
        dest={position(f):f for f in right}
        pairs={}
        for f in left:
            k=position(f)
            if a[k]!=1 or b[k]!=1:
                continue
            g=dest[k]
            if abs(f['seconds']-g['seconds'])<=3 and (
                    (f['recording'] and f['recording']==g['recording']) or
                    comparable(f['title'])==comparable(g['title']) or compare_pair(f,g)[0]=='ok'):
                pairs[f['id']]=g['id']
        return pairs
    pairs={}
    taken=set()
    for field in ('recording','title'):
        def index(rows):
            by_key=collections.defaultdict(list)
            for f in rows:
                k=f[field] if field=='recording' else comparable(f[field])
                if k:
                    by_key[k].append(f)
            return by_key
        a=index(f for f in left if f['id'] not in pairs)
        b=index(f for f in right if f['id'] not in taken)
        for k in a.keys() & b.keys():
            if len(a[k])!=1 or len(b[k])!=1:
                continue
            x,y=a[k][0],b[k][0]
            if abs(x['seconds']-y['seconds'])<=3:
                pairs[x['id']]=y['id']
                taken.add(y['id'])
    pairs.update(audio_pairs([f for f in left if f['id'] not in pairs],
                             [f for f in right if f['id'] not in taken]))
    return pairs


def audio_pairs(left,right):
    """Only reciprocal, unique acoustic matches, independent of tags and disc layout."""
    pairs={}
    edges=collections.defaultdict(list)
    for x in left:
        if not x.get('fp'):
            continue
        for y in right:
            if y.get('fp') and abs(x['seconds']-y['seconds'])<=2 and compare_pair(x,y)[0]=='ok':
                edges[x['id']].append(y['id'])
                edges[y['id']].append(x['id'])
    for x in left:
        hits=edges[x['id']]
        if len(hits)==1 and len(edges[hits[0]])==1:
            pairs[x['id']]=hits[0]
    return pairs


def associate(grouped):
    """Consolidate only reciprocal, unique candidates for library display."""
    sources={}
    targets={}
    for gid,items in grouped.items():
        flac=[f for f in items if f['root']=='archive' and f['codec']=='FLAC']
        opus=[f for f in items if f['root']=='library' and f['codec']=='Opus']
        if flac and not opus:
            sources[gid]=flac
        elif opus and not flac:
            targets[gid]=opus
    durations={k:sorted(f['seconds'] for f in rows) for side in (targets,sources)
               for k,rows in side.items()}
    candidates=collections.defaultdict(list)
    by_artist=collections.defaultdict(set)
    by_album=collections.defaultdict(set)
    lengths=collections.defaultdict(set)
    for gid,tracks in targets.items():
        if all(f.get('fp') for f in tracks):
            lengths[len(tracks),int(sum(f['seconds'] for f in tracks)/len(tracks))].add(gid)
        by_artist[comparable(tracks[0]['artist'])].add(gid)
        by_album[comparable(tracks[0]['album'])].add(gid)
    for gid,tracks in sources.items():
        artist=comparable(tracks[0]['artist'])
        album=comparable(tracks[0]['album'])
        candidates_by_name=by_artist[artist] | by_album[album]
        possible=set(candidates_by_name)
        if all(f.get('fp') for f in tracks):
            avg=int(sum(f['seconds'] for f in tracks)/len(tracks))
            for offset in range(-2,3):
                possible.update(lengths[len(tracks),avg+offset])
        for other in possible:
            target=targets[other]
            if not duration_possible(durations[gid],durations[other]):
                continue
            if artist_key(tracks[0]['artist'])==artist_key(target[0]['artist']):
                ids={f['artistId'] for f in tracks+target if f.get('artistId')}
                if len(ids)>1:
                    continue
            n=max(len(tracks),len(target))
            if min(len(tracks),len(target))<0.8*n:
                continue
            multi=any(f['discs']>1 or f['disc']>1 for f in tracks+target)
            pairs=align(tracks,target,by_position=multi)
            if multi:
                # A position is mandatory for writes, not for browsing different editions.
                lookup={f['id']:f for f in target}
                if len(pairs)<n or any(compare_pair(f,lookup[pairs[f['id']]])[0]!='ok' for f in tracks):
                    audio=audio_pairs(tracks,target)
                    if len(audio)>len(pairs) or len(audio)==n:
                        pairs=audio
            if n<3 or other not in candidates_by_name:
                lookup={f['id']:f for f in target}
                if len(pairs)!=n or any(compare_pair(f,lookup[pairs[f['id']]])[0]!='ok' for f in tracks):
                    continue
                candidates[gid].append((other,pairs))
                candidates[other].append((gid,pairs))
                continue
            same_artist=artist==comparable(target[0]['artist'])
            same_album=album==comparable(target[0]['album'])
            # Require stronger evidence if credits or titles differ.
            if len(pairs)<max(3,n*(0.8 if same_artist and same_album else 0.85)):
                continue
            if not same_artist and len(pairs)<0.9*n:
                recordings={g['recording'] for g in target if g['recording']}
                if not any(f['recording'] in recordings for f in tracks):
                    continue
            candidates[gid].append((other,pairs))
            candidates[other].append((gid,pairs))
    linked={}
    for gid in sources:
        if len(candidates[gid])!=1:
            continue
        other,pairs=candidates[gid][0]
        if len(candidates[other])==1:
            grouped[gid].extend(grouped.pop(other))
            linked[gid]=pairs
    return linked


def position(f):
    return f['disc'],f['n']


def layout_issue(files, *, allow_missing_total=False):
    if not files:
        return 'Format absent.'
    discs={f['disc'] for f in files}
    if sorted(discs)!=list(range(1,len(discs)+1)) or any(f['discs']!=len(discs) for f in files):
        return 'Disque absent ou total de disques incohérent.'
    missing_total=''
    for disc in sorted(discs):
        rows=[f for f in files if f['disc']==disc]
        numbers=[f['n'] for f in rows]
        if len(set(numbers))!=len(rows):
            return f'Disque {disc} · numéro de piste en double.'
        if min(numbers)<1:
            return f'Disque {disc} · numéro de piste absent ou invalide.'
        for expected,actual in enumerate(sorted(numbers),1):
            if actual!=expected:
                return f'Disque {disc} · numéro {expected} absent de la numérotation.'
        if any(f['total'] not in (0,len(rows)) for f in rows):
            return f'Disque {disc} · total de pistes incohérent avec les {len(rows)} fichiers présents.'
        if not allow_missing_total and any(not f['total'] for f in rows) and not missing_total:
            missing_total=f'Disque {disc} · numérotation continue de 1 à {len(rows)}. Total de pistes non renseigné.'
    return missing_total


def can_retag(tracks):
    if not tracks:
        return False
    folders={Path(f['rel']).parent for f in tracks}
    if len(folders)>1:
        by_disc={(f['disc'],Path(f['rel']).parent) for f in tracks}
        if len({d.parent for d in folders})!=1 or len(folders)!=len(by_disc) or len({d for d,_ in by_disc})!=len(folders):
            return False
    return all(f['disc']==f['discs']==1 for f in tracks) or not layout_issue(tracks)


def title_change(left,right):
    if left==right:
        return ''
    return 'style' if comparable(left)==comparable(right) else 'different'


PAIR_WARNING='Éditions distinctes. Pour réencoder, confirme la correspondance audio ou choisis une parution commune dans « Modifier les métadonnées → Édition complète ».'


def split_sources(album):
    """Map complete single / multi-disc editions by unique audio pairs in playback order."""
    masters=sorted((f for f in album['files'] if f['root']=='archive' and f['codec']=='FLAC'),key=position)
    tracks=sorted((f for f in album['files'] if f['root']=='library' and f['codec']=='Opus'),key=position)
    if (not masters or len(masters)!=len(tracks) or len(album['files'])!=2*len(tracks)
            or (tracks[0]['discs']==1)==(masters[0]['discs']==1)
            or not all(can_retag(side) and not layout_issue(side) for side in (masters,tracks))
            or not all(f.get('stamp') and f.get('fp') for f in masters+tracks)
            or any(len({f['release'] for f in side})!=1 or not side[0]['release']
                   or len({f['fp'] for f in side})!=len(side) for side in (masters,tracks))):
        return {}
    pairs=audio_pairs(masters,tracks)
    result={}
    for x,y in zip(masters,tracks):
        if (pairs.get(x['id'])!=y['id'] or y.get('row')!=x['id']
                or x['channels']!=y['channels'] or x['channels'] not in (1,2)
                or x['bits']<16 or x['rate']<44100):
            return {}
        result[y['id']]=x
    return result


def approvals():
    path=m.STATE/'audio-approvals.json'
    return json.loads(path.read_text()) if path.is_file() else {}


def approve(album,version,enable):
    m.require(album.get('audioVersion') and version==album['audioVersion'],
              'Correspondance modifiée ou incomplète. Rouvre la fiche.')
    if enable:
        for f in album['files']:
            checked(f)
    values=approvals()
    if enable:
        values[album['id']]=version
    else:
        values.pop(album['id'],None)
    path=m.STATE/'audio-approvals.json'
    tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(values))
    tmp.replace(path)


def artist_key(name):
    # A display grouping must not strip accents, punctuation or qualifiers.
    return unicodedata.normalize('NFC',name.strip()).casefold()


def artist_sections(albums):
    """Choose one label per unambiguous artist without modifying files or credits."""
    known=collections.defaultdict(set)
    identities={}
    for aid,album in albums.items():
        name=artist_key(album['artist'])
        ids={f['artistId'] for f in album['files'] if f.get('artistId')
             and artist_key(f['artist'])==name}
        known[name].update(ids)
        identities[aid]=(name,ids)
    labels=collections.defaultdict(collections.Counter)
    for aid,album in albums.items():
        name,ids=identities[aid]
        if len(ids)>1:
            identity='conflict-'+aid
        elif len(known[name])>1:
            identity=next(iter(ids),'unverified')
        else:
            identity=next(iter(known[name]),'')
        group=key(json.dumps([name,identity]))
        album['artistGroup']=group
        # Each album gets one vote per spelling. Prefer names in the playback library.
        votes={(f['root']!='library',f['artist'].strip()) for f in album['files']
               if artist_key(f['artist'])==name}
        labels[group].update(votes)
    canonical={group:min(names,key=lambda item:(item[0],-names[item],item[1]))[1]
               for group,names in labels.items()}
    for album in albums.values():
        album['displayArtist']=canonical[album['artistGroup']]


def copy_coverage(masters, opus, comparisons):
    """Explain a structural block without granting permission to retag or encode."""
    if not masters or not opus or any(s!='ok' or position(x)!=position(y) for x,y,s in comparisons):
        return
    left,right=({position(f) for f in rows} for rows in (masters,opus))
    if len(left)!=len(masters) or len(right)!=len(opus) or len(comparisons)!=min(len(left),len(right)):
        return
    releases=[{f['release'] for f in rows if f['release']} for rows in (masters,opus)]
    if left==right:
        totals={f['total'] for f in masters+opus if f['total']}
        if (len(totals)!=1 or len(set.union(*releases))>1 or
                any(f['discs']!=1 or f['disc']!=1 for f in masters+opus)):
            return
        total=totals.pop()
        if total<=len(left) or total>999 or any(not 1<=n<=total for d,n in left):
            return
        missing=[n for n in range(1,total+1) if (1,n) not in left]
        return dict(kind='partial',expected=total,missing=missing,shared=len(left))
    if (layout_issue(masters) or layout_issue(opus) or any(not f['release'] for f in masters+opus)
            or any(len(ids)!=1 for ids in releases) or releases[0]==releases[1]
            or not (left<right or right<left)):
        return
    extra=[dict(codec=f['codec'],disc=f['disc'],n=f['n'],title=f['title'])
           for f in sorted(masters+opus,key=position) if position(f) in (left^right)]
    return dict(kind='editions',extra=extra,shared=len(comparisons))


_pair_context=ContextVar('catalog_pairs',default=None)


@contextmanager
def reuse_pairs(previous):
    """Reuse only content-addressed comparisons within an index update, never for writes."""
    current={}
    token=_pair_context.set((previous,current))
    try:
        yield current
    finally:
        _pair_context.reset(token)


def compare_pair(x,y):
    context=_pair_context.get()
    if context is None or not x.get('fp') or not y.get('fp'):
        return acoustic.check(x,y)
    previous,current=context
    pair=(m.STATE,acoustic.VERSION,x['fp'],y['fp'])
    result=current.get(pair) or previous.get(pair)
    if result is None:
        result=acoustic.check(x,y)
    if result[0]!='missing' and len(current)<32768:
        current[pair]=result
    return result


def groups(files):
    import preferences
    limits=preferences.bitrate_limits()
    accepted=approvals()
    aliases=collections.defaultdict(set)
    files=[dict(f) for f in files]
    identities=collections.defaultdict(set)
    for f in files:
        if f.get('artistId'):
            identities[artist_key(f['artist'])].add(f['artistId'])
    def name(f):
        names=(norm(f['artist']),norm(f['album']))
        if len(identities[artist_key(f['artist'])])>1:
            return names+(f.get('artistId',''),)
        return names
    for f in files:
        if f['release']:
            aliases[name(f)].add(f['release'])
    grouped=collections.defaultdict(list)
    for f in files:
        ids=aliases[name(f)]
        group=f['release'] or (next(iter(ids)) if len(ids)==1 else repr(name(f)))
        grouped[key(group)].append(f)
    linked=associate(grouped)
    result={}
    for id,items in grouped.items():
        items.sort(key=lambda f:(f['disc'],f['n'],f['root'],f['rel']))
        masters=[f for f in items if f['codec']=='FLAC' and f['root'] =='archive']
        opus=[f for f in items if f['codec']=='Opus' and f['root']=='library']
        first=(masters or items)[0]
        ids={f['release'] for f in items}
        exact=len(ids)==1 and '' not in ids
        src={position(f):f for f in masters}
        dst={position(f):f for f in opus}
        issue=''
        retag=can_retag(masters)
        multi=any(f['discs']>1 or f['disc']>1 for f in masters+opus)
        structure=''
        for fmt,tracks in (('FLAC',masters),('Opus',opus)):
            problem=layout_issue(tracks) if tracks or fmt=='FLAC' else ''
            if problem:
                structure=f'{fmt} · {problem}'
                break
        # Keep the strict issue for encoding, approvals and batch maintenance.
        missing_flac_total=bool(masters and structure and any(not f['total'] for f in masters)
                                and not layout_issue(masters,allow_missing_total=True))
        if multi and not structure:
            for fmt,tracks in (('FLAC',masters),('Opus',opus)):
                fingerprints=[f['fp'] for f in tracks if f.get('fp')]
                if len(fingerprints)!=len(set(fingerprints)):
                    structure=f'{fmt} · même flux audio à plusieurs positions.'
                    break
        if not structure and (not retag or (opus and not can_retag(opus))):
            structure='Dossiers ambigus. Vérifie les chemins dans les tags de chaque fichier.'
        if not structure and opus and set(dst)!=set(src):
            structure='Les positions disque et piste diffèrent entre FLAC et Opus.'
        if structure:
            issue=structure+' Consulte les pistes et leurs tags.'
        elif any(not f['recording'] or not f['release'] for f in masters):
            issue='Identifiants FLAC incomplets. Vérifie la parution dans MusicBrainz.'
        elif opus:
            for k,f in dst.items():
                x=src[k]
                if not f['recording'] or f['recording']!=x['recording']:
                    reason='enregistrement absent ou différent'
                elif f['release']!=x['release'] or (f['trackid'] and x['trackid'] and f['trackid']!=x['trackid']):
                    reason='identifiants de parution ou de piste différents'
                elif abs(f['seconds']-x['seconds'])>2:
                    reason='écart de durée supérieur à 2 s'
                else:
                    continue
                issue=f'{k[0]}-{k[1]:02} · {reason}. Compare les éditions avec MusicBrainz.'
                break
        elif not opus and any(f['root']=='library' for f in items):
            issue='Autres formats déjà présents dans Jellyfin. Vérifie le dossier avant un ajout.'
        match=None
        if id in linked:
            pairs=linked[id]
            reverse={v:k for k,v in pairs.items()}
            for f in items:
                f['row']=reverse.get(f['id'],f['id'])
            match=dict(count=len(pairs),total=max(len(masters),len(opus)),
                       editions=[{k:f[k] for k in ('artist','album','year','release','codec')}
                                 for f in (masters[0],opus[0])])
            if multi and not structure and any(pairs.get(f['id'])!=dst[k]['id'] for k,f in src.items()):
                structure='Positions différentes ou correspondances incomplètes.'
            if structure and multi:
                issue=structure+' Rapprochement indicatif uniquement. Compare les numéros dans « Modifier les métadonnées → Édition complète ».'
            elif not structure:
                issue=PAIR_WARNING
        evidence=None
        if masters and opus:
            byid={f['id']:f for f in opus}
            comparisons=[]
            for x in masters:
                y=byid.get(linked[id].get(x['id'])) if id in linked else dst.get(position(x))
                if not y:
                    continue
                status,score=compare_pair(x,y)
                x['audio']=y['audio']=dict(state=status,label=acoustic.LABELS[status],score=score)
                if status=='missing' and acoustic.short_pair(x,y):
                    x['audio'].update(short=True,label='Piste trop courte pour la comparaison audio')
                comparisons.append((x,y,status))
            divergent={x['id']:y['id'] for x,y,_ in comparisons
                       if comparable(x['title'])!=comparable(y['title'])}
            styles={x['id']:y['id'] for x,y,_ in comparisons if title_change(x['title'],y['title'])=='style'}
            for f in items:
                if f['id'] in styles:
                    f['titleStyleWith']=styles[f['id']]
                if f['id'] in divergent:
                    f['titleMismatchWith']=divergent[f['id']]
            total=max(len(masters),len(opus))
            states=collections.Counter(s for x,y,s in comparisons)
            state=next((k for k in ('different','uncertain','missing') if states[k]),'ok' if states['ok']==total else 'missing')
            evidence=dict(state=state,label=acoustic.LABELS[state],ok=states['ok'],total=total,
                          titles=len(comparisons)-len(divergent),titleMismatches=len(divergent),titleStyles=len(styles),
                          lengths=sum(abs(x['seconds']-y['seconds'])<=2 for x,y,s in comparisons),
                          artist=comparable(masters[0]['artist'])==comparable(opus[0]['artist']),
                          album=comparable(masters[0]['album'])==comparable(opus[0]['album']))
            coverage=copy_coverage(masters,opus,comparisons) if (structure and retag and can_retag(opus)
                and len(items)==len(masters)+len(opus)) else None
            if coverage:
                evidence['coverage']=coverage
                if coverage['kind']=='editions':
                    evidence['label']='Éditions de longueurs différentes'
                    issue=f"{len(comparisons)} pistes communes concordantes. Titres supplémentaires sur une seule édition."
                else:
                    issue='Pistes absentes des deux formats selon les tags · '+', '.join(map(str,coverage['missing']))
            if not issue and state!='ok':
                if (state=='missing' and exact and len(comparisons)==total and not divergent
                        and all(s=='ok' or x['audio'].get('short') for x,y,s in comparisons)):
                    evidence.update(shortOnly=True,label='Comparaison audio partielle')
                    issue='Piste trop courte pour la comparaison audio'
                else:
                    issue=acoustic.LABELS[state]+' · Réencodage de l’album bloqué. Actualise l’index ou vérifie les pistes.'
        version=None
        confirmed=False
        if (match and structure and evidence['state']=='ok' and all(f['recording'] for f in masters)
                and split_sources(dict(files=items))):
            issue='Les pistes concordent. La répartition par disque diffère entre les deux éditions.'
            version=key(json.dumps(['layout-v1',[[f['id'],f['stamp'],f['fp'],f['release'],position(f),f['row']] for f in items]]))
        if match and not structure:
            if len(items)!=len(masters)+len(opus) or not all(f.get('stamp') for f in items):
                issue='Fichiers supplémentaires ou index incomplet. Vérifie les fichiers de la fiche.'
            elif any(pairs.get(x['id'])!=dst[k]['id'] for k,x in src.items()):
                issue='Pistes inversées ou sans correspondance unique. Compare les positions des éditions.'
            elif evidence['state']!='ok':
                issue=evidence['label']+' · Vérifie les empreintes des pistes ci-dessous.'
            elif evidence['lengths']!=len(src):
                issue='Écart de durée supérieur à 2 s. Compare les pistes des éditions.'
            elif any(x['channels']!=dst[k]['channels'] or x['channels'] not in (1,2) for k,x in src.items()):
                issue='Canaux incompatibles. Consulte les détails des fichiers.'
            elif any(x['bits']<16 or x['rate']<44100 for x in masters):
                issue='FLAC inférieur à 16 bits ou 44,1 kHz. Vérifie la qualité affichée par piste.'
            else:
                version=key(json.dumps([[f['id'],f['stamp'],f.get('fp'),f['release'],position(f) if multi else f['n']] for f in items]))
        if version:
            confirmed=accepted.get(id)==version
            if confirmed:
                issue=''
        result[id]=dict(added=min((f.get('added') or 0 for f in items),default=0),evidence=evidence,match=match,**classify(items,limits),id=id,artist=first['artist'],album=first['album'],year=first['year'],
            editionInfo=describe(items),positionIssue=structure,missingFlacTotal=missing_flac_total,audioVersion=version,audioConfirmed=confirmed,cover=first['id'],formats=sorted({f['codec'] for f in items}),files=items,
            genericTitles=sum(generic_title(f["title"]) for f in masters+opus),
            flac=len(masters),opus=len(opus),
            mp3=sum(f['root']=='library' and f['codec']=='MP3' for f in items),exact=exact,retag=retag,retagOpus=can_retag(opus),issue=issue,
            opusBytes=sum(f['stamp'][0] for f in opus if 'stamp' in f),
            minRate=min((f['kbps'] for f in opus if f['kbps']),default=0),
            opusMono=any(f['channels']==1 for f in opus),
            missingGain=sum(not f['gain'] for f in opus),
            quality=sorted({f"{f['bits']} bits · {f['rate']/1000:g} kHz" for f in masters}),
            bitrate=round(sum(f['kbps'] for f in opus)/len(opus)) if opus else 0)
    artist_sections(result)
    return result


def scan(previous,progress,*,save=True):
    records={}
    scanned=int(time.time())
    errors=[]
    def error(e):
        errors.append(str(e)[:400])
    for root,base in ROOTS().items():
        m.require(base.is_dir() and not base.is_symlink(),f'Montage absent · {base}')
        for parent,dirs,names in os.walk(base,onerror=error):
            dirs[:]=[d for d in dirs if not d.startswith('.') and not (Path(parent)/d).is_symlink()]
            for name in names:
                p=Path(parent)/name
                if name.startswith('.') or p.suffix.lower() not in EXT or p.is_symlink() or not p.is_file():
                    continue
                try:
                    rel=str(p.relative_to(base))
                    id=key(root+'/'+rel)
                    old=previous.get(id)
                    sig=stamp(p)
                    f=dict(old) if old and old['stamp']==sig else read(p,root,rel,sig)
                    if 'artistId' not in f or 'genre' not in f or 'genres' not in f:
                        updated=read(p,root,rel,sig)
                        for field in ('artistId','groupId','genre','genres','trackArtist','originalYear','explicit'):
                            f[field]=updated[field]
                    f['added']=old.get('added') if old else scanned
                    if (root,f['codec']) in (('archive','FLAC'),('library','Opus')):
                        if not f.get('fp','').startswith(acoustic.VERSION) or not acoustic.cache(f['fp']).exists():
                            try:
                                progress(f"Empreintes locales · {len(records)+1} · {p.name}")
                                f['fp']=acoustic.calculate(p,f['codec'])
                                m.require(stamp(p)==sig,'Fichier modifié pendant le calcul')
                            except Exception as exc:
                                f.pop('fp',None)
                                errors.append(f'{p} · Empreinte indisponible · {str(exc)[:120]}')
                    records[id]=f
                except Exception as e:
                    errors.append(f'{p} · {str(e)[:240]}')
                if len(records)%20==0:
                    progress(f'{len(records)} fichiers indexés')
    data=dict(layout='single-archive',time=int(time.time()),files=records,errors=errors)
    if save:
        persist(data)
    return data


def persist(data):
    tmp=m.STATE/'catalog.tmp'
    tmp.write_text(json.dumps(data,ensure_ascii=False))
    tmp.replace(m.STATE/'catalog.json')


def imported(previous, paths, removed):
    """Update only known publication paths. Caller serializes index writers."""
    records=previous['files'].copy()
    pending=dict.fromkeys(previous.get('pending',()))
    errors=[]
    touched=set()
    now=int(time.time())
    for new,items in ((False,removed),(True,paths)):
        for path in items:
            p=Path(path)
            root=next((k for k,base in ROOTS().items() if p.is_relative_to(base)),None)
            if not root:
                continue
            rel=str(p.relative_to(ROOTS()[root]))
            id=key(root+'/'+rel)
            if not new and p.exists():
                continue
            touched.add(str(p))
            old=records.pop(id,None)
            pending.pop(id,None)
            if not new:
                continue
            try:
                resolve(root,rel)
                sig=stamp(p)
                if old and old['stamp']==sig and old.get('fp') and acoustic.cache(old['fp']).is_file():
                    records[id]=old
                    continue
                f=read(p,root,rel,sig)
                m.require(stamp(p)==sig,'Fichier modifié pendant la lecture')
                f['added']=(old or {}).get('added') or now
                records[id]=f
                pending[id]=None
            except Exception as exc:
                errors.append(f'{p} · {str(exc)[:240]}')
    errors.extend(e for e in previous['errors'] if e.split(' · ',1)[0] not in touched)
    return dict(layout='single-archive',time=now,files=records,errors=errors,
                pending=list(pending),partial=previous.get('partial',not previous['time']))


def complete(data,progress):
    records=data['files'].copy()
    errors=data['errors'].copy()
    pending=data['pending']
    for i,id in enumerate(pending,1):
        f=records[id]
        progress(i,len(pending))
        try:
            path=checked(f)
            fp=acoustic.calculate(path,f['codec'])
            checked(f)
            records[id]=dict(f,fp=fp)
        except Exception as exc:
            path=ROOTS()[f['root']]/f['rel']
            errors.append(f'{path} · Empreinte indisponible · {str(exc)[:120]}')
    return dict(data,files=records,errors=errors,pending=[])
