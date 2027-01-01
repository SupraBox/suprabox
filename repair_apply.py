"""Install validated repair copies under the caller's library_ui.operations lock."""
import os
import logging
from pathlib import Path
import shutil
import stat
import tempfile
import time
import uuid

import catalog
import corrections
import maintenance
import pipeline as m


def _check(path):
    m.require(path.is_absolute() and path.resolve(strict=True)==path and path.is_file()
              and path.stat().st_nlink==1, 'Fichier absent, lié ou chemin non autorisé.')
    return catalog.stamp(path)


def _describe(old, prepared, key, added=None):
    root=added or {'.flac':'archive','.opus':'library'}.get(old.suffix.lower())
    m.require(root and (root=='archive' or m.TARGET=='direct'), 'Destination non autorisée.')
    base=catalog.ROOTS()[root]
    rel=str(old.relative_to(base))
    m.require(catalog.resolve(root,rel)==old and os.access(base,os.W_OK), 'Destination non accessible.')
    proposed=_check(prepared)
    if added:
        suffix='.flac' if root=='archive' else '.opus'
        m.require(root in ('archive','library') and old.suffix in (suffix,'.lrc')
                  and not os.path.lexists(old),'Destination déjà occupée ou invalide.')
        digest=m.digest(prepared)
        return dict(root=root,rel=rel,dest=rel,name='Complément d’édition',albumId=key,
                    added=True,lyrics=old.suffix=='.lrc',stamp=proposed,old=digest,new=digest,
                    before={},updates={}),proposed
    stamp=_check(old)
    m.require(old!=prepared, 'Copie préparée distincte requise.')
    row=dict(root=root,rel=rel,dest=rel,name='Réparation FLAC / Opus',albumId=key,
             stamp=stamp,old=m.digest(old),new=m.digest(prepared),before={},updates={})
    return row,proposed


def _move_checked(path, saved, stamp, digest):
    # A check followed by replace() would silently erase a concurrent rename.
    # Take the actual directory entry aside, then publish only to a vacant name.
    m.require(_check(path)==stamp and m.digest(path)==digest and _check(path)==stamp,
              'Fichier modifié entre-temps.')
    path.rename(saved)
    try:
        # Moving the entry changes ctime, but not the inode or mtime.
        m.require(_check(saved)[:3]==stamp[:3],
                  'Fichier modifié pendant le remplacement.')
    except BaseException:
        _return_file(saved,path)
        raise


def _return_file(saved, path):
    os.link(saved,path,follow_symlinks=False)
    saved.unlink()


def undo_addition(path,row):
    stamp=_check(path)
    m.require(stamp[2]==row['inode'],'Ajout remplacé depuis la vérification.')
    folder=Path(tempfile.mkdtemp(prefix='.undo-',dir=path.parent))
    saved=folder/'removed'
    try:
        _move_checked(path,saved,stamp,row['new'])
        m.require(m.digest(saved)==row['new'],'Conflit de restauration. Copie conservée.')
        saved.unlink()
    finally:
        # Never recursively discard a concurrent change on failure.
        if not os.path.lexists(saved):
            folder.rmdir()


