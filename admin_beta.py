"""Admin-only schedules and read-only cold recovery prerequisites."""
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time

from flask import Blueprint, g, jsonify, request

import access_policy
import module_policy
import batch
import health_ui
import library_ui as lib
import pipeline as m
import playlist_audio
from task_schedule import Operation, Scheduler

bp = Blueprint('admin_beta', __name__)
INTERVALS = (3600, 21600, 43200, 86400, 604800)
_worker = None
_guard = threading.Lock()


@bp.record_once
def _permissions(_setup):
    access_policy.register_admin_beta()


def _health():
    with health_ui.lock:
        if health_ui.state['running'] or not lib.data['time']:
            raise RuntimeError('Index ou bilan indisponible.')
        health_ui.cancel.clear()
        health_ui.state.update(running=True, message='Analyse planifiée', done=0, total=0)
    if not health_ui.run(False, operations_held=True):
        raise RuntimeError('Bilan incomplet.')


def _index():
    try:
        lib.refresh()
    finally:
        lib.state.update(indexing='')


class _Gate:
    def acquire(self, blocking=False):
        if not lib.operations.acquire(blocking=blocking):
            return False
        if lib.state['busy'] or lib.plan or batch.running or health_ui.state['running']:
            lib.operations.release()
            return False
        return True

    def release(self):
        lib.operations.release()


def _audio():
    # The scheduled operation is the cache check. The existing worker handles decoding.
    if not lib.data.get('time') or playlist_audio.status()['running']:
        return
    records=playlist_audio.pending()
    if records:
        playlist_audio.start(records,background=True)


def _scheduler():
    return Scheduler(m.STATE, {'index': Operation(_index), 'health': Operation(_health),
                               'audio': Operation(_audio,default_interval=21600)}, _Gate())


def _loop():
    scheduler = _scheduler()
    initialized=False
    while True:
        try:
            if not initialized:
                scheduler.install_defaults()
                initialized=True
            scheduler.tick(lambda name: name!='health' or module_policy.enabled('health'))
        except BlockingIOError:
            pass
        except Exception:
            logging.error('Planification indisponible. Vérifier les droits et le fichier de planification.')
        time.sleep(30)


def start():
    """Called once after the server, accounts and library are initialized."""
    global _worker
    with _guard:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_loop, name='supra-schedule', daemon=True)
            _worker.start()


@bp.route('/admin/schedule', methods=['GET', 'POST'])
def schedules():
    scheduler = _scheduler()
    actor = g.access_user['id']
    try:
        if request.method == 'POST':
            body = request.get_json(silent=True)
            now = int(time.time())
            if (not isinstance(body, dict) or set(body) != {'name','interval','first','enabled'}
                    or body['interval'] not in INTERVALS or type(body['first']) is not int
                    or not 0 <= body['first'] <= now+366*86400
                    or (body['enabled'] and body['first'] < now-60)):
                return jsonify(error='Choisis une fréquence et une date de départ valides.'), 400
            if body['name']=='health' and not module_policy.enabled('health'):
                return jsonify(error='Module de santé désactivé.'),403
            scheduler.configure(actor, body['name'], body['interval'], body['first'], enabled=body['enabled'])
        tasks = scheduler.list(actor)
        fields = ('enabled','interval','next','status','started','finished')
        return jsonify(tasks={name:{k:item[k] for k in fields if k in item}
                              for name,item in tasks.items() if name in scheduler.registry},
                       running=bool(_worker and _worker.is_alive()), indexed=bool(lib.data['time']))
    except BlockingIOError:
        return jsonify(error='Traitement en cours. Réessaie après sa fin.'), 409
    except PermissionError:
        return jsonify(error='Accès refusé.'), 403
    except ValueError:
        return jsonify(error='Planification invalide.'), 400
    except (OSError, sqlite3.Error, KeyError, TypeError):
        return jsonify(error='Impossible de lire ou enregistrer la planification.'), 503


def _readable(path):
    return path.is_dir() and not path.is_symlink() and os.access(path, os.R_OK | os.X_OK)


@bp.get('/admin/recovery')
def recovery():
    # Only known mounts. No key, archive path or live recovery operations.
    roots = {'inbox':m.INBOX,'archive':m.ARCHIVE,'library':m.LIBRARY}
    if m.TARGET == 'lidarr':
        roots['export'] = m.EXPORT
    required = ('recovery_cli.py','backup_bundle.py','isolated_restore.py','task_schedule.py')
    state = _readable(m.STATE) and os.access(m.STATE, os.W_OK)
    for name in ('accounts.sqlite3', 'worker.lock'):
        path = m.STATE/name
        state = state and path.is_file() and not path.is_symlink() and os.access(path, os.R_OK | os.W_OK)
    return jsonify(state=state, tools=all(Path(__file__).with_name(f).is_file() for f in required),
                   volumes={name:_readable(path) for name,path in roots.items()})
