"""Reversible removal. Store verified copies and a recovery manifest before unlinking."""
import json
import os
import re
import shutil
import tempfile
import threading
import stat
import time
import uuid
from pathlib import Path
import catalog
import performance
import pipeline as m


def root():
    return m.bulk()/'trash'


def version(album):
    return catalog.key(json.dumps(sorted((f['id'],f['stamp']) for f in album['files'])))


def selected(album,choice):
    m.require(version(album)==choice['version'],'L’album a changé. Rouvre sa fiche.')
    rows=[f for f in album['files'] if f['id'] in choice['files']]
    m.require(rows and len(rows)==len(choice['files']),'Sélection incorrecte.')
    return rows


# Only the read-only retention preview uses this snapshot. Never cache the
# manifest or version used for destructive actions (empty, purge, restore).
_times_lock = threading.Lock()
_times_snapshot = None


def _generation(base):
    try:
        info = base.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    return base, revision, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def timestamps():
    """Published lots are immutable and enter/leave by directory rename/removal."""
    global _times_snapshot
    with _times_lock:
        base = root()
        generation = _generation(base)
        if generation is None:
            _times_snapshot = None
            return []
        now = time.monotonic()
        # Periodically re-read even unchanged directories for out-of-band edits.
        hit = (_times_snapshot is not None and _times_snapshot[0] == generation
               and now < _times_snapshot[1])
        performance.cache('trash_dates', hit)
        if hit:
            return list(_times_snapshot[2])
        dates = []
        with os.scandir(base) as entries:
            for entry in entries:
                if not re.fullmatch('[a-f0-9]{32}',entry.name) or not entry.is_dir(follow_symlinks=False):
                    continue
                path = Path(entry.path)/'manifest.json'
                try:
                    if not stat.S_ISREG(path.lstat().st_mode):
                        continue
                    dates.append(json.loads(path.read_text())['time'])
                except FileNotFoundError:
                    # An album can be restored while preferences are being read.
                    continue
        dates.sort(reverse=True)
        if generation == _generation(base):
            _times_snapshot = generation, time.monotonic()+30, tuple(dates)
        return dates


def summary():
    jobs=[]
    if root().is_symlink():
        return []
    for p in root().glob('*/manifest.json'):
        if p.parent.is_symlink() or p.is_symlink():
            continue
        if not re.fullmatch('[a-f0-9]{32}',p.parent.name):
            continue
        raw=p.read_text()
        j=json.loads(raw)
        jobs.append(dict(id=p.parent.name,version=catalog.key(raw),source='source' in j,artist=j['artist'],album=j['album'],time=j['time'],
                         files=[f"/{r['root']}/{r['rel']}" for r in j['rows']],
                         size=sum(r['stamp'][0] for r in j['rows'])))
    return sorted(jobs,key=lambda j:-j['time'])


def read_job(key):
    m.require(isinstance(key,str) and re.fullmatch('[a-f0-9]{32}',key),'Corbeille inconnue')
    return json.loads((root()/key/'manifest.json').read_text())


def backup(rows,metadata,checked,progress):
    global revision
    base=root()
    base.mkdir(exist_ok=True)
    m.require(shutil.disk_usage(base).free>sum(f['stamp'][0] for f in rows)+64*1024**2,
              'Espace insuffisant pour la corbeille dans /state.')
    folder=base/uuid.uuid4().hex
    with tempfile.TemporaryDirectory(dir=base,prefix='.copy-') as tmp:
        records=[]
        for i,f in enumerate(rows):
            progress(f'Copie de sécurité · {i+1}/{len(rows)}')
            path=checked(f)
            target=Path(tmp)/str(i)
            shutil.copy2(path,target)
            digest=m.digest(path)
            m.require(m.digest(target)==digest,'Copie de sécurité incorrecte')
            records.append(dict(root=f['root'],rel=f['rel'],stamp=f['stamp'],digest=digest))
        job=dict(metadata,time=int(time.time()),rows=records)
        (Path(tmp)/'manifest.json').write_text(json.dumps(job))
        for f in rows:
            checked(f)
        Path(tmp).rename(folder)
    revision+=1
    return folder


