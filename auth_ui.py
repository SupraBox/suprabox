"""Flask JSON endpoints for SupraBox accounts."""
from collections import deque
from threading import Lock
from time import monotonic

from flask import current_app, Blueprint, jsonify, request

import accounts
import oidc_auth

bp = Blueprint('auth_ui', __name__)
_attempts = {}
_lock = Lock()


def _allowed():
    # Bound concurrent password checks and attempts from a single peer.
    now = monotonic()
    peer = request.remote_addr
    with _lock:
        for host, queue in list(_attempts.items()):
            while queue and queue[0] <= now - 60:
                queue.popleft()
            if not queue:
                del _attempts[host]
        if len(_attempts) >= 1024 or len(_attempts.get(peer, ())) >= 10:
            return False
        _attempts.setdefault(peer, deque()).append(now)
        return True


@bp.after_request
def no_cache(response):
    response.headers['Cache-Control'] = 'no-store'
    return response


def _session(login=False):
    enabled = oidc_auth.enabled()
    user=accounts.current_user(with_fade=True)
    payload=dict(user=user, csrf=accounts.csrf_token(), oidcEnabled=enabled, localEnabled=accounts.local_enabled())
    if login and user and user['role']=='admin':
        import community
        if community.get('setup-pending-v1') is True:
            payload['setupPending']=True
    return jsonify(payload)


@bp.get('/auth/session')
def session():
    return _session()


def _payload():
    request.max_content_length = 65536
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError('Objet JSON attendu.')
    return data


@bp.errorhandler(ValueError)
def invalid(exc):
    if isinstance(exc, accounts.Conflict):
        return jsonify(error=str(exc)), 409
    return jsonify(error='Paramètres invalides ou action impossible pour ce compte.'), 400


@bp.post('/api/player/fade')
def player_fade():
    data = _payload()
    if set(data) != {'fadeSeconds'}:
        raise ValueError
    try:
        accounts.save_fade(data['fadeSeconds'])
    except PermissionError:
        return '', 403
    return '', 204


@bp.post('/auth/login')
def login():
    if not accounts.local_enabled():
        return jsonify(error='Connexion locale désactivée.'), 403
    if not accounts.check_csrf():
        return jsonify(error='Recharge la page de connexion.'), 403
    data = _payload()
    if not _allowed():
        return jsonify(error='Trop de tentatives. Réessaie dans une minute.'), 429
    try:
        accounts.login_local(data.get('username'), data.get('password'))
    except PermissionError:
        return jsonify(error='Identifiants incorrects ou compte indisponible.'), 401
    with _lock:
        _attempts.pop(request.remote_addr, None)
    return _session(login=True)


@bp.post('/auth/logout')
def logout():
    if not accounts.current_user():
        return jsonify(error='Connexion requise.'), 401
    if not accounts.check_csrf():
        return jsonify(error='Session invalide.'), 403
    try:
        if 'playlist_session' in current_app.blueprints:
            from playlist_session import disconnect_current
            disconnect_current()
    except Exception:
        current_app.logger.warning("Déconnexion distante Jellyfin indisponible")
    finally:
        accounts.logout()
    return _session()


@bp.route('/admin/users', methods=['GET', 'POST'])
def users():
    actor = accounts.current_user()
    if not actor:
        return jsonify(error='Connexion requise.'), 401
    if actor['role'] != 'admin' or (request.method == 'POST' and not accounts.check_csrf()):
        return jsonify(error='Accès refusé.'), 403
    try:
        return jsonify(users=accounts.admin_users(_payload() if request.method == 'POST' else None))
    except PermissionError:
        return jsonify(error='Accès refusé.'), 403


@bp.route('/api/language', methods=['GET', 'POST'])
def language():
    update = None
    if request.method == 'POST':
        update = request.get_json(silent=True)
        if not isinstance(update, dict):
            return jsonify(error='Invalid language preferences'), 400
    try:
        return jsonify(accounts.language_preferences(update))
    except PermissionError:
        return jsonify(error='Forbidden'), 403
    except ValueError:
        return jsonify(error='Invalid language preferences'), 400
