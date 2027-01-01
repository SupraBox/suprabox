from pathlib import Path
import os
import time
import json
import accounts
import access_policy
import auth_ui
import oidc_auth
import queue_resume
import delivery_ui
import delivery_profiles
import sqlite3
import subprocess
import bulk_import
import threading
import secrets
import uuid
import zipfile
import logging
import fcntl
import shutil
from flask import Flask, redirect, g, request, jsonify, abort, send_file
from waitress import create_server
import performance
import pipeline as m
import insights
import playlist_ui
import playlist_dynamic
import ollama_client
import ollama_compare
import activity
import playlist_mix
import playlist_session
import playlist_sync
import playlist_audio
import library_ui as lib
import batch
import preferences
import discovery
import discarded
import upload
import storage
import jelly_config
import playback
import dependencies
import system_updates
import bridge_agents
import health_ui
import gain_audit
import duplicates
import repair
import import_review
import import_mapping
import community
import corrections
import organize
import backups
import editions
import admin_beta, library_beta
import extensions
import integrations
import equalizer
import service_api
import browser_remote
import module_policy
import listen_history, shared_playlists, music_radio

app = Flask(__name__)
sandbox = os.getenv('SUPRABOX_SANDBOX')=='1'
if sandbox:
    app.config['READ_ONLY']=True
performance.install(app)
app.before_request(access_policy.guard)
app.after_request(access_policy.restrict_response)
app.register_blueprint(auth_ui.bp)
app.register_blueprint(service_api.bp)
app.register_blueprint(browser_remote.bp)
app.register_blueprint(queue_resume.bp)
app.register_blueprint(delivery_ui.bp)
app.config['QUEUE_RESUME_ACCESS']=lambda: dict(actor=accounts.current_user()['id'], profileIds=['local'])
app.register_blueprint(oidc_auth.bp)
app.register_blueprint(jelly_config.bp)
app.register_blueprint(lib.bp)
app.register_blueprint(insights.bp)
app.register_blueprint(playlist_ui.bp)
app.register_blueprint(ollama_client.bp)
app.register_blueprint(ollama_compare.bp)
app.register_blueprint(playlist_mix.bp)
app.register_blueprint(playlist_audio.bp)
app.register_blueprint(equalizer.bp)
app.register_blueprint(playlist_sync.bp)
app.register_blueprint(playlist_session.bp)
app.config['PLAYLIST_OWNER_SESSION']=playlist_session.owner_session
app.config['PLAYLIST_CONNECTION']=playlist_session.connection
app.register_blueprint(corrections.bp)
app.register_blueprint(organize.bp)
app.register_blueprint(backups.bp)
app.register_blueprint(editions.bp)
app.register_blueprint(health_ui.bp)
app.register_blueprint(gain_audit.bp)
app.register_blueprint(batch.bp)
app.register_blueprint(dependencies.bp)
app.register_blueprint(system_updates.bp)
app.register_blueprint(bridge_agents.bp)
app.register_blueprint(discovery.bp)
for module in (integrations,extensions,admin_beta,library_beta,listen_history,shared_playlists,music_radio):
    app.register_blueprint(module.bp)
app.config['MAX_CONTENT_LENGTH']=512*1024
lock = threading.RLock()
delay = int(os.getenv('STABILITY','180'))
wake = threading.Event()
upload.register(app,wake)


@app.get('/login')
def login_page():
    if (oidc_auth.enabled() and 'error' not in request.args and 'logout' not in request.args
            and not (request.args.get('local')=='1' and accounts.local_enabled())
            and request.headers.get('Sec-Fetch-Dest')!='iframe'):
        page=oidc_auth.return_page()
        start='/auth/oidc/start'+('?next='+page if page!='/' else '')
        return redirect(page if accounts.current_user() else start,303)
    return app.send_static_file('login.html')


@app.get('/users')
def users_page():
    return app.send_static_file('users.html')


