"""Stage album maintenance separately from the import queue."""
import acoustic
import catalog
from concurrent.futures import ThreadPoolExecutor
import json
import hashlib
import os
import errno
import subprocess
import shutil
import tempfile
import uuid
from pathlib import Path
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus
from checks import audio_sig,value
from tags import clean_tags,retag_fields,write_opus,playback,GAIN,delivery_pictures
from catalog import checked,resolve,tags,can_retag,mbid,position,layout_issue
import pipeline as m


def diff(old,new):
    a=tags(old) if old else {}
    b=tags(new)
    return {k:[a.get(k,[]),b.get(k,[])] for k in sorted(a.keys()|b.keys()) if a.get(k)!=b.get(k)}


def opus_signature(path):
    # Hash the compressed audio independently of Ogg page boundaries and tags.
    return subprocess.check_output(['ffmpeg','-nostdin','-v','error','-xerror','-i',path,
        '-map','0:a:0','-c:a','copy','-f','hash','-hash','sha256','-'],timeout=300)


def check_folders(files,suffix):
    paths={checked(f) for f in files}
    found={p for d in {p.parent for p in paths} for p in d.iterdir() if p.suffix.lower()==suffix}
    m.require(found==paths,'Dossier partagé ou incomplet. Vérifie les fichiers de chaque disque.')


def track_index(audio,f,files):
    """Beets reports a global index even with per-disc file tags."""
    disc=int(value(audio,'discnumber') or 1)
    n=int(value(audio,'tracknumber') or 0)
    total=int(value(audio,'tracktotal') or value(audio,'totaltracks') or 0)
    discs=int(value(audio,'disctotal') or value(audio,'totaldiscs') or 1)
    m.require(discs==f['discs'] and 1<=disc<=discs and 1<=n<=total and
              total==sum(g['disc']==disc for g in files),'Édition incomplète ou découpage différent.')
    if discs>1:
        m.require((disc,n)==position(f),f'Piste inversée ou déplacée · {disc}-{n:02}')
    return sum(g['disc']<disc for g in files)+n


def verified_sources(files,signature,progress):
    import preferences
    def validate(f):
        src=checked(f)
        if f['codec']=='FLAC':
            m.run(['flac','-t','--silent',src])
        result=signature(src)
        checked(f)
        return result
    with ThreadPoolExecutor(max_workers=preferences.values()['MAINTENANCE_WORKERS']) as pool:
        results={}
        for i,sig in enumerate(pool.map(validate,files)):
            progress(f"Contrôle {files[i]['codec']} · {i+1} / {len(files)}")
            m.require(sig not in results,'Pistes identiques. Association ambiguë.')
            results[sig]=files[i]
        return results


