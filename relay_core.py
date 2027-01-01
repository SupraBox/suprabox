"""One outbound Linux DLNA relay per single-process Core. No command replay."""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time

from flask import abort, g, jsonify, request

import module_policy
import system_updates
from upnp import Error, PlayRefused, FormatError, UnsupportedSeek, UnsupportedNext, lan

_lock = threading.Lock()
_pending = {}
_peer = None


def enabled():
    return os.getenv('SUPRABOX_DLNA_MODE', 'direct') == 'relay'


def with_hdmi():
    return os.getenv('SUPRABOX_DLNA_MODE') == 'direct-hdmi'


def accepts_bridge():
    return enabled() or with_hdmi()


def identity():
    if not accepts_bridge() or not request.is_secure or not module_policy.enabled('dlna'):
        return None
    if hasattr(g, 'relay_uid'):
        return g.relay_uid
    match = re.fullmatch(r'Bearer ([a-f0-9]{32})\.([a-f0-9]{64})',
                         request.headers.get('Authorization', ''))
    if not match:
        return None
    uid, token = match.groups()
    try:
        if not _verify(uid, token):
            return None
    except sqlite3.Error:
        return None
    g.relay_uid = uid
    return uid


def _verify(uid, token):
    with system_updates.database(existing=True) as db:
        row = db.execute('SELECT digest,capabilities,seen FROM agents WHERE id=?', (uid,)).fetchone()
        if not row or json.loads(row['capabilities']) != ['dlna-relay'] or not hmac.compare_digest(
                row['digest'], hashlib.sha256(token.encode()).digest()):
            return None
        now = int(time.time())
        if not row['seen'] or now - row['seen'] >= 30:
            db.execute('UPDATE agents SET seen=? WHERE id=?', (now, uid))
    return True


def connected():
    return _peer is not None and time.monotonic() - _peer[2] < 6


def disconnect(uid):
    global _peer
    import dlna
    with _lock:
        if _peer and _peer[0] == uid:
            _peer = None
        for task in _pending.values():
            if task['peer'][0] == uid:
                task['reply'] = {'error': 'revoked'}
                task['event'].set()
    with dlna.lock:
        for key, device in list(dlna.devices.items()):
            if device.get('relay') == uid:
                del dlna.devices[key]
        for key, session in list(dlna.sessions.items()):
            if session['device'].get('relay') == uid:
                dlna.revoke(key)


def _project(uid, origin, frame):
    """Update display telemetry only. The controller still owns queue advancement."""
    import dlna
    if not isinstance(frame, dict):
        return
    stream, playing, ms = (frame.get(k) for k in ('stream', 'playing', 'positionMs'))
    if (not isinstance(stream, str) or not re.fullmatch('[a-f0-9]{64}', stream)
            or type(playing) is not bool or type(ms) is not int or not 0 <= ms <= 86400000):
        return
    with dlna.lock:
        now = time.monotonic()
        for parent in dlna.sessions.values():
            device = parent['device']
            if (device.get('relay') != uid or device.get('origin') != origin
                    or device.get('receiver') != '0'*32 or parent.get('revoked') or parent['until'] <= now):
                continue
            for item in (parent, parent.get('upcoming')):
                if not item or item.get('revoked') or item['until'] <= now:
                    continue
                if hashlib.sha256(item['uri'].encode()).hexdigest() == stream:
                    item['projection'] = (now, ms + round(item['offset']*1000), playing)
                    return


def poll():
    global _peer
    uid = identity()
    if not uid:
        abort(403)
    if not request.content_length or request.content_length > 65536:
        abort(413)
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400)
    origin = body.get('origin')
    try:
        addr = lan(origin)
        if not addr.port or origin != f'http://{addr.hostname}:{addr.port}':
            abort(400)
    except Error:
        abort(400)
    if 'projection' in body:
        _project(uid, origin, body['projection'])
    with _lock:
        _peer = (uid, origin, time.monotonic())
        key = body.get('id')
        task = _pending.get(key) if isinstance(key, str) else None
        if task and task['sent'] and task['peer'] == _peer[:2] and not task['event'].is_set():
            task['reply'] = body
            task['event'].set()
        for job in _pending.values():
            if not job['sent'] and job['peer'] == _peer[:2]:
                job['sent'] = True
                return jsonify(job['payload'])
    return '', 204


class StatusTimeout(Error):
    """No answer to a read-only transport poll."""


