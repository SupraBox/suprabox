"""Authenticated Flask endpoints. All maintenance runs serially with imports."""
import json
import logging
import os
import shutil
import threading
import time
import acoustic
import performance
import uuid
from pathlib import Path
from flask import g,Blueprint,abort,jsonify,request,current_app,Response,send_file
import catalog
import trash
import community
import maintenance
import jelly
import pipeline as m
import insights
import unified_catalog

bp=Blueprint('collection',__name__)
operations=threading.Lock()
source_restored=None
mutex=threading.Lock()
data=dict(time=0,files={},errors=[])
albums={}
_pair_scores={}
plan=None
state=dict(busy=False,message='',error='',revision=0)


# Only the holder of operations publishes a snapshot. Readers never wait on that lock.
_simulation = None


def simulation_step(label, done=0, total=0):
    global _simulation
    ticket = request.headers.get('X-Simulation')
    if ticket:
        _simulation = (ticket, dict(label=label, done=done, total=total))


def end_simulation():
    global _simulation
    _simulation = None


@bp.get('/simulation/progress')
def simulation_progress():
    snapshot = _simulation
    ticket = request.headers.get('X-Simulation')
    return jsonify(snapshot[1] if snapshot and snapshot[0] == ticket else {}), 200, {'Cache-Control':'no-store'}


_clock=threading.local()


def progress(message):
    if getattr(_clock,'active',False):
        label=message.split(' · ')[0]
        now=time.monotonic()
        if label!=_clock.label:
            if _clock.label:
                _clock.steps.append((_clock.label,round(now-_clock.since,3)))
            _clock.label,_clock.since=label,now
            state.update(steps=list(_clock.steps),phaseStart=time.time())
    state.update(message=message)


_warm_lock=threading.Lock()
_warm_next=None
_warm_thread=None


def _warm_covers():
    global _warm_next,_warm_thread
    while True:
        with _warm_lock:
            if _warm_next is None:
                _warm_thread=None
                return
            snapshot,groups,root=_warm_next
            _warm_next=None
        for album in groups.values():
            if snapshot is not data or root!=m.STATE:
                break
            f=snapshot['files'].get(album.get('cover'))
            if f:
                try:
                    catalog.cached_thumbnail(f)
                except Exception:
                    # Missing, unreadable or concurrently moved artwork is optional.
                    continue


def _preheat():
    """Coalesce updates. The index writer never waits for a decode or DB lock."""
    global _warm_next,_warm_thread
    with _warm_lock:
        _warm_next=(data,albums,m.STATE)
        if _warm_thread is not None:
            return
        _warm_thread=worker=threading.Thread(target=_warm_covers,name='cover-preheat',daemon=True)
    # A synchronous executor must be able to acquire the queue lock too.
    try:
        worker.start()
    except RuntimeError:
        with _warm_lock:
            if _warm_thread is worker:
                _warm_thread=None
                _warm_next=None
        logging.warning('Préchauffage des pochettes indisponible')


def refresh_quality(limits):
    # Reuse the index without rescanning, regrouping or recalculating fingerprints.
    for album in albums.values():
        album.update(catalog.classify(album['files'],limits))
    state['revision']+=1


def refresh():
    _install(catalog.scan(data['files'],progress,save=False))
    state.update(indexing='')


def _install(new, moved=None):
    global data,albums,_pair_scores
    def phase(label):
        if moved is not None:
            progress(label)
    phase('Regroupement des albums')
    with catalog.reuse_pairs(_pair_scores if moved is not None else {}) as scores:
        grouped=catalog.groups(new['files'].values())
        phase('Mise à jour des identifiants')
        unified_catalog.build(new,grouped,data,moved)
    phase('Enregistrement de l’index')
    catalog.persist(new)
    data,albums,_pair_scores=new,grouped,scores
    phase('Statistiques de la bibliothèque')
    insights.record(data,albums)
    state.update(revision=state['revision']+1)
    _preheat()