def stage_opus_tags(album,choice,progress,destination=None,*,shared=None):
    m.require_musicbrainz()
    files=[f for f in album['files'] if f['root']=='library' and f['codec']=='Opus']
    m.require(can_retag(files),'Vérifie les dossiers et les positions des Opus.')
    check_folders(files,'.opus')
    with tempfile.TemporaryDirectory(dir=m.bulk()) as temp:
        tmp=Path(temp)
        inputs,tagged,out=(tmp/d for d in ('inputs','tags','result'))
        for d in (inputs,tagged,out):
            d.mkdir()
        sources=verified_sources(files,opus_signature,progress)
        for i,f in enumerate(files if shared is None else ()):
            progress(f'Copie de travail · {i+1} / {len(files)}')
            src=checked(f)
            copy=inputs/f'{i}.opus'
            shutil.copyfile(src,copy)
            audio=OggOpus(copy)
            for k in list(audio.keys()):
                if k.lower().startswith('musicbrainz_'):
                    del audio[k]
            audio.save()
        if shared is not None:
            report=shared['report']
            paths=list(sources)
        else:
            with m.retag_lookup(progress):
                m.beet_import(inputs,tmp,tagged,choice)
            paths=list(tagged.glob('*.opus'))
            m.require(len(paths)==len(files) and (tmp/'distance.json').is_file(),
                      'Parution incomplète ou introuvable pour les Opus. Vérifie le nombre de pistes et l’édition.')
            report=json.loads((tmp/'distance.json').read_text())
        release=mbid(report['release'])
        m.require(release and (not choice or release==choice),'Parution MusicBrainz incohérente')
        items=[]
        seen=set()
        for p in paths:
            progress(f'Contrôle des tags Opus · {len(items)+1} / {len(files)}')
            sig=p if shared is not None else opus_signature(p)
            f=sources.pop(sig,None)
            m.require(f,'La piste proposée ne correspond pas au flux Opus initial.')
            proposed=shared[position(f)] if shared is not None else OggOpus(p)
            n=track_index(proposed,f,files)
            m.require(n not in seen,'Position Opus en double.')
            seen.add(n)
            m.require(value(proposed,m.MB)==release and mbid(value(proposed,'musicbrainz_trackid'))
                      and all(value(proposed,k) for k in ('artist','album','title')),'Tags Opus incomplets')
            if shared is None:
                proposed['album']=m.edition_title(value(proposed,'album'),report.get('edition',''))
            src=checked(f)
            dest=out/f'{n}.opus'
            shutil.copyfile(src,dest)
            audio=OggOpus(dest)
            fields=retag_fields(audio,proposed,report['albumTags'],report['trackTags'][str(n)])
            preserved=playback(audio)
            preserved.update({k:audio[k] for k in ('metadata_block_picture','coverart','coverartmime') if k in audio})
            audio.tags.clear()
            audio.update(fields)
            audio.update(preserved)
            audio.save()
            final=OggOpus(dest)
            m.require(opus_signature(dest)==sig and all(final.get(k)==v for k,v in preserved.items()),
                      'Le flux Opus, la pochette ou les tags de lecture ont changé.')
            items.append(dict(source=f,target=f,rel=f['rel'],file=dest.name,hash=m.digest(dest),
                              size=dest.stat().st_size,changes=diff(src,dest),unchanged=dict(final.tags)==dict(OggOpus(src).tags)))
        items.sort(key=lambda item:int(Path(item['file']).stem))
        job=dict(layout='single-archive',id=uuid.uuid4().hex,album=album['id'],name=files[0]['album'],
                 kind='retag-opus',items=items,release=release)
        (out/'plan.json').write_text(json.dumps(job))
        out.rename(destination or m.bulk()/'preview')
        return job


def stage_both(album,choice,progress):
    m.require(not album.get('positionIssue'),album.get('issue','Positions incompatibles.'))
    m.require(choice and album['retag'] and album['retagOpus'] and album['flac']==album['opus'],
              'Choisis une parution commune pour deux dossiers complets.')
    with tempfile.TemporaryDirectory(dir=m.bulk()) as temp:
        tmp=Path(temp)
        result=tmp/'result'
        result.mkdir()
        progress('Édition commune · analyse des FLAC')
        shared={}
        flac=stage(album,'retag',choice,progress,tmp/'archive',shared=shared)
        progress('Édition commune · analyse des Opus')
        opus=stage_opus_tags(album,choice,progress,tmp/'library',shared=shared)
        items=[]
        pairs={}
        for plan,root,reader in ((flac,'archive',FLAC),(opus,'library',OggOpus)):
            m.require(plan['release']==choice,'Édition inattendue.')
            for row in plan['items']:
                p=tmp/root/row['file']
                a=reader(p)
                n=(int(value(a,'discnumber') or 1),int(value(a,'tracknumber')))
                rec=mbid(value(a,'musicbrainz_trackid'))
                m.require(rec and value(a,m.MB)==choice and root not in pairs.setdefault(n,{}),
                          'Numéro ou enregistrement MusicBrainz incohérent.')
                pairs[n][root]=(row['source'],rec)
                p.rename(result/row['file'])
                items.append(row)
        m.require(set(pairs)=={position(r['source']) for r in flac['items']},'Pistes incomplètes.')
        for i,(n,pair) in enumerate(pairs.items(),1):
            progress(f'Concordance audio · {i} / {len(pairs)}')
            m.require(len(pair)==2,'Une piste manque dans un format.')
            (x,left),(y,right)=pair['archive'],pair['library']
            m.require(left==right and abs(x['seconds']-y['seconds'])<=2 and acoustic.verify(x,y)[0],
                      f'Piste {n} · les deux formats ne correspondent pas avec certitude.')
        job=dict(layout='single-archive',id=uuid.uuid4().hex,album=album['id'],name=album['album'],
                 kind='retag-both',items=items,release=choice)
        (result/'plan.json').write_text(json.dumps(job))
        result.rename(m.bulk()/'preview')
        return job


