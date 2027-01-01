"""Private rolling playlists. Never create a remote target from a schedule."""
import http.client
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from flask import abort, current_app, g, jsonify, request
import accounts
import module_policy
import jelly_config
import library_ui
import listen_history
import personal_access
import playlist_session
import playlist_sync as sync
import playlist_ui as ui

lock = threading.Lock()
DAY = 86400


def summaries(drafts):
    visible = {d['draftId'] for d in drafts}
    result = {}
    with ui.database() as (db,actor):
        for key,body in db.execute('SELECT id,spec FROM rotations WHERE actor=?',(actor,)):
            if key in visible:
                job = json.loads(body)
                result[key] = {k:job[k] for k in ('days','count','rate','recent','last','next','status')}
                result[key]['remote'] = bool(job.get('link'))
                result[key]['untilUnlinked'] = bool(job.get('device'))
                if job.get('expires'):
                    result[key]['expires'] = job['expires']
        for key,rev,created in db.execute('SELECT id,rev,created FROM generations WHERE actor=? ORDER BY rowid DESC',(actor,)):
            if key in visible:
                result.setdefault(key,{}).setdefault('history',[]).append(dict(revision=rev,created=created))
    return result


def recent_ids(actor,days):
    if not days:
        return set()
    with listen_history.database() as db:
        if 'history' not in listen_history.settings(db,actor):
            raise ValueError('Active l’historique dans Mes écoutes ou choisis zéro jour.')
        files = library_ui.data['files']
        return {fid for fid,stamp in db.execute(
            'SELECT file,stamp FROM listens WHERE owner=? AND qualified=1 AND started>=?',
            (actor,time.time()-days*DAY)) if fid in files and stamp==json.dumps(files[fid].get('stamp'))}


def configure(body,key,rev,draft,actor):
    job = {}
    for field,low,high in [('count',1,150),('rate',0,100),('recent',0,365)]:
        value = body.get(field)
        if type(value)!=int or not low<=value<=high:
            raise ValueError('Paramètre de rotation invalide.')
        job[field] = value
    days = body.get('days')
    if type(days)!=int or days not in (1,7) or len(draft['profileIds'])!=1:
        raise ValueError('Choisis une fréquence et un seul profil.')
    recent_ids(actor,job['recent'])
    job.update(days=days,rev=rev,last=None,next=int(time.time())+days*DAY,status='Programmée')
    if body.get('remote') is True:
        if body.get('confirm') is not True or current_app.config.get('READ_ONLY'):
            abort(403)
        api = sync.session_api()
        sync.require(api.writable,'unsupported')
        sync.require(body.get('owner',api.actor)==api.actor,'owner')
        sync.require(draft['profileIds'] in (['local'],[api.actor]),'owner')
        if body.get('untilUnlinked') is True:
            saved = playlist_session.has_owner(actor,api.actor)
            sync.require(saved and 'sealed' in saved and saved['deviceId']==api.device,'owner')
            job['device']=api.device
        spec=dict(owner=api.actor,draftId=key,revision=rev)
        link_id=sync.binding(api,spec)
        with sync.lock:
            db=sync.load(actor)
            link=db['links'].get(link_id)
            if link is None and body.get('createPrivate') is True:
                # Creation already verified the full private snapshot and track order.
                link=sync.create_for_rotation(api,db,actor,spec,draft)
                base=link['baseline']
            else:
                sync.require(link and 'pending' not in link,'verification-required')
                base=link.get('baseline')
                sync.require(base and base['owner']==api.actor and
                             link['scope']==sync.consent_key(link_id,spec,draft),'baseline')
                try:
                    sync.require(sync.read_target(api,base['playlist'])==base,'baseline')
                except (ValueError,TypeError,KeyError,AttributeError):
                    raise sync.Blocked('baseline') from None
        job.update(link=link_id,target=base['playlist'],owner=api.actor,server=api.server,
                   revocation=link.get('rotationRevocation'),expires=None if job.get('device') else int(time.time())+30*DAY)
    return job


