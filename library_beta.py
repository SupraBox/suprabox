"""Authenticated edition inventory and one administrative migration worker."""
import logging
import threading
from flask import Blueprint, abort, current_app, jsonify, request

import delivery_profiles
import library_migration as engine
import library_ui as lib
import pipeline as m
import preferences
import storage


bp = Blueprint('library_beta', __name__)
_lock = threading.Lock()
_pause = threading.Event()
_job = dict(running=False, action=None, batch=None, error=None)


@bp.get('/collection/variants')
def variants():
    return jsonify(albums=[dict(id=a['id'], artist=a['artist'], album=a['album'],
                                editionInfo=a['editionInfo'])
                           for a in lib.albums.values() if a.get('editionInfo')])


def _writable():
    if current_app.config.get('READ_ONLY') or m.TARGET!='direct':
        return False
    try:
        # Archives are inputs and may legitimately be mounted read-only.
        for root in (m.STATE,m.LIBRARY):
            if not root.is_dir() or root.resolve()!=root:
                return False
            rights=storage.measure(root)[1]
            if rights['readonly'] or not rights['writable']:
                return False
        return True
    except (OSError,ValueError):
        return False


def _history():
    rows=[]
    for state in engine.history():
        key=state['token'].split('.')[0]
        folder=engine._folder(key)
        rows.append(dict(id=key, updated=(folder/'state.json').stat().st_mtime,
                         phase=state['phase'],done=state['done'],total=state['total'],
                         token=state['token'],restorable=bool(state['done'] and
                         state['phase'] in ('applied','applying') and
                         state.get('indexed')==state['done'] and
                         not (folder/str(state['done'])/'swap.json').exists())))
    return sorted(rows,key=lambda h:h['updated'],reverse=True)


def _detail(token):
    _,plan,_=engine._read(token)
    return dict(profile=plan['profile'], errors=plan['errors'], volumes=plan['volumes'],
                unchanged=len(plan['unchanged']), backupBytes=plan['backupBytes'],
                eligible=[dict(label=p['label'],tracks=len(p['rows']),
                               estimatedBytes=p['estimatedBytes']) for p in plan['plans']],
                blocked=[dict(label=' · '.join(lib.albums[b['albumId']][k] for k in ('artist','album'))
                              if b['albumId'] in lib.albums else 'Album absent de l’index',
                              reason=b['reason']) for b in plan['blocked']])


def _worker(app,action,token):
    error=None
    key=token.split('.')[0] if token else None
    try:
        with app.app_context():
            if not _writable():
                raise ValueError('Écriture indisponible sur la bibliothèque ou les données.')
            if action=='simulate':
                key=engine.simulate()['token'].split('.')[0]
            else:
                def stop():
                    return _pause.is_set() or not _writable()
                getattr(engine,action)(token,stop)
    except ValueError as exc:
        error=str(exc)[:360]
    except Exception:
        logging.exception('Migration globale interrompue')
        error='Opération interrompue. Vérifie le stockage et le journal avant de reprendre.'
    finally:
        with _lock:
            _job.update(running=False,batch=key,error=error)


@bp.route('/admin/library-migrations',methods=['GET','POST'])
def migrations():
    if request.method=='GET':
        with _lock:
            job=dict(_job,pausing=_pause.is_set() and _job['running'])
        history=_history()
        key=request.args.get('batch') or job['batch']
        selected=next((h for h in history if h['id']==key),None)
        if request.args.get('batch') and not selected:
            abort(404)
        if not selected and history:
            selected=history[0]
        detail=None
        if selected and not job['running']:
            try:
                detail=_detail(selected['token'])
            except (OSError,ValueError):
                job['error']='Simulation absente ou altérée. Vérifie les sauvegardes.'
        return jsonify(job=job, history=history, selected=selected, detail=detail,
                       writable=_writable(),
                       profile=delivery_profiles.Profile.from_settings(preferences.values()).describe())
    if request.method!='POST':
        abort(405)
    data=request.get_json(silent=True)
    if not isinstance(data,dict):
        abort(400)
    action=data.get('action')
    with _lock:
        if action=='pause':
            if not _job['running'] or _job['action']=='simulate' or data.get('batch')!=_job['batch']:
                abort(409)
            _pause.set()
            return '',202
        if not _writable():
            return jsonify(error='Lecture seule ou publication directe indisponible.'),403
        if _job['running']:
            abort(409)
        token=None
        if action=='simulate':
            if set(data)!={'action'}:
                abort(400)
        elif action in ('apply','resume','restore'):
            token=data.get('token')
            if data.get('confirm') is not True or not isinstance(token,str):
                abort(400)
            entry=next((h for h in _history() if h['token']==token),None)
            if not entry or not {'apply':entry['phase']=='review', 'restore':entry['restorable'],
                                 'resume':entry['phase'] in ('applying','restoring')}[action]:
                abort(409)
            if action=='apply':
                try:
                    _,plan,_=engine._read(token)
                except (ValueError,OSError):
                    abort(409)
                if plan['errors'] or not plan['plans']:
                    abort(409)
        else:
            abort(400)
        _pause.clear()
        _job.update(running=True,action=action,batch=token.split('.')[0] if token else None,error=None)
        try:
            threading.Thread(target=_worker,args=(current_app._get_current_object(),action,token),
                             daemon=True,name='library-migration').start()
        except RuntimeError:
            _job.update(running=False)
            raise
    return '',202