def opus_reference(album):
    """Only offer the shortcut for a complete, unambiguous positional match."""
    evidence=album.get('evidence') or {}
    n=album.get('flac')
    missing=album.get('missingFlacTotal')
    if (not n or not album.get('retag') or (album.get('positionIssue') and not missing)
            or (album.get('match') and not album.get('audioVersion'))
            or album.get('opus')!=n or len(album['files'])!=2*n
            or evidence.get('state')!='ok' or evidence.get('ok')!=n or evidence.get('lengths')!=n):
        return None
    masters=[f for f in album['files'] if f['root']=='archive' and f['codec']=='FLAC']
    copies=[f for f in album['files'] if f['root']=='library' and f['codec']=='Opus']
    if missing and (layout_issue(masters,allow_missing_total=True) or layout_issue(copies)):
        return None
    opus={position(f):f for f in copies}
    if (len(opus)!=n or len(masters)!=n or set(opus)!={position(f) for f in masters}
            or any(f.get('release') for f in masters)):
        return None
    releases={f.get('release') for f in copies}
    release=mbid(copies[0].get('release') or '')
    if len(releases)!=1 or not release or not uuid.UUID(release).int:
        return None
    for master in masters:
        copy=opus[position(master)]
        if (master.get('row',master['id'])!=copy.get('row',master['id'])
                or master.get('recording') and copy.get('recording') and master['recording']!=copy['recording']
                or master['channels']!=copy['channels'] or master['channels'] not in (1,2)):
            return None
    return release


def replacement_pairs(album):
    # Limit manual replacement to one complete release with unique, matching IDs.
    targets=[f for f in album['files'] if f['root']=='library' and f['codec']=='Opus']
    if not targets or layout_issue(targets) or not can_retag(targets):
        return []
    release=mbid(targets[0].get('release') or '')
    if not release or any(f.get('release')!=release for f in targets):
        return []
    masters=[f for f in album['files'] if f['root']=='archive' and f['codec']=='FLAC'
             and f.get('release')==release]
    if len(masters)!=len(targets) or layout_issue(masters) or not can_retag(masters):
        return []
    pairs=list(zip(sorted(masters,key=position),sorted(targets,key=position)))
    if len({f.get('trackid') for f in masters})!=len(masters):
        return []
    for src,dst in pairs:
        if (position(src)!=position(dst) or src['channels'] not in (1,2)
                or src['channels']!=dst['channels'] or src['seconds']<=0
                or any(not mbid(src.get(k) or '') or src[k]!=dst.get(k) for k in ('recording','trackid'))):
            return []
    return pairs


def replacement_spec(album,index):
    import trash
    pairs=replacement_pairs(album) if not index.get('partial') else []
    if not pairs:
        return None
    ids={src['id'] for src,_ in pairs}
    excluded=[f['title'] for f in album['files'] if f['root']=='archive'
              and f['codec']=='FLAC' and f['id'] not in ids]
    return dict(release=pairs[0][0]['release'],version=trash.version(album),kbps=m.KBPS,
                count=len(pairs),excluded=excluded,
                folders=sorted({str(Path(t['rel']).parent) for _,t in pairs}))


def validated_replacement(album,index,choice):
    spec=replacement_spec(album,index)
    m.require(spec and all(spec[k]==choice.get(k) for k in ('release','version')),
              'Édition ou pistes modifiées. Rouvre la fiche.')
    pairs=replacement_pairs(album)
    check_folders([dst for _,dst in pairs],'.opus')
    for src,dst in pairs:
        checked(src)
        checked(dst)
    return spec,pairs


