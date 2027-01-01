"""Simulate locally, then commit exactly the checked copies once."""
import logging
import re
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path

from flask import jsonify, request
from mutagen.flac import FLAC
import acoustic
import batch
import catalog as c
from checks import value
import library_ui as lib
import pipeline as m
import repair_apply
import repair_complete
import repair_audio
import repair_sources
import repair_stage


def eligible(j):
    return not j.get('submitted') and (j['status'] in ('review','error') or
        (j['status']=='precheck' and len(j.get('earlyMatches',[]))==1 and
         j['earlyMatches'][0].get('guidance')=='complete'))


def writable():
    return m.TARGET=='direct' and lib.writable('retag-both')


def suggest(job,albums):
    hits=job.get('earlyMatches' if job['status']=='precheck' else 'duplicates',[])
    if hits:
        h=hits[0]
        if len(hits)==1 and albums.get(h.get('oldId'),{}).get('flac')==0:
            return h['oldId']  # Read-only Opus information.
        if len(hits)!=1 or not h.get('release') or h['release']!=h.get('newRelease'):
            return ''
        return h['oldId'] if h.get('oldId') in albums and repair_complete.editions(albums[h['oldId']])==[h['release']] else ''
    ids=set()
    if Path(job['name']).suffix.lower()=='.flac':
        try:
            path=m.INBOX/repair_sources._component(job['name'])
            if path.is_symlink() or not path.is_file():
                return ''
            audio=FLAC(path)
            release=c.mbid(value(audio,'musicbrainz_albumid'))
            if release:
                exact=[key for key,a in albums.items() if repair_complete.editions(a)==[release]]
                return exact[0] if len(exact)==1 else ''
            artist=c.norm(value(audio,'albumartist') or value(audio,'artist'))
            title=c.comparable(value(audio,'title'))
            ids={a['id'] for a in albums.values() if artist==c.norm(a['artist'])
                 and any(title and title==c.comparable(f['title']) and
                         abs(f['seconds']-audio.info.length)<=2 for f in a['files'])}
        except Exception:
            return ''
    return next(iter(ids)) if len(ids)==1 else ''


def positions(album,root,codec):
    files=[f for f in album['files'] if f['root']==root and f['codec']==codec]
    if files:
        m.require(not c.layout_issue(files) and len({f['release'] for f in files})==1,
                  f'{codec} · numérotation incomplète ou éditions multiples.')
    return {c.position(f):f for f in files}


def selection(sources,masters,position):
    if len(sources)>1:
        incoming={(s['disc'],s['n']):s for s in sources}
        m.require(not position and incoming.keys()==masters.keys(),
                  'Les deux albums doivent avoir exactement les mêmes positions disque et piste.')
        return incoming
    s=sources[0]
    if position:
        m.require(re.fullmatch(r'\d{1,3}-\d{1,4}',position),'Position attendue au format 1-04.')
        pos=tuple(map(int,position.split('-')))
    else:
        matches=[p for p,f in masters.items() if c.comparable(f['title'])==c.comparable(s['title'])
                 and abs(f['seconds']-s['seconds'])<=2]
        m.require(len(matches)==1,'Précise le disque et la piste à réparer, par exemple 1-04.')
        pos=matches[0]
    m.require(pos in masters,'Position absente de cet album.')
    return {pos:s}