def publish(actor,key,draft,job):
    """Only update a verified, already bound playlist with an active owner session."""
    sync.require(jelly_config.enabled(),'jellyfin-disabled')
    if current_app.config.get('READ_ONLY') or (not job.get('device') and job['expires']<=time.time()):
        raise sync.Blocked('expired')
    entry = playlist_session.scheduled_owner(actor,job['owner'])
    if entry is None:
        return 'En attente de Quick Connect'
    if job.get('device'):
        sync.require('sealed' in entry and entry['deviceId']==job['device'],'revoked')
    sync.require(draft['profileIds'] in (['local'],[job['owner']]),'owner')
    api = sync.Transport(playlist_session.connection(),entry)
    sync.require(sync.binding(api,dict(owner=job['owner'],draftId=key))==job['link'],'binding')
    sync.require(api.writable and api.actor==job['owner'] and api.server==job['server'],'identity')
    with sync.lock:
        state = sync.load(actor)
        link = state['links'].get(job['link'],{})
        sync.require(link.get('rotationRevocation')==job['revocation'],'revoked')
        base = link.get('baseline')
        sync.require(base and base['playlist']==job['target'] and base['owner']==api.actor,'target')
        scope = sync.consent_key(job['link'],draft,draft)
        if 'pending' in link:
            # Lost acknowledgement or restart between durable intent and read-back.
            # Only reconcile this generation, never repeat an uncertain POST.
            pending = link['pending']
            sync.require(pending.get('target')==job['target'] and pending.get('scope')==scope,'conflict')
            sync.reconcile(state,link,api,actor)
            return 'Synchronisée avec Jellyfin'
        plan = sync.planner.preview(draft,get=api.get,files=library_ui.data['files'],
            root=os.getenv('JELLYFIN_MUSIC_PATH','/data/music'),owner=api.actor,actor=api.actor,
            allowed=api.allowed,consents={api.actor:draft['profileIds']},capabilities=sync.CAPS,baseline=base)
        sync.require(plan['action'] in ('update','unchanged') and plan['before']==base,'conflict')
        if plan['action']=='update':
            sync.require(sync.read_target(api,job['target'])==base,'changed')
            sync.require(playlist_session.still_active(entry) and enabled(actor),'expired')
            link['backup'] = dict(snapshot=base,scope=link['scope'],profiles=link['profiles'])
            link['pending'] = dict(target=job['target'],proposed=plan['proposed'],
                scope=scope,profiles=draft['profileIds'])
            def authorize():
                # Transport has completed its final /Users/Me probe. Failed reads
                # before this point must not leave an ambiguous write marker.
                sync.require(playlist_session.still_active(entry) and enabled(actor)
                             and not current_app.config.get('READ_ONLY'),'expired')
                sync.save(state,actor)
            api.send(plan['proposed'],job['target'],authorize=authorize)
            sync.reconcile(state,link,api,actor)
    return 'Synchronisée avec Jellyfin'


def enabled(actor):
    if not module_policy.enabled('playlists'):
        return False
    with accounts._db() as db:
        return any(personal_access._key(uid)==actor for uid, in db.execute('SELECT id FROM users WHERE enabled=1'))


def read(key,rev=None):
    with ui.database() as (db,actor):
        row = db.execute('SELECT rev,body,created FROM drafts WHERE actor=? AND id=? AND saved=1',(actor,key)).fetchone()
        if not row or (rev is not None and row[0]!=rev):
            abort(409)
        spec = db.execute('SELECT spec FROM rotations WHERE actor=? AND id=?',(actor,key)).fetchone()
    options,draft = json.loads(row[1])
    options['_selectionYear'] = ui.selection_year(options,row[2])
    return actor,row[0],json.dumps([options,draft]),json.loads(spec[0]) if spec else {}


def write_job(db,actor,key,job):
    db.execute('INSERT OR REPLACE INTO rotations VALUES (?,?,?)',(actor,key,json.dumps(job)))


