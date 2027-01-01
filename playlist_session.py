"""Account- and browser-scoped Jellyfin Quick Connect, behind the SupraBox auth and CSRF guard."""
import http.client
import preferences
import json
import os
import re
import secrets
import threading
import time
from urllib.parse import urlsplit, urlencode
from uuid import UUID

from flask import Blueprint, has_request_context, jsonify, request
import performance
import jelly_config
import jelly_link
import sqlite3
import personal_access as privacy

bp = Blueprint('playlist_session', __name__, url_prefix='/api/playlists/session')
COOKIE = '__Host-supra-playlist'
PENDING = 600
LIFETIME = 8*3600
_sessions = {}
_guard = threading.Lock()
FAIL = 'Connexion Jellyfin indisponible. Réessaie plus tard.'


class Refused(Exception):
    pass


def require(ok, reason=FAIL):
    if not ok:
        raise Refused(reason)


def _browser():
    # Reverse proxies may terminate TLS. Only trust an explicitly configured origin.
    if request.is_secure:
        return COOKIE, True
    origin=os.getenv('SUPRABOX_PLAYLIST_ORIGIN','').rstrip('/')
    parsed=urlsplit(origin)
    if parsed.hostname and origin=='https://'+request.host:
        return COOKIE, True
    if preferences.local_allowed() and preferences.local_origin()=='http://'+request.host:
        return 'supra-playlist-lan', False
    raise Refused('Quick Connect nécessite HTTPS. Pour un réseau de confiance, consulte Paramètres → Quick Connect.')


def _key():
    account = privacy.account()
    key = request.cookies.get(_browser()[0])
    with _guard:
        entry = _sessions.get(key)
        if entry and entry['account']==account:
            return key
    return None


def _url(value, internal=False):
    value = value.strip().rstrip('/')
    parsed = urlsplit(value)
    require((parsed.scheme in (('https','http') if internal else ('https',)) or jelly_config.docker_endpoint(value))
            and parsed.hostname and parsed.username is None and not parsed.query
            and not parsed.fragment and not re.search(r'[\s\\]', value) and value.isprintable(),
            'Configure une adresse HTTPS personnelle pour Jellyfin.')
    return value


def _config():
    cfg = jelly_config.connection()
    base = _url(cfg['url'], internal=True)
    return base, dict(cfg, url=_url(os.getenv('JELLYFIN_PLAYLIST_URL') or base))


def connection():
    """Transport configuration only. No management credential is used by Quick Connect."""
    return _config()[1]


def _id(value):
    user = UUID(value)
    require(user.int)
    return user.hex


def _call(url, path, *, method='GET', device=None, token=None, body=None, query=None):
    require(jelly_config.enabled(), 'Module Jellyfin désactivé.')
    # No redirect following, proxy environment, cookies or HTTP client URL logging.
    parts = urlsplit(url)
    secure = parts.scheme=='https'
    require(secure or jelly_config.docker_endpoint(url) or (path=='/System/Info/Public' and not device and not token and not query))
    cls = http.client.HTTPSConnection if secure else http.client.HTTPConnection
    conn = cls(parts.hostname, parts.port, timeout=6)
    headers = {'Accept':'application/json'}
    if device:
        auth = f'MediaBrowser Client="SupraBox", Device="Playlists", DeviceId="{device}", Version="1.0"'
        if token:
            auth += f', Token="{token}"'
        headers['Authorization'] = auth
    if body is not None:
        headers['Content-Type'] = 'application/json'
        body = json.dumps(body).encode()
    with performance.measure('jellyfin'):
        try:
            require(jelly_config.enabled(), 'Module Jellyfin désactivé.')
            conn.request(method, parts.path+path+('?' + urlencode(query) if query else ''),
                     body=body, headers=headers)
            response = conn.getresponse()
            if response.status in (429,500,502,503,504):
                raise OSError('Service temporairement indisponible')
            if path=='/QuickConnect/Connect' and response.status in (400,404,410):
                raise Refused('Code expiré ou refusé par Jellyfin. Demande un nouveau code.')
            require(response.status in (200,204))
            raw = response.read(1048577)
            require(len(raw)<=1048576)
            return json.loads(raw) if raw else {}
        finally:
            conn.close()