def inspect(job,album,body,report=None):
    masters=positions(album,'archive','FLAC')
    opus=positions(album,'library','Opus')
    m.require(masters and (not opus or opus.keys()==masters.keys()),'Disques et pistes incompatibles.')
    m.require(not body['encode'] or opus,'Aucun Opus associé. Décoche le réencodage.')
    incoming=selection(repair_sources.sources(job),masters,body['position'])
    initial={s['path']:c.stamp(s['path']) for s in incoming.values()}
    rows,details,required,warnings=[],[],[],[]
    for pos,f in sorted(masters.items()):
        key='%d-%02d'%pos
        old=c.checked(f)
        op=c.checked(opus[pos]) if opus else None
        row=dict(old=old,opus=op,source=None,disc=pos[0],n=pos[1],selected=False)
        rows.append(row)
        if pos not in incoming:
            continue
        s=incoming[pos]
        path=s['path']
        if report:
            report(f'Comparaison des pistes · {key}',len(details),len(incoming))
        info=repair_audio.compare(path,old,op)
        selected=body['mode']=='replace' or not info['healthy']
        row.update(selected=selected,source=path)
        audio=FLAC(path)
        release=value(audio,'musicbrainz_albumid')
        same=bool(release and release==f['release'])
        title=c.comparable(f['title'])==c.comparable(s['title'])
        delta=info['delta']
        if selected:
            m.require(body['keep'] or (same and (s['disc'],s['n'])==pos),
                      'Conserve les tags pour une piste isolée ou une autre édition.')
            # A duration exception still needs independent recording evidence.
            if delta is not None and delta>2:
                ref=old if info['healthy'] else op
                state,score=repair_audio._fingerprints(path,ref,info['reference'])
                info['reason']+=f' Empreinte sur 120 s · {score} %.'
                row['durationReview']=bool(state=='ok' and title and same and delta<=10)
                m.require(row['durationReview'],f'{key} · durée incompatible, identité insuffisante.')
            m.require(info['match'] or (same and title and delta is not None),
                      f'{key} · aucune référence audio fiable ni édition concordante.')
            if op and body['encode'] and info['healthy']:
                other=opus[pos]
                status,_=acoustic.check({'fp':acoustic.calculate(path,'FLAC')},
                                        {'fp':acoustic.calculate(op,'Opus')})
                if status!='ok' or abs(other['seconds']-s['seconds'])>2:
                    info['reason']+=' Opus à vérifier.'
                    info['match']=False
            if (not info['match'] or not title or (release and not same) or
                    'inférieure' in info['reason']):
                required.append(key)
        details.append(dict(info,position=key,title=f['title'],incoming=s['title'],selected=selected,
                            seconds=s['seconds'],oldSeconds=f['seconds']))
    for path,sig in initial.items():
        m.require(path.resolve()==path and c.stamp(path)==sig,'Source modifiée pendant la comparaison.')
    for f in (*masters.values(),*opus.values()):
        c.checked(f)
    count=sum(r['selected'] for r in rows)
    if not count:
        warnings.append('Aucun FLAC défectueux parmi les pistes fournies.')
    if count and body['encode']:
        warnings.append(f'{count} Opus à réencoder. ReplayGain recalculé sur les {len(opus)} Opus, y compris les pistes conservées.')
    if count and not body['encode']:
        warnings.append('Seuls les FLAC seront remplacés. Les Opus et leurs gains restent inchangés.')
    warnings.append('Sauvegarde dans Paramètres → Stockage. Tu pourras mettre la source à la corbeille depuis la fiche de l’import terminé.')
    return rows,dict(rows=details,required=required,warnings=warnings,canApply=bool(count))


def signatures(paths):
    return {p:(c.stamp(p),m.digest(p)) for p in paths if p}


def verify(snapshot):
    for p,(stamp,digest) in snapshot.items():
        m.require(p.resolve()==p and c.stamp(p)==stamp and m.digest(p)==digest,
                  'Fichier modifié. Relance la simulation.')


def simulate(job,album,body,folder,report=None):
    rows,result=inspect(job,album,body,report)
    if not result['canApply']:
        return result,{},{}
    before=signatures(r[k] for r in rows for k in ('old','opus','source'))
    estimate=sum(r['source'].stat().st_size for r in rows if r['selected'])
    if body['encode']:
        estimate+=sum(r['opus'].stat().st_size for r in rows)
    m.require(shutil.disk_usage(folder).free>estimate+64*1024**2,'Espace de simulation insuffisant.')
    mapping=repair_stage.stage(rows,folder,body['keep'],body['encode'],report or lib.progress,report=report)
    for done,(old,new) in enumerate(mapping.items()):
        if report:
            report('Vérification des copies',done,len(mapping))
        codec='FLAC' if old.suffix.lower()=='.flac' else 'Opus'
        acoustic.calculate(new,codec)
        root='archive' if codec=='FLAC' else 'library'
        meta=c.read(new,root,str(old.relative_to(c.ROOTS()[root])),c.stamp(new))
        m.require(meta['codec']==codec,'Copie non indexable.')
    if report:
        report('Contrôle final des fichiers')
    verify(before)
    return result,mapping,before|signatures(mapping.values())