def separate_options(album,index):
    if index.get('partial') or not album.get('opus') or not album.get('flac'):
        return []
    masters={}
    for f in album['files']:
        if f['root']=='archive' and f['codec']=='FLAC' and mbid(f.get('release') or ''):
            masters.setdefault(f['release'],[]).append(f)
    if not masters:
        return []
    if all(any(f['root']=='library' and f['codec']=='Opus' and f.get('release')==rid
               for f in album['files']) for rid in masters):
        return []
    existing={f.get('release') for f in index['files'].values()
              if f['root']=='library' and f['codec']=='Opus'}
    options=[]
    for release,tracks in masters.items():
        if release in existing or layout_issue(tracks) or not can_retag(tracks):
            continue
        if len({(f['artist'],f['album']) for f in tracks})!=1:
            continue
        options.append(dict(release=release,count=len(tracks),source=str(Path(tracks[0]['rel']).parent)))
    return options


def separate_source(album,index,choice):
    import trash
    release=choice['release']
    m.require(choice['version']==trash.version(album) and
              any(o['release']==release for o in separate_options(album,index)),
              'Édition indisponible ou déjà présente. Rouvre la fiche.')
    tracks=sorted((f for f in album['files'] if f['root']=='archive' and
                   f['codec']=='FLAC' and f['release']==release),key=position)
    check_folders(tracks,'.flac')
    for f in album['files']:
        checked(f)
    artist,name=m.label(FLAC(checked(tracks[0])))
    folder=Path(artist)/f'{name} [{len(tracks)} pistes - {release[:8]}]'
    path=resolve('library',str(folder))
    m.require(not path.exists() and not path.is_symlink() and (not path.parent.exists()
              or not any(p.name.casefold()==path.name.casefold() for p in path.parent.iterdir())),
              'Dossier de destination déjà présent.')
    return tracks,dict(release=release,version=choice['version'],folder=str(folder),
                       preserved=album['opus'],kbps=m.KBPS)