def refresh_tags(changes,verified=None):
    """Update committed (root, old relative path, new relative path) under operations."""
    try:
        roots=catalog.ROOTS()
        removed=[roots[root]/old for root,old,new in changes if old!=new]
        paths=[roots[root]/new for root,old,new in changes]
        progress(f'Actualisation des tags · {len(paths)} fichiers')
        new=catalog.imported(data,paths,removed)
        changed=set()
        progress('Contrôle des empreintes en cache')
        for root,old,dest in changes:
            previous=data['files'].get(catalog.key(root+'/'+old))
            key=catalog.key(root+'/'+dest)
            row=new['files'].get(key)
            m.require(row is not None,'Fichier corrigé inaccessible.')
            if previous and old!=dest:
                new['files'][key]=dict(row,added=previous.get('added',row['added']))
            # Only a verified tag-only installation can reuse the previous fingerprint.
            proof=(verified or {}).get((root,dest))
            if (old==dest and previous and (previous.get('fp') or '').startswith(acoustic.VERSION+'-')
                    and proof==(previous['stamp'],row['stamp'])
                    and acoustic.cache(previous['fp']).is_file()):
                new['files'][key]=dict(row,fp=previous['fp'])
            changed.add(key)
        # Recheck the edited streams against the local fingerprint cache.
        # Leave unrelated imports to their own background worker.
        pending=new['pending']
        new['pending']=[key for key in pending if key in changed and not new['files'][key].get('fp')]
        new=catalog.complete(new,lambda i,n:progress(f'Vérification des pistes modifiées · {i}/{n}'))
        new['pending']=[key for key in pending if key not in changed]
        moved={catalog.key(root+'/'+dest):catalog.key(root+'/'+old)
               for root,old,dest in changes}
        _install(new,moved)
    except Exception:
        logging.exception('Actualisation ciblée impossible, reprise par indexation complète')
        refresh()


def _finish_import():
    # A full scan or newer publication may have replaced the snapshot while
    # waiting for the worker. Always read the current pending list under lock.
    with operations:
        if not data.get('pending'):
            return
        try:
            def report(i,total):
                state.update(indexing=f'Empreintes en arrière-plan · {i} / {total}')
            _install(catalog.complete(data,report))
        except Exception:
            state.update(error='Empreintes interrompues. Actualise l’index.')
            logging.exception('Empreintes après import')
        finally:
            state.update(indexing='')


def _resume():
    if data.get('pending'):
        state.update(indexing='Empreintes en attente · '+str(len(data['pending']))+' fichiers')
        threading.Thread(target=_finish_import,daemon=True).start()


def imported(master,dest,removed=()):
    """Called under operations by the import worker, after verified publication."""
    state.update(indexing='Indexation de l’album publié')
    removed=[Path(p) for p in removed]
    created=[]
    try:
        created=sorted([*dest.glob('*.opus'),*dest.glob('*.mp3')]) if dest else []
        paths=sorted(master.glob('*.flac'))+created
        _install(catalog.imported(data,paths,removed))
        try:
            import discovery
            roots=catalog.ROOTS()
            ids={catalog.key(root+'/'+str(path.relative_to(base)))
                 for path in paths for root,base in roots.items() if path.is_relative_to(base)}
            discovery.imported(data['files'][fid] for fid in ids if fid in data['files'])
        except Exception:
            logging.exception('Actualisation des listes de découverte')
        state.update(indexing='')
        _resume()
    except Exception:
        logging.exception('Indexation après publication')
        state.update(indexing='',error='Actualisation à relancer après publication')
    deleted=[p for p in removed if p.is_relative_to(m.LIBRARY) and not p.exists()]
    for paths,kind in ((deleted,'Deleted'),(created,'Created')):
        if paths:
            notify_changes(paths,kind)


def notify_changes(paths,kind):
    """Send Jellyfin updates without invalidating a targeted index update."""
    try:
        jelly.notify(paths,kind)
    except Exception:
        state.update(error='Enregistrement de la notification impossible')


