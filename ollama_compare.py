"""One sequential, cancellable series per instance. No media or individual profiles."""
import json
import os
import tempfile
import threading
import time
import uuid

from flask import Blueprint, jsonify, request
import pipeline
import module_policy
import ollama_client as client
from playlist_bench import CASES, check

bp = Blueprint('ollama_compare', __name__)
_lock = threading.RLock()
_active = None
_stop = threading.Event()
_failed = None
LIMIT = 30


def _path():
    return pipeline.STATE/'ollama-comparisons.json'


def _read():
    try:
        data = json.loads(_path().read_text())
    except FileNotFoundError:
        return []
    if not isinstance(data,list) or not all(isinstance(r,dict) and 'id' in r for r in data):
        raise ValueError('Historique invalide')
    return data


def _record(run):
    rows = [run]+[r for r in _read() if r['id']!=run['id']][:LIMIT-1]
    with tempfile.NamedTemporaryFile('w',dir=pipeline.STATE,delete=False) as f:
        try:
            json.dump(rows,f,allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name,_path())
        finally:
            pipeline.Path(f.name).unlink(missing_ok=True)


def _snapshot():
    history = []
    for row in _read():
        if _active and row['id']==_active['id']:
            continue
        if row['status'] in ('running','stopping'):
            row.update(status='stopped',error='Interrompu au redémarrage.')
        history.append(row)
    if _failed:
        history = [_failed]+[r for r in history if r['id']!=_failed['id']]
    return jsonify(active=_active,history=history)


def sample(cfg, case):
    start = time.monotonic()
    row = dict(model=cfg['model'],case=case['case'],label=case['label'],valid=False,success=False,
               error=None,loadMs=None,promptMs=None,evalMs=None,tokensPerSecond=None,
               loadedBefore=None,vramBytes=None,sizeBytes=None,digest=None)
    try:
        value, metrics = client.measure(cfg,case['prompt'],case['schema'])
        row.update(metrics,valid=True,success=check(case,value))
        if not row['success']:
            row['error']='Critères différents de la réponse attendue.'
    except (ValueError,OSError) as exc:
        row['elapsedMs']=round((time.monotonic()-start)*1000)
        row['error']=('Délai dépassé.' if 'Délai' in str(exc) else
                      'Réponse non conforme.' if str(exc)==client.INVALID else 'Modèle indisponible ou requête refusée.')
    return row


def module_disabled():
    with _lock:
        if _active:
            _stop.set()
            _active['status']='stopping'
    client.module_disabled()


def _work(run,cfg):
    global _active,_failed
    status='done'
    try:
        for model in run['models']:
            for case in CASES:
                if _stop.is_set() or not module_policy.enabled('ollama'):
                    status='stopped'
                    return
                result=sample(dict(cfg,model=model),case)
                with _lock:
                    if _stop.is_set():
                        return
                    run['results'].append(result)
                    _record(run)
    except Exception:
        status='error'
    finally:
        with _lock:
            run.update(status='stopped' if _stop.is_set() else status,finishedAt=int(time.time()))
            try:
                _record(run)
            except (OSError,ValueError):
                run.update(status='error',error='Impossible de sauvegarder les mesures.')
                _failed=run
            _active=None


@bp.route('/admin/ollama/compare',methods=['GET','POST'])
def compare():
    global _active,_failed
    if not module_policy.enabled('ollama'):
        return jsonify(error='Ollama est désactivé.'),403
    try:
        with _lock:
            if request.method=='GET':
                return _snapshot()
            data=request.get_json(silent=True)
            if not isinstance(data,dict):
                return jsonify(error='Requête incorrecte.'),400
            if data.get('action')=='stop':
                if _active:
                    _stop.set()
                    _active['status']='stopping'
                return _snapshot()
            if _active:
                return jsonify(error='Comparaison déjà en cours.'),409
            models=data.get('models')
            label=data.get('label','')
            if (data.get('action')!='start' or not isinstance(models,list) or not 1<=len(models)<=3
                    or not all(client._model(m) for m in models) or len(set(models))!=len(models)
                    or not isinstance(label,str) or len(label)>80 or (label and not label.isprintable())):
                return jsonify(error='Choisis un à trois modèles distincts et un libellé court.'),400
        # Discover outside the mutex. Never accept a server address from this endpoint.
        cfg=client.config()
        if not set(models)<=set(client.discover(cfg['url'])):
            return jsonify(error='Modèle absent du serveur Ollama enregistré.'),400
        with _lock:
            if _active or not module_policy.enabled('ollama') or cfg!=client.config():
                return jsonify(error='Comparaison en cours ou configuration modifiée.'),409
            run=dict(id=uuid.uuid4().hex,startedAt=int(time.time()),status='running',protocol=1,
                     label=label.strip() or 'Comparaison',models=models,total=len(models)*len(CASES),results=[])
            _record(run)
            _failed=None
            _stop.clear()
            _active=run
            try:
                threading.Thread(target=_work,args=(run,cfg),daemon=True,name='ollama-compare').start()
            except RuntimeError:
                _active=None
                return jsonify(error='Comparaison indisponible.'),503
            return _snapshot()
    except (OSError,ValueError):
        return jsonify(error='Vérifie Ollama et l’accès à l’historique des comparaisons.'),503
