"""Explicit FLAC / Opus metadata choices, preview and reversible file replacements."""
import copy
import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import uuid
from collections import OrderedDict, defaultdict
from pathlib import Path

import mutagen
import requests
from flask import Blueprint, jsonify, request
import batch
import catalog
import community
import jelly
import library_ui as lib
import maintenance
import pipeline as m
from checks import audio_sig

bp=Blueprint('corrections',__name__,url_prefix='/corrections')
FIELDS=('title','artist','album','albumartist','date','originalyear','genre','composer','tracknumber','discnumber')
FORMATS={'FLAC':'archive','Opus':'library'}
cache=OrderedDict()
guard=threading.RLock()


def remember(kind,value):
    with guard:
        key=uuid.uuid4().hex
        cache[key]=(kind,value)
        while len(cache)>512:
            cache.popitem(last=False)
        return key


def recall(kind,key):
    with guard:
        record=cache.get(key) if isinstance(key,str) else None
        m.require(record and record[0]==kind,'Aperçu expiré. Recommence la comparaison.')
        return record[1]


def credit(row):
    return ''.join(
        (a.get('name') or a.get('artist',{}).get('name',''))+a.get('joinphrase','')
        for a in row.get('artist-credit',[]))


def lookup(rid):
    m.require_musicbrainz()
    data=community.remote('mb','https://musicbrainz.org/ws/2/release/'+rid,
        params={'fmt':'json','inc':'recordings artist-credits release-groups'})
    m.require(data['id']==rid,'Édition MusicBrainz incohérente.')
    group=data.get('release-group') or {}
    result={}
    for medium in data['media']:
        for track in medium.get('tracks',[]):
            rec=track.get('recording',{})
            fields=dict(title=track.get('title') or rec.get('title'),artist=credit(track) or credit(rec) or credit(data),
                album=m.edition_title(data['title'],data.get('disambiguation') or ''),albumartist=credit(data),
                date=data.get('date'),originalyear=(group.get('first-release-date') or '')[:4],
                discnumber=str(medium['position']),tracknumber=str(track['position']))
            if track.get('id'):
                result[track['id']]=(rec.get('id'),{k:[v] for k,v in fields.items() if v})
    return result


def compare(a,online):
    rows=defaultdict(dict)
    editions={}
    notes=set()
    if online and not m.musicbrainz_enabled():
        online=False
        notes.add('MusicBrainz désactivé. Comparaison limitée aux métadonnées locales.')
    for f in a['files']:
        fmt=f['codec']
        if FORMATS.get(fmt)!=f['root']:
            continue
        key=f.get('row') or (f['disc'],f['n'] or f['id'])
        row=rows[key]
        m.require(fmt not in row,'Numérotation ambiguë. Vérifie les pistes de cette édition.')
        path=catalog.checked(f)
        audio=mutagen.File(path)
        fields={k:list(audio[k]) for k in FIELDS if audio.get(k)}
        mb={}
        rid=catalog.mbid(f.get('release',''))
        if online and rid:
            if rid not in editions:
                try:
                    editions[rid]=lookup(rid)
                except (requests.RequestException,KeyError,ValueError,TypeError):
                    editions[rid]={}
                    notes.add('MusicBrainz indisponible pour cette édition.')
            rec,values=editions[rid].get(f.get('trackid'),(None,{}))
            if rec and (not f.get('recording') or rec==f['recording']):
                mb=values
        if online and not mb:
            notes.add('Certaines pistes ne sont pas identifiées avec certitude sur MusicBrainz.')
        row[fmt]=dict(file=f,values=fields,mb=mb,generic=catalog.generic_title(' '.join(fields.get('title',[]))))
    result=[]
    for sources in rows.values():
        x,y=sources.get('FLAC'),sources.get('Opus')
        pair=False
        if x and y:
            l,r=x['file'],y['file']
            same=bool(l.get('recording') and l['recording']==r.get('recording'))
            conflict=bool(l.get('recording') and r.get('recording') and not same)
            status=(l.get('audio') or {}).get('state')
            pair=not conflict and status not in ('different','uncertain') and (same or status=='ok') and abs(l['seconds']-r['seconds'])<=2
            if max(l['discs'],r['discs'])>1:
                pair=(not a.get('positionIssue') and catalog.position(l)==catalog.position(r) and status=='ok' and
                      abs(l['seconds']-r['seconds'])<=2 and not conflict)
        result.append(dict(sources=sources,pair=pair))
    m.require(result,'Aucune piste FLAC ou Opus.')
    return dict(name=a['artist']+' · '+a['album'],rows=result,notes=sorted(notes))