def sent(paths,kind):
    notify_changes(paths,kind)
    if data['time']:
        try:
            refresh()
        except Exception:
            state.update(error='Actualisation à relancer après publication')
        progress('')


def execute(action,id,choice):
    global plan
    started=time.monotonic()
    timed_plan=(plan or {}) if action=='publish' else {}
    timed_album=albums.get(timed_plan.get('album',id),{})
    _clock.active=action in ('retag','retag-both','retag-opus','publish')
    _clock.steps=[]
    _clock.label=''
    state.update(steps=[],phaseStart=None)
    try:
        with operations:
            if action in ('remove','recover'):
                if action=='recover' and 'source' in trash.read_job(id):
                    trash.restore(id,progress,source_restored)
                    progress('Source restaurée dans Traitement → Écartés')
                    return
                if action=='remove' and choice.get('duplicate'):
                    import duplicates
                    edition,kept=duplicates.removal(albums,choice['duplicate'],choice['side'])
                    m.require(edition['id']==id and choice['files']==[f['id'] for f in edition['files']],
                              'Sélection modifiée.')
                    for f in kept['files']:
                        catalog.checked(f)
                try:
                    paths=(trash.put(albums[id],choice,progress) if action=='remove' else trash.restore(id,progress))
                except Exception:
                    refresh()
                    raise
                if action=='remove' and choice.get('duplicate'):
                    removed=[catalog.resolve(f['root'],f['rel']) for f in edition['files']]
                    try:
                        _install(catalog.imported(data,[],removed))
                    except Exception:
                        refresh()
                    if paths:
                        notify_changes(paths,'Deleted')
                elif paths:
                    sent(paths,'Deleted' if action=='remove' else 'Created')
                else:
                    refresh()
                progress('Fichiers placés dans la corbeille' if action=='remove' else 'Fichiers restaurés')
            elif action=='scan':
                refresh()
                progress('Index à jour')
            elif action=='retry':
                jelly.retry()
                progress('Nouvelle tentative terminée')
            elif action in ('retag','retag-opus','retag-both','opus'):
                if action=='retag' and isinstance(choice,dict):
                    album=albums[id]
                    m.require(not data.get('partial') and choice['version']==trash.version(album),
                              'Album modifié. Rouvre la fiche.')
                    plan=maintenance.stage(album,action,choice['release'],progress,from_opus=True)
                elif action=='opus' and isinstance(choice,dict):
                    plan=maintenance.stage(albums[id],action,choice,progress,index=data)
                else:
                    plan=maintenance.stage(albums[id],action,choice,progress)
                timed_plan=plan
                progress('Aperçu prêt')
            elif action=='cancel':
                shutil.rmtree(m.bulk()/'preview')
                plan=None
                progress('Préparation écartée')
            elif action=='publish':
                job=plan
                paths=(maintenance.publish(job,album=albums.get(job['album']),index=data)
                       if job.get('separate') or job.get('replacement') else maintenance.publish(job,progress=progress))
                plan=None
                if job['kind']=='opus':
                    sent(paths,'Modified' if job['items'][0]['target'] else 'Created')
                else:
                    edited=[r for r in job['items'] if not r.get('unchanged')]
                    if not edited:
                        progress('Tags déjà à jour')
                        return
                    if paths and job['kind'] in ('retag-opus','retag-both'):
                        notify_changes(paths,'Modified')
                    proofs={(r['target']['root'],r['rel']):(r['target']['stamp'],r.get('installed')) for r in edited}
                    refresh_tags([(r['target']['root'],r['target']['rel'],r['rel']) for r in edited],proofs)
                    if job.get('opusReferences') or any(r.get('differential') for r in edited):
                        progress('Tags FLAC appliqués · sauvegarde dans Stockage')
                        return
                    if job['kind']=='retag-both':
                        progress('Édition commune appliquée · sauvegarde dans Stockage')
                        return
                progress('Publication terminée'+(' · sauvegarde dans '+str(m.bulk())+'/backups/'+id if job['items'][0]['target'] else ''))
    except Exception as e:
        msg=str(e)
        for k in ('ACOUSTID_KEY','SUPRABOX_PASSWORD','JELLYFIN_API_KEY','LIDARR_API_KEY'):
            if os.getenv(k):
                msg=msg.replace(os.environ[k],'***')
        state.update(error=msg[:500] or 'Échec du traitement',message='')
    finally:
        if _clock.active:
            if _clock.label and (state['error'] or not _clock.steps):
                _clock.steps.append((_clock.label,round(time.monotonic()-_clock.since,2)))
            state.update(steps=_clock.steps,phaseStart=None)
            _clock.active=False
            try:
                performance.record_retag(action,timed_album,timed_plan,_clock.steps,
                                         time.monotonic()-started,state.get('error'))
            except Exception:
                logging.exception('Historique des durées indisponible')
        state.update(busy=False)