def rotate(key,rev,restore=None):
    actor,rev,old,job = read(key,rev)
    if not restore and job.get('rev')!=rev:
        raise ValueError('Enregistre les réglages de la playlist dynamique.')
    tracks = ui.local_inventory()
    if restore:
        with ui.database() as (db,_):
            snapshot = db.execute('SELECT body,created FROM generations WHERE actor=? AND id=? AND rev=?',
                                  (actor,key,restore)).fetchone()
        if not snapshot:
            abort(404)
        options,draft = json.loads(snapshot[0])
        options['_selectionYear'] = ui.selection_year(options,snapshot[1])
        ui.checked(snapshot[0],tracks,snapshot[1])
    else:
        options,prior = json.loads(old)
        options.pop('_selectionYear',None)
        options.pop('order',None)
        options.update(count=job['count'],_discovery=job['rate'],
                       _prior=[{k:t.get(k) for k in ('fileId','artist','title','recordingId')} for t in prior['tracks']])
        skip = recent_ids(actor,job['recent'])-set(options.get('pinned',[]))
        draft = ui.presentation(options,ui.calculate(options,tracks,skip))
        if not draft['tracks']:
            raise ValueError('Aucun titre compatible. La sélection précédente est conservée.')
    now = int(time.time())
    new = secrets.randbits(52)+1
    draft.update(draftId=key,revision=new)
    if not module_policy.enabled('playlists'):
        abort(404)
    with ui.database() as (db,_):
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM drafts WHERE actor=? AND id=? AND saved=0 AND created>=?',
                      (actor,key,now-DAY)).fetchone():
            raise ValueError('Un aperçu est en attente. Enregistre-le avant le renouvellement.')
        if not db.execute('UPDATE drafts SET rev=?,created=?,body=? WHERE actor=? AND id=? AND saved=1 AND rev=?',
                          (new,now,json.dumps([options,draft]),actor,key,rev)).rowcount:
            abort(409)
        db.execute('INSERT INTO generations VALUES (?,?,?,?,?)',(actor,key,rev,now,old))
        db.execute('DELETE FROM generations WHERE rowid IN (SELECT rowid FROM generations WHERE actor=? AND id=? ORDER BY rowid DESC LIMIT -1 OFFSET 10)',(actor,key))
        if job:
            job.pop('retryAt',None)
            job.pop('attempts',None)
            job.update(rev=new,last=now,next=now+job['days']*DAY,status='Restaurée' if restore else 'Renouvelée',
                       waiting=bool(job.get('link')) and jelly_config.enabled())
            write_job(db,actor,key,job)
    if job.get('waiting'):
        deliver(actor,key,draft,job)
    return draft


def deliver(actor,key,draft,job):
    if not module_policy.enabled('playlists'):
        return
    try:
        job['status'] = publish(actor,key,draft,job)
        job['waiting'] = job['status']=='En attente de Quick Connect'
    except Exception as exc:
        if isinstance(exc,(OSError,http.client.HTTPException)) or (
                isinstance(exc,sync.Blocked) and str(exc)=='remote-unavailable'):
            job.update(waiting=True,status='Jellyfin indisponible. Nouvelle tentative programmée.')
        else:
            job.update(waiting=False,status='Jellyfin à vérifier. Contrôle la version distante et les autorisations.')
    if job['waiting']:
        retry(job)
    else:
        job.pop('retryAt',None)
        job.pop('attempts',None)
    with ui.database() as (db,_):
        db.execute('UPDATE rotations SET spec=? WHERE actor=? AND id=? AND EXISTS (SELECT 1 FROM drafts WHERE actor=? AND id=? AND saved=1 AND rev=?)',
                   (json.dumps(job),actor,key,actor,key,job['rev']))