def artist_groups(album_id=None):
    albums=lib.albums
    if album_id:
        m.require(isinstance(album_id,str) and album_id in albums,'Album absent de cet index.')
        scope={f.get('artistId') for f in albums[album_id]['files']}
    groups=defaultdict(lambda:defaultdict(list))
    for aid,album in albums.items():
        for f in album['files']:
            uid=f.get('artistId')
            if not uid or (album_id and uid not in scope) or FORMATS.get(f['codec'])!=f['root']:
                continue
            if catalog.mbid(uid)==uid and uid!=str(uuid.UUID(int=0)) and f['artist'].isprintable():
                groups[uid][f['artist']].append((aid,f))
    return {uid:variants for uid,variants in groups.items() if len(variants)>1}


def artist_choices(album_id):
    return [dict(id=uid,names=[dict(name=name,count=len(rows),albums=sorted({f['album'] for _,f in rows}))
                               for name,rows in sorted(variants.items(),key=lambda x:(-len(x[1]),x[0]))])
            for uid,variants in artist_groups(album_id).items()]


def artist_plan(spec):
    m.require(isinstance(spec,dict) and isinstance(spec.get('id'),str),'Artiste invalide.')
    uid,name=spec['id'],spec.get('name')
    variants=artist_groups().get(uid,{})
    m.require(isinstance(name,str) and name in variants and name.strip(),'Variante absente de la bibliothèque.')
    def read(f):
        path=catalog.checked(f)
        a=mutagen.File(path)
        # Index artistId can fall back to the track credit. Require an explicit, unique album credit.
        m.require(a.get('albumartist')==[f['artist']] and
                  [catalog.mbid(x) for x in a.get('musicbrainz_albumartistid',[])]==[uid],
                  'Crédit d’album ambigu ou non identifié · '+f['rel'])
        return path,a
    reference=variants[name][0][1]
    read(reference)
    items=[]
    seen=set()
    for old,rows in variants.items():
        if old==name:
            continue
        for aid,f in rows:
            path,a=read(f)
            m.require(path not in seen,'Fichier présent plusieurs fois.')
            seen.add(path)
            updates={'albumartist':[name]}
            ids=[catalog.mbid(x) for x in a.get('musicbrainz_artistid',[])]
            artists=a.get('artist',[])
            if ids and ids[0]==uid and len(artists)==1:
                credit=artists[0]
                suffix=credit[len(old):]
                if credit==old and len(ids)==1 or (len(ids)>1 and credit.startswith(old) and
                        suffix.startswith((' feat. ',' ft. ',' & ', ', ', ' featuring ', ' x '))):
                    updates['artist']=[name+suffix]
            items.append(dict(root=f['root'],rel=f['rel'],dest=f['rel'],disc=f['disc'],n=f['n'],
                              old=m.digest(path),stamp=f['stamp'],name=old+' · '+f['album'],albumId=aid,
                              updates=updates,before={k:list(a[k]) for k in updates}))
    m.require(items,'Aucune variante à corriger.')
    return dict(items=items,checks=[reference])