@app.before_request
def player_shell():
    if request.method=='GET' and request.path in access_policy.PAGES and 'text/html' in request.headers.get('Accept','') and request.headers.get('Sec-Fetch-Dest')!='iframe' and request.args.get('embedded')!='1':
        with app.open_resource('static/player.html', mode='r', encoding='utf-8') as shell:
            theme = preferences.overrides.get('THEME', preferences.DEFAULTS['THEME'])
            accent = preferences.overrides.get('ACCENT', preferences.DEFAULTS['ACCENT'])
            return shell.read().replace('<body>', f'<body data-default-theme="{theme}" data-default-accent="{accent}">', 1)


@app.after_request
def headers(response):
    if response.mimetype=='text/html' and response.status_code==200 and request.path in access_policy.PAGES:
        response.direct_passthrough=False
        content=response.get_data()
        # Fixed keys only. No configuration, identity or origin enters the markup.
        disabled=' '.join(k for k in module_policy.KEYS+module_policy.FEATURES if k!='oidc' and not module_policy.enabled(k))
        content=content.replace(b'<html lang="fr">',b'<html lang="fr" data-modules-off="'+disabled.encode('ascii')+b'">',1)
        if sandbox:
            content=content.replace(b'<title>SupraBox',b'<title>[Test] SupraBox').replace(b'>SupraBox</',b'>SupraBox TEST</')
        response.set_data(content)
        response.headers.pop('ETag',None)
        response.headers.pop('Last-Modified',None)
    if not (request.url_rule and (request.url_rule.rule=='/discover/art/<source>/<digest>' or
            (request.url_rule.rule=='/collection/<kind>/<id>' and request.view_args.get('kind')=='cover')) and response.status_code in (200,304)
            and response.cache_control.private and response.cache_control.no_cache):
        response.headers['Cache-Control']='no-store'
    response.headers.update({'Content-Security-Policy':"default-src 'self'; img-src 'self' https://coverartarchive.org https://archive.org https://*.archive.org; style-src 'self' 'unsafe-inline'; frame-ancestors 'self'; base-uri 'none'",'X-Content-Type-Options':'nosniff'})
    if request.path=='/settings' and request.args.get('section')=='extensions':
        response.headers['Content-Security-Policy'] += "; connect-src 'self' https://api.github.com"
    return response


def new_install():
    # Earlier versions always create at least one of these before serving.
    return not sandbox and not any((m.STATE/name).exists() for name in (
        'accounts.sqlite3','community.sqlite','queue.sqlite','catalog.json',
        'settings.json','worker.lock','playlists','work','trash'))

def init_configuration():
    global delay
    first_start=new_install()
    # Only bootstrap a fresh state. Never override an existing administrator choice.
    if first_start:
        profile=os.getenv('SUPRABOX_INITIAL_PROFILE','listening')
        if profile not in module_policy.PRESETS:
            raise ValueError('SUPRABOX_INITIAL_PROFILE doit valoir listening, management ou full.')
    init()
    community.init()
    if first_start:
        community.store_many({'setup-pending-v1':True, module_policy.PROFILE_STORE:module_policy.PRESETS[profile].copy()})
    delay=preferences.init()


def init():
    global db, guard_file
    guard_file=(m.STATE/'worker.lock').open('a')
    fcntl.flock(guard_file,fcntl.LOCK_EX | fcntl.LOCK_NB)
    import secret_store
    secret_store.migrate(m.STATE)
    import state_upgrade
    if not (m.STATE/"accounts.sqlite3").exists():
        state_upgrade.snapshot(m.STATE)
    accounts.init()
    db=sqlite3.connect(m.STATE/'queue.sqlite',check_same_thread=False)
    db.execute('CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, data TEXT)')
    for j in jobs():
        activity.update(j)
        m.recover(m.bulk()/'work'/j['id'])
        if j['status']=='comparing':
            save(j,status='review',phase='Édition à valider')
        if j['status']=='running':
            save(j,status='error',phase='Traitement interrompu, contrôle requis')


def jobs(*,history=False):
    return import_review.queue_rows(db,lock,history)


def job_by_id(key):
    return import_review.queue_item(db,lock,key)


playback.register(app,jobs)

