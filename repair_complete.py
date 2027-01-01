"""Conservative, local-only additions to a selected MusicBrainz edition."""
import os
import shutil
import mutagen

import batch_audio
import catalog as c
import delivery
import pipeline as m
import repair_sources
import repair_stage as stage


def editions(album):
    return sorted({f['release'] for f in album['files'] if f.get('release')})


def inspect(path, release):
    m.require(path.resolve()==path and path.is_file() and path.stat().st_nlink==1,
              'Piste liée ou absente.')
    audio=mutagen.File(path)
    def single(field):
        values=audio.get(field,[])
        m.require(len(values)<=1,f'{path.name} · plusieurs valeurs pour {field}.')
        return values[0].strip() if values else ''
    def numbers(kind):
        raw,_,suffix=single(kind+'number').partition('/')
        totals={c.number(v) for v in (suffix,single(kind+'total'),single('total'+kind+'s')) if v}
        n=c.number(raw)
        m.require(len(totals)==1 and 0<n<=min(totals)<=999,
                  f'{path.name} · position ou total {kind} absent ou ambigu.')
        return n,totals.pop()
    d,discs=numbers('disc')
    n,total=numbers('track')
    m.require(c.mbid(single('musicbrainz_albumid'))==release,
              f'{d}-{n:02} · autre édition ou identifiant de parution absent.')
    track=c.mbid(single('musicbrainz_releasetrackid'))
    recording=c.mbid(single('musicbrainz_trackid'))
    title=single('title')
    m.require(track and recording and title and single('album'),f'{d}-{n:02} · identité de piste incomplète.')
    return (d,n),dict(path=path,discs=discs,total=total,title=title,track=track,recording=recording,
                      seconds=audio.info.length,album=single('album'),artist=single('albumartist'),
                      group=single('musicbrainz_releasegroupid'),barcode=single('barcode'),
                      year=single('date')[:4],comment=single('musicbrainz_albumcomment'))


def check_folders(paths):
    for folder in {p.parent for p in paths}:
        expected={p for p in paths if p.parent==folder}
        m.require({p for p in folder.iterdir() if p.suffix.lower() in c.EXT}==expected,
                  'Dossier partagé ou modifié. Actualise le catalogue.')


def analyse(album,source,release):
    m.require(isinstance(release,str) and release and editions(album)==[release],
              'Choisis une édition unique de la bibliothèque. Les éditions mélangées sont exclues.')
    masters,opus,incoming={},{},{}
    for f in album['files']:
        target={('archive','FLAC'):masters,('library','Opus'):opus}.get((f['root'],f['codec']))
        m.require(target is not None,'Cet album contient un format non pris en charge.')
        pos,item=inspect(c.checked(f),release)
        m.require(pos not in target,'Deux exemplaires à la même position dans la bibliothèque.')
        target[pos]=item
    for target in (masters,opus):
        if target:
            paths={t['path'] for t in target.values()}
            m.require(len({p.parent for p in paths})==1,'Édition répartie entre plusieurs dossiers.')
            check_folders(paths)
    for path in source:
        pos,item=inspect(path,release)
        m.require(pos not in incoming,f'{pos[0]}-{pos[1]:02} · deux sources pour la même position.')
        incoming[pos]=item
    m.require(masters and incoming,'Archive FLAC et source locale requises.')
    tracks={}
    totals={}
    trackids={}
    fields={}
    for group in (masters,opus,incoming):
        for pos,t in group.items():
            for field in ('discs','album','artist','group','barcode','year','comment'):
                value=t[field]
                m.require(not value or fields.setdefault(field,value)==value,
                          f'Éditions incompatibles · {field}.')
            m.require(totals.setdefault(pos[0],t['total'])==t['total'],
                      f'Disque {pos[0]} · totaux incompatibles.')
            ref=tracks.setdefault(pos,t)
            m.require(trackids.setdefault(t['track'],pos)==pos and
                      all(t[k]==ref[k] for k in ('title','recording','track')) and
                      abs(t['seconds']-ref['seconds'])<=2,
                      f'{pos[0]}-{pos[1]:02} · titre, durée ou identifiant contradictoire.')
    m.require(sum(totals.values())<=1000,'Album trop grand pour la simulation.')
    return masters,opus,incoming,tracks,totals,fields


def source_files(job):
    src=m.job_source(job) if job.get('bulk') else m.INBOX/repair_sources._component(job['name'])
    m.require(m.stamp(src)==job['stamp'],'Import modifié. Relance son analyse.')
    if src.is_dir():
        return [p for p in src.iterdir() if p.suffix.lower() in m.AUDIO_INPUTS|{'.lrc'}]
    side=src.with_suffix('.lrc')
    if src.suffix.lower()=='.flac' and os.path.lexists(side):
        m.require(side.resolve()==side and side.is_file() and side.stat().st_nlink==1 and
                  side.stat().st_size<=1024**2,'Paroles liées ou trop volumineuses.')
        return [src,side]
    return [src]


