"""One-shot private test installation. Never copy credentials, accounts or queues."""
import json
import os
from pathlib import Path
import sqlite3
from contextlib import closing
import preferences

OFF = dict(AUTO_PUBLISH=False, CLEAN_INPUT=False, DELETE_ZIP_AFTER_EXTRACT=False,
           MAINTENANCE_AUTO_RESUME=False, QUICK_CONNECT_LAN=False, JELLYFIN_ENABLED=False,
           CHARTS_ENABLED=False, ACOUSTID_MODE='off')


def seed(source, target):
    marker = target / '.sandbox-v1'
    if marker.is_file():
        print('Configuration de test déjà importée')
        return
    if any(target.iterdir()) or source.resolve()==target.resolve():
        raise ValueError('Un nouveau volume de test vide est nécessaire.')
    db = source/'community.sqlite'
    if db.is_symlink() or not db.is_file():
        raise ValueError('Base des préférences absente')
    with closing(sqlite3.connect(db.as_uri()+'?mode=ro', uri=True, timeout=5)) as live:
        live.execute('PRAGMA trusted_schema=OFF')
        row = live.execute("SELECT body FROM stats WHERE id='settings-v1'").fetchone()
    if not row:
        raise ValueError('Préférences introuvables')
    saved = json.loads(row[0])
    preferences.validate(saved)
    settings = {k:v for k,v in saved.items() if k in preferences.DEFAULTS}
    settings.update(OFF)
    preferences.validate(settings)
    with closing(sqlite3.connect(target/'community.sqlite')) as copy:
        with copy:
            copy.execute('CREATE TABLE stats (id TEXT PRIMARY KEY, updated INTEGER, body TEXT)')
            copy.execute("INSERT INTO stats VALUES ('settings-v1',unixepoch(),?)",(json.dumps(settings),))
        if json.loads(copy.execute("SELECT body FROM stats").fetchone()[0])!=settings:
            raise ValueError('Copie invalide')
    model = source/'ollama.json'
    if model.is_file() and not model.is_symlink():
        import ollama_client
        cfg = ollama_client._settings(json.loads(model.read_text()))
        (target/'ollama.json').write_text(json.dumps(dict(cfg,enabled=False)))
    marker.write_text('1')
    print('Préférences vérifiées',len(saved),'dont neutralisées',sorted(k for k in saved if saved[k]!=settings.get(k)))


if __name__=='__main__':
    os.umask(0o077)
    source,target=Path('/source'),Path('/state')
    if not (source.is_mount() and target.is_mount() and os.statvfs(source).f_flag & os.ST_RDONLY):
        raise SystemExit('Le montage source doit être en lecture seule.')
    seed(source,target)
