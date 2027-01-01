"""Authenticated encryption for reusable credentials. No provider data in errors."""
import json
import os
from pathlib import Path
import tempfile
import threading

from cryptography.fernet import Fernet, InvalidToken

# Keep retired credential files encrypted during upgrades and restores.
FILES = {'extensions.json':'providers', 'oidc.json':'clientSecret', 'lastfm-connection.json':'key',
         'jellyfin-connection.json':'key'}
KEY = 'connections.key'
_lock = threading.RLock()


def option(name):
    """Docker secret files take precedence. Never republish them in the environment."""
    source = os.getenv(name + '_FILE')
    if not source:
        return os.getenv(name, '')
    value = Path(source).read_text().rstrip('\r\n')
    if not value or '\n' in value or '\r' in value:
        raise ValueError('Fichier de secret invalide : ' + name)
    return value


def _sync(directory):
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _cipher(root, create=False):
    external = os.getenv('SUPRABOX_KEY_FILE')
    path = Path(external) if external else root / KEY
    if external and (not path.is_absolute() or path.resolve().is_relative_to(root.resolve())):
        raise ValueError('Monter la clé externe en dehors de /state.')
    if create and not external and not path.exists():
        # The worker lock serializes instances. Never replace a concurrent key.
        with tempfile.NamedTemporaryFile(dir=root) as tmp:
            tmp.write(Fernet.generate_key())
            tmp.flush()
            os.fsync(tmp.fileno())
            os.link(tmp.name, path)
        _sync(root)
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as f:
            if not external and os.fstat(f.fileno()).st_mode & 0o077:
                os.fchmod(f.fileno(), 0o600)
            return Fernet(f.read().strip())
    except (OSError, ValueError):
        raise RuntimeError('Clé des connexions absente ou invalide. Restaurer la clé initiale.') from None


def _read(path):
    if path.name not in FILES or path.is_symlink():
        raise ValueError('Chemin de connexion invalide.')
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError('Connexion invalide.')
    if 'sealed' not in data:
        if FILES[path.name] not in data:
            raise ValueError('Ancienne connexion invalide.')
        return data, True
    try:
        if data.get('version') != 1:
            raise ValueError()
        payload = json.loads(_cipher(path.parent).decrypt(data['sealed'].encode('ascii')))
        if payload['file'] != path.name or not isinstance(payload['config'], dict):
            raise ValueError()
        return payload['config'], False
    except (InvalidToken, ValueError, TypeError, KeyError, AttributeError):
        raise RuntimeError('Connexion illisible. Vérifier la clé et le fichier ' + path.name) from None


def read(path):
    with _lock:
        return _read(path)[0]


def write(path, config):
    with _lock:
        if path.name not in FILES or path.is_symlink():
            raise ValueError('Chemin de connexion invalide.')
        if path.exists():
            _read(path)
        key = _cipher(path.parent, create=True)
        sealed = key.encrypt(json.dumps(dict(file=path.name,config=config)).encode()).decode()
        with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as out:
            try:
                json.dump(dict(version=1,sealed=sealed),out)
                out.flush()
                os.fsync(out.fileno())
                os.replace(out.name,path)
                _sync(path.parent)
            finally:
                Path(out.name).unlink(missing_ok=True)


def migrate(root):
    """Called under worker.lock. Check all existing files before rewriting any."""
    with _lock:
        legacy = {}
        for name in FILES:
            path = root / name
            if path.exists() or path.is_symlink():
                data, plain = _read(path)
                if plain:
                    legacy[path] = data
        for path, data in legacy.items():
            write(path, data)