ERRORS = (sqlite3.Error, Refused, KeyError, ValueError, TypeError, AttributeError, OSError,
          http.client.HTTPException, RecursionError)


def _server():
    require(jelly_config.enabled(), 'Module Jellyfin désactivé.')
    base,cfg = _config()
    require(cfg['users'], 'Aucun profil Jellyfin autorisé dans les paramètres.')
    info = _call(cfg['url'], '/System/Info/Public')
    require(re.fullmatch('[a-zA-Z0-9_-]{1,128}',info['Id'])
            and re.fullmatch('[a-zA-Z0-9.+_-]{1,64}',info['Version']))
    if base != cfg['url']:
        local = _call(base, '/System/Info/Public')
        require(local['Id']==info['Id'] and local['Version']==info['Version'],
                'Les deux adresses Jellyfin ne correspondent pas au même serveur.')
    return cfg, dict(url=cfg['url'], serverId=info['Id'], version=info['Version'])


def _enabled(server):
    require(_call(server['url'],'/QuickConnect/Enabled') is True,
            'Quick Connect est désactivé sur Jellyfin.')


def _revoke(entry):
    if entry.get('token'):
        try:
            require(_call(entry['url'],'/System/Info/Public')['Id']==entry['serverId'])
            _call(entry['url'],'/Sessions/Logout',method='POST',device=entry['deviceId'],
                  token=entry['token'])
        except ERRORS:
            return False
    return True


def _drop(key):
    with _guard:
        entry = _sessions.pop(key,None)
    if entry:
        entry['timer'].cancel()
        return _revoke(entry)
    return True


def _store(data, seconds):
    key = secrets.token_hex(32)
    timer = threading.Timer(seconds, _drop, args=(key,))
    timer.daemon = True
    entry = dict(data, account=privacy.account(), expiresAt=int(time.time())+seconds, timer=timer, mutex=threading.Lock())
    with _guard:
        require(len(_sessions)<128, 'Trop de connexions en cours. Réessaie plus tard.')
        _sessions[key] = entry
        timer.start()
    return key, entry


def _cookie(response, key=None, seconds=0):
    try:
        name,secure=_browser()
    except Refused:
        return response
    # On a trusted LAN also allow the same verified connection for discovery and logout.
    for path in (('/',) if secure else ('/api/playlists','/discover','/auth/logout','/api/listens')):
        response.set_cookie(name, key or '', max_age=seconds, path=path, secure=secure,
                            httponly=True, samesite='Strict')
    return response


def _state(reason='', available=False, entry=None):
    linked = bool(entry and entry.get('token'))
    return dict(connected=linked,available=available,reason=reason,
                actor=entry['actor'] if linked else None, name=entry['name'] if linked else '',
                persistent=bool(entry and 'sealed' in entry),
                expiresAt=entry.get('expiresAt') if entry else None,
                canPublish=bool(linked and entry['privateVerified']))


def _verify(entry, cfg):
    require(entry['token']!=cfg['key'])
    me = _call(entry['url'],'/Users/Me',device=entry['deviceId'],token=entry['token'])
    require(_id(me['Id'])==entry['actor'] and entry['actor'] in cfg['users']
            and not (me.get('Policy') or {}).get('IsDisabled'),
            'Ce profil Jellyfin n’est pas autorisé.')
    if me.get('ServerId'):
        require(me['ServerId']==entry['serverId'])
    entry['name'] = cfg['users'][entry['actor']]
    # Explicit, operator-attested server/version pair only.
    entry['privateVerified'] = cfg.get('privateServer', os.getenv('JELLYFIN_PLAYLIST_PRIVATE_VERIFIED')) == (
        entry['serverId']+'@'+entry['version'])


