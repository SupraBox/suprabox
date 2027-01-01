"""Optional Authelia code flow. Browser cookies hold no tokens or account claims."""
from collections import OrderedDict
import json
import secret_store
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import quote_plus, urlsplit

from authlib.integrations.requests_client import OAuth2Session
from authlib.oidc.core import CodeIDToken
from flask import Blueprint, abort, has_request_context, jsonify, redirect, request
from joserfc import jwt
from joserfc.jwk import KeySet
import requests

bp = Blueprint('oidc_auth', __name__)
CALLBACK = '/auth/oidc/callback'
COOKIE = '__Host-supra-oidc'
POLICY = ('autoCreate','syncRoles','allowedGroup','adminGroup')
DEFAULTS = dict(enabled=False, issuer='', clientId='', clientSecret='', redirectUri='',
                autoCreate=False, syncRoles=False, allowedGroup='', adminGroup='')
pending = OrderedDict()
lock = threading.RLock()
TTL = 300
# Keep only the most recent attempt in memory, never provider data.
last_attempt = None


def report(message):
    global last_attempt
    with lock:
        last_attempt = dict(at=int(time.time()), message=message)


class ClientRejected(Exception):
    pass



class Refused(Exception):
    pass


def require(ok):
    if not ok:
        raise Refused()


def path():
    import pipeline
    return pipeline.STATE/'oidc.json'


def read():
    try:
        return secret_store.read(path())
    except FileNotFoundError:
        return DEFAULTS.copy()


def enabled():
    try:
        # Keep the OIDC error path available even on a damaged configuration.
        # Local access is governed independently by accounts.local_enabled().
        return read()['enabled'] is not False
    except (OSError,ValueError,TypeError,KeyError,RuntimeError):
        return True


def write(cfg):
    secret_store.write(path(),cfg)
    pending.clear()


def public(cfg):
    result = {k:cfg[k] for k in DEFAULTS if k!='clientSecret'}
    result['lastAttempt'] = last_attempt
    result['secretConfigured'] = bool(cfg['clientSecret'])
    if not result['redirectUri']:
        result['redirectUri'] = 'https://'+request.host+CALLBACK
    return jsonify(result)


def https(value):
    # Explicit admin trust anchor. No credentials, ambiguous authorities or URL parameters.
    require(isinstance(value,str) and len(value)<=2048 and re.fullmatch(
        r'https://[a-zA-Z0-9.-]+(?::[0-9]+)?(?:/[a-zA-Z0-9._~/-]*)?',value))
    url = urlsplit(value)
    require(url.hostname and url.port!=0 and not set(url.path.split('/')) & {'.','..'})
    return url


def candidate(saved, body):
    cfg = {k:body.get(k,saved[k]) for k in DEFAULTS}
    for key,default in DEFAULTS.items():
        require(type(cfg[key]) is type(default))
        if isinstance(default,str):
            require(len(cfg[key])<=2048 and cfg[key].isprintable() and cfg[key]==cfg[key].strip())
    if not body.get('clientSecret'):
        require(all(cfg[k]==saved[k] for k in ('issuer','clientId')))
        cfg['clientSecret'] = saved['clientSecret']
    require(cfg['clientId'] and cfg['clientSecret'] and ':' not in cfg['clientId'])
    require(cfg['clientSecret'].isascii() and cfg['clientId'].isascii())
    require(not cfg['issuer'].endswith('/'))
    https(cfg['issuer'])
    require(https(cfg['redirectUri']).path==CALLBACK)
    require(all(len(cfg[k])<=255 for k in ('adminGroup','allowedGroup')))
    require(not cfg['adminGroup'] or cfg['adminGroup']!=cfg['allowedGroup'])
    return cfg


def get_json(url, token=None):
    headers = {'Accept':'application/json'}
    if token:
        headers['Authorization'] = 'Bearer '+token
    with requests.Session() as client:
        client.trust_env = False
        with client.get(url,headers=headers,allow_redirects=False,timeout=(4,8),stream=True) as response:
            require(response.status_code==200)
            raw = bytearray()
            for chunk in response.iter_content(16384):
                raw.extend(chunk)
                require(len(raw)<=1024*1024)
            data = json.loads(raw)
            require(isinstance(data,dict))
            return data


def discover(cfg):
    issuer = cfg['issuer']
    origin = https(issuer).netloc
    doc = get_json(issuer+'/.well-known/openid-configuration')
    require(doc['issuer']==issuer)
    for field,needed in [('response_types_supported','code'),('code_challenge_methods_supported','S256'),
                         ('token_endpoint_auth_methods_supported','client_secret_basic'),
                         ('id_token_signing_alg_values_supported','RS256')]:
        require(isinstance(doc[field],list) and needed in doc[field])
    endpoints = {}
    for key in ('authorization_endpoint','token_endpoint','userinfo_endpoint','jwks_uri'):
        require(https(doc[key]).netloc==origin)
        endpoints[key] = doc[key]
    return endpoints