def start(action,id='',choice=None):
    with mutex:
        if state['busy']:
            abort(409)
        if action in ('remove','recover'):
            import batch
            if plan or batch.running or (batch.active and batch.active['status'] in ('paused','review')):
                abort(409)
            if not isinstance(choice,dict) or choice.get('confirm') is not True:
                abort(400)
            try:
                if action=='remove':
                    if not isinstance(choice.get('files'),list):
                        abort(400)
                    rows=trash.selected(albums[id],choice)
                else:
                    rows=trash.read_job(id)['rows']
            except (KeyError,ValueError,FileNotFoundError):
                abort(409)
            if any(not (os.access(m.INBOX,os.W_OK) if f['root']=='inbox' else writable('retag' if f['root']=='archive' else 'opus')) for f in rows):
                abort(403)
        if action in ('retag','retag-opus','retag-both','opus','publish'):
            import batch
            if batch.running or (batch.active and batch.active['status'] in ('paused','review')
                                 and not (action=='publish' and batch.independent_opus(batch.active,plan))):
                abort(Response(json.dumps(dict(conflict='batch')),status=409,mimetype='application/json'))
        if action=='retag-both' and not choice:
            abort(400)
        if action in ('retag','retag-opus','retag-both','opus') and (plan or id not in albums):
            abort(409)
        if action in ('cancel','publish'):
            if not plan or id!=plan['id']:
                abort(409)
            if action=='publish' and not writable(plan['kind']):
                abort(403)
        if action not in ('remove','recover','scan','retry','retag','retag-opus','retag-both','opus','cancel','publish'):
            abort(404)
        state.update(busy=True,error='',steps=[],phaseStart=None,message='En attente du traitement en cours')
        threading.Thread(target=execute,args=(action,id,choice),daemon=True).start()


def init():
    global data,albums,plan,_pair_scores
    index=m.STATE/'catalog.json'
    if index.exists():
        cached=json.loads(index.read_text())
        if cached.get('layout')=='single-archive':
            with catalog.reuse_pairs({}) as scores:
                grouped=catalog.groups(cached['files'].values())
                new=dict(cached)
                unified_catalog.build(new,grouped,cached)
            if new!=cached:
                catalog.persist(new)
            data,albums,_pair_scores=new,grouped,scores
            insights.record(data,albums)
            _preheat()
            _resume()
        else:
            progress('Dossier des archives modifié. Actualise l’index.')
    preview=m.bulk()/'preview'/'plan.json'
    if preview.exists():
        plan=json.loads(preview.read_text())
        if plan.get('layout')!='single-archive':
            progress('Ancienne préparation à télécharger ou écarter avant de la relancer.')


def writable(kind):
    if plan and plan.get('layout')!='single-archive':
        return False
    if kind=='retag-both':
        return writable('retag') and writable('retag-opus')
    if kind=='retag':
        return os.access(m.ARCHIVE,os.W_OK)
    return m.TARGET=='direct' and os.access(m.LIBRARY,os.W_OK)


