"""Offline batch engine. Call in an admin worker, never on a request thread.

simulate() records an immutable preview. apply(token) confirms only eligible
albums. resume(token) continues a started direction. restore(token) reverses
completed albums, including a paused batch at an album boundary.
"""
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid

import batch
import catalog as c
import delivery
import delivery_profiles as dp
import delivery_ui as single
import jelly
import library_ui as lib
from migration_refs import protected
import organize
import pipeline as m
import preferences


def _folder(key):
    m.require(isinstance(key,str) and re.fullmatch('[0-9a-f]{32}',key),'Lot inconnu')
    p=m.STATE/'library-migrations'/key
    m.require(p.resolve()==p,'Journal lié')
    return p


def _save(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent,mode='w',delete=False) as out:
        json.dump(value,out,ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name,path)
    fd=os.open(path.parent,os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _load(path):
    m.require(path.resolve()==path and path.stat().st_nlink==1,'Journal invalide')
    return json.loads(path.read_text())


def _guard():
    m.require(m.TARGET=='direct' and not lib.plan and not batch.running and
              not (batch.active and batch.active['status'] in ('review','paused')),
              'Publication directe et maintenance terminée requises')
    m.require(lib.data.get('time') and not lib.data.get('partial'),'Index incomplet')


def _space(plans,undo=False):
    new=sum(p['estimatedBytes'] for p in plans)
    old=sum(p['backupBytes'] for p in plans)
    peak=max((p['estimatedBytes'] for p in plans),default=0)
    # Conservative: never count space freed by a future deletion.
    return dp._space(single.volume(m.LIBRARY),single.volume(m.STATE),
                     old if undo else new,0 if undo else old+peak,dp.MARGIN)


def _check_refs(rows,refs):
    m.require(not any(r[k] in refs for r in rows for k in ('oldId','newId')),
              'Référence privée à préserver (liste, note ou file)')


def _prepare_plan(album,refs):
    masters=[f for f in album['files'] if f['root']=='archive' and f['codec']=='FLAC']
    copies=[f for f in album['files'] if f['root']=='library']
    m.require(masters and copies,'Archive ou diffusion absente')
    m.require(len({f['release'] for f in masters+copies})==1 and masters[0]['release'],
              'Éditions MusicBrainz absentes ou divergentes')
    source={c.position(f):f for f in masters}
    for f in copies:
        master=source.get(c.position(f))
        m.require(master and not (master.get('trackid') and f.get('trackid') and
                  master['trackid']!=f['trackid']),'Piste de parution différente')
    plan=single.preview(album)
    for r in plan['rows']:
        for k in ('old','new'):
            r[k+'Id']=c.key('library/'+r[k])
    _check_refs(plan['rows'],refs)
    return plan


def simulate(ids=None):
    with lib.operations:
        _guard()
        ids=list(lib.albums if ids is None else ids)
        m.require(ids and len(ids)==len(set(ids)) and set(ids)<=lib.albums.keys(),'Sélection invalide')
        profile=dp.Profile.from_settings(preferences.values()).describe()
        plans=[]
        blocked=[]
        unchanged=[]
        seen=set()
        with protected() as refs:
            # Release the SQLite read transactions before scanning audio.
            refs=set(refs)
        for aid in ids:
            album=lib.albums[aid]
            copies=[f for f in album['files'] if f['root']=='library']
            if copies and all(f['codec'].lower()==profile['format'] for f in copies):
                unchanged.append(aid)
                continue
            try:
                plan=_prepare_plan(album,refs)
            except (ValueError,OSError) as exc:
                blocked.append(dict(albumId=aid,reason=str(exc)))
                continue
            m.require(plan['profile']==profile,'Profil modifié')
            for r in plan['rows']:
                for field in ('old','new'):
                    name=dp._name(r[field])
                    m.require(name not in seen,'Collision entre albums')
                    seen.add(name)
            plans.append(plan)
        volumes,errors=_space(plans)
        if not plans:
            errors.append('Aucun album éligible')
        folder=_folder(uuid.uuid4().hex)
        folder.mkdir(parents=True,mode=0o700)
        preview=dict(plans=plans,blocked=blocked,unchanged=unchanged,errors=errors,
                     profile=profile,volumes=volumes,backupBytes=sum(p['backupBytes'] for p in plans))
        _save(folder/'plan.json',preview)
        digest=m.digest(folder/'plan.json')
        _save(folder/'state.json',dict(phase='review',done=0,digest=digest,total=len(plans)))
        return dict(preview,token=folder.name+'.'+digest)


def _read(token):
    m.require(isinstance(token,str) and token.count('.')==1,'Simulation inconnue')
    key,digest=token.split('.')
    folder=_folder(key)
    path=folder/'plan.json'
    m.require(path.resolve()==path and m.digest(path)==digest,'Simulation modifiée')
    state=_load(folder/'state.json')
    m.require(state['digest']==digest,'Journal et simulation incompatibles')
    return folder,_load(path),state


def history():
    root=m.STATE/'library-migrations'
    m.require(root.resolve()==root,'Dossier de lots lié')
    result=[]
    for path in root.glob('*/state.json'):
        state=_load(path)
        key=path.parent.name
        m.require(path.parent==_folder(key),'Lot invalide')
        result.append(dict(state,token=key+'.'+state['digest']))
    return result


def status(token):
    m.require(isinstance(token,str) and token.count('.')==1,'Lot inconnu')
    key,digest=token.split('.')
    state=_load(_folder(key)/'state.json')
    m.require(digest==state['digest'],'Lot inconnu')
    return state


def _file(r,k):
    return c.resolve('archive' if k=='source' else 'library',r[k])


def _hash(path):
    m.require(path.resolve()==path and path.is_file() and path.stat().st_nlink==1,'Fichier absent ou lié')
    return m.digest(path)


def _preflight(rows,undo):
    src,dst=('new','old') if undo else ('old','new')
    occupied={dp._name(p) for p in single.occupied(r[src] for r in rows)}
    for r in rows:
        m.require(dp._name(r[dst]) not in occupied,'Destination occupée')
        m.require(_hash(_file(r,src))==r[src+'Hash'],'Diffusion modifiée')
        if not undo:
            m.require(_hash(_file(r,'source'))==r['sourceHash'],'Archive modifiée')


def _copy(path,target,digest):
    with path.open('rb') as src, target.open('xb') as out:
        shutil.copyfileobj(src,out)
        out.flush()
        os.fsync(out.fileno())
    m.require(_hash(target)==digest,'Copie incomplète')


def _stage(folder,plan,undo):
    rows=plan['rows']
    _preflight(rows,undo)
    src,dst=('new','old') if undo else ('old','new')
    scratch=[]
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        if not undo:
            for i,r in enumerate(rows):
                delivery.encode(_file(r,'source'),Path(tmp)/(str(i)+Path(r['new']).suffix),plan['profile'])
            m.run(['rsgain','easy',tmp])
        try:
            for i,r in enumerate(rows):
                backup=folder/str(i)
                if undo:
                    prepared=backup
                else:
                    prepared=Path(tmp)/(str(i)+Path(r['new']).suffix)
                    delivery.verify(prepared,_file(r,'source'))
                    r['newHash']=_hash(prepared)
                    if not backup.exists():
                        pending=Path(tmp)/f'backup-{i}'
                        _copy(_file(r,'old'),pending,r['oldHash'])
                        organize.rename(pending,backup)
                m.require(_hash(backup)==r['oldHash'],'Sauvegarde altérée')
                parent=_file(r,src).parent
                stage=Path(tempfile.mkdtemp(dir=parent,prefix='.migration-'))
                scratch.append(stage)
                _copy(prepared,stage/'ready',r[dst+'Hash'])
                (stage/'ready').chmod(0o664)
                r['scratch']=stage.name
                r['inode']=(stage/'ready').stat().st_ino
            _preflight(rows,undo)
            _save(folder/'swap.json',dict(rows=rows,undo=undo))
        except Exception:
            if not (folder/'swap.json').exists():
                for path in scratch:
                    shutil.rmtree(path)
            raise


def _verified_rows(plan,rows):
    m.require(len(rows)==len(plan['rows']),'Journal incomplet')
    for original,r in zip(plan['rows'],rows):
        m.require(all(r.get(k)==v for k,v in original.items() if k not in ('inode','scratch'))
                  and re.fullmatch(r'\.migration-[a-z0-9_]{8}',r['scratch'])
                  and re.fullmatch('[a-f0-9]{64}',r['newHash']),'Journal incohérent')
    return rows


def _swap(folder,plan,undo):
    journal=_load(folder/'swap.json')
    m.require(journal['undo']==undo,'Terminer la reprise en cours')
    src,dst=('new','old') if undo else ('old','new')
    rows=_verified_rows(plan,journal['rows'])
    for i,r in enumerate(rows):
        m.require(_hash(folder/str(i))==r['oldHash'],'Sauvegarde modifiée')
        if not undo:
            m.require(_hash(_file(r,'source'))==r['sourceHash'],'Archive modifiée')
    for r in rows:
        old,new=_file(r,src),_file(r,dst)
        scratch=old.parent/r['scratch']
        m.require(scratch.resolve()==scratch and scratch.is_dir(),'Préparation indisponible')
        saved,ready=scratch/'original',scratch/'ready'
        if ready.exists():
            m.require(_hash(ready)==r[dst+'Hash'] and ready.stat().st_ino==r['inode'],'Préparation modifiée')
            m.require(dp._name(r[dst]) not in {dp._name(p) for p in single.occupied([r[src]])},
                      'Destination occupée')
            if not saved.exists():
                m.require(_hash(old)==r[src+'Hash'],'Original modifié')
                organize.rename(old,saved)
            m.require(not os.path.lexists(old) and _hash(saved)==r[src+'Hash'],'Original déplacé ou modifié')
            organize.rename(ready,new)
        m.require(new.stat().st_ino==r['inode'] and _hash(new)==r[dst+'Hash']
                  and not os.path.lexists(old) and _hash(saved)==r[src+'Hash'],'Installation divergente')
    _save(folder/('restored.json' if undo else 'installed.json'),rows)


def _rollback(folder,plan,undo):
    # Restore only files we moved. Never overwrite an external creator.
    src,dst=('new','old') if undo else ('old','new')
    rows=_verified_rows(plan,_load(folder/'swap.json')['rows'])
    for r in reversed(rows):
        old,new=_file(r,src),_file(r,dst)
        stage=old.parent/r['scratch']
        m.require(stage.resolve()==stage,'Préparation liée')
        saved,ready=stage/'original',stage/'ready'
        if not saved.exists():
            continue
        m.require(_hash(saved)==r[src+'Hash'] and not os.path.lexists(old),'Original en conflit')
        if not os.path.lexists(ready):
            m.require(new.stat().st_ino==r['inode'] and _hash(new)==r[dst+'Hash'],
                      'Conflit de restauration')
            organize.rename(new,ready)
        organize.rename(saved,old)


def _cleanup(folder,rows,undo):
    for r in rows:
        stage=_file(r,'old').parent/r['scratch']
        if stage.resolve()==stage and stage.is_dir():
            saved=stage/'original'
            if saved.exists() and _hash(saved)==r['newHash' if undo else 'oldHash']:
                saved.unlink()
            if not any(stage.iterdir()):
                stage.rmdir()
    (folder/'swap.json').unlink(missing_ok=True)


def _sync(folder,plans,state,undo):
    start=state.get('indexed',0)
    end=state['done']
    if start==end:
        return
    rows=[r for p in plans[start:end] for r in p['rows']]
    deleted=[_file(r,'new' if undo else 'old') for r in rows]
    created=[_file(r,'old' if undo else 'new') for r in rows]
    new=c.imported(lib.data,created,deleted)
    m.require(all(r['oldId' if undo else 'newId'] in new['files'] for r in rows),
              'Indexation incomplète, reprendre le lot')
    m.require(all(not os.path.lexists(p) for p in deleted),'Ancien chemin à nouveau occupé')
    lib._install(new)
    lib._resume()
    for kind,paths in [('Deleted',deleted),('Created',created)]:
        if not state.get(kind):
            jelly.notify(paths,kind)
            state[kind]=True
            _save(folder/'state.json',state)
    state.update(indexed=end,Deleted=False,Created=False)
    _save(folder/'state.json',state)


def _run(token,action,stop):
    with lib.operations:
        _guard()
        folder,preview,state=_read(token)
        plans=preview['plans']
        phase=state['phase']
        m.require(not preview['errors'],'Simulation bloquée')
        if action=='apply':
            m.require(phase=='review','Simulation déjà utilisée')
            phase='applying'
        elif action=='restore':
            count=state['done']
            m.require(phase in ('applied','applying') and count and state.get('indexed')==count
                      and not (folder/str(count)/'swap.json').exists(),'Terminer la reprise en cours')
            phase='restoring'
            state=dict(done=0,count=count,total=count,digest=state['digest'])
        else:
            m.require(phase in ('applying','restoring'),'Lot sans interruption')
        undo=phase=='restoring'
        if undo:
            plans=plans[:state['count']]
        elif preview['profile']!=dp.Profile.from_settings(preferences.values()).describe():
            raise ValueError('Profil modifié depuis la simulation')
        if action!='resume':
            _,errors=_space(plans,undo)
            m.require(not errors,' · '.join(errors))
            with protected() as refs:
                for p in plans:
                    _check_refs(p['rows'],refs)
            for i,p in enumerate(plans):
                if undo:
                    rows=_verified_rows(p,_load(folder/str(i)/'installed.json'))
                    single.restoration(folder/str(i),dict(p,rows=rows))
                else:
                    _preflight(p['rows'],False)
            state.update(phase=phase)
            _save(folder/'state.json',state)
        _sync(folder,plans,state,undo)
        try:
            while state['done']<len(plans):
                if stop and stop():
                    break
                i=state['done']
                p=plans[i]
                sub=folder/str(i)
                m.require(sub.resolve()==sub,'Dossier de lot lié')
                sub.mkdir(exist_ok=True,mode=0o700)
                marker=sub/('restored.json' if undo else 'installed.json')
                if not marker.exists():
                    if not (sub/'swap.json').exists():
                        _,errors=_space([p],undo)
                        m.require(not errors,' · '.join(errors))
                        if undo:
                            p=dict(p,rows=_verified_rows(p,_load(sub/'installed.json')))
                        _stage(sub,p,undo)
                    with protected(lock=True) as refs:
                        _check_refs(p['rows'],refs)
                        if not undo:
                            m.require(preview['profile']==dp.Profile.from_settings(preferences.values()).describe(),
                                      'Profil modifié')
                        try:
                            _swap(sub,p,undo)
                        except Exception:
                            if not marker.exists():
                                _rollback(sub,p,undo)
                            raise
                completed=_verified_rows(p,_load(marker))
                for r in completed:
                    k='old' if undo else 'new'
                    m.require(_hash(_file(r,k))==r[k+'Hash'],'Fichier modifié avant validation')
                _cleanup(sub,completed,undo)
                state.update(done=i+1)
                _save(folder/'state.json',state)
        finally:
            _sync(folder,plans,state,undo)
        if state['done']==len(plans):
            state.update(phase='restored' if undo else 'applied')
            _save(folder/'state.json',state)
        return state


def apply(token,stop=None):
    return _run(token,'apply',stop)


def resume(token,stop=None):
    return _run(token,'resume',stop)


def restore(token,stop=None):
    return _run(token,'restore',stop)