def action():
    body = request.get_json()
    if not isinstance(body,dict):
        abort(400)
    key,rev = ui.reference(body)
    op = body.get('action')
    if not lock.acquire(False):
        return jsonify(error='Une rotation est en cours. Réessaie dans un instant.'),409
    try:
        actor,_,old,job = read(key,rev)
        if op=='disable':
            with ui.database() as (db,_):
                db.execute('DELETE FROM rotations WHERE actor=? AND id=?',(actor,key))
        elif op=='configure':
            draft = ui.checked(old,ui.local_inventory())
            job = configure(body,key,rev,draft,actor)
            with ui.database() as (db,_):
                db.execute('BEGIN IMMEDIATE')
                if not db.execute('SELECT 1 FROM drafts WHERE actor=? AND id=? AND rev=? AND saved=1',(actor,key,rev)).fetchone():
                    abort(409)
                db.execute('DELETE FROM weekly WHERE actor=? AND id=?',(actor,key))
                write_job(db,actor,key,job)
        elif op in ('now','restore'):
            target = body.get('restore')
            if op=='restore' and (type(target)!=int or not 0<target<2**63 or body.get('confirm') is not True):
                abort(400)
            rotate(key,rev,target if op=='restore' else None)
        else:
            abort(400)
        return jsonify(ok=True)
    except sync.Blocked as exc:
        messages={
            'unsupported':'Vérifie les playlists privées dans Paramètres → Jellyfin pour cette version du serveur.',
            'owner-session':'Connecte ton compte Jellyfin avec Quick Connect.',
            'owner':'Choisis ta bibliothèque ou ton propre profil et vérifie ta liaison Jellyfin.',
            'name-conflict':'Ce nom existe déjà dans Jellyfin. Renomme ta playlist SupraBox avant de réessayer.',
            'verification-required':'Création non confirmée. Vérifie la liaison dans la synchronisation manuelle avant de réessayer.',
            'unresolved':'Certaines pistes sont absentes, ambiguës ou en double. Vérifie la simulation Jellyfin.',
            'baseline':'La playlist a changé. Compare les versions dans la synchronisation manuelle.',
            'draft-unavailable':'La sélection a changé. Rouvre ta playlist.'}
        return jsonify(error=messages.get(str(exc),'Impossible de vérifier la playlist privée Jellyfin. Vérifie la connexion et les droits.')),409
    finally:
        lock.release()


def rotation_signals(actor,uid,entry):
    # Keep only this rotation's signals in the worker context. Do not overwrite
    # discovery history or recreate previously cleared snapshots.
    import personal
    import jelly_config
    import playlist_profiles
    cfg=jelly_config.connection()
    rows=personal.fetch_for_owner(uid,entry,cfg,audio_only=True)
    signals=playlist_profiles.capture(rows,cfg,time.time())
    if not playlist_session.still_active(entry) or not enabled(actor):
        raise PermissionError
    return signals


def retry(job):
    previous = job.get('attempts',0)
    attempts = min(previous+1,7) if type(previous) is int and previous>=0 else 1
    job.update(attempts=attempts,retryAt=int(time.time())+min(3600,60*2**(attempts-1)))


def review_saved(app):
    """Run explicitly scheduled comparisons only for the original linked device."""
    if not module_policy.enabled('playlists') or not jelly_config.enabled() or app.config.get('READ_ONLY') or not accounts._path().is_file():
        return
    with accounts._db() as db:
        actors = [personal_access._key(uid) for uid, in db.execute(
            'SELECT uid FROM jelly_links JOIN users ON users.id=uid WHERE enabled=1')]
    for actor in actors:
        if not module_policy.enabled('playlists'):
            return
        try:
            jobs = sync.load(actor)['schedules']
            for key,job in jobs.items():
                if not job.get('device') or job['next']>time.time():
                    continue
                with app.app_context():
                    review_one(actor,key,job)
        except Exception:
            logging.warning('Vérification Jellyfin différée pour un compte.')


