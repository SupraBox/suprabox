"""Retention of correction and maintenance rollback copies, independent of the trash."""
import logging
import re
import threading
import time
from flask import Blueprint, jsonify, request, abort
import batch
import corrections
import library_ui as lib
import pipeline as m

bp=Blueprint('backups',__name__)
lock=threading.RLock()


def policy(days=None):
    with lock:
        path=m.STATE/'backup-policy.json'
        value=batch.load(path)
        if value is None or days is not None:
            value=dict(since=value['since'] if value else time.time(),days=30 if days is None else days)
            batch.write(path,value)
        if type(value['days'])!=int or not 0<=value['days']<=3650:
            raise ValueError('Durée de conservation invalide.')
        return value


def files(directory,pattern):
    if directory.is_symlink():
        raise ValueError('Dossier de sauvegarde invalide.')
    if directory.exists():
        for p in directory.iterdir():
            if re.fullmatch(pattern,p.name) and not p.is_symlink() and p.is_file():
                yield p


def records():
    for kind,base,name in [('correction',corrections.folder(),'journal.json'),('maintenance',batch.base(),'job.json')]:
        if base.is_symlink():
            continue
        for path in base.glob('*/'+name):
            directory=path.parent
            if directory.is_symlink() or path.is_symlink() or not re.fullmatch('[a-f0-9]{32}',directory.name):
                continue
            j=batch.load(path)
            if j['id']!=directory.name:
                continue
            albums={}
            copies=[]
            if kind=='correction':
                stamp=j['time']
                safe=j['status'] in ('applied','restored')
                for r in j['items']:
                    albums[corrections.album_id(r)]=(r['name'],j['status']=='restored' or r.get('restored',False))
                headers={str(i)+'.header' for i,r in enumerate(j['items']) if 'delta' in r and r.get('file')==str(i)}
                copies=[p for p in files(directory,r'[0-9]+(?:\.header)?')
                        if p.name.isdigit() or p.name in headers]
            else:
                stamp=j.get('backupTime',j['updated'])
                safe=j['status']=='done'
                for e in j['entries']:
                    if e['status'] not in ('applied','restored'):
                        continue
                    if not re.fullmatch('[a-f0-9]{32}',e['id']):
                        raise ValueError('Identifiant invalide.')
                    album=directory/e['id']
                    if album.is_symlink():
                        raise ValueError('Dossier invalide.')
                    if e['status']=='applied' and (album/'restore.json').exists():
                        safe=False
                    albums[e['id']]=(e['artist']+' · '+e['album'],e['status']=='restored')
                    copies.extend(files(album/'backups',r'[0-9]+\.opus'))
            if albums:
                yield j,kind,stamp,safe,albums,copies


def inventory(remove=None):
    config=policy()
    days=config['days']
    now=time.time()
    rows=[]
    matched=False
    for j,kind,stamp,safe,albums,copies in records():
        expires=max(config['since'],stamp)+86400*days if days else None
        expired=expires and expires<=now
        targeted=remove==(kind,j['id'])
        if targeted and (not safe or j.get('purgedAt')):
            abort(409)
        if remove and safe and (targeted or j.get('purgedAt') or (remove=='expired' and expired)):
            matched=True
            # Disable restore before unlinking. Retry interrupted deletions on the next sweep.
            if not j.get('purgedAt'):
                j['purgedAt']=now
                if kind=='correction':
                    corrections.save(j)
                else:
                    batch.write(batch.root(j)/'job.json',j)
                    if batch.active and batch.active['id']==j['id']:
                        batch.active['purgedAt']=now
            for p in copies:
                p.unlink(missing_ok=True)
            copies=[]
        rows.append(dict(kind=kind,id=j['id'],time=stamp,expires=expires,purged=j.get('purgedAt'),
                         protected=not safe,bytes=sum(p.stat().st_size for p in copies),
                         albums=[dict(id=k,name=n,restored=r) for k,(n,r) in albums.items()]))
    if isinstance(remove,tuple) and not matched:
        abort(404)
    return dict(days=days,bytes=sum(r['bytes'] for r in rows),jobs=sorted(rows,key=lambda r:-r['time']))


def purge(target):
    with lock,batch.guard,lib.mutex:
        if batch.running or lib.state['busy'] or not lib.operations.acquire(blocking=False):
            return None
        try:
            return inventory(target)
        finally:
            lib.operations.release()


@bp.get('/api/backups')
def report():
    with lock:
        return jsonify(inventory())


@bp.post('/api/backups')
def update():
    data=request.get_json()
    if not isinstance(data,dict) or data.get('confirm') is not True:
        abort(400)
    if 'days' in data:
        days=data['days']
        if type(days)!=int or not 0<=days<=3650:
            abort(400)
        return jsonify(policy(days))
    target=(data.get('kind'),data.get('id'))
    if target[0] not in ('maintenance','correction') or not isinstance(target[1],str):
        abort(400)
    if purge(target) is None:
        abort(409)
    return '',204


def schedule():
    while True:
        try:
            purge('expired')
        except Exception:
            logging.exception('Purge des sauvegardes interrompue')
        time.sleep(3600)