def simulate(body):
    selections=body.get('selections')
    m.require(isinstance(selections,list) and 0<len(selections)<=300,'Sélectionne de 1 à 300 albums.')
    items=[]
    seen=set()
    destinations=set()
    checks={}
    for selection in selections:
        m.require(isinstance(selection,dict),'Sélection incorrecte.')
        album=recall('album',selection.get('key'))
        fmt=selection.get('target')
        source=selection.get('source')
        fields=selection.get('fields')
        skip=selection.get('skip',[])
        m.require(fmt in ('FLAC','Opus') and source in ('FLAC','Opus','MusicBrainz','keep') and
                  isinstance(fields,list) and all(k in FIELDS for k in fields) and isinstance(skip,list),'Champs invalides.')
        for i,row in enumerate(album['rows']):
            target=row['sources'].get(fmt)
            if not target or i in skip:
                continue
            f=target['file']
            path=catalog.checked(f)
            updates={}
            for k in fields:
                overrides=selection.get('choices',{})
                m.require(isinstance(overrides,dict),'Choix incorrect.')
                choice=overrides.get(str(i)+'/'+k,source)
                if choice in ('keep',fmt):
                    continue
                if choice=='manual':
                    titles=selection.get('titles',{})
                    title=titles.get(str(i)) if isinstance(titles,dict) else None
                    m.require(k=='title' and isinstance(title,str) and 0<len(title.strip())<=500 and
                              title.isprintable() and not catalog.generic_title(title.strip()),
                              'Saisis un titre valide de 1 à 500 caractères.')
                    values={'title':[title.strip()]}
                elif choice=='MusicBrainz':
                    values=target['mb']
                else:
                    m.require(choice in ('FLAC','Opus'),'Source inconnue.')
                    if not row['pair']:
                        continue
                    other=row['sources'][choice]
                    ref=other['file']
                    catalog.checked(ref)
                    checks[ref['id']]=ref
                    if k in ('album','date','discnumber','tracknumber') and ref.get('release')!=f.get('release'):
                        continue
                    values=other['values']
                v=values.get(k)
                if not v or v==target['values'].get(k) or (k=='title' and catalog.generic_title(' '.join(v))):
                    continue
                if k in ('discnumber','tracknumber') and f['discs']>1:
                    expected=f['disc'] if k=='discnumber' else f['n']
                    m.require(int(v[0].split('/')[0])==expected,'Position multidisque modifiée. Compare les éditions.')
                updates[k]=v
            title=(updates.get('title') or target['values'].get('title') or [''])[0]
            dest=path
            if selection.get('rename') is True and title and not catalog.generic_title(title):
                number=(updates.get('tracknumber') or [str(f['n'])])[0].split('/')[0]
                m.require(number.isdecimal() and 0<int(number)<10000,'Numéro de piste invalide.')
                prefix=f"{f['disc']}-" if f['discs']>1 else ''
                dest=path.with_name(prefix+f'{int(number):02} - {m.safe(title)}{path.suffix}')
            if not updates and dest==path:
                continue
            m.require(path not in seen and dest not in destinations,'Plusieurs pistes visent le même fichier.')
            m.require(dest==path or not os.path.lexists(dest),'Nom déjà utilisé · '+dest.name)
            if dest!=path:
                for lyric in path.parent.iterdir():
                    if lyric.suffix.lower()!='.lrc' or lyric.stem!=path.stem:
                        continue
                    target_lyric=dest.with_suffix(lyric.suffix)
                    m.require(not lyric.is_symlink() and lyric.is_file() and lyric not in seen and
                              target_lyric not in destinations and not os.path.lexists(target_lyric),
                              'Conflit de paroles · '+lyric.name)
                    m.require(not any(p!=path and p.stem==lyric.stem and p.suffix.lower() in catalog.EXT
                                      for p in path.parent.iterdir()),'Paroles partagées entre plusieurs pistes.')
                    base=catalog.ROOTS()[f['root']]
                    items.append(dict(root=f['root'],rel=str(lyric.relative_to(base)),dest=str(target_lyric.relative_to(base)),
                                      old=m.digest(lyric),stamp=catalog.stamp(lyric),name=album['name'],albumId=album['albumId'],
                                      updates={},before={},lyrics=True))
                    seen.add(lyric)
                    destinations.add(target_lyric)
            seen.add(path)
            destinations.add(dest)
            items.append(dict(root=f['root'],rel=f['rel'],dest=str(dest.relative_to(catalog.ROOTS()[f['root']])),
                titleChange=catalog.title_change(' '.join(target['values'].get('title',[])),' '.join(updates['title'])) if 'title' in updates else '',
                disc=f['disc'],n=f['n'],old=m.digest(path),stamp=f['stamp'],name=album['name'],albumId=album['albumId'],updates=updates,
                before={k:target['values'].get(k,[]) for k in updates}))
    m.require(items,'Aucun changement applicable. Vérifie les sources, les champs ou les correspondances.')
    return dict(items=items,checks=list(checks.values()))


