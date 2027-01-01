"""Local accounts and opaque, server-revocable Flask sessions."""
import hashlib
import hmac
import os
import secret_store
import secrets
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from urllib.parse import urlsplit

from flask import after_this_request, g, has_request_context, request
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

import pipeline as m

LOCAL_TTL = 12 * 3600
OIDC_TTL = 3600
ANON_TTL = 900
_anonymous = URLSafeTimedSerializer(secrets.token_bytes(32), salt='login')
_dummy = generate_password_hash(secrets.token_hex(32))


class Conflict(ValueError):
    pass


def _path():
    return m.STATE / 'accounts.sqlite3'


@contextmanager
def _db(write=False):
    db = sqlite3.connect(_path().as_uri() + '?mode=rw', uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute('PRAGMA foreign_keys=ON')
        with db:
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db
    finally:
        db.close()


def init(password=None):
    """Call once at startup under the application lock. Never reset a password."""
    path = _path()
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    with _db(True) as db:
        first = not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
        if first:
            password = secret_store.option('SUPRABOX_PASSWORD') if password is None else password
            if isinstance(password, bytes):
                password = password.decode()
            if not isinstance(password, str) or not password.strip() or len(password.encode()) < 16:
                raise ValueError('Mot de passe initial absent ou trop court.')
            db.execute("""CREATE TABLE users (
                id TEXT PRIMARY KEY, username TEXT NOT NULL, canonical TEXT UNIQUE NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('admin','user')), password TEXT,
                enabled INTEGER NOT NULL DEFAULT 1, lastLogin INTEGER,
                issuer TEXT, subject TEXT, UNIQUE(issuer,subject),
                CHECK((issuer IS NULL) = (subject IS NULL)),
                CHECK(password IS NOT NULL OR issuer IS NOT NULL))""")
            db.execute("""CREATE TABLE sessions (
                sid TEXT PRIMARY KEY, uid TEXT NOT NULL REFERENCES users(id),
                provider TEXT NOT NULL, expires INTEGER NOT NULL)""")
            db.execute("INSERT INTO users(id,username,canonical,role,password) VALUES(?,?,?,?,?)",
                       ('local-admin', 'admin', 'admin', 'admin', generate_password_hash(password)))
        db.execute('''CREATE TABLE IF NOT EXISTS jelly_links (
            uid TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            account TEXT NOT NULL UNIQUE, sealed BLOB NOT NULL)''')
        db.execute("""CREATE TABLE IF NOT EXISTS eq_profiles (
            uid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name TEXT NOT NULL, bands TEXT NOT NULL, intensity INTEGER NOT NULL,
            PRIMARY KEY (uid,name))""")
        db.execute("""CREATE TABLE IF NOT EXISTS player_fade (
            uid TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            seconds INTEGER NOT NULL CHECK(seconds BETWEEN 0 AND 12))""")
        db.execute("""CREATE TABLE IF NOT EXISTS ui_language (
            uid TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            lang TEXT NOT NULL CHECK(lang IN ('auto','fr','en')))""")
        db.execute("""CREATE TABLE IF NOT EXISTS site_language (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            lang TEXT NOT NULL CHECK(lang IN ('auto','fr','en')))""")
        _ensure_admin(db)
        db.execute('DELETE FROM sessions')


def _ensure_admin(db):
    if not db.execute("SELECT 1 FROM users WHERE enabled=1 AND role='admin' AND password IS NOT NULL").fetchone():
        raise Conflict('Conserve au moins un administrateur local actif.')


def _cookie():
    return '__Host-suprabox' if request.is_secure else 'suprabox-local'


def _sid(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def _raw():
    return getattr(g, 'account_cookie', request.cookies.get(_cookie(), ''))


def _set_cookie(raw, ttl):
    g.account_cookie = raw
    name, secure = _cookie(), request.is_secure

    @after_this_request
    def persist(response):
        if g.account_cookie == raw:
            response.set_cookie(name, raw, max_age=ttl, secure=secure, httponly=True,
                                samesite='Lax', path='/')
        response.headers['Cache-Control'] = 'no-store'
        return response


def local_enabled():
    # Compose supplies an empty string when the variable is omitted.
    # This gates access, it never changes existing password hashes.
    return bool(os.getenv('SUPRABOX_PASSWORD', '').strip())


def _admin_session(db, provider):
    # A configured bootstrap password need not be the current account password.
    # Password resets, role changes and deactivation revoke the proving session.
    return db.execute("""SELECT 1 FROM sessions JOIN users ON uid=id
        WHERE enabled=1 AND role='admin' AND provider=? AND expires>?
        AND (?!='local' OR length(password)>0) LIMIT 1""",
        (provider, int(time.time()), provider)).fetchone() is not None


def _local_ready(db):
    return local_enabled() and _admin_session(db, 'local')


@contextmanager
def oidc_change(*, disabling, protect):
    """Serialize the last access check with account changes and session revocation."""
    with _db(True) as db:
        actor = _user(db)
        if not actor or actor['role'] != 'admin' or not check_csrf():
            raise PermissionError
        if protect and not _local_ready(db):
            raise Conflict('Active la connexion locale et connecte un administrateur via /login?local=1 '
                           'dans un autre navigateur avant de modifier Authelia.')
        if disabling:
            db.execute("DELETE FROM sessions WHERE provider='oidc'")
        yield


def _user(db):
    if not _raw():
        return None
    row = db.execute("""SELECT id,username,role,provider FROM users JOIN sessions ON uid=id
                        WHERE sid=? AND enabled=1 AND expires>?""",
                     (_sid(_raw()), int(time.time()))).fetchone()
    if row and row['provider']=='local' and not local_enabled():
        return None
    return dict(row) if row else None


def current_user(*, with_fade=False):
    if not has_request_context() or not _raw():
        return None
    with _db() as db:
        user = _user(db)
        if user and with_fade:
            row = db.execute('SELECT seconds FROM player_fade WHERE uid=?', (user['id'],)).fetchone()
            user['fadeSeconds'] = row[0] if row else 0
        return user


def save_fade(seconds):
    if type(seconds) is not int or not 0 <= seconds <= 12:
        raise ValueError
    if not check_csrf():
        raise PermissionError
    with _db(True) as db:
        user = _user(db)
        if not user:
            raise PermissionError
        db.execute('INSERT OR REPLACE INTO player_fade VALUES(?,?)', (user['id'], seconds))


def _valid_cookie():
    raw = _raw()
    if not raw:
        return False
    if raw.startswith('anon:'):
        try:
            _anonymous.loads(raw[5:], max_age=ANON_TTL)
            return True
        except BadData:
            return False
    return current_user() is not None


def _csrf():
    return _sid('csrf:' + _raw())


def csrf_token():
    if not _valid_cookie():
        _set_cookie('anon:' + _anonymous.dumps(secrets.token_urlsafe(32)), ANON_TTL)
    return _csrf()


def check_csrf():
    return _valid_cookie() and hmac.compare_digest(
        request.headers.get('X-SupraBox', '').encode(), _csrf().encode())


def logout():
    with _db(True) as db:
        db.execute('DELETE FROM sessions WHERE sid=?', (_sid(_raw()),))
    _set_cookie('', 0)


def _open(db, uid, provider):
    raw = secrets.token_urlsafe(32)
    now = int(time.time())
    ttl = LOCAL_TTL if provider == 'local' else OIDC_TTL
    db.execute('DELETE FROM sessions WHERE expires<=? OR sid=?', (now, _sid(_raw())))
    db.execute('INSERT INTO sessions VALUES(?,?,?,?)', (_sid(raw), uid, provider, now+ttl))
    db.execute('UPDATE users SET lastLogin=? WHERE id=?', (now, uid))
    _set_cookie(raw, ttl)
    return _user(db)


def _text(value, maximum=100):
    if (not isinstance(value, str) or not 1 <= len(value) <= maximum or value != value.strip()
            or not value.isprintable()):
        raise ValueError('Valeur absente ou invalide.')
    return value


def _canonical(name):
    return unicodedata.normalize('NFKC', _text(name)).casefold()


def login_local(username, password):
    try:
        canonical = _canonical(username)
    except ValueError:
        raise PermissionError from None
    if not isinstance(password, str) or not password or not has_request_context():
        raise PermissionError
    with _db() as db:
        row = db.execute('SELECT * FROM users WHERE canonical=?', (canonical,)).fetchone()
    digest = row['password'] if row else None
    try:
        valid = check_password_hash(digest or _dummy, password)
    except UnicodeError:
        raise PermissionError from None
    if not valid or not digest:
        raise PermissionError
    with _db(True) as db:
        if not local_enabled():
            raise PermissionError
        if not db.execute('SELECT 1 FROM users WHERE id=? AND enabled=1 AND password=?',
                          (row['id'], digest)).fetchone():
            raise PermissionError
        return _open(db, row['id'], 'local')


def _identity(issuer, subject):
    url = urlsplit(_text(issuer, 2048))
    if (url.scheme != 'https' or not url.hostname or url.username is not None or
            '?' in issuer or '#' in issuer or '\\' in issuer or ' ' in issuer):
        raise ValueError('Émetteur HTTPS invalide.')
    _text(subject, 255)


def _create(db, name, role, password=None, issuer=None, subject=None):
    uid = secrets.token_hex(16)
    db.execute("""INSERT INTO users(id,username,canonical,role,password,issuer,subject)
                  VALUES(?,?,?,?,?,?,?)""",
               (uid, name, _canonical(name), role, password, issuer, subject))
    return uid


def _revoke(db, uid):
    db.execute('DELETE FROM jelly_links WHERE uid=?', (uid,))
    db.execute('DELETE FROM sessions WHERE uid=?', (uid,))


def login_oidc(issuer, subject, username, groups, policy):
    """Only for verified OIDC claims. Commit revocations even when denying login."""
    if not has_request_context():
        raise PermissionError
    try:
        _identity(issuer, subject)
        if not isinstance(policy, dict):
            raise PermissionError
        auto, sync = policy['autoCreate'], policy['syncRoles']
        required, admins = policy['allowedGroup'], policy['adminGroup']
        if type(auto) is not bool or type(sync) is not bool:
            raise PermissionError
        for group in (required, admins):
            if group != '':
                _text(group, 255)
        with _db(True) as db:
            row = db.execute('SELECT * FROM users WHERE issuer=? AND subject=?',
                             (issuer, subject)).fetchone()
            valid = isinstance(groups, (tuple, list, set)) and all(isinstance(v, str) for v in groups)
            if not valid or (required and required not in groups):
                if row:
                    _revoke(db, row['id'])
            else:
                role = 'admin' if sync and admins and admins in groups else 'user'
                if row is None:
                    if not auto:
                        raise PermissionError
                    uid = _create(db, username, role, issuer=issuer, subject=subject)
                else:
                    if not row['enabled']:
                        raise PermissionError
                    uid = row['id']
                    if sync and not row['password'] and role != row['role']:
                        _revoke(db, uid)
                        db.execute('UPDATE users SET role=? WHERE id=?', (role, uid))
                return _open(db, uid, 'oidc')
    except (ValueError, KeyError, sqlite3.IntegrityError):
        raise PermissionError from None
    raise PermissionError


def _list(db):
    rows = db.execute("""SELECT id,username,role,enabled,lastLogin,
                       CASE WHEN password IS NULL THEN 'oidc' ELSE 'local' END AS provider,
                       issuer IS NOT NULL AS linked, EXISTS(SELECT 1 FROM jelly_links WHERE uid=users.id) AS jellyLinked FROM users ORDER BY canonical""")
    return [dict(row, enabled=bool(row['enabled']), linked=bool(row['linked'])) for row in rows]


def _password(data):
    value = data.get('password')
    if not isinstance(value, str) or not 16 <= len(value) <= 1024:
        raise ValueError('Le mot de passe doit comporter entre 16 et 1024 caractères.')
    return generate_password_hash(value)


def admin_users(data=None):
    """Recheck administrator rights inside the same transaction as the change."""
    with _db(data is not None) as db:
        actor = _user(db)
        if not actor or actor['role'] != 'admin':
            raise PermissionError
        if data is None:
            return _list(db)
        if not check_csrf():
            raise PermissionError
        try:
            _change(db, data)
        except sqlite3.IntegrityError:
            raise Conflict('Nom ou identité déjà utilisé.') from None
        _ensure_admin(db)
        if (actor['provider']=='oidc' and data.get('id')==actor['id']
                and data.get('action') in ('disable','role') and not _local_ready(db)
                and not _admin_session(db,'oidc')):
            raise Conflict('Conserve une autre session administrateur active avant cette modification.')
        return _list(db)


def _change(db, data):
    action = data.get('action')
    role = data.get('role', 'user' if action == 'create' else None)
    if action in ('create', 'role') and role not in ('user', 'admin'):
        raise ValueError('Rôle invalide.')
    if action == 'create':
        _create(db, data.get('username'), role, password=_password(data))
        return
    if action == 'link':
        issuer, subject = data.get('issuer'), data.get('subject')
        _identity(issuer, subject)
        if 'id' not in data:
            _create(db, data.get('username'), 'user', issuer=issuer, subject=subject)
            return
    uid = _text(data.get('id'))
    row = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    if row is None:
        raise ValueError('Compte inconnu.')
    if action == 'delete':
        if not isinstance(data.get('confirmName'), str):
            raise ValueError('Confirmation requise.')
        if uid == _user(db)['id']:
            raise Conflict('Un autre administrateur doit supprimer ton compte.')
        if not row['password'] or row['issuer']:
            raise Conflict('Seul un compte local dissocié d’Authelia peut être supprimé.')
        if data.get('confirmName') != row['username']:
            raise Conflict('Recopie exactement le nom du compte à supprimer.')
        _revoke(db, uid)
        db.execute('DELETE FROM users WHERE id=?', (uid,))
        return
    if action == 'unlinkJellyfin':
        db.execute('DELETE FROM jelly_links WHERE uid=?', (uid,))
        return
    if action == 'role':
        if row['password'] and row['issuer'] and role == 'admin':
            raise Conflict('Délie d’abord ce compte local.')
        db.execute('UPDATE users SET role=? WHERE id=?', (role, uid))
    elif action == 'password' and row['password']:
        db.execute('UPDATE users SET password=? WHERE id=?', (_password(data), uid))
    elif action in ('enable', 'disable'):
        db.execute('UPDATE users SET enabled=? WHERE id=?', (action == 'enable', uid))
    elif action == 'link' and row['password'] and not row['issuer'] and row['role'] == 'user':
        db.execute('UPDATE users SET issuer=?, subject=? WHERE id=?', (issuer, subject, uid))
    elif action == 'unlink' and row['password'] and row['issuer']:
        db.execute('UPDATE users SET issuer=NULL, subject=NULL WHERE id=?', (uid,))
    elif action != 'revoke':
        raise ValueError('Action impossible pour ce compte.')
    _revoke(db, uid)


def language_preferences(update=None):
    """Update both scopes atomically. Resolve browser preferences on the device."""
    with _db(update is not None) as db:
        user = _user(db)
        if not user:
            if update is not None:
                raise PermissionError
            row = db.execute('SELECT lang FROM site_language WHERE singleton=1').fetchone()
            return dict(default=row[0] if row else 'auto', profile='inherit', admin=False)
        admin = user['role'] == 'admin'
        uid = user['id']
        if update is not None:
            if not check_csrf() or ('default' in update and not admin):
                raise PermissionError
            allowed = ('auto', 'fr', 'en')
            if (not update or set(update) - {'default', 'profile'}
                    or update.get('default', 'auto') not in allowed
                    or update.get('profile', 'inherit') not in (*allowed, 'inherit')):
                raise ValueError
            if 'default' in update:
                db.execute('INSERT OR REPLACE INTO site_language VALUES(1,?)', (update['default'],))
            if 'profile' in update:
                if update['profile'] == 'inherit':
                    db.execute('DELETE FROM ui_language WHERE uid=?', (uid,))
                else:
                    db.execute('INSERT OR REPLACE INTO ui_language VALUES(?,?)', (uid, update['profile']))
        default = db.execute('SELECT lang FROM site_language WHERE singleton=1').fetchone()
        personal = db.execute('SELECT lang FROM ui_language WHERE uid=?', (uid,)).fetchone()
        return dict(default=default[0] if default else 'auto',
                    profile=personal[0] if personal else 'inherit', admin=admin)
