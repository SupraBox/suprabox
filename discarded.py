"""Trash only the latest unchanged source after dismissal or completed repair."""
import os
import uuid
from pathlib import Path
import pipeline as m
from checks import snapshot


def inspect(job, jobs):
    name = job['name']
    repaired = job['status']=='done' and job.get('repairBackup') and not job.get('sourceTrashed')
    m.require((job['status']=='ignored' or repaired) and not job.get('submitted'), 'Source indisponible.')
    m.require(name and not name.startswith('.') and Path(name).name==name, 'Nom de source invalide.')
    latest = next(j for j in jobs if j['name']==name)
    m.require(latest['id']==job['id'], 'Une autre entrée utilise ce nom.')
    src=m.INBOX/name
    if not os.path.lexists(src):
        m.require(not repaired, "Source déjà absente. La réparation reste dans l’historique.")
        return None, dict(name=name,files=0,size=0,version='absent')
    m.require(os.access(m.INBOX,os.W_OK), 'Entrée en lecture seule. Vérifie INPUT_ACCESS et les droits de /inbox.')
    m.require(not src.is_symlink() and not src.is_mount() and src.resolve()==src, 'Lien ou montage refusé.')
    m.require(job['stamp']!='invalid' and m.stamp(src)==job['stamp'], 'Source modifiée. Relance l’analyse.')
    if src.is_dir():
        files=snapshot(src)
        m.require(os.access(src,os.W_OK), 'Dossier source en lecture seule.')
        count,size=len(files),sum(x[0] for x in files.values())
    else:
        count,size=1,src.stat().st_size
    return src,dict(name=name,files=count,size=size,version=job['stamp']+':'+str(job['updated']))


def remove(src,job):
    # Isolate the checked entry from new uploads of the same name.
    held=m.INBOX/('.discard-'+uuid.uuid4().hex+src.suffix)
    src.rename(held)
    try:
        children=snapshot(held) if held.is_dir() else None
        m.require(not held.is_symlink() and m.stamp(held)==job['stamp'],'Source remplacée, suppression refusée.')
        if children is None:
            held.unlink()
        else:
            for name in children:
                (held/name).unlink()
            held.rmdir()
    except Exception:
        if not os.path.lexists(src):
            held.rename(src)
        raise


def move_to_trash(src, job):
    import trash
    import catalog
    files=sorted(src.iterdir()) if src.is_dir() else [src]
    m.require(files and all(p.is_file() and not p.is_symlink() for p in files),'Source invalide.')
    rows=[dict(root='inbox',rel=str(p.relative_to(m.INBOX)),stamp=catalog.stamp(p)) for p in files]
    def checked(row):
        path=m.INBOX/row['rel']
        m.require(path.resolve()==path and catalog.stamp(path)==row['stamp'],'Fichier modifié pendant la copie.')
        return path
    trash.backup(rows,dict(artist='ZIP multidisque publié' if job.get('publishedZip') else 'Source de réparation' if job.get('repairBackup') else 'Source écartée',album=src.name,source=src.name,
                           directory=src.is_dir()),checked,lambda message:None)
    remove(src,job)


def restore(folder, manifest, progress, register):
    import shutil
    import tempfile
    name=manifest['source']
    m.require(name and Path(name).name==name and not name.startswith('.'),'Source invalide.')
    dest=m.INBOX/name
    directory=manifest['directory']
    rows=manifest['rows']
    m.require(rows and (directory or len(rows)==1 and dest.suffix.lower() in m.INPUT_FILES),'Lot invalide.')
    m.require(not os.path.lexists(dest),'Une entrée porte déjà ce nom. La corbeille est conservée.')
    with tempfile.TemporaryDirectory(dir=m.INBOX,prefix='.restore-') as tmp:
        copies=[]
        for i,row in enumerate(rows):
            rel=Path(row['rel'])
            m.require(row['root']=='inbox' and (rel.parent==Path(name) if directory else rel==Path(name))
                      and rel.name not in ('','.','..'),'Chemin de restauration incorrect.')
            progress(f'Restauration de la source · {i+1}/{len(rows)}')
            src=folder/str(i)
            copy=Path(tmp)/str(i)
            m.require(src.is_file() and not src.is_symlink(),'Copie invalide.')
            shutil.copy2(src,copy)
            m.require(m.digest(copy)==row['digest'],'Corbeille endommagée.')
            copies.append((copy,m.INBOX/rel))
        if directory:
            dest.mkdir()
        created=[]
        try:
            for copy,target in copies:
                os.link(copy,target)
                created.append((copy,target))
            register(dest)
        except Exception:
            for copy,target in created:
                if not target.is_symlink() and target.exists() and target.samefile(copy):
                    target.unlink()
            if directory and not any(dest.iterdir()):
                dest.rmdir()
            raise
    shutil.rmtree(folder)