def save(j,**fields):
    with lock, db:
        j.update(fields,updated=int(time.time()))
        db.execute('INSERT INTO jobs VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                   (j['id'],json.dumps(j)))
        activity.update(j)


import_mapping.register(app,jobs,save,lock,wake)


def source_restored(src):
    with lock:
        save(dict(id=uuid.uuid4().hex,name=src.name,stamp=m.stamp(src),progress=0,target=m.TARGET),
             count=m.source_count(src),status='ignored',
             phase='Source restaurée · réanalyse manuelle')


lib.source_restored=source_restored
import_review.register(app,jobs,save,lock,wake)
repair.register(app,jobs,save,lock)


def regroup(current,entries,moves=None):
    db.execute('CREATE TABLE IF NOT EXISTS bulk_moves(name TEXT PRIMARY KEY,sig TEXT,grp TEXT)')
    claimed,changes=bulk_import.reconcile(db,current,entries,delay,m.TARGET,moves)
    with db:
        if moves:
            db.executemany('INSERT OR REPLACE INTO bulk_moves VALUES (?,?,?)',
                           [(n,sig,k) for n,(sig,k) in moves.items()])
        for j in changes:
            j['updated']=int(time.time())
            db.execute('INSERT OR REPLACE INTO jobs VALUES (?,?)',(j['id'],json.dumps(j)))
    for j in changes:
        activity.update(j)
    return claimed


@app.post('/import/bulk/<id>')
def bulk_action(id):
    if not module_policy.enabled('imports'):
        abort(403)
    body=request.get_json()
    if not isinstance(body,dict) or type(body.get('index'))!=int:
        abort(400)
    try:
        with lock:
            def active(uid,version):
                j=job_by_id(uid)
                if (not j or not j.get('bulk') or not bulk_import.editable(j)
                        or j['bulk']['version']!=version or m.stamp(m.job_source(j))!=j['stamp']):
                    abort(409)
                return j
            src=active(id,body.get('version'))
            rows=src['bulk']['tracks']
            index=body['index']
            if not 0<=index<len(rows):
                abort(409)
            row=rows[index]
            dest=body.get('target')
            if body.get('action')=='compare':
                other=body.get('other')
                if type(other)!=int or not 0<=other<len(rows) or other==index:
                    abort(400)
                paths=[bulk_import.local(m.INBOX,rows[i]['name']) for i in (index,other)]
            elif body.get('action')=='move':
                if not isinstance(dest,str) or dest==id:
                    abort(400)
                if dest=='separate':
                    group=uuid.uuid4().hex
                else:
                    target=active(dest,body.get('targetVersion'))
                    group=target['bulk']['key']
                    for r in target['bulk']['tracks']:
                        if any(row[k] and r[k] and row[k]!=r[k] for k in ('rid','barcode')):
                            return jsonify(error='edition'),409
                regroup(jobs(),list(m.INBOX.iterdir()),{row['name']:(row['stamp'],group)})
                wake.set()
                return '',204
            else:
                abort(400)
        import acoustic
        if not lib.operations.acquire(blocking=False):
            abort(409)
        try:
            result=acoustic.compare(*(acoustic.load(acoustic.cache(acoustic.calculate(p,'FLAC'))) for p in paths))
            with lock:
                active(id,body['version'])
            return jsonify(state=result[0],score=result[1])
        finally:
            lib.operations.release()
    except (OSError,ValueError,TimeoutError,subprocess.TimeoutExpired):
        abort(409)


def scan():
    with lock:
        if not module_policy.enabled('imports'):
            return
        current = jobs()
        entries=list(m.INBOX.iterdir())
        claimed=regroup(current,entries)
        current=[j for j in current if not j.get('bulk') and j['name'] not in claimed]
        latest={}
        for job in current:
            latest.setdefault(job['name'],job)
        names={p.name for p in entries if not p.is_symlink()}
        for j in current:
            if j['status'] in ('waiting','queued',import_review.PAUSED) and j['name'] not in names:
                save(j,status='obsolete',phase='Source retirée')
        for src in entries:
            if src.name in claimed or src.name.startswith('.') or src.is_symlink() or not (src.is_dir() or src.suffix.lower() in m.INPUT_FILES):
                continue
            prev = latest.get(src.name)
            try:
                sig = m.stamp(src)
                n = m.source_count(src)
                if src.is_dir() and not n:
                    if prev and prev['status'] in ('waiting','queued'):
                        save(prev,status='obsolete',phase='Source retirée')
                    continue
                issue = ''
            except Exception as e:
                sig,issue = 'invalid',str(e)
            # A folder can reappear while an older preparation remains in review.
            # Keep its work files, but only the latest verified source is actionable.
            if (not issue and prev and prev['status']=='review' and prev.get('hashes')
                    and prev.get('release') and prev['stamp']==sig and not prev.get('submitted')):
                for prior in current:
                    if (prior['id']!=prev['id'] and prior['name']==src.name and
                            prior['status']=='review' and not prior.get('submitted') and
                            prior.get('release')==prev['release']):
                        save(prior,status='obsolete',phase='Ancienne préparation du même dossier · remplacée dans la liste')
            unchanged = prev and prev['stamp']==sig and prev['status']!='obsolete'
            if unchanged and prev['status']!='waiting':
                continue
            # A ZIP's end record signals completion. The normal extraction and
            # safety checks still run before any source can be removed.
            ready_zip = (not issue and src.suffix.lower()=='.zip' and src.is_file()
                         and zipfile.is_zipfile(src))
            status,phase = ('queued','En attente') if ready_zip else ('waiting','Stabilisation des fichiers')
            if unchanged:
                if ready_zip or time.time()-prev['updated']>=delay:
                    save(prev,status='queued',phase='En attente')
                continue
            if prev and issue and prev.get('hashes') and prev['status'] in ('waiting','queued','review','error','queued_publish','queued_compare',import_review.PAUSED) and not prev.get('submitted'):
                save(prev,stamp=sig,status='error',phase=issue)
                continue
            if prev and prev['status'] in ('waiting','queued','review','error','queued_publish','queued_compare',import_review.PAUSED) and not issue and not prev.get('submitted'):
                save(prev,stamp=sig,status=status,phase=phase,
                     count=n,converted=[],changes=prev.get('changes',0)+1,progress=0,choice=None,mapping=None,discNotice=None,sourceHint=None,suggestedRelease=None,release=None,artist=None,album=None,
                     encoded=0,preview=False,comparison=None,comparisonWarning='',titles=[],reused=None)
                continue
            if prev and prev['status'] in ('waiting','queued','review','queued_publish','error') and not prev.get('submitted'):
                save(prev,status='obsolete',phase='Source modifiée')
                shutil.rmtree(m.bulk()/'work'/prev['id'],ignore_errors=True)
            save(dict(id=uuid.uuid4().hex,name=src.name,stamp=sig,progress=0,target=m.TARGET),
                 count=0 if issue else n,status='error' if issue else status,phase=issue or phase)


def step():
    with lock:
        if not module_policy.enabled('imports'):
            return False
        scan()
        ready=[x for x in reversed(jobs()) if x['status'] in ('queued','queued_publish','queued_compare')]
        j=next((x for x in ready if x.get('manual')),ready[0] if ready else None)
        if not j or not module_policy.enabled('imports'):
            return False
        publish = j['status']=='queued_publish'
        comparing = j['status']=='queued_compare'
        if comparing:
            save(j,status='comparing',phase='Comparaison avec les FLAC d’origine')
        else:
            save(j,status='running',phase='Préparation',manual=False,archiveLayoutError=False)
    try:
        def update(**kw):
            save(j,**kw)
        if comparing:
            save(j,status='review',phase='Édition à valider',**m.enrich(j))
        elif publish and m.TARGET=='direct':
            hits,policy=duplicates.audit(j,lib,preferences.values()['DUPLICATES'],update)
            selected=j.get('duplicateChoice')
            if hits!=j.get('duplicates',[]) or (hits and not selected and policy=='review'):
                reason=('Comparaison modifiée depuis la préparation. Vérifie les résultats actualisés.'
                        if hits!=j.get('duplicates',[]) else 'Doublon à vérifier')
                update(status='review',phase=reason,duplicates=hits,duplicateChoice=None)
                return True
            choice=selected or policy
            if choice in ('replace','edition'):
                if lib.plan or batch.running or (batch.active and batch.active['status'] in ('paused','review')):
                    update(status='review',phase='Termine la maintenance avant de remplacer',duplicateChoice=None)
                    return True
                if choice=='edition':
                    try:
                        plan=duplicates.edition_preview(j,lib.albums)
                        m.require(plan['signature']==j.get('editionSignature'),'Simulation périmée.')
                    except (ValueError,OSError) as exc:
                        update(status='review',phase='Remplacement suspendu · '+str(exc),duplicateChoice=None)
                        return True
                else:
                    m.require(len(hits)==1 and hits[0]['replaceable'],'Remplacement non vérifié')
            rel=m.publication_path(j)
            master=m.ARCHIVE/rel
            dest=m.LIBRARY/rel
            m.publish(j,update)
            removed=[]
            if choice in ('replace','edition'):
                try:
                    m.require(m.matches(dest,j,j.get('delivery','opus')) and m.matches(master,j,'flac'),'Copies modifiées')
                    m.require(dest!=m.LIBRARY/hits[0]['folder'],'Même dossier')
                    retire=duplicates.retire_voluntary if choice=='edition' else duplicates.retire
                    removed=retire(hits[0],lib.albums,lib.progress)
                    update(phase=j['phase']+' · anciens Opus en corbeille')
                except Exception:
                    logging.exception('Ancienne édition à contrôler')
                    update(phase=j['phase']+' · vérifier l’ancienne édition dans Maintenance')
            lib.imported(master,dest,removed)
        elif publish:
            if any(x.get('release')==j['release'] and x['id']!=j['id'] and
                   (x['status']=='done' or x.get('submitted')) for x in jobs()):
                raise ValueError('Édition déjà traitée ou soumise')
            m.publish(j,update)
            lib.imported(m.ARCHIVE/m.publication_path(j),None)
        else:
            if j.get('hashes') and j.get('artist') and j.get('album') and not j.get('plannedPath'):
                update(plannedPath=str(m.publication_path(j)))
            update(duplicates=[],duplicateChoice=None,publishedFolder=None)
            def prepared(**fields):
                if 'hashes' in fields and fields.get('status') in ('review','queued_publish') and m.TARGET=='direct':
                    hits,policy=duplicates.audit(j,lib,preferences.values()['DUPLICATES'],update)
                    fields.update(duplicates=hits)
                    if hits and (policy=='review' or fields['status']=='review'):
                        fields.update(status='review',phase='Doublon à vérifier')
                update(**fields)
            m.prepare(j,prepared)
    except Exception as e:
        msg=str(e)
        for name in ['ACOUSTID_KEY','SUPRABOX_PASSWORD','LIDARR_API_KEY']:
            if os.getenv(name):
                msg=msg.replace(os.environ[name],'***')
        if comparing:
            save(j,status='review',phase='Édition à valider',comparisonWarning=msg[:300])
        else:
            save(j,status='error',phase=msg[:600] or type(e).__name__,archiveLayoutError=isinstance(e,m.ArchiveLayoutError))
    return True


def worker():
    while True:
        try:
            # Stay dormant without taking the catalogue lock. A running operation
            # finishes its transaction before the next admission check.
            if module_policy.enabled('imports'):
                # Read newly arrived tags before taking the library and queue locks.
                bulk_import.collect(m.INBOX.iterdir())
                with lib.operations:
                    if step():
                        continue
        except Exception:
            logging.exception('Surveillance impossible')
        wake.wait(20)
        wake.clear()


@app.get('/account')
def account_page():
    return app.send_static_file('account.html')


@app.get('/')
@app.get('/dashboard')
def dashboard():
    return app.send_static_file('dashboard.html')


@app.get('/storage')
def storage_page():
    return app.send_static_file('storage.html')


@app.get('/api/storage')
def storage_report():
    return jsonify(storage.report(lib.data))


@app.get('/settings')
def settings_page():
    if request.args.get('section')=='schedule':
        return app.send_static_file('schedule.html')
    if request.args.get('section')=='setup':
        return app.send_static_file('setup.html')
    return app.send_static_file('settings.html')


@app.route('/preferences',methods=['GET','POST'])
def preferences_api():
    global delay
    if request.method=='GET':
        return jsonify(preferences.describe())
    body=request.get_json()
    with lib.mutex:
        if lib.state['busy'] or batch.running or not lib.operations.acquire(blocking=False):
            return 'Traitement en cours. Réessaie lorsqu’il sera terminé.',409
        try:
            if isinstance(body,dict) and isinstance(body.get('changes'),dict) and set(body['changes']).intersection({'OPUS_KBPS','MP3_KBPS','DELIVERY_FORMAT',*preferences.BITRATE_KEYS.values()}) and (
                lib.plan or (batch.active and batch.active['status'] in ('paused','review'))):
                return 'Termine la préparation ou la simulation avant de changer le débit.',409
            if (isinstance(body,dict) and isinstance(body.get('changes'),dict)
                    and any(k.startswith('META_') for k in body['changes'])
                    and batch.active and batch.active['status'] in ('paused','review')):
                return 'Termine la simulation en cours avant de changer les règles de métadonnées.',409
            try:
                previous=preferences.bitrate_limits()
                delay=preferences.save(body)
                limits=preferences.bitrate_limits()
                if previous!=limits:
                    lib.refresh_quality(limits)
            except ValueError as exc:
                return str(exc),400
            wake.set()
            return jsonify(preferences.describe())
        finally:
            lib.operations.release()


@app.get('/health')
def health():
    return 'ok'


@app.get('/traitement')
def home():
    return app.send_static_file('index.html')


@app.get('/cover/<id>')
def cover(id):
    if not (job_by_id(id) or {}).get('preview'):
        abort(404)
    return send_file(m.STATE/'covers'/(id+'.jpg'),mimetype='image/jpeg')


@app.get('/api/activity')
def activity_status():
    return jsonify(activity.snapshot()),200,{'Cache-Control':'no-store'}


@app.get('/api')
def api():
    user = g.access_user
    token = accounts.csrf_token()
    imports=module_policy.enabled('imports')
    if user['role'] != 'admin' or not imports:
        return jsonify(user=user,token=token,now=int(time.time()),jobs=[],importsEnabled=imports,
                       writable=False,uploadable=False,zipDelete=False)
    public=[]
    for j in jobs(history=True):
        if j.get('absorbed'):
            continue
        row={k:v for k,v in j.items() if k not in ('hashes','stamp','zipStamp')}
        path=m.bulk()/'work'/j['id']/'opus'
        if j['status'] in ('review','error','comparing','queued_compare','waiting') and j.get('hashes'):
            with performance.measure('disk'):
                if path.is_dir():
                    row['opusPath']=str(path)+'/'
        if j.get('artist') and j.get('album') and j.get('hashes') and not row.get('plannedPath'):
            row['plannedPath']=str(m.publication_path(j))
        if j.get('duplicates'):
            row['duplicateVersion']=duplicates.token(j['duplicates'])
            albums=lib.albums
            row['duplicates']=[dict(h,existingFlac=albums.get(h.get('oldId'),{}).get('flac'))
                               for h in j['duplicates']]
        if j.get('bulk'):
            b=j['bulk']
            row['bulk']={**{k:b[k] for k in ('kind','expected','missing','conflicts','version')},
                         'editable':bulk_import.editable(j),
                         'tracks':[{k:r[k] for k in ('name','title','n','d')} for r in b['tracks']]}
            row['name']=j.get('album') or b['tracks'][0].get('album') or b['tracks'][0]['name']
        public.append(row)
    return jsonify(user=user,uploadable=os.access(m.INBOX,os.W_OK),jobs=public,jelly=lib.jelly.status(),
                   now=int(time.time()),stability=delay,acoustid=m.MODE,token=token,target=m.TARGET,auto=m.AUTO,clean=m.CLEAN,zipDelete=m.DELETE_ZIP and os.access(m.INBOX,os.W_OK),kbps=m.KBPS,delivery=delivery_profiles.Profile.from_settings(preferences.values()).describe(),
                   writable=m.publication_writable())


# One short-lived, single-use approval per import. Never enable this via automatic policy.
edition_previews={}


@app.post('/edition-preview/<id>')
def preview_edition(id):
    if not lib.operations.acquire(blocking=False):
        phase=lib.state.get('indexing') or (lib.state.get('message') if lib.state['busy'] else '')
        if not phase and batch.running:
            phase='Maintenance en cours'
        if not phase:
            phase=activity.current_phase()
        return jsonify(busy=True,error='Bibliothèque occupée · '+(phase or 'Opération en cours')),409
    try:
        job=job_by_id(id)
        m.require(job and job['status']=='review' and not job.get('submitted') and
                  request.form.get('version')==duplicates.token(job.get('duplicates',[])),
                  'Import modifié. Actualise la page.')
        with performance.measure('disk'):
            m.require(m.stamp(m.job_source(job))==job['stamp'],'Source modifiée.')
        plan=duplicates.edition_preview(job,lib.albums,reuse=True)
        ticket=secrets.token_hex(24)
        confirmation='audio-difference' if plan.get('audioReview') else 'edition'
        names={name:i for i,name in enumerate(playback.staged(lambda:[job],id))}
        token=playback._preview_id(g.access_user['id'],id)
        for row in plan['rows']:
            if 'stagedName' in row:
                name=row.pop('stagedName')
                m.require(name in names,'Préécoute indisponible.')
                row['previewId']=token+'-'+str(names[name])
        with lock:
            m.require(job==job_by_id(id),'Import modifié pendant la comparaison.')
            now=time.monotonic()
            for key,entry in list(edition_previews.items()):
                if entry[0]<now:
                    del edition_previews[key]
            edition_previews[id]=(now+900,ticket,job['updated'],plan.pop('signature'),confirmation,g.access_user['id'])
        return jsonify(**plan,ticket=ticket)
    except ValueError as exc:
        return jsonify(error=str(exc)),409
    except OSError:
        return jsonify(error='Fichiers indisponibles. Actualise la bibliothèque.'),409
    finally:
        lib.operations.release()


@app.post('/action/<action>/<id>')
def action(action,id):
    with lock:
        if not module_policy.enabled('imports'):
            abort(403)
        if action!='scan':
            j=job_by_id(id)
            if not j or j.get('submitted'):
                abort(409)
            if action in ('removal','remove'):
                if j.get('bulk'):
                    abort(409)
                try:
                    src,info=discarded.inspect(j,jobs())
                    if action=='removal':
                        return jsonify(**info,days=lib.trash.days,repair=j['status']=='done')
                    if request.form.get('confirm')!=info['version']:
                        return 'Confirmation absente ou périmée.',409
                    if src is not None:
                        if not lib.operations.acquire(blocking=False):
                            return 'Traitement en cours. Réessaie dans un instant.',409
                        try:
                            discarded.move_to_trash(src,j)
                        finally:
                            lib.operations.release()
                    if j['status']=='done':
                        save(j,sourceTrashed=True,phase='Réparation effectuée · source envoyée à la corbeille')
                        return '',204
                    (m.STATE/'covers'/(id+'.jpg')).unlink(missing_ok=True)
                    with db:
                        db.execute('DELETE FROM jobs WHERE id=?',(id,))
                    return '',204
                except ValueError as exc:
                    return str(exc),409
                except OSError:
                    return 'Mise à la corbeille interrompue. Vérifie les droits et l’espace disponible.',409
            if action in ('choose','retry'):
                try:
                    if j.get('bulk') and j['count']==1 and action=='retry':
                        track=j['bulk']['tracks'][0]
                        path=bulk_import.local(m.INBOX,track['name'])
                        sig=bulk_import.signature(path)
                        if sig!=track['stamp'] and bulk_import.assess([bulk_import.inspect(path,sig)])['kind']=='single':
                            j.pop('bulk')
                            j['name']=path.name
                    current_stamp=m.stamp(m.job_source(j))
                    if j.get('bulk') and current_stamp!=j['stamp']:
                        abort(409)
                except (OSError,ValueError):
                    return 'Source absente ou invalide',409
            if action in ('publish','keep','replace','edition') and j['status']=='review':
                hits=j.get('duplicates',[])
                if hits:
                    if action=='publish' or request.form.get('version')!=duplicates.token(hits):
                        abort(409)
                    if action=='replace' and (len(hits)!=1 or not hits[0]['replaceable']):
                        abort(409)
                elif action!='publish':
                    abort(409)
                if not m.publication_writable():
                    return 'Vérifie les droits d’écriture sur l’archive FLAC et la destination audio.',409
                signature=None
                if action=='edition':
                    preview=edition_previews.get(id)
                    if (not preview or preview[0]<time.monotonic() or preview[2]!=j['updated']
                            or request.form.get('ticket')!=preview[1] or request.form.get('confirm')!=preview[4] or preview[5]!=g.access_user['id']
                            or m.TARGET!='direct' or not os.access(m.ARCHIVE,os.W_OK)):
                        abort(409)
                    signature=edition_previews.pop(id)[3]
                save(j,status='queued_publish',phase='Publication demandée',duplicateChoice=action,editionSignature=signature)
            elif action=='compare' and j['status']=='review':
                save(j,status='queued_compare',phase='Comparaison demandée',comparisonWarning='')
            elif action=='choose' and import_mapping.can_choose(j):
                if j.get('bulk') and request.form.get('bulkVersion')!=j['bulk']['version']:
                    abort(409)
                raw=request.form.get('release','').strip().split('?')[0].rstrip('/')
                try:
                    choice=str(uuid.UUID(raw.removeprefix('https://musicbrainz.org/release/')))
                except ValueError:
                    return 'Identifiant MusicBrainz incorrect',400
                save(j,choice=choice,mapping=None,manual=True,stamp=current_stamp,status='queued',phase='Vérification de l’édition choisie',progress=0,target=m.TARGET)
            elif action=='retry' and (j['status'] in ('review','error','ignored') or (j['status']=='waiting' and j.get('hashes'))):
                save(j,choice=None,mapping=None,manual=True,stamp=current_stamp,status='queued',phase='Réanalyse demandée',target=m.TARGET,progress=0)
            elif action=='ignore' and j['status'] in ('review','error','waiting','queued'):
                shutil.rmtree(m.bulk()/'work'/id,ignore_errors=True)
                save(j,status='ignored',phase='Écarté · source conservée')
            else:
                abort(409)
    wake.set()
    return '',204


def listen_port():
    value=os.getenv('WEB_PORT','8787')
    if not (value.isascii() and value.isdecimal() and len(value)<=5 and 1<=int(value)<=65535):
        raise ValueError('WEB_PORT doit être un port TCP de 1 à 65535.')
    return int(value)


if __name__=='__main__':
    port=listen_port()
    if Path('/app/.fixtures-only').is_file():
        if not sandbox or not all((root/'.synthetic-only').is_file() for root in (m.ARCHIVE,m.LIBRARY,m.INBOX)):
            raise SystemExit('Dev GHCR réservé au bac à sable sur données fictives.')
        if any(m.INBOX.glob('[!.]*')) or os.getenv('SUPRABOX_JOBS_DIR')!='/jobs':
            raise SystemExit('Bac à sable Dev avec entrée vide et worker dédié requis.')
    if sandbox:
        if not (m.STATE/'.sandbox-v1').is_file() or Path('/source').exists():
            raise SystemExit('État de test absent ou accès direct aux réglages de production.')
        for root in (m.ARCHIVE,m.LIBRARY,m.INBOX):
            if not root.is_mount() or not (os.statvfs(root).f_flag & os.ST_RDONLY):
                raise SystemExit(f'Montage de test non protégé : {root}')
    import split_storage
    split_storage.validate(m.STATE, m.bulk())
    init_configuration()
    lib.init()
    threading.Thread(target=discovery.schedule,daemon=True).start()
    threading.Thread(target=community.schedule,daemon=True).start()
    batch.init()
    if not sandbox:
        extensions.start()
        threading.Thread(target=playlist_dynamic.worker,args=(app,),daemon=True).start()
    admin_beta.start()
    if sandbox and not lib.data['time']:
        lib.start('scan')
    threading.Thread(target=backups.schedule,daemon=True).start()
    threading.Thread(target=preferences.trash.schedule,daemon=True).start()
    if not sandbox:
        threading.Thread(target=worker,daemon=True).start()
    options={}
    if proxy := os.getenv('TRUSTED_PROXY','').strip():
        from ipaddress import ip_address
        options=dict(trusted_proxy=str(ip_address(proxy)),trusted_proxy_headers={'x-forwarded-proto'})
    logging.basicConfig()
    http=create_server(app,host='0.0.0.0',port=port,threads=4,**options)
    performance.start(http)
    http.print_listen('Serving on http://{}:{}')
    http.run()