def register(app,jobs,save,lock):
    pending={}
    guard=threading.Lock()

    def discard(token=None):
        with guard:
            if pending and (token is None or token==pending['token']):
                pending['folder'].cleanup()
                pending.clear()

    def current(key):
        job=next((x for x in jobs() if x['id']==key and eligible(x)),None)
        m.require(job,'Import modifié ou indisponible.')
        return job

    @app.get('/repair/options')
    def repair_options():
        albums={k:a for k,a in lib.albums.items() if a['flac'] or a.get('opus')}
        choices=[dict(id=j['id'],label=j['name'],suggested=suggest(j,albums),
                      completeOnly=j['status']=='precheck' or not (j.get('hashes') or j['name'].lower().endswith('.flac')))
                 for j in jobs() if eligible(j)]
        return jsonify(jobs=choices,writable=writable(),albums=sorted(
            [dict(id=k,editions=repair_complete.editions(a),flac=a['flac'],opus=a.get('opus',0),
                  label=f"{a['artist']} · {a['album']} ({a['year']}) · "+
                  ' + '.join(f'{n} {codec}' for n,codec in ((a['flac'],'FLAC'),(a.get('opus'),'Opus')) if n))
             for k,a in albums.items()],key=lambda a:a['label'].casefold()))

    def preview(body):
        m.require(body.get('mode') in ('repair','replace','complete') and
                  all(type(body.get(k)) is bool for k in ('keep','encode')) and
                  all(isinstance(body.get(k),str) for k in ('position','job','album')),
                  'Options de simulation invalides.')
        job=current(body['job'])
        if job['status']=='precheck':
            hit=job['earlyMatches'][0]
            m.require(body['mode']=='complete' and body['album']==hit['oldId'] and
                      body.get('release')==hit['release']==hit['newRelease'],
                      'Seul le complément de cette édition est disponible avant encodage.')
        album=lib.albums.get(body['album'])
        m.require(album,'Album absent de la bibliothèque.')
        m.require(album['flac'],'Aucun FLAC archivé pour cet album. Consulte les choix de l’import.')
        discard()
        folder=tempfile.TemporaryDirectory(dir=m.bulk(),prefix='.repair-')
        try:
            existing=set()
            additions={}
            if body['mode']=='complete':
                snapshot=signatures(c.checked(f) for f in album['files'])
                existing=set(snapshot)
                snapshot.update(signatures(repair_complete.source_files(job)))
                result,mapping,additions=repair_complete.simulate(
                    job,album,body.get('release'),Path(folder.name),lib.simulation_step)
                verify(snapshot)
                snapshot.update(signatures(mapping.values()))
            else:
                result,mapping,snapshot=simulate(job,album,body,Path(folder.name),lib.simulation_step)
            m.require(current(job['id'])==job and m.stamp(m.job_source(job))==job['stamp'],
                      'Import modifié pendant la simulation.')
            if mapping and writable():
                token=secrets.token_urlsafe(24)
                result['token']=token
                result['warnings'].append('Simulation disponible 30 minutes ou jusqu’à la prochaine simulation.')
                with guard:
                    pending.update(folder=folder,job=job,token=token,required=result['required'],
                                   existing=existing,snapshot=snapshot,mapping=mapping,additions=additions,kbps=m.KBPS,
                                   expires=time.monotonic()+1800,revision=lib.state['revision'])
                folder=None
                timer=threading.Timer(1800,discard,(token,))
                timer.daemon=True
                timer.start()
            return jsonify(result)
        finally:
            if folder:
                folder.cleanup()

    def commit(body):
        with guard:
            m.require(pending and pending['token']==body.get('token') and
                      time.monotonic()<pending['expires'] and lib.state['revision']==pending['revision']
                      and m.KBPS==pending['kbps'],'Simulation périmée. Relance la comparaison.')
            m.require(writable() and body.get('confirm') is True and
                      body.get('approved')==pending['required'],'Confirme toutes les positions signalées.')
            plan=pending.copy()
            pending.clear()
        with plan['folder']:
            j=plan['job']
            verify(plan['snapshot'])
            mapping=plan['mapping']
            additions=plan['additions']
            msg=('Édition complétée.' if additions else 'Remplacement terminé.')+' Sauvegarde disponible dans Stockage.'
            with lock:
                m.require(current(j['id'])==j and m.stamp(m.job_source(j))==j['stamp'],
                          'Import modifié. Relance la comparaison.')
                if additions:
                    repair_complete.check_folders(plan['existing'])
                key=repair_apply.apply(mapping,lib.progress,additions=additions)
                try:
                    save(j,status='done',phase='Réparation effectuée · source conservée',progress=100,
                         repairBackup=key,duplicates=[],duplicateChoice=None)
                except Exception:
                    logging.exception('Enregistrement de la réparation %s',key)
                    msg+=' Vérifie l’import avant de poursuivre.'
            try:
                lib._install(c.imported(lib.data,[p for p in mapping if p.suffix!='.lrc'],[]))
                lib._resume()
            except Exception:
                logging.exception('Suivi de la réparation %s',key)
                msg+=' Actualise la bibliothèque et vérifie l’import avant de poursuivre.'
            created=[p for p in additions if p.suffix=='.opus']
            if created:
                lib.notify_changes(created,'Created')
            changed=[p for p in mapping if p not in additions and p.is_relative_to(m.LIBRARY)]
            if changed:
                lib.notify_changes(changed,'Modified')
            return jsonify(message=msg,backup=key)

    @app.post('/repair/simulate')
    @app.post('/repair/apply')
    def repair_action():
        body=request.get_json(silent=True)
        if not isinstance(body,dict):
            return jsonify(error='Requête incorrecte.'),400
        if (lib.state['busy'] or lib.plan or batch.running or
                (batch.active and batch.active['status'] in ('paused','review')) or
                not lib.operations.acquire(blocking=False)):
            return jsonify(error='Termine la préparation ou la maintenance en cours.'),409
        try:
            return preview(body) if request.path.endswith('/simulate') else commit(body)
        except ValueError as exc:
            return jsonify(error=str(exc)[:400]),409
        except Exception:
            logging.exception('Opération de réparation interrompue')
            return jsonify(error='Réparation interrompue. Vérifie les fichiers, les droits et l’espace disponible.'),409
        finally:
            lib.end_simulation()
            lib.operations.release()
