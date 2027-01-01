"""One persistent simulation at a time. Album checkpoints survive container restarts."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import math
import json
import preferences
import resources_monitor
import logging
import os
from pathlib import Path
import shutil
import tempfile
import threading
import module_policy
import time
import uuid
from flask import Blueprint,abort,current_app,jsonify,request
import batch_audio as audio
import catalog
import trash
import jelly
import library_ui as lib
import pipeline as m

bp=Blueprint('maintenance',__name__)
guard=threading.RLock()
pause=threading.Event()
running=False
message=''
active=None
PHASES=('simulate','apply','restore')
# One coordinator owns the persisted job, ledger and notifications.
inflight={}
local=threading.local()
capacity=3
rate=None


def settings():
    return preferences.values()


def completed(job):
    # 0.3.2 saved a contiguous prefix. New lots may finish in any order.
    return set(job['finished']) if 'finished' in job else set(range(job['cursor']))


def eta(job):
    if not running or not job or not rate or pause.is_set():
        return None
    finished=completed(job)
    now=time.monotonic()
    work=[]
    for i,entry in enumerate(job['entries']):
        if i in finished or not eligible(job['phase'],entry):
            continue
        duration=max(1,entry['tracks'])*rate
        elapsed=now-inflight[i]['start'] if i in inflight else 0
        work.append(max(1,duration-elapsed))
    if not work:
        return None
    return math.ceil(max(max(work),sum(work)/capacity))



def base():
    return m.bulk()/'maintenance'


def root(job):
    return base()/job['id']


def write(path,data):
    temp=path.with_suffix('.tmp')
    temp.write_text(json.dumps(data,ensure_ascii=False))
    temp.replace(path)


def load(path,default=None):
    return json.loads(path.read_text()) if path.exists() else default


def save(job):
    job['updated']=time.time()
    write(root(job)/'job.json',job)


def init():
    global active
    base().mkdir(exist_ok=True)
    jobs=history()
    active=jobs[0] if jobs else None
    if active and active['status'] in PHASES:
        if (active['status']==active['phase']=='simulate' and settings()['MAINTENANCE_AUTO_RESUME']
                and module_policy.batch_allowed(active['options']) and not rules_changed(active) and not active.get('pauseRequested') and active['kbps']==m.KBPS
                and (root(active)/'input.json').is_file()):
            start(active,'simulate',True)
            return
        active['status']='paused'
        active['note']='Interruption détectée. Vérifie le lot avant de reprendre.'
        save(active)


def history():
    return sorted((load(p) for p in base().glob('*/job.json')),key=lambda j:j['updated'],reverse=True)


def progress(s):
    global message
    i=getattr(local,'index',None)
    if i is None:
        message=s
    else:
        with guard:
            inflight[i]['progress']=s


def rules(options):
    snapshot={}
    if options.get('ops'):
        snapshot['audio']=audio.profile(options)
        if 'encode' in options['ops'] and not options.get('singleOpus'):
            snapshot['limits']=preferences.bitrate_limits()
    if options.get('organize'):
        snapshot['layout']=settings()['FOLDER_LAYOUT']
    return snapshot


def rules_changed(job):
    return job.get('rules')!=rules(job['options'])


def create(ids,options):
    job=dict(id=uuid.uuid4().hex,options=options,status='simulate',phase='simulate',created=time.time(),
             cursor=0,rules=rules(options),note='',kbps=m.KBPS,entries=[],notifications=[])
    folder=root(job)
    folder.mkdir()
    for aid in ids:
        a=lib.albums[aid]
        job['entries'].append(dict(id=aid,artist=a['artist'],album=a['album'],tracks=a['opus'] or a.get('flac',0),status='waiting',moves=[],blockedMoves=[]))
    write(folder/'input.json',{aid:lib.albums[aid] for aid in ids})
    save(job)
    return job


def simulation_budget(job,album):
    tracks=[f for f in album['files'] if f['root']=='library' and f['codec']=='Opus']
    if not job['options']['ops']:
        return 0
    budget=sum(max(f['stamp'][0],int(f['seconds']*m.KBPS*150)) for f in tracks)
    factor=4 if 'musicbrainz' in job['options']['ops'] else 1
    return budget*factor


def file_moves(album,moves):
    # Keep both path-derived IDs even after the index has been rebuilt.
    for move in moves:
        source=Path(move['source'])
        for f in album['files']:
            path=Path(f['rel'])
            if f['root']==move['root'] and path.is_relative_to(source):
                dest=str(Path(move['dest'])/path.relative_to(source))
                yield dict(root=f['root'],source=f['rel'],dest=dest,oldId=f['id'],
                           newId=catalog.key(f['root']+'/'+dest))


def simulate_one(job,entry,album,ledger):
    folder=root(job)/entry['id']
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir()
    try:
        if audio.ALIGN_OPS.intersection(job['options']['ops']):
            entry['numberingOnly']='numbering' in job['options']['ops']
            entry['titleDifferences']=0 if entry['numberingOnly'] else (album.get('evidence') or {}).get('titleMismatches',0)
            entry['eligibility']=audio.harmonization(album)[0]
            if entry['eligibility']=='renumber':
                entry['opusDiscSizes']=[f['total'] for f in sorted(album['files'],key=catalog.position)
                                        if f['codec']=='Opus' and f['n']==1]
                entry['discSizes']=[f['total'] for f in sorted(album['files'],key=catalog.position)
                                    if f['codec']=='FLAC' and f['n']==1]
            entry['editions']=album['match']['editions'] if album['match'] else []
        rows,note=audio.simulate(album,job['options'],folder,ledger,progress)
        changed=[r for r in rows if r['new']!=r['old']]
        organize=job['options'].get('organize')
        if organize:
            import batch_folders
            staged={r['f']['id']:folder/'audio'/r['file'] for r in changed}
            plan=batch_folders.plan(album,organize,staged)
            write(folder/'file-moves.json',list(file_moves(album,plan['moves'])))
            write(folder/'folders.json',plan)
            entry.update(moves=[{k:v for k,v in move.items() if k in ('root','source','dest','kind','extras','tracks')}
                                for move in plan['moves']],blockedMoves=plan['blockedMoves'],
                         folderHash=m.digest(folder/'folders.json'))
        write(folder/'rows.json',rows)
        entry['rowsHash']=m.digest(folder/'rows.json')
        entry.update(status='ready' if changed or entry.get('moves') else 'unchanged',changed=len(changed),note=note,
                     encoded=sum(r['encode'] for r in rows),
                     short=sum(r['reason'].startswith('Extrait protégé') for r in rows),
                     blocked=sum(r['reason'].startswith(('FLAC absent','FLAC non','Dossier partagé','Bloqué')) for r in rows),
                     before=sum(r['f']['stamp'][0] for r in changed),after=sum(r['size'] for r in changed))
    finally:
        shutil.rmtree(folder/'mb',ignore_errors=True)
        if not (folder/'rows.json').exists():
            shutil.rmtree(folder,ignore_errors=True)


def install(source,path,expected,current):
    # No cross-device rename. Stage and verify beside the file that will be replaced.
    with tempfile.TemporaryDirectory(dir=path.parent,prefix='.suprabox-') as tmp:
        pending=Path(tmp)/'copy'
        shutil.copyfile(source,pending)
        shutil.copymode(path,pending)
        m.require(m.digest(pending)==expected,'Copie incomplète')
        m.require(m.digest(path)==current,'Fichier modifié pendant la copie')
        pending.replace(path)


def publish_audio(job,entry,restore=False):
    folder=root(job)/entry['id']
    rows=load(folder/'rows.json')
    changed=[r for r in rows if r['old']!=r['new']]
    m.require(changed,'Aucun changement')
    backups=folder/'backups'
    backups.mkdir(exist_ok=True)
    journal=folder/('restore.json' if restore else 'apply.json')
    recovering=journal.exists()
    if not restore and audio.ALIGN_OPS.intersection(job['options']['ops']):
        audio.maintenance.check_folders([r['source'] for r in rows],'.flac')
        if not recovering:
            audio.maintenance.check_folders([r['f'] for r in rows],'.opus')
            current=lib.albums.get(entry['id'])
            status=audio.harmonization(current)[0] if current else None
            if 'numbering' in job['options']['ops']:
                m.require(status=='renumber' and entry.get('numberingOnly') and
                          all(not r['encode'] and r['sig']==r['audio'] and set(r['changes'])<=audio.NUMBER_FIELDS.keys() for r in rows),
                          'Simulation de numérotation invalide.')
            if status=='renumber':
                sources=audio.split_sources(current)
                m.require(entry.get('eligibility')=='renumber' and not lib.data.get('partial')
                          and all(sources.get(r['f']['id'],{}).get('id')==r['source']['id'] for r in rows),
                          'Correspondances modifiées. Relance la simulation.')
            m.require(status in ('eligible','renumber') and status==entry.get('eligibility')
                      and {f['id'] for f in current['files']}=={r[k]['id'] for r in rows for k in ('f','source')},
                      'Rapprochement modifié. Relance la simulation.')
    if not restore and not recovering:
        if single:=job['options'].get('singleOpus'):
            current=lib.albums.get(entry['id'])
            m.require(current and not lib.data.get('partial') and trash.version(current)==job['options']['version']
                      and [r['f']['id'] for r in rows if r['encode']]==[single],
                      'Album modifié. Relance la simulation.')
            audio.single_source(current,single)
            audio.maintenance.check_folders([r['f'] for r in rows],'.opus')
        m.require(all(not r['encode'] or r.get('verified') for r in changed),
                  'Ancienne simulation sans contrôle audio. Relance la simulation.')
    before,after=('new','old') if restore else ('old','new')
    incoming=backups if restore else folder/'audio'
    rollback=folder/'audio' if restore else backups
    paths=[]
    m.require(shutil.disk_usage(m.bulk()).free>sum(r['size'] if restore else r['f']['stamp'][0] for r in changed)+64*1024**2,
              'Espace insuffisant pour la sauvegarde')
    for r in rows:
        f=r['f']
        path=catalog.resolve('library',f['rel'])
        if not restore and not recovering:
            catalog.checked(f)
        if not restore and r['source'] and (r['encode'] or 'cover' in job['options']['ops']):
            catalog.checked(r['source'])
        if r['new']==r['old']:
            if not restore:
                m.require(m.digest(path)==r['old'],'Autre piste modifiée depuis la simulation')
            continue
        actual=m.digest(path)
        m.require(actual==r[before] or (recovering and actual==r[after]),
                  'Fichier modifié entre-temps. Aucun écrasement.')
        m.require(m.digest(incoming/r['file'])==r[after],'Sauvegarde ou préparation modifiée')
        if not recovering:
            rollback.mkdir(exist_ok=True)
            shutil.copy2(path,rollback/r['file'])
        m.require(m.digest(rollback/r['file'])==r[before],'Sauvegarde incomplète')
        paths.append((path,r,actual))
    write(journal,{'started':time.time()})
    done=[]
    try:
        for path,r,actual in paths:
            if actual!=r[after]:
                install(incoming/r['file'],path,r[after],r[before])
            done.append((path,r))
    except Exception:
        for path,r in reversed(done):
            install(rollback/r['file'],path,r[before],r[after])
        raise
    entry.update(status='restored' if restore else 'applied',note='')
    return rows


def publish_one(job,entry,restore=False):
    folder=root(job)/entry['id']
    if entry.get('rowsHash'):
        m.require(m.digest(folder/'rows.json')==entry['rowsHash'],'Aperçu audio modifié.')
    if not entry.get('moves'):
        return publish_audio(job,entry,restore)
    import batch_folders
    m.require(m.digest(folder/'folders.json')==entry['folderHash'],'Aperçu des dossiers modifié.')
    plan=load(folder/'folders.json')
    rows=load(folder/'rows.json')
    changed={r['f']['id']:r['new'] for r in rows if r['old']!=r['new']}
    # The folder engine has its own durable per-rename journal. Repeat an
    # interrupted call, never reinstall audio at a potentially moved path.
    marker=folder/('undo-paths.json' if restore else 'paths.json')
    step=load(marker,{})
    if restore:
        if not step:
            for r in rows:
                if r['f']['id'] in changed:
                    m.require(m.digest(folder/'backups'/r['file'])==r['old'],'Sauvegarde modifiée.')
            pairs=batch_folders.restore(plan,folder)
            write(marker,dict(done=True,pairs=relative_pairs(pairs)))
        if changed:
            publish_audio(job,entry,True)
    elif not step.get('done'):
        if not step:
            if not (folder/'apply.json').exists():
                batch_folders.validate(plan)
            if changed:
                publish_audio(job,entry)
            write(marker,dict(done=False))
        pairs=batch_folders.apply(plan,folder,changed)
        write(marker,dict(done=True,pairs=relative_pairs(pairs)))
    entry.update(status='restored' if restore else 'applied',note='',pathPairs=load(marker)['pairs'])
    return rows


def relative_pairs(pairs):
    def rel(p):
        p=Path(p)
        return str(p.relative_to(m.LIBRARY) if p.is_absolute() else p)
    return [[rel(a),rel(b)] for a,b in pairs]


def commit_changes(job,rows,ledger,entry):
    restore=job['phase']=='restore'
    pairs=entry.pop('pathPairs',[])
    moved={src for src,dst in pairs}
    destinations={dst for src,dst in pairs}
    def relocate():
        transfers={}
        for src,dst in pairs:
            old,new=[catalog.key('library/'+p) for p in (src,dst)]
            if old in ledger:
                transfers[new]=ledger.pop(old)
        ledger.update(transfers)
    if restore:
        relocate()
    for r in rows:
        f=r['f']
        if restore:
            ledger.pop(f['id'],None)
        else:
            ledger[f['id']]=dict(done=[audio.profile(job['options']),r['new'],r['source'] and r['source']['stamp']],
                                audio=r['audio'],encoded=[audio.PROFILE,m.KBPS] if r['encode'] else r['previous'])
        if r['old']!=r['new'] and f['rel'] not in moved|destinations:
            job['notifications'].append(f['rel'])
    if not restore:
        relocate()
    job.setdefault('relocations',[]).extend(pairs)
    if entry.get('moves'):
        job['reindex']=True
    write(base()/'ledger.json',ledger)


def notify(job):
    pairs=job.get('relocations',[])
    if not (job['notifications'] or pairs or job.get('reindex')):
        return
    if job['options'].get('singleOpus') or audio.ALIGN_OPS.intersection(job['options']['ops']):
        lib.refresh_tags([('library',p,p) for p in dict.fromkeys(job['notifications'])])
    else:
        lib.refresh()
    if jelly.enabled():
        for kind,names in [('Deleted',[a for a,b in pairs]),('Created',[b for a,b in pairs]),
                           ('Modified',job['notifications'])]:
            if names and kind not in job.get('notified',[]):
                jelly.notify([catalog.resolve('library',p) for p in dict.fromkeys(names)],kind)
                job.setdefault('notified',[]).append(kind)
                save(job)
        job['notice']='Jellyfin · '+('En attente' if jelly.status()['pending'] else 'Notification acceptée')
        if pairs:
            try:
                job['notice']='Jellyfin · '+jelly.request_music_scan()
            except OSError:
                job['notice']='Jellyfin · demande impossible, relance une analyse musicale'
    else:
        job['notice']='Notifications Jellyfin désactivées'
    job.update(notifications=[],relocations=[],reindex=False,notified=[])


def eligible(phase,entry):
    return phase=='simulate' or entry['status']==('ready' if phase=='apply' else 'applied')


def process(job,i,album,ledger):
    local.index=i
    entry=job['entries'][i].copy()
    rows=None
    try:
        if job['phase']=='simulate':
            simulate_one(job,entry,album,ledger)
        else:
            progress('Restauration' if job['phase']=='restore' else 'Application')
            rows=publish_one(job,entry,job['phase']=='restore')
    except Exception as exc:
        folder=root(job)/entry['id']
        if entry.get('moves') and ((job['phase']=='apply' and
            ((folder/'paths.json').exists() or entry['status']=='applied')) or
            (job['phase']=='restore' and (folder/'undo-paths.json').exists())):
            # Keep the original entry eligible. Its sub-journals drive resume.
            raise
        msg=str(exc)[:360]
        for name in ('ACOUSTID_KEY','SUPRABOX_PASSWORD','JELLYFIN_API_KEY','LIDARR_API_KEY'):
            if os.getenv(name):
                msg=msg.replace(os.environ[name],'***')
        entry['note']=msg
        if job['phase']!='restore':
            entry['status']='error'
    return entry,rows,time.monotonic()


def parallel(job,albums,ledger):
    global rate
    phase=job['phase']
    finished=completed(job)
    pending=[]
    paths=set()
    for i,entry in enumerate(job['entries']):
        if i in finished:
            continue
        if not eligible(phase,entry) or (phase=='restore' and job.get('restoreIds') and entry['id'] not in job['restoreIds']):
            finished.add(i)
            continue
        album=albums[entry['id']]
        if phase!='simulate':
            for f in album['files']:
                if f['root']=='library' and f['codec']=='Opus':
                    m.require(f['rel'] not in paths,'Piste commune à plusieurs albums.')
                    paths.add(f['rel'])
        pending.append(i)
    def checkpoint():
        job.update(finished=sorted(finished),cursor=len(finished))
        save(job)
    with guard:
        checkpoint()
    futures={}
    with ThreadPoolExecutor(max_workers=capacity,thread_name_prefix='album') as pool:
        while pending or futures:
            while pending and len(futures)<capacity and not pause.is_set():
                i=pending[0]
                entry=job['entries'][i]
                album=albums[entry['id']]
                budget=simulation_budget(job,album) if phase=='simulate' else max(entry.get('before',0),entry.get('after',0))
                # Defer the next album if simultaneous staging could fill /state.
                reserved=sum(x['budget'] for x in inflight.values())
                if shutil.disk_usage(m.bulk()).free<=reserved+budget+64*1024**2:
                    if futures:
                        break
                    with guard:
                        job['note']=f'Espace insuffisant dans {m.bulk()}. Libère de la place puis reprends le lot.'
                    return
                with guard:
                    if pause.is_set():
                        break
                    pending.pop(0)
                    inflight[i]=dict(artist=entry['artist'],album=entry['album'],progress='Préparation',
                                     start=time.monotonic(),budget=budget)
                    futures[pool.submit(process,job,i,album,ledger)]=i
            if not futures:
                break
            for future in wait(futures,return_when=FIRST_COMPLETED).done:
                i=futures.pop(future)
                entry,rows,end=future.result()
                with guard:
                    if rows is not None:
                        commit_changes(job,rows,ledger,entry)
                    duration=end-inflight.pop(i)['start']
                    if entry['status']!='error' and duration>0:
                        sample=duration/max(1,entry['tracks'])
                        rate=sample if rate is None else .75*rate+.25*sample
                    job['entries'][i]=entry
                    finished.add(i)
                    checkpoint()
                if rows is not None:
                    shutil.rmtree(root(job)/entry['id']/'audio',ignore_errors=True)


def worker(job,initial=False):
    global running
    phase=job['phase']
    try:
        with lib.operations:
            if phase=='apply' and initial and (rules_changed(job) or
                    (lib.plan and not independent_opus(job,lib.plan))):
                # No writes yet. Restore the complete review, including unchecked albums.
                with guard:
                    for entry in job['entries']:
                        if entry['status']=='excluded':
                            entry['status']='ready'
                    job.update(status='review',phase='simulate',cursor=len(job['entries']))
                    job.pop('finished',None)
                    save(job)
                return
            if phase!='simulate':
                ids=job.get('restoreIds') if phase=='restore' else job.get('selectedIds')
                ids=ids or [e['id'] for e in job['entries'] if eligible(phase,e)]
                if not can_write(job,ids):
                    raise PermissionError()
            ledger=load(base()/'ledger.json',{})
            albums=load(root(job)/'input.json')
            parallel(job,albums,ledger)
            if phase=='simulate' and job['options'].get('directSingle') and job['cursor']==1:
                entry=job['entries'][0]
                ids=[entry['id']]
                with guard:
                    if entry['status']!='ready' or entry.get('encoded')!=1:
                        job.update(status='discarded',note=entry.get('note') or 'Aucune piste à modifier.')
                        save(job)
                        return
                    if (pause.is_set() or lib.plan or rules_changed(job) or not can_write(job,ids)
                            or m.KBPS!=job['kbps'] or not module_policy.batch_allowed(job['options'])):
                        job.update(status='review',note='Vérifie les réglages et les opérations en attente.')
                        save(job)
                        return
                    phase='apply'
                    job.update(status=phase,phase=phase,selectedIds=ids,cursor=0,finished=[])
                    save(job)
                parallel(job,albums,ledger)
            if phase!='simulate':
                notify(job)
            if job['cursor']<len(job['entries']):
                job['status']='paused'
            elif phase=='simulate':
                job['status']='review'
            else:
                job['status']='done'
                if phase=='apply':
                    job['backupTime']=time.time()
                for entry in job['entries']:
                    if entry['status']!='applied' and not (root(job)/entry['id']/'apply.json').exists():
                        shutil.rmtree(root(job)/entry['id']/'audio',ignore_errors=True)
            with guard:
                save(job)
    except Exception:
        logging.exception('Maintenance interrompue')
        job.update(status='paused',note='Interruption. Contrôle le stockage puis reprends le lot.')
        with guard:
            save(job)
    finally:
        with guard:
            inflight.clear()
            running=False
            progress('')


def writable():
    return m.TARGET=='direct' and os.access(m.LIBRARY,os.W_OK)


def check_selection(job,ids):
    destinations=set()
    for entry in job['entries']:
        if entry['id'] not in ids:
            continue
        for move in entry.get('moves',[]):
            key=(move['root'],Path(catalog.norm(move['dest'])))
            for root_name,path in destinations:
                if root_name==key[0]:
                    m.require(not (path.is_relative_to(key[1]) or key[1].is_relative_to(path)),
                              'Deux albums visent des dossiers en conflit. Réduis la sélection.')
            destinations.add(key)


def entry_writable(entry):
    if entry.get('changed') and not writable():
        return False
    return all(lib.writable('retag' if move['root']=='archive' else 'opus')
               for move in entry.get('moves',[]))


def can_write(job,ids):
    selected=set(ids)
    return all(entry_writable(entry) for entry in job['entries'] if entry['id'] in selected)


def independent_opus(job,preview):
    """Only a reviewed single-track repair and a new Opus album can coexist."""
    if not preview or not job or job.get('status')!='review' or job.get('phase')!='simulate':
        return False
    try:
        opts=job['options']
        if (preview['kind']!='opus' or not preview.get('verified') or preview['layout']!='single-archive'
                or not preview['items'] or opts['ops']!=['encode'] or not opts.get('singleOpus')
                or opts.get('organize') or lib.data.get('partial')):
            return False
        entry,=job['entries']
        if entry['status']!='ready' or entry.get('moves') or entry['id']==preview['album']:
            return False
        current=lib.albums[entry['id']]
        if trash.version(current)!=opts['version']:
            return False
        files=current['files']
        ids={f['id'] for f in files}
        if opts['singleOpus'] not in ids:
            return False
        folders={(f['root'],Path(f['rel']).parent) for f in files}
        for row in preview['items']:
            src=row['source']
            if (row['target'] is not None or src['id'] in ids or src['root']!='archive'
                    or ('archive',Path(src['rel']).parent) in folders
                    or ('library',Path(row['rel']).parent) in folders):
                return False
        return True
    except (KeyError,TypeError,ValueError):
        return False


def start(job,phase,resume=False):
    global active,running,capacity,rate
    ids=job.get('restoreIds') if phase=='restore' else None
    ids=ids or [e['id'] for e in job['entries'] if eligible(phase,e)]
    if phase!='simulate' and (not can_write(job,ids) or (lib.plan and not (phase=='apply' and independent_opus(job,lib.plan)))):
        abort(403)
    if phase=='simulate' and job['options'].get('ops') and m.KBPS!=job['kbps']:
        abort(409)
    if not resume:
        job.update(cursor=0,finished=[])
    job['pauseRequested']=False
    capacity=1 if phase!='simulate' and job['options'].get('organize') else settings()['MAINTENANCE_WORKERS']
    rate=None
    job.update(status=phase,phase=phase,note='')
    save(job)
    active=job
    pause.clear()
    running=True

    threading.Thread(target=worker,args=(job,not resume),daemon=True).start()


@bp.get('/maintenance')
def page():
    return current_app.send_static_file('maintenance.html')


def numbering_matches(job):
    """Offer the live approval only for applied entries in the latest numbering report."""
    if (not job or job['status']!='done' or job['phase']!='apply' or job.get('purgedAt')
            or job['options'].get('ops')!=['numbering'] or lib.data.get('partial')):
        return {}
    result={}
    for entry in job['entries']:
        aid=entry['id']
        a=lib.albums.get(aid)
        if (entry['status']=='applied' and entry.get('numberingOnly') and a and a.get('match')
                and a.get('audioVersion') and not a.get('positionIssue')
                and a['evidence']['state']=='ok' and a['evidence']['ok']==a['opus']==a['flac']==entry['tracks']):
            result[aid]=dict(version=a['audioVersion'],confirmed=a['audioConfirmed'],tracks=a['opus'])
    return result


def verify_numbering(job_id,aid,version):
    """Bind the final click to the applied files, including pre-upgrade reports."""
    m.require(active and active['id']==job_id and
              numbering_matches(active).get(aid,{}).get('version')==version and version,
              'Bilan périmé.')
    entry=next(e for e in active['entries'] if e['id']==aid)
    path=root(active)/aid/'rows.json'
    m.require(m.digest(path)==entry['rowsHash'],'Aperçu modifié.')
    rows=load(path)
    files={f['id']:f for f in lib.albums[aid]['files']}
    m.require(len(rows)==entry['tracks'] and set(files)=={r[k]['id'] for r in rows for k in ('f','source')},
              'Album modifié.')
    for row in rows:
        source=row['source']
        opus=files[row['f']['id']]
        m.require(source['stamp']==files[source['id']]['stamp'] and opus.get('row')==source['id']
                  and catalog.position(opus)==catalog.position(source) and opus.get('fp')==row['f'].get('fp')
                  and opus['release']==row['f']['release'],'Correspondance modifiée.')


@bp.get('/batch')
def status():
    with guard:
        if ticket:=request.args.get('single'):
            if not active or ticket!=active['id'] or not active['options'].get('directSingle'):
                return jsonify(status='expired')
            entry=active['entries'][0]
            return jsonify(status=active['status'],result=entry['status'],
                           progress=inflight.get(0,{}).get('progress',''),
                           note=active.get('note') or entry.get('note',''))
        if request.args.get('summary')=='1':
            job=None
            if active:
                job=dict(status=active['status'],cursor=active['cursor'],total=len(active['entries']))
            return jsonify(job=job,eta=eta(active),running=running,pausing=running and pause.is_set(),
                           active=len(inflight),workers=capacity if running else settings()['MAINTENANCE_WORKERS'])
        current=[{k:v[k] for k in ('artist','album','progress')} for v in inflight.values()]
        preview=lib.plan
        restorable=[]
        if active and active['status']=='done' and not active.get('purgedAt') and not preview and not running:
            restorable=[e['id'] for e in active['entries'] if e['status']=='applied'
                        and entry_writable(e)]
        stale=bool(active and active['phase']=='simulate' and active['status'] in ('review','paused')
                   and rules_changed(active))
        return jsonify(rulesChanged=stale,restorableIds=restorable,workers=capacity if running else settings()['MAINTENANCE_WORKERS'],
                       eta=eta(active),activeAlbums=current,resources=resources_monitor.sample(),
                       libraryPreview=lib.preview_info(preview),independentPreview=independent_opus(active,preview),
                       job=active,numberingMatches=numbering_matches(active),progress=message,pausing=running and pause.is_set(),running=running,
                       writable=(can_write(active,[e['id'] for e in active['entries'] if e['status']=='ready'])
                                 if active and active['status']=='review' and active['options'].get('organize')
                                 else writable()),free=shutil.disk_usage(m.bulk()).free,jelly=jelly.status(),
                       kbps=m.KBPS)


@bp.get('/batch/history')
def previous():
    return jsonify([dict(id=j['id'],created=j['created'],status=j['status'],ops=j['options']['ops'],
                         organize=j['options'].get('organize'),purged=bool(j.get('purgedAt')),applied=sum(e['status']=='applied' for e in j['entries']),
                         restored=sum(e['status']=='restored' for e in j['entries'])) for j in history()])


@bp.get('/batch/<batch_id>/<album_id>')
def report(batch_id,album_id):
    if not all(len(k)==32 and all(c in '0123456789abcdef' for c in k) for k in (batch_id,album_id)):
        abort(404)
    path=base()/batch_id/album_id/'rows.json'
    if not path.exists():
        abort(404)
    return jsonify([dict(title=r['f']['title'],file=r['f']['rel'],rate=r['rate'],newrate=r.get('newrate'),
                         reason=r['reason'],encode=r['encode'],changes=r['changes'],
                         source=r['source']['rel'] if r['source'] else None) for r in load(path)])


@bp.post('/batch/<action>')
def command(action):
    global active
    body=request.get_json()
    if not isinstance(body,dict):
        abort(400)
    with guard,lib.mutex:
        if action in ('resume','apply','select') and active and not module_policy.batch_allowed(active['options']):
            abort(403)
        if action=='pause' and running and active['status'] in PHASES and active['id']==body.get('id'):
            pause.set()
            active['pauseRequested']=True
            save(active)
            return '',202
        if running or lib.state['busy']:
            abort(409)
        pending=active and active['status'] in ('paused','review')
        direct=action=='recode'
        if direct:
            if not body.get('singleOpus') or body.get('confirmSingle')!=body['singleOpus']:
                abort(400)
            if not writable():
                return 'Bibliothèque en lecture seule.',400
            action='simulate'
        if action=='simulate' and pending:
            return jsonify(conflict='batch'),409
        if action=='simulate' and lib.plan:
            return jsonify(conflict='preview',preview=lib.preview_info(lib.plan)),409
        if action=='simulate':
            if not lib.albums:
                abort(409)
            ids=body.get('ids')
            ops=body.get('ops',[])
            if not isinstance(ops,list):
                abort(400)
            if not module_policy.batch_allowed(body):
                abort(403)
            organize=body.get('organize')
            if organize is not None:
                if not isinstance(organize,dict) or set(organize)!={'scope','kinds'}:
                    abort(400)
                scope,kinds=organize['scope'],organize['kinds']
                if (scope not in ('archive','library','both') or not isinstance(kinds,list) or not kinds
                        or not all(k in ('case','name','tree') for k in kinds) or len(set(kinds))!=len(kinds)):
                    abort(400)
            def available_album(k):
                a=lib.albums[k]
                return (ops and a['opus']) or (organize and
                       ((scope!='library' and a['flac']) or (scope!='archive' and a['opus'])))
            limits=preferences.bitrate_limits()
            threshold=limits['Opus']
            if 'bitrateLimits' in body and body['bitrateLimits']!=limits:
                abort(409)
            if 'encode' in ops and 'singleOpus' not in body and body.get('threshold',threshold)!=threshold:
                abort(409)
            if (not isinstance(ids,list) or not ids or not all(isinstance(k,str) and k in lib.albums and
                available_album(k) for k in ids) or len(set(ids))!=len(ids)
                or (not ops and not organize) or not all(isinstance(k,str) and k in audio.OPS for k in ops)
                or type(threshold)!=int or not 64<=threshold<=320):
                abort(400)
            if audio.ALIGN_OPS.intersection(ops) and (len(ops)!=1 or organize or lib.data.get('partial')):
                abort(400)
            if 'audioVersion' in body and (len(ids)!=1 or not audio.ALIGN_OPS.intersection(ops)
                    or not body['audioVersion'] or lib.albums[ids[0]].get('audioVersion')!=body['audioVersion']):
                abort(409)
            options=dict(ops=sorted(set(ops)),threshold=threshold,force=body.get('force') is True,
                         includeShort=body.get('includeShort') is True)
            if 'singleOpus' in body:
                fid=body['singleOpus']
                if (len(ids)!=1 or ops!=['encode'] or organize or lib.data.get('partial')
                        or not isinstance(fid,str) or not fid or body.get('version')!=trash.version(lib.albums[ids[0]])):
                    abort(409)
                try:
                    opus,master=audio.single_source(lib.albums[ids[0]],fid)
                except ValueError as exc:
                    return str(exc),400
                options.update(singleOpus=fid,version=body['version'],title=opus['title'],
                               oldSeconds=opus['seconds'],newSeconds=master['seconds'])
            if organize:
                options['organize']=organize
            if direct:
                options['directSingle']=True
            job=create(ids,options)
            start(job,'simulate')
            if direct:
                return jsonify(id=job['id']),202
        elif action=='restore' and not pending:
            job=next((j for j in history() if j['id']==body.get('id')),None)
            if not job or job['status']!='done' or job.get('purgedAt') or lib.plan:
                abort(409)
            if not module_policy.batch_allowed(job['options']):
                abort(403)
            available={e['id'] for e in job['entries'] if e['status']=='applied'}
            ids=body.get('ids',sorted(available))
            if not isinstance(ids,list) or not ids or not all(isinstance(k,str) and k in available for k in ids):
                abort(409)
            if len(set(ids))!=len(ids) or not can_write(job,ids):
                abort(409)
            job['restoreIds']=ids
            job.setdefault('backupTime',job['updated'])
            start(job,'restore')
        elif not pending or active['id']!=body.get('id'):
            abort(409)
        elif action=='resume' and active['status']=='paused':
            if active['phase']=='simulate' and rules_changed(active):
                abort(409)
            start(active,active['phase'],True)
        elif action=='discard' and active['phase']=='simulate':
            active['status']='discarded'
            save(active)
            for entry in active['entries']:
                shutil.rmtree(root(active)/entry['id'],ignore_errors=True)
        elif action in ('select','apply') and active['status']=='review':
            if action=='apply' and rules_changed(active):
                abort(409)
            chosen=body.get('ids')
            available={e['id'] for e in active['entries'] if e['status']=='ready'}
            if not isinstance(chosen,list) or (action=='apply' and not chosen) or not all(isinstance(k,str) and k in available for k in chosen):
                abort(400)
            if len(set(chosen))!=len(chosen):
                abort(400)
            try:
                check_selection(active,chosen)
            except ValueError as exc:
                return str(exc),409
            if action=='select':
                active['selectedIds']=chosen
                save(active)
                return '',204
            renumber=sorted(e['id'] for e in active['entries'] if e['id'] in chosen and e.get('eligibility')=='renumber')
            if renumber and body.get('confirmRenumber')!=renumber:
                return 'Confirme la renumérotation des Opus sélectionnés.',409
            single=active['options'].get('singleOpus')
            if single and (len(chosen)!=1 or body.get('confirmSingle')!=single):
                abort(409)
            if lib.plan and not independent_opus(active,lib.plan):
                return jsonify(conflict='preview',preview=lib.preview_info(lib.plan)),409
            if not can_write(active,chosen):
                abort(409)
            if active['options']['ops'] and active['kbps']!=m.KBPS:
                abort(409)
            active['selectedIds']=chosen
            for entry in active['entries']:
                if entry['status']=='ready' and entry['id'] not in chosen:
                    entry['status']='excluded'
            start(active,'apply')
        else:
            abort(409)
    return '',202
