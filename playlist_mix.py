"""Private, bounded, in-memory suggestions. No model call on a web worker."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import hashlib
from threading import RLock
from time import monotonic

from flask import Blueprint, abort, current_app, g, jsonify, request
import performance
import module_policy
import ollama_client
import playlist_ai
import playlist_ui as ui

bp = Blueprint('playlist_mix', __name__)
_catalog = ThreadPoolExecutor(1, 'playlist-inventory')
_model = ThreadPoolExecutor(1, 'playlist-ollama')
_lock = RLock()
_jobs = {}


def submit(pool, key, ttl, work):
    now = monotonic()
    with _lock:
        for old, (task, until) in list(_jobs.items()):
            if until is not None and until < now:
                del _jobs[old]
        performance.cache('playlist_job_'+key[0],key in _jobs)
        if key not in _jobs:
            if len(_jobs) >= 128:
                victim = next((k for k,(job,_) in _jobs.items() if job.done()), None)
                if victim is not None:
                    del _jobs[victim]
            if sum(not t.done() for t,_ in _jobs.values()) >= 6:
                raise RuntimeError('busy')
            def completed(task):
                with _lock:
                    failed = task.exception() is not None
                    if not failed and key[0]=='model':
                        failed = task.result().get('fallback',False)
                    _jobs[key] = task, monotonic() + (30 if failed else ttl)
            task = pool.submit(work)
            _jobs[key] = task, None
            task.add_done_callback(completed)
        task = _jobs[key][0]
        if not task.done():
            return None
    return task.result()


def inventory(app, scope, ids):
    if not module_policy.enabled('playlists'):
        raise PermissionError
    with app.app_context():
        g.playlist_scope = scope
        tracks = ui.for_profiles(ids, ui.local_inventory(indexed=True))
        profiles = ui.source.profiles(ids, scope, tracks, [])
        rows = ui.engine.suggestions(profiles, tracks, date.today().year)
        library, identities, blocked = ui.engine.candidates(profiles, tracks)
        # Only aggregate genre labels. Do not send history, titles or listener data.
        from collections import Counter
        styles = Counter(g for key,t in library.items() if identities[key] not in blocked
                         for g in t.get('styles',()) if playlist_ai._text(g,48))
        return rows, tuple(sorted(styles,key=lambda g:(-styles[g],g)))


def propose(cfg, prompt, rows, styles):
    if not module_policy.enabled('playlists'):
        raise PermissionError
    if cfg != ollama_client.config():
        raise ValueError('Configuration modifiée')
    def generate(text, schema):
        if not module_policy.enabled('playlists'):
            raise PermissionError
        try:
            return ollama_client.generate(text, schema, cfg)
        except (ValueError, OSError) as exc:
            raise RuntimeError('Ollama indisponible') from exc
    return playlist_ai.plan(prompt, rows, generate, styles=styles)


def respond(scope, ids, prompt=None):
    if not ids or not set(ids) <= set(scope['profileIds']):
        abort(403)
    app = current_app._get_current_object()
    # Scope includes group consent and rejection lists. Never share results across browsers.
    scope_key = hashlib.sha256(repr(scope).encode()).digest(), tuple(ids)
    rows = []
    result = dict(profileId=ids[0], suggestions=rows, pending=False)
    try:
        # Revalidate profile visibility and expiry even for an already-completed job.
        snapshots = ui.source.snapshots(ids,scope)
        sources = tuple((id(s),s.get('updated')) if s else None for s in snapshots.values())
        index_key = ('inventory', scope_key, ui.source.inventory_key(), sources, ui.notes_revision)
        inventory_result = submit(_catalog, index_key, 90, lambda: inventory(app, scope, ids))
        if inventory_result is None:
            return jsonify(dict(result, pending=True))
        rows, styles = inventory_result
        result['suggestions'] = rows
        cfg = ollama_client.config()
        if not rows or not cfg.get('enabled'):
            if prompt is not None:
                result['message'] = 'Choisis une ambiance disponible ou vérifie la configuration Ollama.'
            return jsonify(result)
        key = ('model', scope_key, styles, cfg['url'], cfg['model'], date.today(),
               tuple((r['name'],r['count']) for r in rows),
               hashlib.sha256((prompt or '').encode()).digest())
        plan = submit(_model, key, 3600, lambda: propose(cfg, prompt or '', rows, styles))
        if plan is None:
            result['pending'] = True
        elif prompt is not None:
            result['plan'] = plan
        else:
            chosen = next(r for r in rows if r['name']==plan['name'])
            result['suggestions'] = [dict(chosen, title=plan['title'],description=plan['description'])] + [
                r for r in rows if r is not chosen]
    except PermissionError:
        abort(403)
    except playlist_ai.MissingTheme as exc:
        result['message'] = str(exc)
    except ValueError:
        result['message'] = 'Demande non reconnue. Précise une ambiance disponible et une période facultative.'
    except Exception:
        # Never pass provider errors, prompts or profile attributes to the browser.
        result['message'] = ('Ollama indisponible. Reformule ou choisis une ambiance.'
                             if rows else 'Vérifie la bibliothèque.' if not module_policy.enabled('discovery') else 'Actualise les écoutes du profil dans Découverte et vérifie la bibliothèque.')
    return jsonify(result)


@bp.get('/api/playlists/home')
def home():
    scope = ui.access()
    return respond(scope, [scope['profileIds'][0]])


@bp.post('/api/playlists/compose')
def compose():
    data = request.get_json()
    if not isinstance(data, dict):
        abort(400)
    text = data.get('prompt')
    if not isinstance(text, str) or not text.strip() or len(text)>500:
        abort(400)
    try:
        ids = ui.strings(data.get('profileIds'),12)
    except ValueError:
        abort(400)
    scope = ui.access()
    if len(ids)>1 and any(set(scope.get('consents',{}).get(u,[]))!=set(ids) for u in ids):
        abort(403)
    return respond(scope, ids, text.strip())