@bp.get('/library')
def home():
    return current_app.send_static_file('library.html')


@bp.get('/collection')
def collection():
    import preferences
    counts={root:0 for root in catalog.ROOTS()}
    for f in data['files'].values():
        if f['codec']=='FLAC' and f['root'] in counts:
            counts[f['root']]+=1
    fid=request.args.get('locate')
    lookup={}
    if request.args.get('alignment')=='1' and getattr(g,'access_user',{}).get('role')=='admin':
        from batch_audio import harmonization
        lookup['alignment']={a['id']:harmonization(a) for a in albums.values()
                             if a.get('match') or (a.get('evidence') or {}).get('titleMismatches')}
    if fid:
        lookup['located']=unified_catalog.locate(albums,data,fid)
    return jsonify(**lookup,bitrateLimits=preferences.bitrate_limits(),partial=data.get('partial',False),sources=counts,albums=[dict({k:v for k,v in a.items() if k!='files'},community=community.details(a)) for a in albums.values()],
                   errors=data['errors'][:100],count=len(data['errors']),files=len(data['files']),time=data['time'])


def preview_info(pending):
    if not pending:
        return None
    album=albums.get(pending.get('album'),{})
    items=pending.get('items',[])
    return dict(id=pending['id'],artist=album.get('artist',''),name=pending.get('name',''),
                kind=pending.get('kind',''),album=pending.get('album'),
                count=len(items),size=sum(r.get('size',0) for r in items))


@bp.get('/collection/state')
def status():
    pending=plan
    info=preview_info(pending)
    return jsonify(**state,phaseSeconds=round(max(0,time.time()-(state.get('phaseStart') or time.time())),1),previewInfo=info,trashDays=trash.days,trashRevision=trash.revision,community=community.status(),jelly=jelly.status(),kbps=m.KBPS,preview=pending and pending['id'],
                   writeOpus=writable('opus'),writeFlac=writable('retag'))


@bp.get('/collection/links/<id>')
def external(id):
    import external_links
    item=albums.get(id)
    if not item:
        abort(404)
    return external_links.describe(item)


@bp.post('/collection/links')
def external_preferences():
    import external_links
    return jsonify(order=external_links.preferences())


@bp.get('/collection/album/<id>')
def album(id):
    if id not in albums:
        id=unified_catalog.locate(albums,data,id)
    if id not in albums:
        abort(404)
    item=albums[id]
    from source_selection import Sources
    index=data['files']
    # The local library is shared by all authenticated members. Unlike a
    # Jellyfin playlist, this endpoint never uses a discovery profile.
    sources=Sources.for_files(index,(f['id'] for f in item['files']))
    decisions=sources.album_choices(f['id'] for f in item['files'])
    import batch_audio
    recode={}
    replacement=maintenance.replacement_spec(item,data)
    if not data.get('partial') and (item.get('exact') or replacement) and item.get('flac') and item.get('opus'):
        for f in item['files']:
            if f['codec']=='Opus':
                try:
                    _,source=batch_audio.single_source(item,f['id'])
                    recode[f['id']]=source['id']
                except ValueError:
                    pass
    occurrences=unified_catalog.detail(item,decisions) if 'referenceEditionId' in item else []
    opus_reference=None if data.get('partial') else maintenance.opus_reference(item)
    from listen_history import album_plays
    personal = album_plays(item['files'],index)
    response = jsonify(dict(item,personalPlays=personal,replaceOpus=replacement,separateOpus=maintenance.separate_options(item,data),opusReference=opus_reference,occurrences=occurrences,sourceChoices=decisions,recode=recode,version=trash.version(item),community=community.details(item,True)))
    response.cache_control.no_store = True
    response.cache_control.private = True
    return response


@bp.get('/collection/trash')
def deleted():
    return jsonify(trash.summary())


