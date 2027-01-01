"""Loose FLACs are virtual albums. Never rename, link, or remove inbox files."""
from collections import defaultdict
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time
import unicodedata
import uuid

from mutagen.flac import FLAC
from mutagen import MutagenError

EDITABLE={'waiting','queued','error'}


def digest(data):
    return hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()


def key(text):
    return ' '.join(unicodedata.normalize('NFC',text).casefold().split())


def signature(path):
    s=path.lstat()
    if not stat.S_ISREG(s.st_mode):
        raise ValueError('Fichier non autorisé')
    return digest([s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns])


def local(root,name):
    if not name or Path(name).name!=name or name.startswith('.') or Path(name).suffix.lower() not in ('.flac','.lrc'):
        raise ValueError('Nom non autorisé')
    return root/name


@lru_cache(maxsize=16384)
def inspect(path,stamp):
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as stream:
        tags=FLAC(stream)
    invalid=False
    def field(*keys):
        nonlocal invalid
        values={v.strip() for k in keys for v in tags.get(k,[]) if v.strip()}
        if len(values)>1 or any(len(v)>512 for v in values):
            invalid=True
            return ''
        return next(iter(values),'')
    def pair(name,*keys):
        nonlocal invalid
        raw=field(name)
        total=field(*keys)
        if not raw and not total:
            return 0,0
        parts=raw.split('/')
        if len(parts)>2 or any(not re.fullmatch('[0-9]{1,4}',v.strip()) or not int(v) for v in parts+([total] if total else [])):
            invalid=True
            return 0,0
        nums=list(map(int,parts))
        if total and len(nums)==2 and int(total)!=nums[1]:
            invalid=True
        return nums[0],int(total or (nums[1] if len(nums)>1 else 0))
    n,total=pair('tracknumber','tracktotal','totaltracks')
    d,discs=pair('discnumber','disctotal','totaldiscs')
    artist=field('albumartist','album artist') or field('artist')
    album=field('album')
    rid=field('musicbrainz_albumid')
    if rid:
        try:
            rid=str(uuid.UUID(rid))
        except ValueError:
            rid=''
            invalid=True
    barcode=field('barcode','upc')
    cat=field('catalognumber','cataloguenumber')
    label=field('label','organization')
    year=field('date')[:4] or field('year')
    title=field('title') or path.stem
    return dict(name=path.name,stamp=stamp,artist=artist,album=album,title=title,
                rid=rid,barcode=barcode,cat=cat,label=label,year=year,
                d=d or 1,discs=discs,n=n,total=total,invalid=invalid)


def identity(r):
    if r['rid']:
        return ['mb',r['rid']]
    if r['barcode']:
        return ['barcode',r['barcode']]
    if r['cat']:
        return ['catalog',key(r['cat']),key(r['label']),key(r['album'])]
    if r['artist'] and r['album']:
        return ['tags',key(r['artist']),key(r['album']),r['year'],key(r['label'])]
    return ['unknown',r['name']]


def assess(rows):
    reasons=[]
    for field in ('rid','barcode','cat','label','year','album','artist'):
        if len({key(r[field]) for r in rows if r[field]})>1:
            reasons.append(field)
    discs={r['discs'] for r in rows if r['discs']}
    by_disc=defaultdict(list)
    for r in rows:
        by_disc[r['d']].append(r)
    count=max(discs or {max(by_disc)})
    if len(discs)>1 or max(by_disc)>count or count>100 or (count>1 and not discs):
        reasons.append('discs')
    if any(r['invalid'] or not r['n'] for r in rows):
        reasons.append('tags')
    missing=[]
    expected=0
    for d in range(1,min(max(count,max(by_disc)),100)+1):
        tracks=by_disc[d]
        if not tracks:
            missing.append(f'CD {d}')
            continue
        totals={r['total'] for r in tracks if r['total']}
        positions={r['n'] for r in tracks}
        if len(totals)!=1 or len(positions)!=len(tracks) or max(positions)>max(totals or {0}):
            reasons.append('positions')
            continue
        total=next(iter(totals))
        expected+=total
        missing.extend((f'{d}-' if count>1 else '')+str(n) for n in range(1,total+1)
                       if n not in positions and len(missing)<40)
    if any(not r['album'] or not r['artist'] for r in rows):
        reasons.append('unknown')
    if expected>9999:
        reasons.append('size')
    kind=('unknown' if 'unknown' in reasons and len(rows)==1 else 'uncertain' if reasons
          else 'incomplete' if missing else 'single' if len(rows)==1 else 'complete')
    return dict(kind=kind,missing=missing[:40],expected=expected if not reasons and len(by_disc)==count else None,
                conflicts=sorted(set(reasons)))


