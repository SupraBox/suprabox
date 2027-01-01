"""Private connections for Jellyfin."""
import secret_store
import os
import re
from urllib.parse import urlsplit

import requests
from flask import Blueprint, request, jsonify
import pipeline as m
import performance
import module_policy

bp = Blueprint('jelly_config', __name__)


def path():
    return m.STATE / 'jellyfin-connection.json'


def connection():
    try:
        return secret_store.read(path())
    except FileNotFoundError:
        users = {}
        for pair in os.getenv('JELLYFIN_PROFILES', '').split(','):
            uid, _, label = pair.strip().partition('=')
            uid = uid.replace('-', '').lower()
            if re.fullmatch('[a-f0-9]{32}', uid):
                users[uid] = label.strip() or uid[:8]
        return dict(url=os.getenv('JELLYFIN_URL', '').rstrip('/'),
                    key=secret_store.option('JELLYFIN_API_KEY'), users=users)


def enabled():
    return module_policy.enabled('jellyfin')


def configured():
    cfg = connection()
    return bool(cfg['url'] and cfg['key'])


def measured_request(send, *args, **kwargs):
    if not enabled():
        raise requests.RequestException('Module Jellyfin désactivé.')
    with performance.measure('jellyfin'):
        return send(*args, **kwargs)


def headers(cfg):
    return {'Authorization': 'MediaBrowser Client="SupraBox", Device="Docker", DeviceId="suprabox", Version="1.4.4-beta.1", Token="'+cfg['key']+'"'}


def persist(cfg, destination=None):
    secret_store.write(destination or path(),cfg)


def public(cfg):
    return jsonify(url=cfg['url'], hasKey=bool(cfg['key']), users=cfg['users'],
                   privateConfigured=bool(cfg.get('privateServer',os.getenv('JELLYFIN_PLAYLIST_PRIVATE_VERIFIED'))))


def private_access(old, data):
    import playlist_sync as sync
    if data['action']=='private-disable':
        cfg=dict(old,privateServer='')
    else:
        name=data.get('name')
        if not isinstance(name,str) or not name.strip():
            return 'Indique le nom exact de la playlist privée à vérifier.',400
        try:
            api=sync.session_api()
            matches=[k for k,v in sync.planner.index(api.get,api.actor,'Playlist').items()
                     if v['Name']==name.strip()]
            if len(matches)!=1:
                return 'Choisis une playlist Jellyfin privée existante avec un nom unique.',409
            snapshot=sync.planner.snapshot(api.get,api.actor,matches[0],name.strip())
            proof=sync.fingerprint([api.identity,api.server,api.actor,snapshot])
            if data['action']=='private-check':
                return jsonify(proof=proof,version=api.version)
            if data.get('confirm') is not True or proof!=data.get('proof'):
                return 'Refais la vérification et confirme la confidentialité.',409
            cfg=dict(old,privateServer=api.server_id+'@'+api.version)
        except sync.Blocked:
            return 'Vérifie ta connexion personnelle Jellyfin et le serveur enregistré.',409
        except (ValueError,TypeError,KeyError,AttributeError,OSError):
            return 'Playlist partagée ou confidentialité impossible à vérifier.',409
    if connection()!=old:
        return 'Configuration modifiée. Actualise la page.',409
    persist(cfg)
    return public(cfg)


@bp.route('/admin/jellyfin', methods=['GET','POST'])
def admin():
    old = connection()
    if request.method == 'GET':
        return public(old)
    data = request.get_json()
    if not isinstance(data, dict):
        return 'Configuration incorrecte.',400
    if data.get('action') == 'disconnect':
        cfg = dict(url='',key='',users={},privateServer='')
        persist(cfg)
        return public(cfg)
    if not enabled():
        return 'Module Jellyfin désactivé.',409
    if data.get('action') in ('private-check','private-enable','private-disable'):
        return private_access(old,data)
    url, key = data.get('url'), data.get('key','')
    if not isinstance(url,str) or not isinstance(key,str):
        return 'Adresse ou clé invalide.',400
    url = url.strip().rstrip('/')
    try:
        parts = urlsplit(url)
        _ = parts.port
        if (parts.scheme not in ('http','https') or not parts.hostname or parts.username is not None
                or parts.query or parts.fragment or any(x.isspace() for x in url) or chr(92) in url):
            raise ValueError()
    except ValueError:
        return 'Indique une adresse HTTP ou HTTPS sans identifiants ni paramètres.',400
    key = key.strip() or (old['key'] if url == old['url'] else '')
    if not re.fullmatch('[a-zA-Z0-9._-]{1,256}',key):
        return 'Saisis une clé API pour cette adresse Jellyfin.',400
    cfg = dict(url=url,key=key)
    try:
        response = measured_request(requests.get, url+'/Users',headers=headers(cfg),timeout=(4,10),allow_redirects=False)
        if response.status_code in (401,403):
            return 'Accès refusé. Vérifie la clé et le droit de lister les utilisateurs.',403
        if response.status_code != 200:
            raise ValueError()
        users = {}
        for user in response.json():
            uid = user['Id'].replace('-','').lower()
            if re.fullmatch('[a-f0-9]{32}',uid) and isinstance(user['Name'],str):
                users[uid] = user['Name']
    except (requests.RequestException,ValueError,TypeError,KeyError,AttributeError):
        return 'Impossible de lire les utilisateurs Jellyfin. Vérifie le serveur.',502
    if data.get('action') == 'test':
        return jsonify(users=users)
    selected = data.get('users')
    if data.get('action') != 'save' or not isinstance(selected,list) or not all(
            isinstance(u,str) and u in users for u in selected):
        return 'Actualise la liste des utilisateurs.',400
    if url!=old['url'] or key!=old['key']:
        cfg['privateServer']=''
    elif 'privateServer' in old:
        cfg['privateServer']=old['privateServer']
    cfg['users'] = {u:users[u] for u in selected}
    persist(cfg)
    return public(cfg)


def docker_endpoint(url):
    # Only the configured internal service, never arbitrary HTTP or redirects.
    return url=='http://jellyfin:8096' and connection()['url'].rstrip('/')==url