def put(album,choice,progress):
    rows=selected(album,choice)
    folder=backup(rows,dict(artist=album['artist'],album=album['album']),catalog.checked,progress)
    try:
        for f in rows:
            catalog.checked(f).unlink()
    except Exception:
        restore(folder.name,progress)
        raise
    return [catalog.resolve(f['root'],f['rel']) for f in rows if f['root']=='library']


def restore(key,progress,register=None):
    global revision
    job=read_job(key)
    folder=root()/key
    if 'source' in job:
        import discarded
        m.require(register is not None,'Restauration de source indisponible.')
        discarded.restore(folder,job,progress,register)
        revision+=1
        return []
    copies=[]
    for i,r in enumerate(job['rows']):
        dest=catalog.resolve(r['root'],r['rel'])
        src=folder/str(i)
        m.require(m.digest(src)==r['digest'],'Corbeille endommagée')
        if dest.exists():
            m.require(dest.is_file() and m.digest(dest)==r['digest'],'Un autre fichier occupe cet emplacement.')
        else:
            copies.append((src,dest,r))
    for i,(src,dest,r) in enumerate(copies):
        progress(f'Restauration · {i+1}/{len(copies)}')
        dest.parent.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent,prefix='.restore-') as tmp:
            copy=Path(tmp)/'audio'
            shutil.copy2(src,copy)
            m.require(m.digest(copy)==r['digest'],'Copie incomplète')
            catalog.resolve(r['root'],r['rel'])
            os.link(copy,dest)  # Atomic, fails if another writer created the path.
    for r in job['rows']:
        m.require(m.digest(catalog.resolve(r['root'],r['rel']))==r['digest'],'Fichier modifié pendant la restauration')
    remove_entry(folder)
    return [catalog.resolve(r['root'],r['rel']) for r in job['rows'] if r['root']=='library']


days=0
revision=0


def complete(folder,cutoff=None):
    if root().is_symlink() or folder.is_symlink() or not re.fullmatch('[a-f0-9]{32}',folder.name):
        return False
    manifest=folder/'manifest.json'
    if not manifest.is_file() or manifest.is_symlink():
        return False
    job=read_job(folder.name)
    if type(job['time'])!=int or job['time']<=0 or not job['rows']:
        return False
    if cutoff is not None and job['time']>cutoff:
        return False
    names={str(i) for i in range(len(job['rows']))}|{'manifest.json'}
    if {p.name for p in folder.iterdir()}!=names:
        return False
    for i,r in enumerate(job['rows']):
        p=folder/str(i)
        if p.is_symlink() or not p.is_file() or p.stat().st_size!=r['stamp'][0]:
            return False
    return True


def remove_entry(folder):
    global revision
    shutil.rmtree(folder)
    revision+=1


def empty(expected):
    """Caller holds operations. Refuse stale confirmations before deleting any lot."""
    actual={j['id']:j['version'] for j in summary()}
    m.require(actual and actual==expected,'La corbeille a changé. Vérifie son contenu.')
    folders=[root()/key for key in actual]
    m.require(all(complete(folder) for folder in folders),
              'Lot incomplet ou modifié. Aucun lot supprimé.')
    for folder in folders:
        remove_entry(folder)


def purge(now=None):
    """Only expire complete trash entries, never music folders or maintenance backups."""
    if days<=0 or root().is_symlink():
        return
    cutoff=(time.time() if now is None else now)-days*86400
    for folder in root().glob('*'):
        try:
            if complete(folder,cutoff):
                remove_entry(folder)
        except (ValueError,TypeError,KeyError,IndexError,OSError):
            import logging
            logging.exception('Purge impossible pour %s',folder.name)


def schedule():
    import library_ui
    while True:
        if days and not library_ui.state['busy']:
            with library_ui.operations:
                purge()
        time.sleep(3600)
