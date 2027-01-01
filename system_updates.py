"""Admin inventory only. No listener, installer, remote commands or Docker access."""
from contextlib import closing, contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import threading
import time

from flask import Blueprint, abort, jsonify, request
from packaging.version import Version

import dependencies
import performance
import pipeline

bp = Blueprint('system_updates', __name__)
CHANNELS = ('stable', 'beta', 'dev')
CATALOG = Path('/updates/releases.json')
CAPABILITIES = {'display-read', 'dlna-relay', 'inventory', 'health', 'audio-analysis'}
PRESENCE_SECONDS = 120
_refresh = threading.Lock()


@contextmanager
def database(*, existing=False):
    path = pipeline.STATE / 'system-updates.sqlite3'
    # Polling should never create a database or take a write lock just to read it.
    if existing:
        with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db, db:
            db.row_factory = sqlite3.Row
            yield db
        return
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN IMMEDIATE')
        db.execute("""CREATE TABLE IF NOT EXISTS settings (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), channel TEXT, checked INTEGER, latest TEXT)""")
        db.execute("INSERT OR IGNORE INTO settings VALUES(1,'stable',NULL,'{}')")
        db.execute("""CREATE TABLE IF NOT EXISTS agents (
            id TEXT PRIMARY KEY, name TEXT, version TEXT, capabilities TEXT, digest BLOB, seen INTEGER)""")
        db.execute('CREATE TABLE IF NOT EXISTS agent_owners(agent TEXT PRIMARY KEY,owner TEXT NOT NULL)')
        yield db


def valid_version(value):
    return isinstance(value, str) and len(value)<=64 and bool(re.fullmatch(
        r'\d{1,8}\.\d{1,8}\.\d{1,8}(?:-(?:alpha|beta|rc|dev)\.\d{1,8})?', value, re.ASCII))


def register_agent(name, version, capabilities, *, owner=None):
    """Trusted local provisioning only. The credential is returned once."""
    if (not isinstance(name, str) or not name.strip() or len(name)>64 or not name.isprintable()
            or not valid_version(version) or not isinstance(capabilities, list) or not capabilities
            or not all(isinstance(c, str) and c in CAPABILITIES for c in capabilities)):
        raise ValueError('Invalid agent')
    if 'display-read' in capabilities and (capabilities!=['display-read'] or not owner):
        raise ValueError('Dedicated display required')
    uid, token = secrets.token_hex(16), secrets.token_hex(32)
    with database() as db:
        if 'dlna-relay' in capabilities and (list(capabilities) != ['dlna-relay'] or
                db.execute('SELECT 1 FROM agents WHERE capabilities=?', (json.dumps(['dlna-relay']),)).fetchone()):
            raise ValueError('Un seul relais dédié est autorisé.')
        db.execute('INSERT INTO agents VALUES(?,?,?,?,?,NULL)',
                   (uid, name.strip(), version, json.dumps(sorted(set(capabilities))),
                    hashlib.sha256(token.encode()).digest()))
        if owner:
            db.execute('INSERT INTO agent_owners VALUES(?,?)',(uid,owner))
    return uid, token


def heartbeat(uid, token, version):
    """Presence only. Never accept permissions or another identity from a peer."""
    if not valid_version(version) or not isinstance(uid,str) or not isinstance(token,str) or len(token)!=64:
        return False
    with database() as db:
        row = db.execute('SELECT digest FROM agents WHERE id=?', (uid,)).fetchone()
        if not row or not hmac.compare_digest(row['digest'], hashlib.sha256(token.encode()).digest()):
            return False
        db.execute('UPDATE agents SET version=?,seen=? WHERE id=?', (version, int(time.time()), uid))
    return True


@bp.post('/admin/system-updates/agents/<agent_id>/revoke')
def revoke(agent_id):
    with database() as db:
        db.execute('DELETE FROM agent_owners WHERE agent=?',(agent_id,))
        db.execute('DELETE FROM agents WHERE id=?', (agent_id,))
    import relay_core
    relay_core.disconnect(agent_id)
    return '', 204


def channel_version(channel, version):
    if channel not in CHANNELS or not valid_version(version):
        return False
    if channel=='stable':
        return '-' not in version
    if channel=='beta':
        return '-' not in version or '-beta.' in version or '-rc.' in version
    return True


def releases():
    try:
        with CATALOG.open('rb') as stream:
            raw = stream.read(16385)
        if len(raw)<=16384:
            data = json.loads(raw)
            if isinstance(data, dict):
                return {k:v for k,v in data.items() if channel_version(k,v)}
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def component(key, name, version, latest):
    status = 'unknown'
    if latest:
        try:
            if key in dependencies.DEB:
                result = subprocess.run(['dpkg','--compare-versions',latest,'gt',version],
                                        timeout=3, capture_output=True)
                if result.returncode not in (0,1):
                    raise ValueError()
                newer = result.returncode==0
            else:
                newer = Version(latest)>Version(version)
            status = 'available' if newer else 'current'
        except (ValueError, OSError, subprocess.SubprocessError):
            latest = None
    return dict(id=key,name=name,version=version,status=status,latest=latest)


def refresh():
    if not _refresh.acquire(False):
        abort(409)
    try:
        if not dependencies.lock.acquire(False):
            abort(409)
        dependencies.refresh()  # Releases its own lock, including on failure.
        latest = {k:v for k,v in dependencies.latest.items()
                  if k in dependencies.DEB or k in dependencies.PIP}
        latest['suprabox'] = releases()
        with database() as db:
            db.execute('UPDATE settings SET checked=?,latest=?', (int(time.time()), json.dumps(latest)))
    finally:
        _refresh.release()


def snapshot():
    path = pipeline.STATE / 'system-updates.sqlite3'
    if path.is_symlink():
        abort(503)
    if not path.exists():
        return 'stable', None, '{}', []
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
            return 'stable', None, '{}', []
        channel, checked, raw = db.execute('SELECT channel,checked,latest FROM settings').fetchone()
        now = int(time.time())
        agents = [dict(id=uid,name=name,version=version,capabilities=json.loads(caps),
                       online=seen is not None and 0<=now-seen<PRESENCE_SECONDS)
                  for uid,name,version,caps,seen in db.execute(
                      'SELECT id,name,version,capabilities,seen FROM agents ORDER BY name,id')]
    return channel, checked, raw, agents


@bp.route('/admin/system-updates', methods=['GET','POST'])
def inventory():
    if request.method=='POST':
        body = request.get_json()
        if not isinstance(body,dict) or len(body)!=1:
            abort(400)
        if body.get('channel') in CHANNELS:
            with database() as db:
                db.execute('UPDATE settings SET channel=?', (body['channel'],))
        elif body.get('refresh') is True:
            refresh()
        else:
            abort(400)
    channel, checked, raw, agents = snapshot()
    from bridge_agents import ROLES, release
    for agent in agents:
        for kind, capability in ROLES.items():
            if agent['capabilities']==[capability]:
                agent.update(kind=kind, **release(kind,channel,agent['version']))
    latest = json.loads(raw)
    version = performance.APP_VERSION
    announced = latest.get('suprabox',{}).get(channel)
    components = [component('suprabox','SupraBox',version,
                            announced if channel_version(channel,announced) else None)]
    try:
        packages = dependencies.installed()
    except (OSError, subprocess.SubprocessError, LookupError, ImportError, ValueError):
        packages = {}
    components.extend(component(key,dependencies.DEB.get(key,key),installed,latest.get(key))
                      for key,installed in packages.items())
    return jsonify(version=version,channel=channel,checkedAt=checked,components=components,agents=agents)