def _exchange(entry, cfg):
    device = entry['deviceId']
    state = _call(entry['url'],'/QuickConnect/Connect',device=device,query={'secret':entry['secret']})
    require(state.get('Secret',entry['secret'])==entry['secret'])
    require(state.get('DeviceId',device)==device)
    if state['Authenticated'] is False:
        return None
    require(state['Authenticated'] is True)
    auth = _call(entry['url'],'/Users/AuthenticateWithQuickConnect',method='POST',
                 device=device,body={'Secret':entry['secret']})
    token = auth['AccessToken']
    require(token!=cfg['key'] and re.fullmatch('[a-zA-Z0-9._-]{1,256}',token))
    data = {k:entry[k] for k in ('url','serverId','version','deviceId')}
    data['token'] = token
    try:
        require(auth['ServerId']==entry['serverId'])
        require((auth.get('SessionInfo') or {}).get('DeviceId',device)==device)
        data['actor'] = _id(auth['User']['Id'])
        _verify(data,cfg)
        return data
    except ERRORS:
        _revoke(data)
        raise


def _linked(entry):
    # Revalidate on each use, including unattended runs. Never send a token
    # to another server, even if a configured URL has been reassigned.
    cfg,server = _server()
    require(entry['url']==server['url'] and entry['serverId']==server['serverId'],
            'Serveur différent. Dissocie Jellyfin avant de changer de serveur.')
    entry['version']=server['version']
    require(jelly_link.active(entry) and entry['actor'] in cfg['users'])
    _verify(entry,cfg)
    require(jelly_link.active(entry))
    return entry


def _current(check=False, probe=True):
    require(jelly_config.enabled(), 'Module Jellyfin désactivé.')
    key = _key()
    with _guard:
        entry = _sessions.get(key)
    if not entry:
        saved = jelly_link.load(privacy.account())
        if saved:
            return None,_linked(saved)
        if not probe:
            return None,None
        _,server = _server()
        _enabled(server)
        return None,None
    with entry['mutex']:
        with _guard:
            if _sessions.get(key) is not entry:
                return None,None
        try:
            require(entry['expiresAt']>time.time(), 'Connexion expirée.')
            cfg,server = _server()
            require(all(entry[k]==v for k,v in server.items()), 'Le serveur Jellyfin a changé.')
            data = None
            if 'token' in entry:
                _verify(entry,cfg)
            elif check:
                data = _exchange(entry,cfg)
            with _guard:
                valid = _sessions.get(key) is entry and entry['expiresAt']>time.time()
                if valid and data:
                    _sessions.pop(key)
                    entry['timer'].cancel()
            if data:
                try:
                    require(valid, 'Connexion expirée.')
                    if entry.get('remember'):
                        return None,jelly_link.save(entry['account'],data)
                    return _store(data,LIFETIME)
                except ERRORS:
                    _revoke(data)
                    raise
            require(valid, 'Connexion expirée.')
            return None,entry
        except (OSError,http.client.HTTPException):
            if 'secret' in entry and entry['expiresAt']>time.time():
                return None,entry
            # No access while offline. Keep the existing deadline and verify
            # identity again on the next request, without renewing the cookie.
            raise
        except ERRORS:
            _drop(key)
            raise


def owner_session():
    """Trusted adapter for PLAYLIST_OWNER_SESSION. Never serialize this return value."""
    if not has_request_context():
        return None
    try:
        _,entry = _current(probe=False)
        if entry and 'token' in entry:
            return {k:entry[k] for k in ('url','token','serverId','version','actor',
                                          'privateVerified','deviceId')}
    except ERRORS:
        pass
    return None


@bp.before_request
def require_account():
    privacy.account()


def disconnect_current():
    """Call before invalidating SupraBox credentials. Never revoke another account's token."""
    try:
        return _drop(_key())
    except ERRORS:
        return False


@bp.after_request
def no_cache(response):
    response.headers['Cache-Control']='no-store'
    response.headers['X-SupraBox-Time']=str(int(time.time()))
    return response