def folder():
    return m.bulk()/'corrections'


def save(job):
    path=folder()/job['id']
    tmp=path/'journal.tmp'
    tmp.write_text(json.dumps(job,ensure_ascii=False))
    tmp.replace(path/'journal.json')


def paths(item):
    return tuple(catalog.resolve(item['root'],item[k]) for k in ('rel','dest'))


def signature(path,root):
    return audio_sig(path) if root=='archive' else maintenance.opus_signature(path)


def install(source,path,expected,*,digest=None):
    # Stage in the destination directory. New names must never overwrite another file.
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as handle:
        temp=Path(handle.name)
    try:
        if digest:
            maintenance.copy_staged(source,temp)
            shutil.copystat(source,temp)
        else:
            shutil.copy2(source,temp)
        m.require(m.digest(temp)==(digest or m.digest(source)),'Copie incomplète.')
        prepared=catalog.stamp(temp)
        if expected is None:
            os.link(temp,path)
        else:
            m.require(path.is_file() and not path.is_symlink() and m.digest(path)==expected,'Fichier modifié entre-temps.')
            os.replace(temp,path)
        installed=catalog.stamp(path)
        return installed if installed[:3]==prepared[:3] else None
    finally:
        temp.unlink(missing_ok=True)


def album_id(row):
    return row.get('albumId') or row['name']


def selection(job,ids=None):
    m.require(not job.get('purgedAt'),'Sauvegarde purgée.')
    available={album_id(r) for r in job['items'] if not r.get('restored')}
    if ids is not None:
        m.require(job['status']=='applied' and isinstance(ids,list) and ids and
                  all(isinstance(k,str) and k in available for k in ids),'Sélection indisponible.')
    chosen=ids or job.get('restoringIds') or available
    return [(i,r) for i,r in enumerate(job['items']) if album_id(r) in chosen]


def delta_header(directory,i,row):
    backup=directory/(str(i)+'.header')
    delta=row['delta']
    m.require(row.get('file')==str(i) and isinstance(delta,dict)
              and type(delta.get('size')) is int and 0<delta['size']<=128*1024**2
              and directory.resolve()==directory and not backup.is_symlink() and backup.is_file()
              and backup.stat().st_size==delta['size'],'Sauvegarde différentielle invalide.')
    header=backup.read_bytes()
    m.require(len(header)==delta['size'] and hashlib.sha256(header).hexdigest()==delta.get('before'),
              'En-tête sauvegardé altéré.')
    return header


def check_delta(directory,i,row,path,interrupted):
    import flac_fast
    m.require(row['root']=='archive' and path.suffix.lower()=='.flac' and not row.get('added')
              and row['rel']==row['dest'] and path.is_file() and path.stat().st_nlink==1,
              'Cible FLAC invalide.')
    stamp=catalog.stamp(path)
    original=delta_header(directory,i,row)
    delta=row['delta']
    if interrupted:
        initial=row.get('stamp')
        m.require(isinstance(initial,list) and len(initial)>=3 and initial[2]==stamp[2]
                  and initial[0]==stamp[0],'Cible FLAC remplacée pendant l’application.')
        # Only the marked in-place write can have an unreadable block chain.
        with path.open('rb') as stream:
            current=stream.read(len(original))
    else:
        current=flac_fast.read_header(path)
    fingerprint=hashlib.sha256(current)
    restored=current==original
    m.require(len(current)==len(original) and (interrupted or restored or fingerprint.hexdigest()==delta.get('after')),
              'En-tête FLAC modifié depuis la correction.')
    # Verify both complete files in one pass, without a temporary audio copy.
    previous=hashlib.sha256(original)
    audio=hashlib.sha256()
    with path.open('rb') as stream:
        stream.seek(len(current))
        for chunk in iter(lambda:stream.read(1024*1024),b''):
            audio.update(chunk)
            previous.update(chunk)
            fingerprint.update(chunk)
    m.require(stamp==catalog.stamp(path) and stamp[0]>len(current)
              and audio.hexdigest()==delta.get('audio') and previous.hexdigest()==row['old']
              and (interrupted or fingerprint.hexdigest()==row['old' if restored else 'new']),
              'Fichier FLAC ou sauvegarde modifiés.')
    return stamp,restored