def review_one(actor,key,job):
    if not module_policy.enabled('playlists') or not jelly_config.enabled():
        return
    spec = job['spec']
    last = dict(action='blocked',time=time.time())
    try:
        entry = playlist_session.scheduled_owner(actor,spec['owner'])
        sync.require(entry and 'sealed' in entry and entry['deviceId']==job['device'],'revoked')
        api = sync.Transport(playlist_session.connection(),entry)
        sync.require(api.writable and api.actor==spec['owner'] and sync.binding(api,spec)==key,'owner')
        g.playlist_scope = dict(actor=actor,accountKey=actor,profileIds=['local',api.actor])
        state = sync.load(actor)
        sync.require(state['schedules'].get(key)==job and
                     'pending' not in state['links'].get(key,{}),'changed')
        plan = sync.simulate(state,api,spec)['plan']
        if plan['action']!='blocked' and playlist_session.still_active(entry):
            last.update(action=plan['action'],differences=sync.delta(
                (plan.get('before') or {}).get('ids',[]),plan['proposed']['ids']))
    except Exception:
        # Keep a generic result. Never persist provider messages or credentials.
        last['action'] = 'blocked'
    with sync.lock:
        state = sync.load(actor)
        if state['schedules'].get(key)==job and enabled(actor):
            job.update(last=last,next=time.time()+job['hours']*3600)
            state['schedules'][key] = job
            sync.save(state,actor)


def tick(app):
    if not module_policy.enabled('playlists'):
        return
    path = ui.pipeline.STATE/'playlists'/'private.sqlite'
    if not path.is_file() or app.config.get('READ_ONLY'):
        return
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rotations'").fetchone():
            return
        jobs = db.execute('SELECT actor,id,spec FROM rotations').fetchall()
    for actor,key,body in jobs:
        if not module_policy.enabled('playlists'):
            return
        try:
            due = json.loads(body)
            if due.get('retryAt',0)>time.time() or (not due.get('waiting') and due['next']>time.time()):
                continue
        except (ValueError,TypeError,KeyError,AttributeError):
            logging.warning('Programmation de playlist illisible, ignorée.')
            continue
        with lock,app.app_context():
            if not enabled(actor):
                continue
            g.playlist_scope = dict(actor=actor,accountKey=actor,profileIds=['local'])
            try:
                _,rev,old,job = read(key,due['rev'])
                if job!=due:
                    continue
                ids = json.loads(old)[0]['profileIds']
                if not jelly_config.enabled() and (ids!=['local'] or job.get('link')):
                    # Skip this occurrence. Do not publish a missed rotation on reactivation.
                    job.update(waiting=False,next=int(time.time())+job['days']*DAY,
                               status='Rotation ignorée · Jellyfin désactivé')
                    job.pop('retryAt',None)
                    job.pop('attempts',None)
                    with ui.database() as (db,_):
                        db.execute('UPDATE rotations SET spec=? WHERE actor=? AND id=? AND spec=?',
                                   (json.dumps(job),actor,key,body))
                    continue
                if ids!=['local']:
                    entry=playlist_session.scheduled_owner(actor,ids[0]) if len(ids)==1 else None
                    if not entry:
                        raise PermissionError
                    g.playlist_scope['profileIds']=ids
                    if job.get('device') and ('sealed' not in entry or entry['deviceId']!=job['device']):
                        raise PermissionError
                    if 'sealed' in entry:
                        g.playlist_scope['rotationSignals']={ids[0]:rotation_signals(actor,ids[0],entry)}
                if job.get('waiting'):
                    deliver(actor,key,ui.checked(old,ui.local_inventory()),job)
                elif job['next']<=time.time():
                    rotate(key,rev)
            except Exception:
                if not module_policy.enabled('playlists'):
                    return
                due.update(status='Rotation en attente. Vérifie le profil, les écoutes et les aperçus.')
                retry(due)
                with ui.database() as (db,_):
                    db.execute('UPDATE rotations SET spec=? WHERE actor=? AND id=? AND spec=?',
                               (json.dumps(due),actor,key,body))


def worker(app):
    while True:
        time.sleep(60)
        try:
            tick(app)
            review_saved(app)
        except Exception:
            logging.exception('Rotation des playlists interrompue')