class Source:
    suffix=''
    def __init__(self,root,job):
        self.root=root
        self.job=job
    def is_file(self):
        return False
    def is_dir(self):
        return True
    def iterdir(self):
        for r in self.job['bulk']['tracks']:
            yield local(self.root,r['name'])
            if r.get('lyrics'):
                yield local(self.root,r['lyrics'])
    def stamp(self):
        return digest([(p.name,signature(p)) for p in self.iterdir()])
    def stage(self,folder):
        folder.mkdir()
        for p in self.iterdir():
            with os.fdopen(os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as src:
                if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                    raise ValueError('Source invalide')
                with (folder/p.name).open('xb') as out:
                    shutil.copyfileobj(src,out)
        if self.stamp()!=self.job['stamp']:
            raise ValueError('Sources modifiées pendant la copie')
        for r in self.job['bulk']['tracks']:
            p=folder/r['name']
            if r['invalid']:
                continue
            audio=FLAC(p)
            changed=False
            for tag,total_tag,num,total in [('tracknumber','tracktotal',r['n'],r['total']),
                                           ('discnumber','disctotal',r['d'],r['discs'])]:
                if '/' in audio.get(tag,[''])[0]:
                    audio[tag]=str(num)
                    audio[total_tag]=str(total)
                    changed=True
            if changed:
                audio.save()
        return folder


def editable(j):
    return (j['status'] in EDITABLE and not any(j.get(k) for k in
            ('submitted','hashes','mapping','choice','repairBackup','earlyMatches','zipRemoved')))


def collect(entries):
    files={}
    for p in entries:
        if p.name.startswith('.') or p.suffix.lower()!='.flac' or p.is_symlink() or not p.is_file():
            continue
        try:
            stamp=signature(p)
            row=inspect(p,stamp).copy()
            side=p.with_suffix('.lrc')
            if side.is_file() and not side.is_symlink():
                row.update(lyrics=side.name,lyricStamp=signature(side))
            files[p.name]=row
        except (MutagenError,OSError,ValueError,OverflowError):
            continue  # still transferring, standard stability checks apply
    return files


def reconcile(db,current,entries,delay,target,overrides=None):
    """Plan a single atomic queue revision, retaining completed and prepared imports."""
    files=collect(entries)
    latest={}
    for j in current:
        if j['status']!='obsolete':
            latest.setdefault(j['name'],j)
    groups={}
    old={}
    for j in latest.values():
        if j.get('bulk'):
            if editable(j):
                old[j['bulk']['key']]=j
            else:
                for r in j['bulk']['tracks']:
                    if files.get(r['name'],{}).get('stamp')==r['stamp']:
                        files.pop(r['name'],None)
    claimed={r['name'] for j in latest.values() if j.get('bulk') and not editable(j)
             for r in j['bulk']['tracks'] if r['name'] not in files}
    import pipeline as m
    manual={name:(sig,group) for name,sig,group in db.execute('SELECT name,sig,grp FROM bulk_moves')}
    manual.update(overrides or {})
    for name,r in files.items():
        prev=latest.get(name)
        if prev and not prev.get('bulk') and not editable(prev) and prev.get('stamp')==m.stamp(m.INBOX/name):
            continue
        sig,group=manual.get(name,(None,None))
        pinned=sig==r['stamp']
        k=group if pinned else digest(identity(r))
        if not pinned and r['total']==r['n']==1 and r['d']==1 and r['discs']<=1 and not r['invalid']:
            continue
        r['pinned']=pinned
        groups.setdefault(k,[]).append(r)
    updates=[]
    for k,rows in groups.items():
        rows.sort(key=lambda r:(r['d'],r['n'],r['name']))
        claimed.update(r['name'] for r in rows)
        prev=old.pop(k,None)
        sig=digest([(name,stamp) for r in rows for name,stamp in
                    [(r['name'],r['stamp']),(r.get('lyrics'),r.get('lyricStamp'))] if name])
        info=assess(rows)
        if prev and prev['stamp']==sig:
            if prev['status']=='waiting' and info['kind'] in ('complete','single') and time.time()-prev['updated']>=delay:
                updates.append(dict(prev,status='queued',phase='En attente',progress=0))
            continue
        row=rows[0]
        uid=prev['id'] if prev else uuid.uuid4().hex
        name=row['name'] if len(rows)==1 else '.bulk-'+uid
        info.update(key=k,tracks=rows,version=digest([k,sig]))
        expected=info['expected']
        progress=int(len(rows)*100/expected) if expected and info['kind']=='incomplete' else 0
        phase='Stabilisation des fichiers' if info['kind'] in ('complete','single') else 'Regroupement à vérifier'
        if expected and len(info['missing'])==1:
            phase=f"{len(rows)}/{expected} · En attente de la piste {info['missing'][0]}"
        updates.append(dict(id=uid,name=name,stamp=sig,bulk=info,artist=row['artist'],album=row['album'],
                            target=target,count=len(rows),progress=progress,status='waiting',
                            phase=phase))
    for j in list(old.values())+[latest[n] for n in claimed if n in latest and not latest[n].get('bulk')]:
        if editable(j):
            updates.append(dict(j,status='obsolete',absorbed=True,phase='Regroupement remplacé'))
    return claimed,updates
