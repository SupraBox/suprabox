"""Offline copy only. The original state remains usable for rollback."""
import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import uuid

HEAVY = {'work','preview','maintenance','backups','corrections','trash','delivery'}
MARK = '.storage-pair'


def check(ok, msg):
    if not ok:
        raise ValueError(msg)


def validate(state, bulk):
    if state == bulk:
        check(not (state/MARK).exists(), 'Volume /bulk manquant')
        return
    check(bulk.is_absolute() and bulk.resolve() == bulk and bulk.is_dir()
          and state not in bulk.parents and bulk not in state.parents, 'Racine bulk invalide')
    key = (state/MARK).read_bytes()
    check(len(key)==32 and key == (bulk/MARK).read_bytes(), 'Paire de volumes incorrecte')
    check(not any((state/name).exists() for name in HEAVY), 'Anciennes données dans /state')


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').digest()


def migrate(src, state, bulk, apply=False):
    for p in (src,state,bulk):
        check(p.is_absolute() and p.resolve()==p and p.is_dir(), 'Dossier absolu existant requis')
        for q in (src,state,bulk):
            check(q not in p.parents, 'Volumes imbriqués')
    check(len({(p.stat().st_dev,p.stat().st_ino) for p in (src,state,bulk)})==3,'Volumes identiques')
    check(not any(state.iterdir()) and not any(bulk.iterdir()), 'Destinations non vides')
    check(not (src/MARK).exists() and (src/'accounts.sqlite3').is_file(), 'État source invalide')
    check(not (src/'worker.lock').is_symlink(), 'Verrou invalide')
    with (src/'worker.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        totals = {state:0,bulk:0}
        files = []
        for p in sorted(src.rglob('*')):
            check(not p.is_symlink() and (p.is_dir() or p.is_file()), 'Entrée spéciale refusée')
            rel = p.relative_to(src)
            top = rel.parts[0]
            base = bulk if top in HEAVY or top.startswith(('before-', '.repair-', '._')) else state
            if p.is_file():
                totals[base] += p.stat().st_size
            files.append((p,base/rel))
        for base,size in totals.items():
            print(base, size, 'octets')
            check(shutil.disk_usage(base).free > size + 16*1024**2,'Espace insuffisant')
        if not apply:
            return
        for p,q in files:
            if p.is_dir():
                q.mkdir(mode=0o700)
            else:
                shutil.copy2(p,q)
                check(digest(p)==digest(q), 'Copie différente')
        for db in state.iterdir():
            if db.suffix in ('.sqlite','.sqlite3','.db') and db.is_file():
                with sqlite3.connect(db.as_uri()+'?mode=ro', uri=True) as conn:
                    check(conn.execute('PRAGMA integrity_check').fetchall()==[('ok',)],'Base invalide')
                conn.close()
        key = uuid.uuid4().hex
        for folder in (state,bulk):
            (folder/MARK).write_text(key)
        validate(state,bulk)
        print(len(files),'entrées vérifiées')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('source','state','bulk'):
        parser.add_argument(name,type=Path)
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    migrate(args.source,args.state,args.bulk,args.apply)