def simulate(job,album,release,work,report):
    src=m.job_source(job) if job.get('bulk') else m.INBOX/repair_sources._component(job['name'])
    m.require(m.stamp(src)==job['stamp'],'Import modifié. Relance son analyse.')
    folder=m.source_folder(src,work/'input')
    if src.is_file() and src.suffix.lower()=='.flac':
        for side in source_files(job)[1:]:
            shutil.copyfile(side,folder/side.name)
    masters,opus,incoming,tracks,totals,fields=analyse(album,m.flacs(folder),release)
    rows=[]
    warnings=[f"{fields['album']} · {fields.get('year','')} · {fields.get('comment','')} · {release}"]
    blocked=False
    for d in range(1,fields['discs']+1):
        if d not in totals:
            warnings.append(f'Disque {d} absent. Nombre de pistes inconnu.')
            blocked=True
        for n in range(1,totals.get(d,0)+1):
            pos=d,n
            t=tracks.get(pos,{})
            missing=pos not in masters and pos not in incoming
            blocked |= missing
            add=[]
            if pos not in masters and not missing:
                add.append('FLAC')
            if opus and pos not in opus and not missing:
                add.append('Opus')
            rows.append(dict(position=f'{d}-{n:02}',title=t.get('title','Piste inconnue'),
                             selected=bool(add),action='Source FLAC manquante' if missing else
                             'Ajouter '+' + '.join(add) if add else 'Conserver',
                             reference=t.get('track',''),incoming=incoming[pos]['path'].name if pos in incoming else ''))
    required=[r['position'] for r in rows if r['selected']]
    result=dict(rows=rows,required=required,warnings=warnings,canApply=bool(required) and not blocked,
                release=release)
    if not result['canApply']:
        warnings.append('Fournis les pistes manquantes ensemble.' if blocked else 'Aucune position à compléter.')
        return result,{},{}
    warnings.append('La source reste dans les imports. Restauration disponible dans Stockage.')
    if opus.keys()-masters.keys():
        warnings.append('Les Opus déjà présents sont conservés.')
    mapping={}
    additions={}
    def add(root,base,name,path):
        dest=base/name
        m.require(not os.path.lexists(dest) and dest not in mapping,'Nom déjà occupé · '+name)
        mapping[dest]=path
        additions[dest]=root
        return dest
    archive=next(iter(masters.values()))['path'].parent
    encode=bool(opus and tracks.keys()-opus.keys())
    if encode:
        library=next(iter(opus.values()))['path'].parent
        warnings.append('Recalcul du ReplayGain sur tous les Opus. Les flux déjà présents restent identiques.')
    checks={}
    encoded={}
    for i,pos in enumerate(sorted(tracks)):
        report('Complément de l’édition',i,len(tracks))
        t=tracks[pos]
        path=t['path'] if pos in masters else incoming[pos]['path']
        prefix=f'{pos[0]}-' if fields['discs']>1 else ''
        stem=prefix+f'{pos[1]:02} - '+m.safe(t['title'])
        lrc=path.with_suffix('.lrc')
        def lyrics(dest,root):
            if os.path.lexists(lrc):
                m.require(lrc.resolve()==lrc and lrc.is_file() and lrc.stat().st_nlink==1 and
                          lrc.stat().st_size<=1024**2,'Paroles liées ou trop volumineuses.')
                copy=work/(root+str(i)+'.lrc')
                shutil.copyfile(lrc,copy)
                add(root,dest.parent,dest.with_suffix('.lrc').name,copy)
            else:
                m.require(not os.path.lexists(dest.with_suffix('.lrc')),'Paroles déjà présentes à destination.')
        if pos not in masters:
            copy=work/(stem+'.flac')
            stage.prepare_flac(dict(source=path),copy,False)
            dest=add('archive',archive,copy.name,copy)
            lyrics(dest,'archive')
            path=copy
        if encode:
            out=work/(stem+'.opus')
            if pos in opus:
                old=opus[pos]['path']
                checks[out]=stage.prepare_opus(old,out,None,True,m.KBPS)
                mapping[old]=out
            else:
                delivery.encode(path,out,dict(format='opus',encoder='libopus',kbps=m.KBPS))
                encoded[out]=path
                info=m.OggOpus(out)
                checks[out]=(stage.tag_digest(stage.metadata(info)),batch_audio.stream(out)[0],m.FLAC(path).info)
                dest=add('library',library,out.name,out)
                lyrics(dest,'library')
    if checks:
        stage.scan_gain(checks,lambda msg:report(msg),report)
    for out,master in encoded.items():
        delivery.verify(out,master)
        original=m.FLAC(master)
        copy=m.OggOpus(out)
        for tag in ('musicbrainz_releasetrackid','composer','lyricist','lyrics','syncedlyrics'):
            m.require(not original.get(tag) or original[tag]==copy.get(tag),
                      f'Métadonnée non conservée · {tag}.')
    return result,mapping,additions