def stage(album,kind,choice,progress,destination=None,*,from_opus=False,index=None,shared=None):
    separate=replacement=None
    if kind=='opus' and isinstance(choice,dict) and choice.get('replace'):
        replacement,pairs=validated_replacement(album,index,choice)
        album=dict(id=album['id'],album=album['album'],files=[f for pair in pairs for f in pair],
                   retag=True,issue='')
    elif kind=='opus' and isinstance(choice,dict):
        tracks,separate=separate_source(album,index,choice)
        # A new release has no replacement targets, even at matching positions.
        album=dict(id=album['id'],album=album['album'],files=tracks,retag=True,issue='')

    if kind in ('retag','retag-both','retag-opus'):
        m.require_musicbrainz()
    if kind=='retag-both':
        return stage_both(album,choice,progress)
    if kind=='retag-opus':
        return stage_opus_tags(album,choice,progress)
    source=[f for f in album['files'] if f['root'] =='archive' and f['codec']=='FLAC']
    opus={position(f):f for f in album['files'] if f['root']=='library' and f['codec']=='Opus'}
    m.require(album['retag'],'Vérifie les dossiers et les positions des FLAC.')
    is_tags=kind=='retag'
    if from_opus:
        m.require(is_tags and choice and choice==opus_reference(album),'Référence Opus modifiée. Rouvre la fiche.')
        for f in source:
            if album.get('missingFlacTotal') and not f['total']:
                # Older indexes also store zero for an invalid explicit total.
                original=FLAC(checked(f))
                m.require('tracktotal' not in original and 'totaltracks' not in original
                          and '/' not in value(original,'tracknumber'),
                          'Total FLAC invalide. Vérifie les tags avant la correction.')
            ok,reason=acoustic.verify(f,opus[position(f)])
            m.require(ok,reason)
    m.require(is_tags or not album['issue'],album['issue'])
    if not is_tags and album.get('audioConfirmed'):
        from catalog import approvals,split_sources
        if album.get('positionIssue'):
            pairs=split_sources(album)
            m.require(pairs,'Découpage à revérifier.')
            opus={position(pairs[f['id']]):f for f in opus.values()}
        m.require(approvals().get(album['id'])==album['audioVersion'],'Confirmation audio périmée. Rouvre la fiche.')
    for f in source+([] if is_tags else list(opus.values())):
        checked(f)
    with tempfile.TemporaryDirectory(dir=m.bulk()) as temp:
        tmp=Path(temp)
        out=tmp/'result'
        out.mkdir()
        items=[]
        if is_tags:
            check_folders(source,'.flac')
            inputs=tmp/'source'
            inputs.mkdir()
            for i,f in enumerate(source):
                progress(f'Copie de travail · {i+1} / {len(source)}')
                p=inputs/f'{i}.flac'
                shutil.copyfile(checked(f),p)
                a=FLAC(p)
                for k in list(a.keys()):
                    if k.lower().startswith('musicbrainz_'):
                        del a[k]
                a.save()
            options={'multidisc':True} if source[0]['discs']>1 else {}
            with m.retag_lookup(progress):
                folder,release=m.identify(inputs,tmp,m.flacs(inputs),choice,**options)
            report=json.loads((tmp/'distance.json').read_text())
            m.require(report['release']==release,'Édition incohérente')
            progress('Association des copies FLAC')
            by_audio={audio_sig(p):p for p in m.flacs(folder)}
            signatures={position(f):sig for sig,f in verified_sources(source,audio_sig,progress).items()}
            m.require(len(signatures)==len(by_audio)==len(source),'Association FLAC ambiguë.')
            if shared is not None:
                shared['report']=report
        else:
            release=source[0]['release']
            first=checked(source[0])
            art=m.art(first.parent,first.parent,FLAC(first))
            base=Path(separate['folder']) if separate else Path(*m.label(FLAC(first)))
            if not opus:
                m.require(not resolve('library',str(base)).exists(),'Un dossier existe déjà à destination.')
        for i,f in enumerate(source):
            progress(f'Préparation · {i+1} / {len(source)}')
            src=checked(f)
            ref=FLAC(src)
            if is_tags:
                dest=out/f'{i}.flac'
                sig=signatures[position(f)]
                m.require(sig in by_audio,'Flux ou illustration modifiés')
                by_audio.pop(sig).rename(dest)
                a=FLAC(dest)
                if shared is not None:
                    # Only edition fields. Never transfer local lyrics, credits or playback tags.
                    m.require((int(value(a,'discnumber') or 1),int(value(a,'tracknumber')))==position(f),
                              'Positions différentes pour la parution commune.')
                    names=('artist album title albumartist date tracknumber tracktotal totaltracks discnumber '
                           'disctotal totaldiscs musicbrainz_albumid musicbrainz_trackid musicbrainz_artistid '
                           'musicbrainz_albumartistid musicbrainz_releasegroupid albumartistsort artistsort '
                           'albumsort titlesort compilation').split()
                    shared[position(f)]={k:a[k] for k in names if k in a}
                fields=retag_fields(ref,a,report['albumTags'],report['trackTags'][str(track_index(a,f,source))])
                fields.update(playback(ref))
                a.tags.clear()
                a.update(fields)
                a.save()
                m.require(sig==audio_sig(dest) and ref.info.write()==a.info.write(),'Flux ou illustration modifiés')
                if from_opus:
                    expected=opus[position(f)].get('recording')
                    m.require(release==choice and value(a,m.MB)==choice and
                              (int(value(a,'discnumber') or 1),int(value(a,'tracknumber')))==position(f)
                              and (not expected or value(a,'musicbrainz_trackid')==expected),
                              'Piste ou édition MusicBrainz différente de la référence Opus.')
                target=f
            else:
                m.run(['flac','-t','--silent',src])
                m.require(ref.info.channels in (1,2) and all(value(ref,k) for k in ('artist','album','title')),
                          'Tags incomplets ou audio multicanal')
                dest=out/f'{i}.opus'
                target=opus.get(position(f))
                if target and not replacement:
                    ok,reason=acoustic.verify(f,target)
                    m.require(ok,f"{f['title']} · {reason}")
                m.run(['ffmpeg','-nostdin','-v','error','-xerror','-i',src,'-map','0:a:0','-map_metadata','-1',
                    '-c:a','libopus','-b:a',f'{m.KBPS}k','-vbr','on','-compression_level','10','-ar','48000',dest])
                if replacement or album.get('audioConfirmed'):
                    old=OggOpus(checked(target))
                    new=OggOpus(dest)
                    new.tags.clear()
                    new.update({k:old[k] for k in old if not k.lower().startswith(('replaygain_','r128_'))})
                    new.save()
                else:
                    write_opus(OggOpus(dest),clean_tags(ref),delivery_pictures(ref.pictures,art))
            prefix=f"{f['disc']}-" if f['discs']>1 else ''
            rel=target['rel'] if target else str(base/(prefix+f"{f['n']:02} - "+m.safe(f['title'])+'.opus'))
            items.append(dict(source=f,target=target,rel=rel,file=dest.name))
        if not is_tags:
            progress('ReplayGain et vérification audio')
            m.run(['rsgain','easy',out])
        for item in items:
            p=out/item['file']
            src=checked(item['source'])
            if not is_tags:
                a=FLAC(src)
                if not a.pictures and art:
                    a.add_picture(art)
                year=clean_tags(a).get('ORIGINALYEAR')
                if year:
                    a['originalyear']=year
                elif 'originalyear' in a:
                    del a['originalyear']
                if replacement or album.get('audioConfirmed'):
                    old,new=OggOpus(checked(item['target'])),OggOpus(p)
                    def kept(op):
                        return {k.lower():op[k] for k in op if not k.lower().startswith(('replaygain_','r128_','encoder'))}
                    m.require(kept(old)==kept(new) and abs(new.info.length-a.info.length)<.15 and
                              new.info.channels==a.info.channels and all(k in new for k in GAIN),
                              'Tags ou audio des Opus non conformes après encodage.')
                    m.run(['ffmpeg','-nostdin','-v','error','-xerror','-i',p,'-map','0:a:0','-f','null','-'])
                else:
                    m.check_opus(p,a)
            old=checked(item['target']) if item['target'] else None
            if is_tags:
                item['unchanged']=dict(FLAC(old).tags)==dict(FLAC(p).tags)
            item.update(hash=m.digest(p),size=p.stat().st_size,changes=diff(old,p))
        job=dict(layout='single-archive',id=uuid.uuid4().hex,album=album['id'],name=album['album'],verified=True,kind=kind,items=items,release=release)
        if replacement:
            job['replacement']=replacement
        if separate:
            job['separate']=separate
        if from_opus:
            job['opusReferences']=[{k:f[k] for k in ('root','rel','stamp')} for f in opus.values()]
        (out/'plan.json').write_text(json.dumps(job))
        out.rename(destination or m.bulk()/'preview')
        return job


