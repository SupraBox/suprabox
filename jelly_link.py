"""One private, encrypted Jellyfin device per authenticated SupraBox account."""
import json
import os

from cryptography.fernet import Fernet, InvalidToken
import accounts
import backup_bundle
import personal_access


def cipher(create=False):
    path = accounts.m.STATE / 'jelly-link.key'
    if create and not path.exists():
        # Caller holds the accounts write transaction, including first use.
        backup_bundle.atomic(path, Fernet.generate_key())
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
        return Fernet(stream.read())


def save(account, data):
    with accounts._db(True) as db:
        user = accounts._user(db)
        if not user or personal_access._key(user['id']) != account:
            raise ValueError('Compte indisponible')
        entry = {k:data[k] for k in ('token','deviceId','actor','serverId','url','version')}
        entry['account'] = account
        sealed = cipher(True).encrypt(json.dumps(entry).encode())
        db.execute('INSERT INTO jelly_links(uid,account,sealed) VALUES(?,?,?)',
                   (user['id'],account,sealed))
    return dict(data, account=account, sealed=sealed)


def load(account):
    if not accounts._path().is_file():
        return None
    with accounts._db() as db:
        row = db.execute('''SELECT sealed,uid FROM jelly_links JOIN users ON users.id=uid
                            WHERE account=? AND enabled=1''',(account,)).fetchone()
    return _decode(row,account)


def _decode(row,account):
    if not row:
        return None
    try:
        entry = json.loads(cipher().decrypt(row['sealed']))
    except InvalidToken:
        raise ValueError('Liaison illisible') from None
    if entry['account'] != account or personal_access._key(row['uid']) != account:
        raise ValueError('Identité invalide')
    return dict(entry, sealed=row['sealed'])


def active(entry):
    with accounts._db() as db:
        return bool(db.execute('''SELECT 1 FROM jelly_links JOIN users ON users.id=uid
                                  WHERE account=? AND sealed=? AND enabled=1''',
                               (entry['account'],entry['sealed'])).fetchone())


def remove(entry):
    with accounts._db(True) as db:
        db.execute('DELETE FROM jelly_links WHERE account=? AND sealed=?',
                   (entry['account'],entry['sealed']))


def exists(account):
    if not accounts._path().is_file():
        return False
    with accounts._db() as db:
        return bool(db.execute('SELECT 1 FROM jelly_links WHERE account=?',(account,)).fetchone())


def detach(account):
    # Commit local revocation even if the device key has disappeared or the
    # stored token is illegible. Never revoke a different account's device.
    if not accounts._path().is_file():
        return None
    with accounts._db(True) as db:
        user = accounts._user(db)
        if not user or personal_access._key(user['id']) != account:
            raise ValueError('Compte indisponible')
        row = db.execute('DELETE FROM jelly_links WHERE uid=? AND account=? RETURNING uid,sealed',
                         (user['id'],account)).fetchone()
    return _decode(row,account)