@bp.post('/start')
def start():
    try:
        _browser()
        _,server = _server()
        _enabled(server)
        require(not jelly_link.load(privacy.account()), 'Dissocie d’abord la connexion enregistrée.')
        body=request.get_json(silent=True)
        remember=isinstance(body,dict) and body.get('remember') is True
        device = secrets.token_hex(16)
        result = _call(server['url'],'/QuickConnect/Initiate',method='POST',device=device)
        require(re.fullmatch('[0-9]{6}',result['Code']) and result['Secret']
                and isinstance(result['Secret'],str) and len(result['Secret'])<=512)
        require(result.get('DeviceId',device)==device)
        _drop(_key())
        key,entry = _store(dict(server,remember=remember,deviceId=device,secret=result['Secret'],code=result['Code']),PENDING)
        return _cookie(jsonify(code=result['Code'],expiresAt=entry['expiresAt']),key,PENDING)
    except ERRORS as exc:
        reason = str(exc) if isinstance(exc,Refused) else FAIL
        return jsonify(error=reason,reason=reason),409


@bp.get('')
@bp.post('/check')
def status():
    if not jelly_config.enabled():
        state = _state('Module Jellyfin désactivé.')
        state.update(pending=False, needsUnlink=jelly_link.exists(privacy.account()))
        return jsonify(state)
    check = request.method=='POST'
    try:
        key,entry = _current(check)
        pending = bool(entry and 'secret' in entry)
        state = _state('En attente de validation dans Jellyfin.' if pending else '',True,entry)
        state['pending'] = pending
        if pending:
            state['code']=entry['code']
        if check and not entry:
            state['reason']='Session introuvable. Vérifie les cookies et l’adresse de SupraBox puis demande un nouveau code.'
        if not _browser()[1]:
            state['lan']=True
        response = jsonify(state)
        if check and state['persistent']:
            return _cookie(response)
        return _cookie(response,key,LIFETIME) if key else response
    except (OSError,http.client.HTTPException):
        state = _state('Jellyfin est temporairement indisponible. Réessaie avec « Revérifier ».')
        preserve = True
    except ERRORS as exc:
        state = _state(str(exc) if isinstance(exc,Refused) else FAIL)
        preserve = False
    try:
        _browser()
        state['needsUnlink']=jelly_link.exists(privacy.account())
    except ERRORS:
        pass
    if check:
        state['pending'] = False
    return jsonify(state) if preserve else _cookie(jsonify(state))


@bp.post('/logout')
def logout():
    revoked=True
    try:
        revoked = _drop(_key())
        try:
            saved = jelly_link.detach(privacy.account())
        except (ValueError,OSError,KeyError,TypeError):
            revoked=False
            raise
        if saved:
            revoked=False
            cfg,server = _server()
            revoked = saved['url']==server['url'] and saved['serverId']==server['serverId'] and _revoke(saved)
        _,server = _server()
        _enabled(server)
        state = _state(available=True)
        state['lan']=not _browser()[1]
    except ERRORS as exc:
        state = _state(str(exc) if isinstance(exc,Refused) else FAIL)
    if not revoked:
        state['reason'] = 'Déconnexion locale effectuée. Vérifie les appareils dans Jellyfin.'
    return _cookie(jsonify(state))


def has_owner(account,owner):
    saved = jelly_link.load(account)
    if saved and saved['actor']==owner:
        return saved
    with _guard:
        return next((e for e in _sessions.values() if e['account']==account and
                     e.get('actor')==owner and e.get('token') and e['expiresAt']>time.time()),None)


def still_active(entry):
    if 'sealed' in entry:
        return jelly_link.active(entry)
    with _guard:
        return entry['expiresAt']>time.time() and any(e is entry for e in _sessions.values())


def scheduled_owner(account,owner):
    """Reuse a live session for an explicitly scheduled account/owner pair. Never extend its lifetime."""
    if not jelly_config.enabled():
        return None
    entry = has_owner(account,owner)
    if entry is None:
        return None
    if 'sealed' in entry:
        return _linked(entry)
    with entry['mutex']:
        cfg,server = _server()
        require(still_active(entry) and all(entry[k]==v for k,v in server.items()))
        _verify(entry,cfg)
        require(still_active(entry))
        return entry