def keys(url):
    entries = get_json(url)['keys']
    require(isinstance(entries,list) and 0<len(entries)<=64)
    signing = [k for k in entries if k['kty']=='RSA' and k.get('use','sig')=='sig'
               and k.get('alg','RS256')=='RS256' and 'd' not in k]
    require(signing and len({k['kid'] for k in signing})==len(signing))
    result = KeySet.import_key_set({'keys':signing})
    require(all(k.public_key.key_size>=2048 for k in result.keys))
    return result


def _commit(saved, cfg):
    import accounts
    with lock:
        try:
            if saved != read():
                raise accounts.Conflict('Configuration modifiée. Recharge la page.')
            if cfg == saved:
                return
            with accounts.oidc_change(disabling=not cfg['enabled'] and saved['enabled'],
                                      protect=saved['enabled']):
                write(cfg)
        except accounts.Conflict as exc:
            raise ValueError(str(exc)) from None
        except (OSError, sqlite3.Error, RuntimeError, KeyError) as exc:
            raise ValueError('Impossible de vérifier les accès ou d’enregistrer Authelia.') from None


def _verify(cfg):
    try:
        require(https(cfg['redirectUri']).netloc == request.host)
        keys(discover(cfg)['jwks_uri'])
    except Exception:
        raise ValueError('Vérifie l’adresse de retour, la découverte et les clés OIDC.') from None


def set_module_enabled(enabled: bool):
    """Admin POST only. Preserve the encrypted provider configuration on either transition."""
    import accounts
    if type(enabled) is not bool or not has_request_context() or request.method!='POST':
        raise ValueError('Demande de modification invalide.')
    user = accounts.current_user()
    if not user or user['role']!='admin' or not accounts.check_csrf():
        raise ValueError('Session administrateur invalide.')
    try:
        saved = read()
        require(type(saved['enabled']) is bool)
        if saved['enabled'] == enabled:
            return enabled
        cfg = dict(saved, enabled=enabled)
        if enabled:
            require(request.is_secure)
            candidate(saved, cfg)
            require(not cfg['clientSecret'].lower().startswith('$pbkdf2'))
    except (Refused, KeyError, TypeError, OSError, RuntimeError, ValueError):
        raise ValueError('Configure Authelia en HTTPS dans Utilisateurs et accès avant de l’activer.') from None
    if enabled:
        _verify(cfg)
    _commit(saved, cfg)
    return enabled


@bp.route('/admin/oidc', methods=['GET','POST'])
def admin():
    import accounts
    user = accounts.current_user()
    if not user or user['role']!='admin':
        abort(403)
    if request.method=='POST' and not accounts.check_csrf():
        abort(403)
    try:
        saved = read()
        if request.method=='GET':
            return public(saved)
        body = request.get_json(silent=True)
        require(isinstance(body,dict))
        action = body.get('action')
        require(action in ('save','test','disable'))
        if action!='disable' and not request.is_secure:
            return jsonify(error='Ouvre SupraBox en HTTPS pour configurer Authelia.'),400
        if action!='disable' and str(body.get('clientSecret','')).lower().startswith('$pbkdf2'):
            return jsonify(error='Saisis le Random Password original. Le Digest PBKDF2 est réservé à Authelia.'),400
        # Turning off an active provider never replaces its registered secret or policy.
        disabling = action=='disable' or (action=='save' and saved['enabled'] and body.get('enabled') is False)
        cfg = dict(saved,enabled=False) if disabling else candidate(saved,body)
    except (Refused,ValueError,KeyError,TypeError,OSError,RuntimeError):
        return jsonify(error='Configuration invalide. Vérifie les adresses HTTPS, les groupes et les identifiants.'),400
    if action=='test' or cfg['enabled']:
        try:
            _verify(cfg)
        except ValueError as exc:
            return jsonify(error=str(exc)),502
        if action=='test':
            return jsonify(ok=True,message='Découverte et clés vérifiées. Une connexion complète reste nécessaire pour tester le secret.')
    try:
        _commit(saved,cfg)
    except ValueError as exc:
        return jsonify(error=str(exc)),409
    return public(cfg)


def oauth(cfg):
    client = OAuth2Session(cfg['clientId'],cfg['clientSecret'],redirect_uri=cfg['redirectUri'],
                           scope='openid profile groups',code_challenge_method='S256',
                           token_endpoint_auth_method='client_secret_basic',default_timeout=(4,8))
    client.trust_env = False
    return client


def configuration():
    cfg = read()
    require(cfg['enabled'] is True and request.is_secure and
            request.host==https(cfg['redirectUri']).netloc)
    return cfg


def return_page():
    # Only known page paths, never query strings, actions or external URLs.
    from access_policy import PAGES
    page = request.args.get('next')
    return page if page in PAGES else '/'


def finish(success, page='/'):
    response = redirect(page if success else '/login?error=oidc',303)
    response.delete_cookie(COOKIE,secure=True,httponly=True,samesite='Lax')
    response.headers.update({'Cache-Control':'no-store','Referrer-Policy':'no-referrer'})
    return response