def restore_delta(directory,i,row,path,checked):
    import flac_fast
    stamp,restored=checked
    original=delta_header(directory,i,row)
    m.require(catalog.stamp(path)==stamp and path.stat().st_nlink==1,'Cible FLAC modifiée entre-temps.')
    if not restored:
        flac_fast.restore_header(path,original,audio_hash=row['delta']['audio'])
        m.require(m.digest(path)==row['old'],'Restauration FLAC incomplète.')


def restore(job,ids=None):
    selected=selection(job,ids)
    directory=folder()/job['id']
    deltas={}
    writing=job.get('writing') if job['status']=='applying' else None
    if type(writing) is not int:
        writing=None
    # Check every backup and both names before touching any file.
    for i,r in selected:
        old,new=paths(r)
        if 'delta' in r:
            deltas[i]=check_delta(directory,i,r,old,i==writing)
            continue
        m.require(m.digest(directory/str(i))==r['old'],'Sauvegarde altérée.')
        if r.get('added'):
            m.require(old==new and (old.is_file() or job['status']!='applied'),
                      'Ajout déplacé depuis la réparation.')
            if old.exists():
                m.require(old.stat().st_ino==r['inode'] and old.stat().st_nlink==1
                          and m.digest(old)==r['new'],'Ajout modifié depuis la réparation.')
        elif old==new:
            m.require(m.digest(old) in (r['old'],r['new']),'Fichier modifié depuis la correction.')
        else:
            if job['status']=='applied':
                m.require(not old.exists() and new.exists(),'Chemin modifié depuis la correction.')
            m.require(old.exists() or new.exists(),'Piste déplacée entre-temps.')
            m.require(not old.exists() or m.digest(old)==r['old'],'Ancien nom déjà occupé.')
            m.require(not new.exists() or m.digest(new)==r['new'],'Piste renommée modifiée.')
    # Keep the recovery marker durable until the partial header is repaired.
    if writing in deltas:
        row=job['items'][writing]
        restore_delta(directory,writing,row,paths(row)[0],deltas[writing])
        job.pop('writing')
    job['restoringIds']=sorted({album_id(r) for _,r in selected})
    job['status']='restoring'
    save(job)
    for i,r in selected:
        old,new=paths(r)
        if i==writing and i in deltas:
            continue
        if i in deltas:
            restore_delta(directory,i,r,old,deltas[i])
        elif r.get('added'):
            if old.exists():
                from repair_apply import undo_addition
                undo_addition(old,r)
        elif old==new:
            if m.digest(old)!=r['old']:
                install(directory/str(i),old,r['new'])
        else:
            if not old.exists():
                install(directory/str(i),old,None)
            if new.exists():
                m.require(m.digest(old)==r['old'] and m.digest(new)==r['new'],'Conflit de restauration.')
                new.unlink()
    for _,r in selected:
        r['restored']=True
    job.pop('restoringIds',None)
    job['status']='restored' if all(r.get('restored') for r in job['items']) else 'applied'
    save(job)


def publish_common(plan,work):
    # Both formats share a single journal and a single rollback boundary.
    items=[]
    copies=[]
    for row in plan['items']:
        f=row['target']
        original=catalog.checked(f)
        items.append(dict(root=f['root'],rel=f['rel'],dest=f['rel'],name=plan['name'],
            albumId=plan['album'],stamp=f['stamp'],old=m.digest(original),
            before={k:v[0] for k,v in row['changes'].items()},
            updates={k:v[1] for k,v in row['changes'].items()}))
        copies.append((work/row['file'],row['hash']))
    installed=apply(dict(id=plan['id'],time=time.time(),status='pending',checks=[],items=items),copies)
    for row,stamp in zip(plan['items'],installed):
        row['installed']=stamp