def copy_staged(source,dest):
    """Allow kernel-assisted copies, resuming at the current offset if unsupported."""
    with source.open('rb',buffering=0) as src,dest.open('wb',buffering=0) as dst:
        if hasattr(os,'copy_file_range'):
            try:
                while os.copy_file_range(src.fileno(),dst.fileno(),8*1024*1024):
                    pass
                return
            except OSError as exc:
                if exc.errno not in (errno.EXDEV,errno.EOPNOTSUPP,errno.ENOSYS,errno.EINVAL,errno.EPERM):
                    raise
        # Both descriptors retain their offsets after short copies.
        while block:=src.read(1024*1024):
            view=memoryview(block)
            while view:
                n=dst.write(view)
                if not n:
                    raise OSError('Copie interrompue')
                view=view[n:]


def backup_verified(source,dest,target):
    # Hash the original as it is copied. Independently re-read the backup.
    digest=hashlib.sha256()
    with source.open('rb') as src,dest.open('xb') as dst:
        for chunk in iter(lambda:src.read(1024*1024),b''):
            digest.update(chunk)
            dst.write(chunk)
    shutil.copystat(source,dest)
    m.require(m.digest(dest)==digest.hexdigest(),'Sauvegarde incomplète')
    checked(target)


def publish(job,*,album=None,index=None,progress=lambda message:None):
    if job.get('replacement'):
        m.require(album and album['id']==job['album'] and index,'Album indisponible.')
        spec,pairs=validated_replacement(album,index,job['replacement'])
        m.require(spec==job['replacement'] and job['kind']=='opus' and spec['release']==job['release']
                  and [(s['id'],t['id'],t['rel']) for s,t in pairs]==
                      [(r['source']['id'],r['target']['id'],r['rel']) for r in job['items']],
                  'Préparation périmée. Relance la simulation.')
    if job.get('separate'):
        spec=job['separate']
        m.require(album and album['id']==job['album'] and index,'Album indisponible.')
        tracks,current=separate_source(album,index,spec)
        m.require(current==spec and job['kind']=='opus' and job['release']==spec['release']
                  and [r['source']['id'] for r in job['items']]==[f['id'] for f in tracks]
                  and all(r['target'] is None and str(Path(r['rel']).parent)==spec['folder']
                          for r in job['items']),'Préparation périmée. Relance la simulation.')
    m.require(job.get('layout')=='single-archive','Ancien montage. Écarte cet aperçu et relance la préparation.')
    root='archive' if job['kind']=='retag' else 'library'
    work=m.bulk()/'preview'
    rows=job['items']
    new=not rows[0]['target']
    m.require(new or job['kind']!='opus' or job.get('verified'),'Relance la préparation avec le contrôle audio.')
    for i,row in enumerate(rows,1):
        progress(f'Contrôle des copies · {i} / {len(rows)}')
        checked(row['source'])
        if row['target']:
            checked(row['target'])
        m.require(m.digest(work/row['file'])==row['hash'],'Préparation modifiée')
    for ref in job.get('opusReferences',[]):
        checked(ref)
    if job['kind'] in ('retag','retag-opus','retag-both'):
        rows=[r for r in rows if not r.get('unchanged')]
        if not rows:
            shutil.rmtree(work)
            return []
        job=dict(job,items=rows)
    if job['kind']=='retag':
        import retag_delta
        if retag_delta.publish(job,work,progress):
            shutil.rmtree(work)
            return [] if job.get('opusReferences') else [resolve(root,r['rel']) for r in rows]
    if job['kind']=='retag-both' or job.get('opusReferences'):
        import corrections
        corrections.publish_common(job,work)
        shutil.rmtree(work)
        return [resolve('library',r['rel']) for r in rows if r['target']['root']=='library']
    paths=[resolve(root,r['rel']) for r in rows]
    if new:
        folder=paths[0].parent
        m.require(not folder.exists(),'Dossier déjà présent')
        folder.parent.mkdir(exist_ok=True,parents=True)
        with tempfile.TemporaryDirectory(dir=folder.parent,prefix='.suprabox-') as tmp:
            stage=Path(tmp)/'album'
            stage.mkdir()
            for row,p in zip(rows,paths):
                shutil.copyfile(work/row['file'],stage/p.name)
                m.require(m.digest(stage/p.name)==row['hash'],'Copie incomplète')
            m.require(not folder.exists(),'Dossier déjà présent')
            if job.get('separate'):
                import organize
                organize.rename(stage,folder)
            else:
                stage.rename(folder)
    else:
        backup=m.bulk()/'backups'/job['id']
        backup.mkdir(parents=True)
        (backup/'plan.json').write_text(json.dumps(job))
        for i,(row,p) in enumerate(zip(rows,paths),1):
            progress(f'Sauvegarde · {i} / {len(rows)}')
            old=backup/row['file']
            backup_verified(p,old,row['target'])
        done=[]
        with tempfile.TemporaryDirectory(dir=paths[0].parent,prefix='.suprabox-') as tmp:
            try:
                for row,p in zip(rows,paths):
                    progress(f'Application · {len(done)+1} / {len(rows)}')
                    pending=Path(tmp)/row['file']
                    if job['kind'] in ('retag','retag-opus'):
                        copy_staged(work/row['file'],pending)
                    else:
                        shutil.copyfile(work/row['file'],pending)
                    shutil.copymode(p,pending)
                    m.require(m.digest(pending)==row['hash'],'Copie incomplète')
                    checked(row['source'])
                    checked(row['target'])
                    prepared=catalog.stamp(pending)
                    pending.replace(p)
                    done.append((row,p))
                    installed=catalog.stamp(p)
                    row['installed']=installed if installed[:3]==prepared[:3] else None
            except Exception:
                for row,p in done:
                    restore=Path(tmp)/row['file']
                    shutil.copy2(backup/row['file'],restore)
                    restore.replace(p)
                raise
    shutil.rmtree(work)
    return paths