@bp.post('/collection/trash/empty')
def empty_trash():
    body=request.get_json(silent=True)
    if not isinstance(body,dict) or body.get('confirm') is not True or not isinstance(body.get('entries'),dict):
        abort(400)
    with mutex:
        if state['busy'] or not operations.acquire(blocking=False):
            abort(409)
    try:
        trash.empty(body['entries'])
    except ValueError as exc:
        return str(exc),400
    except (OSError,KeyError,TypeError,IndexError):
        return 'Vidage interrompu. Vérifie les lots restants et les droits sur /state.',400
    finally:
        operations.release()
    return '',204


@bp.post('/collection/community')
def community_action():
    return community.action(albums)


@bp.get('/collection/preview')
def preview():
    import batch
    pending=plan
    if not pending:
        abort(404)
    job=batch.active
    blocked=bool(batch.running or (job and job['status'] in ('paused','review') and not batch.independent_opus(job,pending)))
    return jsonify(dict(pending,artist=preview_info(pending)['artist'],batchPending=blocked))


@bp.get('/collection/output/<id>/<int:index>')
def output(id,index):
    if not plan or id!=plan['id'] or index>=len(plan['items']):
        abort(404)
    row=plan['items'][index]
    return send_file(m.bulk()/'preview'/row['file'],as_attachment=True,download_name=m.Path(row['rel']).name)


@bp.get('/collection/<kind>/<id>')
def file(kind,id):
    f=data['files'].get(id)
    if not f:
        abort(404)
    try:
        if kind=='cover':
            jpeg,etag=catalog.cached_thumbnail(f)
            if data['files'].get(id) is not f:
                abort(409)
            response=Response(jpeg,mimetype='image/jpeg')
            response.set_etag(etag)
            response.headers['Cache-Control']='private, no-cache, must-revalidate'
            response.vary.add('Cookie')
            return response.make_conditional(request)
        if kind=='tags':
            import performance
            with performance.measure('disk'):
                tags=catalog.tags(catalog.checked(f))
            return jsonify(tags)
    except Exception:
        abort(409)
    abort(404)


@bp.post('/collection/confirm-audio/<aid>')
def confirm_audio(aid):
    import batch
    body=request.get_json()
    if not isinstance(body,dict) or body.get('confirm') is not True or type(body.get('enable'))!=bool:
        abort(400)
    with batch.guard,mutex:
        if (state['busy'] or plan or batch.running or (batch.active and batch.active['status'] in ('paused','review'))
                or aid not in albums or not operations.acquire(blocking=False)):
            abort(409)
        try:
            a=albums[aid]
            if 'numberingJob' in body:
                if not body['enable']:
                    abort(400)
                batch.verify_numbering(body['numberingJob'],aid,body.get('version'))
            catalog.approve(a,body.get('version'),body['enable'])
            albums[aid]=dict(a,audioConfirmed=body['enable'],issue='' if body['enable'] else catalog.PAIR_WARNING)
            state['revision']+=1
        except (ValueError,OSError):
            abort(409)
        finally:
            operations.release()
    return '',204


@bp.post('/collection/<action>/<id>')
def action(action,id):
    if action in ('remove','recover'):
        payload=request.get_json()
        if isinstance(payload,dict) and 'duplicate' in payload:
            abort(400)
        start(action,id,payload)
        return '',202
    choice=request.form.get('release','').strip().split('?')[0].rstrip('/')
    if choice:
        choice=catalog.mbid(choice.removeprefix('https://musicbrainz.org/release/'))
        if not choice:
            return 'Identifiant de parution incorrect',400
    if action=='retag' and 'opusVersion' in request.form:
        choice=dict(release=choice,version=request.form['opusVersion'])
    if action=='opus' and 'editionVersion' in request.form:
        if not choice:
            abort(400)
        choice=dict(release=choice,version=request.form['editionVersion'],replace=request.form.get('replace')=='1')
    start(action,id,choice or None)
    return '',202