def _send(peer, action, device=None, args=None):
    key = secrets.token_hex(16)
    task = dict(peer=peer, sent=False, event=threading.Event(),
                payload=dict(id=key, action=action, device=device, args=args or {}))
    with _lock:
        if not accepts_bridge() or not connected() or _peer[:2] != peer:
            raise Error('Relais Linux hors ligne ou modifié. Relance la découverte.')
        if len(_pending) >= 8:
            raise Error('Relais Linux occupé.')
        _pending[key] = task
    try:
        if not task['event'].wait(12 if action in ('discover','SetAVTransportURI','BridgeVolume','PrepareHDMI') else 6):
            if action=='GetTransportInfo' and device=='0'*32:
                raise StatusTimeout('État HDMI non confirmé.')
            raise Error('Le relais Linux ne répond pas. Vérifie le récepteur avant de réessayer.')
        reply = task['reply']
        if action=='SetNextAVTransportURI' and reply.get('error')=='unsupportedNext':
            raise UnsupportedNext('Préchargement indisponible.')
        if reply.get('error') == 'seek':
            raise UnsupportedSeek('Déplacement refusé.')
        if action=='Play' and reply.get('error')=='play701':
            raise PlayRefused()
        if reply.get('error') == 'format':
            raise FormatError('Format refusé par le récepteur.')
        if 'error' in reply:
            raise Error('Aucun récepteur autorisé disponible.' if action == 'discover'
                        else 'Commande refusée par le relais ou le récepteur.')
        return reply.get('result')
    finally:
        with _lock:
            _pending.pop(key, None)


def discover():
    peer = _peer
    if not peer:
        raise Error('Relais Linux hors ligne. Vérifie sa connexion à SupraBox.')
    uid, origin, _ = peer
    result = _send((uid, origin), 'discover')
    if not isinstance(result, list) or not 1 <= len(result) <= 12:
        raise Error('Aucun récepteur autorisé disponible.')
    devices = []
    addresses = set()
    keys = set()
    for item in result:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ('id','name','ip')):
            raise Error('Récepteur invalide.')
        key = item['id']
        if not re.fullmatch('[a-f0-9]{32}', key) or lan('http://' + item['ip']).hostname != item['ip']:
            raise Error('Récepteur invalide.')
        if (item['ip']==lan(origin).hostname) != (key=='0'*32):
            raise Error('Adresse dédiée au moteur local.')
        if item['ip'] in addresses or key in keys:
            raise Error('Adresses ou identifiants de récepteurs ambigus.')
        addresses.add(item['ip'])
        keys.add(key)
        route = dict(relay=uid, origin=origin, receiver=key, control=f'relay:{uid}:{key}')
        device = dict(route, name=item['name'][:100], ip=item['ip'])
        if key=='0'*32 and item.get('prepareHDMI') is True:
            device['prepareHDMI']=True
        if key!='0'*32 and item.get('airplay') is True:
            device['airplay']=True
        if (key=='0'*32 or device.get('airplay')) and item.get('batchVolume') is True:
            device['batchVolume']=True
        if key=='0'*32 and item.get('volumeStep')==5:
            device['volumeStep']=5
        if item.get('manager'):
            device['manager'] = route
        if item.get('relativeHK') is True:
            device['relativeHK']=True
        if item.get('rendering'):
            device['rendering'] = route
        devices.append(device)
    return devices


class HDMIUnavailable(Error):
    pass


def prepare_hdmi(device):
    if not device.get('prepareHDMI') or device.get('receiver')!='0'*32:
        return
    import bridge_agents
    with system_updates.database(existing=True) as db:
        row = db.execute('SELECT owner FROM agent_owners WHERE agent=?',(device['relay'],)).fetchone()
        if not row:
            return
        power = bridge_agents._power(db,row[0])
        avr = bridge_agents._avr_wake(db,row[0])
    if not (power['cec'] or avr):
        return
    if command(device,'PrepareHDMI',dict(tv=power['cec'],avr=avr)).get('ready')!='1':
        raise HDMIUnavailable('Sortie HDMI indisponible après le réveil CEC. Vérifie l’ampli et son entrée HDMI.')


def command(device, action, args):
    result = _send((device['relay'], device['origin']), action, device['receiver'], args)
    if not isinstance(result, dict) or not all(isinstance(v, str) for v in result.values()):
        raise Error('Réponse du relais invalide.')
    return result


if __name__ == '__main__':
    uid, token = system_updates.register_agent('Linux DLNA', '1.4.4-alpha.3', ['dlna-relay'])
    print(uid + '.' + token)
