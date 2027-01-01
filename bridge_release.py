"""Strict local signed manifest. No remote URL, installation or shell command."""
from functools import lru_cache
import hashlib
import stat
import json
from pathlib import Path
import re
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from packaging.version import Version

KEY = Path('/etc/suprabox/agents.pub')
ROOT = Path('/updates')


def bounded(path, limit):
    with path.open('rb') as stream:
        raw = stream.read(limit+1)
    if len(raw)>limit:
        raise ValueError()
    return raw


@lru_cache(maxsize=12)
def artifact_hash(path, identity):
    # Avoid hashing the same release for every display heartbeat.
    with path.open('rb') as artifact:
        return hashlib.file_digest(artifact,'sha256').hexdigest()


def release(kind,channel,current):
    import system_updates
    unknown = dict(status='unknown',latest=None,verified=False)
    if kind not in ('bridge','display') or channel not in system_updates.CHANNELS:
        return unknown
    name = f'{kind}-{channel}'
    try:
        raw = bounded(ROOT/(name+'.json'),4096)
        key = Ed25519PublicKey.from_public_bytes(bounded(KEY,32))
        key.verify(bounded(ROOT/(name+'.sig'),64),raw)
        data = json.loads(raw)
        if not isinstance(data,dict):
            return unknown
        version = data['version']
        if (data['kind']!=kind or data['channel']!=channel or type(data['expires']) is not int
                or data['expires']<=time.time() or not system_updates.valid_version(version)
                or not re.fullmatch('[a-f0-9]{64}',data['sha256'])
                or (channel=='stable' and '-' in version)
                or (channel=='beta' and not re.fullmatch(r'[0-9.]+(?:-(?:beta|rc)\.\d+)?',version))):
            return unknown
        artifact = ROOT/(name+'.bin')
        info = artifact.lstat()
        if not stat.S_ISREG(info.st_mode) or not 0<info.st_size<=512*1024*1024:
            return unknown
        identity = (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)
        if artifact_hash(artifact,identity)!=data['sha256']:
            return unknown
        return dict(status='available' if Version(version)>Version(current) else 'current',
                    latest=version,verified=True)
    except (OSError,ValueError,TypeError,KeyError,RecursionError,InvalidSignature):
        return unknown