def apply(mapping: dict[Path,Path], progress, *, additions=None) -> str:
    """One reversible correction. Caller validates the preview, refreshes and notifies."""
    m.require(isinstance(mapping,dict) and mapping, 'Aucune copie préparée.')
    key=uuid.uuid4().hex
    pairs=list(mapping.items())
    m.require(all(isinstance(p,Path) and isinstance(q,Path) and q not in mapping
                  for p,q in pairs), 'Correspondance de fichiers invalide.')
    additions=additions or {}
    m.require(additions.keys()<=mapping.keys(),'Ajout inconnu.')
    rows,stamps=zip(*(_describe(p,q,key,additions.get(p)) for p,q in pairs))
    job=dict(id=key,time=time.time(),status='pending',checks=[],items=list(rows))
    directory=corrections.folder()/key
    m.require(directory.parent.resolve()==directory.parent, 'Dossier de sauvegarde invalide.')
    m.require(shutil.disk_usage(m.bulk()).free>sum(r['stamp'][0] for r in rows)+64*1024**2,
              'Espace insuffisant pour la sauvegarde.')
    directory.mkdir(parents=True)
    staged=[]
    installed=[]
    try:
        for i,((path,source),row) in enumerate(zip(pairs,rows)):
            progress(f'Préparation et sauvegarde · {i+1}/{len(rows)}')
            added=row.get('added')
            unchanged=not os.path.lexists(path) if added else _check(path)==row['stamp']
            m.require(unchanged and _check(source)==stamps[i],
                      'Source ou préparation modifiée.')
            backup=directory/str(i)
            shutil.copy2(source if added else path,backup)
            m.require(m.digest(backup)==row['old'], 'Sauvegarde incomplète.')
            stage=Path(tempfile.mkdtemp(prefix='.repair-'+key+'-',dir=path.parent))
            staged.append(stage)
            new=stage/'new'
            shutil.copyfile(source,new)
            new.chmod(stat.S_IMODE(backup.stat().st_mode) & 0o777)
            m.require(m.digest(new)==row['new'] and _check(source)==stamps[i],
                      'Copie préparée modifiée.')
            reader=m.FLAC if row['root']=='archive' else m.OggOpus
            if not row.get('lyrics'):
                reader(new)
            if added:
                row['inode']=new.stat().st_ino
            # Fail before moving any original on mounts without hard links.
            os.link(new,stage/'probe')
            (stage/'probe').unlink()
            changes={} if added else maintenance.diff(backup,new)
            row['before']={k:v[0] for k,v in changes.items()}
            row['updates']={k:v[1] for k,v in changes.items()}
        job['status']='applying'
        corrections.save(job)
        for i,((path,_),row,stage) in enumerate(zip(pairs,rows,staged)):
            progress(f'Remplacement · {i+1}/{len(rows)}')
            m.require(_check(stage/'new')[0]>0 and m.digest(stage/'new')==row['new']
                      and m.digest(directory/str(i))==row['old'], 'Préparation ou sauvegarde altérée.')
            if row.get('added'):
                _return_file(stage/'new',path)
            else:
                _move_checked(path,stage/'old',row['stamp'],row['old'])
                try:
                    _return_file(stage/'new',path)
                except BaseException:
                    _return_file(stage/'old',path)
                    raise
            installed.append((path,stage,row,catalog.stamp(path)))
        for path,stage,row,stamp in installed:
            m.require(_check(path)==stamp and m.digest(path)==row['new']
                      and (row.get('added') or m.digest(stage/'old')==row['old']), 'Conflit après remplacement.')
        job['status']='applied'
        corrections.save(job)
    except BaseException as exc:
        conflict=False
        for path,stage,row,stamp in reversed(installed):
            try:
                _move_checked(path,stage/'undo',stamp,row['new'])
                if not row.get('added'):
                    _return_file(stage/'old',path)
                (stage/'undo').unlink()
            except (OSError,ValueError):
                conflict=True
        if conflict or any(os.path.lexists(s/'old') for s in staged):
            raise ValueError(f'Conflit de restauration. Sauvegarde conservée · {key}') from exc
        if (directory/'journal.json').exists():
            job['status']='restored'
            for row in rows:
                row['restored']=True
            corrections.save(job)
        else:
            shutil.rmtree(directory,ignore_errors=True)
        raise
    else:
        for stage in staged:
            try:
                (stage/'old').unlink(missing_ok=True)
            except OSError:
                logging.warning('Nettoyage incomplet après réparation %s',key)
        return key
    finally:
        # Never recursively remove a concurrent edit retained beside the originals.
        for stage in staged:
            try:
                (stage/'new').unlink(missing_ok=True)
                stage.rmdir()
            except OSError:
                pass