def apply(job,copies=None):
    installed=[]
    directory=folder()/job['id']
    for ref in job['checks']:
        catalog.checked(ref)
    for r in job['items']:
        old,new=paths(r)
        m.require(catalog.stamp(old)==r['stamp'] and m.digest(old)==r['old'],'Fichier modifié depuis la simulation.')
        m.require(old==new or not os.path.lexists(new),'Nom déjà utilisé.')
    m.require(shutil.disk_usage(m.bulk()).free>2*sum(r['stamp'][0] for r in job['items'])+64*1024**2,
              'Espace insuffisant pour la préparation et la sauvegarde.')
    directory.mkdir(parents=True)
    try:
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            for i,r in enumerate(job['items']):
                lib.progress(f"Préparation des tags · {i+1}/{len(job['items'])}")
                old,new=paths(r)
                backup=directory/str(i)
                shutil.copy2(old,backup)
                m.require(m.digest(backup)==r['old'],'Sauvegarde incomplète.')
                copyfile=Path(tmp)/str(i)
                if copies:
                    copyfile,digest=copies[i]
                    m.require(m.digest(copyfile)==digest and signature(copyfile,r['root'])==signature(backup,r['root']),
                              'Copie préparée ou flux audio modifié.')
                else:
                    shutil.copy2(backup,copyfile)
                if not copies and r['updates']:
                    sig=signature(backup,r['root'])
                    audio=mutagen.File(copyfile)
                    audio.update(r['updates'])
                    audio.save()
                    m.require(signature(copyfile,r['root'])==sig,'Flux audio modifié.')
                    final=mutagen.File(copyfile)
                    m.require(all(final.get(k)==v for k,v in r['updates'].items()),'Tags non conformes.')
                r['new']=digest if copies else m.digest(copyfile)
            for ref in job['checks']:
                catalog.checked(ref)
            job['status']='applying'
            save(job)
            for i,r in enumerate(job['items']):
                old,new=paths(r)
                m.require(m.digest(old)==r['old'],'Source modifiée.')
                if copies:
                    lib.progress(f"Application · {i+1}/{len(job['items'])}")
                    installed.append(install(copies[i][0],new,r['old'],digest=r['new']))
                else:
                    install(Path(tmp)/str(i),new,r['old'] if old==new else None)
                if old!=new:
                    m.require(m.digest(old)==r['old'] and m.digest(new)==r['new'],'Conflit de renommage.')
                    old.unlink()
            job['status']='applied'
            save(job)
            return installed
    except Exception:
        if (directory/'journal.json').exists():
            restore(job)
        else:
            shutil.rmtree(directory,ignore_errors=True)
        raise


def notify(job):
    events=defaultdict(list)
    for row in job['items']:
        if row['root']!='library' or row.get('lyrics'):
            continue
        old,new=paths(row)
        if row.get('added'):
            events['Deleted' if job['status']=='restored' else 'Created'].append(new)
            continue
        if job['status']=='restored':
            old,new=new,old
        if old==new:
            events['Modified'].append(new)
        else:
            events['Deleted'].append(old)
            events['Created'].append(new)
    for kind,files in events.items():
        jelly.notify(files,kind)


def run(job,undo,ids=None):
    initial=job['status']
    changes=None
    try:
        try:
            if undo:
                selected=selection(job,ids)
                restore(job,ids)
                changes=[(r['root'],r['dest'],r['rel']) for _,r in selected if not r.get('lyrics')]
                if any(r.get('added') for _,r in selected):
                    changes=None
                notify(dict(status='restored',items=[r for _,r in selected]))
            else:
                apply(job)
                changes=[(r['root'],r['rel'],r['dest']) for r in job['items'] if not r.get('lyrics')]
        finally:
            try:
                if not undo and job.get('status') in ('applied','restored') and job.get('status')!=initial:
                    notify(job)
            finally:
                if changes is None:
                    # An interrupted transaction can leave either path on disk.
                    lib.refresh()
                else:
                    lib.refresh_tags(changes)
        lib.progress('Correction annulée' if undo else 'Correction enregistrée')
    except Exception as exc:
        lib.state.update(error=str(exc)[:280] if isinstance(exc,ValueError) else
            'Opération interrompue. Vérifie les droits et consulte l’historique des corrections.',message='')
    finally:
        lib.operations.release()
        with lib.mutex:
            lib.state['busy']=False