@bp.get('/auth/oidc/start')
def start():
    stage = "Vérifie le HTTPS et le domaine de retour."
    try:
        require(request.method=='GET')
        cfg = configuration()
        stage = "Vérifie la disponibilité de l’émetteur et ses paramètres OpenID."
        endpoints = discover(cfg)
        state, nonce, binding = (secrets.token_urlsafe(32) for _ in range(3))
        verifier = secrets.token_urlsafe(64)
        with oauth(cfg) as client:
            url,_ = client.create_authorization_url(endpoints['authorization_endpoint'],state=state,
                                                     nonce=nonce,code_verifier=verifier)
        with lock:
            require(cfg==read())
            while pending and (len(pending)>=512 or next(iter(pending.values()))['expires']<=time.monotonic()):
                pending.popitem(last=False)
            pending[state] = dict(page=return_page(),config=cfg,binding=binding,nonce=nonce,verifier=verifier,
                                  endpoints=endpoints,expires=time.monotonic()+TTL,issued=int(time.time()))
        response = redirect(url)
        response.set_cookie(COOKIE,binding,max_age=TTL,secure=True,httponly=True,samesite='Lax')
        response.headers.update({'Cache-Control':'no-store','Referrer-Policy':'no-referrer'})
        return response
    except Exception:
        report(stage)
        return finish(False)


def check_response(response):
    if response.status_code in (400,401) and len(response.content)<=16384:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload,dict) and payload.get('error') == 'invalid_client':
            raise ClientRejected
    require(response.status_code==200 and len(response.content)<=1024*1024)
    return response


def identity(cfg, flow, code):
    endpoints = flow['endpoints']
    with oauth(cfg) as client:
        client.register_compliance_hook('access_token_response',check_response)
        # RFC 6749 §2.3.1: form-encode both credentials before HTTP Basic.
        auth = requests.auth.HTTPBasicAuth(quote_plus(cfg['clientId']), quote_plus(cfg['clientSecret']))
        token = client.fetch_token(endpoints['token_endpoint'],grant_type='authorization_code',
                                   code=code,code_verifier=flow['verifier'],auth=auth,allow_redirects=False)
    access = token['access_token']
    require(isinstance(access,str) and access and token['token_type'].lower()=='bearer')
    signed = jwt.decode(token['id_token'],keys(endpoints['jwks_uri']),algorithms=['RS256'])
    require(signed.header['alg']=='RS256' and signed.header.get('kid'))
    client_id = cfg['clientId']
    claims = CodeIDToken(signed.claims,signed.header,
                         options={'iss':{'value':cfg['issuer']},'aud':{'value':client_id}},
                         params=dict(nonce=flow['nonce'],client_id=client_id,access_token=access))
    now = int(time.time())
    claims.validate(now=now,leeway=0)
    require(claims['iss']==cfg['issuer'] and claims['aud'] in (client_id,[client_id])
            and claims.get('azp',client_id)==client_id)
    require(all(type(claims[k]) is int for k in ('exp','iat','nbf') if k in claims))
    require(flow['issued']-60<=claims['iat']<=now<claims['exp'] and claims.get('nbf',now)<=now)
    subject = claims['sub']
    require(isinstance(subject,str) and 0<len(subject)<=255 and subject.isascii() and subject.isprintable())
    profile = get_json(endpoints['userinfo_endpoint'],access)
    require(profile['sub']==subject)
    username = profile['preferred_username']
    groups = profile.get('groups',[])
    require(isinstance(username,str) and username.strip() and username.isprintable())
    require(isinstance(groups,list) and all(isinstance(g,str) and g and g.isprintable() for g in groups))
    return subject,username,groups


@bp.get(CALLBACK)
def callback():
    stage = "Vérifie le HTTPS et le domaine de retour."
    try:
        import accounts
        cfg = configuration()
        stage = "Session absente, expirée ou déjà utilisée. Recommence dans le même navigateur."
        query = request.args
        require(request.method=='GET' and all(len(query.getlist(k))==1 for k in query))
        with lock:
            flow = pending.pop(query.get('state'),None)
        require(flow and flow['config']==cfg and flow['expires']>time.monotonic())
        require(secrets.compare_digest(flow['binding'],request.cookies.get(COOKIE,'')))
        stage = "Réponse d’autorisation refusée ou incomplète. Vérifie le consentement et l’émetteur."
        require('error' not in query and query.get('iss',cfg['issuer'])==cfg['issuer'])
        code = query.get('code')
        require(code and len(code)<=4096)
        stage = "Échec de l’échange ou de la validation des jetons. Vérifie les journaux Authelia et l’heure du serveur."
        subject,username,groups = identity(cfg,flow,code)
        with lock:
            require(cfg==read() and flow['expires']>time.monotonic())
            # Pass missing memberships too: the account engine revokes prior access.
            stage = "Accès au compte refusé. Vérifie le groupe requis, la création automatique et l’état du compte."
            user = accounts.login_oidc(cfg['issuer'],subject,username,groups,{k:cfg[k] for k in POLICY})
            require(user)
        report("Connexion réussie.")
        return finish(True,flow['page'])
    except ClientRejected:
        report("Client refusé par Authelia. Vérifie l’identifiant, le secret et la méthode client_secret_basic.")
        return finish(False)
    except Exception:
        report(stage)
        # Never echo provider exceptions, codes, claims, credentials or account state.
        return finish(False)
