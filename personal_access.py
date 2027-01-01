"""Private data ownership derives only from the authenticated SupraBox account."""
import hashlib
import module_policy
from flask import abort, current_app, g, has_request_context


def _key(uid):
    return hashlib.sha256(('suprabox-account:'+uid).encode()).hexdigest()


INITIAL = _key('local-admin')


def account():
    if not has_request_context():
        raise PermissionError('Session requise.')
    import accounts
    user = accounts.current_user()
    if not isinstance(user,dict) or not isinstance(user.get('id'),str) or not user['id']:
        abort(401)
    return _key(user['id'])


def owner():
    key = account()
    if not module_policy.enabled('jellyfin'):
        return None
    if getattr(g,'personal_owner_key',None)!=key:
        provider = current_app.config.get('PLAYLIST_OWNER_SESSION')
        g.personal_owner = provider() if provider else None
        g.personal_owner_key = key
    return g.personal_owner


def migrate_discovery(db):
    """Move only pre-account preferences. Never attribute legacy state to first visitor."""
    with db:
        db.execute("""UPDATE stats SET id=? || id WHERE
            id IN ('level','listening','playlistTracks') OR id GLOB 'mark:*'
            OR id GLOB 'ignore:*' OR id GLOB 'user:*'""", ('account:'+INITIAL+':',))


def migrate_drafts(db):
    """Pre-account actor keys were browser digests. Preserve conflicting originals."""
    db.execute('CREATE TABLE IF NOT EXISTS migrations (name TEXT PRIMARY KEY)')
    if db.execute("SELECT 1 FROM migrations WHERE name='account-owner'").fetchone():
        return
    db.execute('BEGIN IMMEDIATE')
    if db.execute("INSERT OR IGNORE INTO migrations VALUES ('account-owner')").rowcount:
        # Keep the newest conflicting note active. Older collisions remain for recovery.
        for table, partition, order in (
            ('drafts','id,saved','created DESC,rowid DESC'),
            ('notes','id','rowid DESC'),
            ('weekly','id','rowid DESC'),
        ):
            db.execute(f'UPDATE OR IGNORE {table} SET actor=? WHERE rowid IN ('
                       f'SELECT rowid FROM (SELECT rowid, row_number() OVER '
                       f'(PARTITION BY {partition} ORDER BY {order}) AS n '
                       f'FROM {table}) WHERE n=1)', (INITIAL,))
    db.commit()