@bp.errorhandler(ValueError)
def invalid(exc):
    return jsonify(error=str(exc)[:280]),400


@bp.errorhandler(OSError)
def inaccessible(exc):
    return jsonify(error='Fichier inaccessible. Vérifie le stockage et actualise l’index.'),409


@bp.post('/compare')
def comparison():
    body=request.get_json()
    if isinstance(body,dict) and body.get('artists') is True:
        return jsonify(artists=artist_choices(body.get('id')))
    m.require(isinstance(body,dict) and isinstance(body.get('id'),str),'Album invalide.')
    a=lib.albums.get(body['id'])
    m.require(a,'Album absent de cet index.')
    result=compare(a,body.get('online') is True)
    result['albumId']=body['id']
    return jsonify(key=remember('album',result),**result)


@bp.post('/simulate')
def preview():
    body=request.get_json()
    m.require(isinstance(body,dict),'Sélection incorrecte.')
    result=artist_plan(body["artist"]) if "artist" in body else simulate(body)
    return jsonify(key=remember('preview',result),items=result['items'],
                   bytes=sum(r['stamp'][0] for r in result['items']))


def summary(j):
    return dict(id=j['id'],time=j['time'],status='purged' if j.get('purgedAt') else j['status'],remaining=sum(not r.get('restored') for r in j['items']),count=len(j['items']),
                albums=sorted({r['name'] for r in j['items']}))


@bp.get('/history')
def history():
    rows=[summary(json.loads(p.read_text())) for p in folder().glob('*/journal.json')]
    return jsonify(sorted(rows,key=lambda j:j['time'],reverse=True))


@bp.get('/history/<key>')
def detail(key):
    m.require(len(key)==32 and all(c in '0123456789abcdef' for c in key),'Identifiant incorrect.')
    job=json.loads((folder()/key/'journal.json').read_text())
    return jsonify(items=[{k:r[k] for k in ('name','rel','dest','updates','before')} for r in job['items']])


@bp.post('/<action>')
def start(action):
    body=request.get_json()
    m.require(isinstance(body,dict) and body.get('confirm') is True and action in ('apply','restore'),
              'Confirmation requise.')
    undo=action=='restore'
    key=body.get('key')
    m.require(isinstance(key,str) and len(key)==32 and all(c in '0123456789abcdef' for c in key),'Identifiant incorrect.')
    with lib.mutex:
        if lib.plan:
            kind={'retag':'Tags FLAC','retag-opus':'Tags Opus','retag-both':'Tags FLAC et Opus','opus':'Encodage Opus'}.get(lib.plan.get('kind'),'Préparation')
            return jsonify(error=f"{kind} en attente pour « {lib.plan.get('name','album')} ». "
                           "Utilise « Examiner les fichiers » ci-dessous. "
                           "Valide ou écarte la préparation, puis reviens ici. Si tu la valides, refais la comparaison."),409
        if batch.running or (batch.active and batch.active['status'] in ('paused','review')):
            return jsonify(error='Maintenance en attente. Termine le lot dans Traitement → Maintenance avant de réessayer.'),409
        if lib.state['busy'] or not lib.operations.acquire(blocking=False):
            return jsonify(error='Une écriture est en cours. Réessaie une fois le traitement terminé.'),409
        try:
            ids=body.get('ids') if undo else None
            if undo:
                job=json.loads((folder()/key/'journal.json').read_text())
                m.require(job['id']==key and job['status'] in ('applied','applying','restoring'),'Lot déjà restauré.')
                targets=[r for _,r in selection(job,ids)]
            else:
                job=copy.deepcopy(recall('preview',key))
                job.update(id=key,time=time.time(),status='pending')
                m.require(not (folder()/key).exists(),'Simulation déjà utilisée.')
                targets=job['items']
            m.require(all(lib.writable('retag' if r['root']=='archive' else 'retag-opus') for r in targets),
                      'Destination en lecture seule.')
            lib.state.update(busy=True,message='Vérification des fichiers',error='')
            threading.Thread(target=run,args=(job,undo,ids),daemon=True).start()
        except Exception:
            lib.state['busy']=False
            lib.operations.release()
            raise
    return '',202
