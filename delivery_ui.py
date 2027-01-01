"""One album at a time. Never transcode a distribution copy."""
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

from flask import Blueprint, abort, jsonify, request
import acoustic
import catalog as c
import delivery
import delivery_profiles as dp
import library_ui as lib
import organize
import pipeline as m
import preferences

bp=Blueprint('delivery',__name__)
guard=threading.Lock()
state=dict(running=False,message='',plan=None)


def volume(root):
    usage=shutil.disk_usage(root)
    return dp.Volume((root.stat().st_dev,),usage.total,usage.used,usage.free,os.access(root,os.W_OK))


def measured(path,root):
    m.require(path.resolve()==path and path.is_file() and path.stat().st_nlink==1,
              'Fichier absent, lié ou déplacé')
    return dp.File(str(path.relative_to(root)),path.stat().st_size,m.digest(path),True)


def occupied(paths):
    result=[]
    for parent in {c.resolve('library',name).parent for name in paths}:
        m.require(os.access(parent,os.W_OK|os.X_OK),'Dossier en lecture seule')
        result.extend(str(path.relative_to(m.LIBRARY)) for path in parent.iterdir())
    return result


def preview(album):
    profile=dp.Profile.from_settings(preferences.values())
    copies=[f for f in album['files'] if f['root']=='library']
    masters=[f for f in album['files'] if f['root']=='archive' and f['codec']=='FLAC']
    for group in (copies,masters):
        issue=c.layout_issue(group)
        m.require(not issue,issue)
    m.require(len({f['codec'] for f in copies})==1 and copies[0]['codec'] in ('MP3','Opus'),
              'Un seul format de diffusion par album est nécessaire pour le ReplayGain')
    m.require(len(copies)==len(masters),'Nombre de pistes différent')
    by_position={c.position(f):f for f in masters}
    tracks=[]
    for index,f in enumerate(copies,1):
        state.update(message=f'Contrôle de la piste {index} / {len(copies)}')
        master=by_position.get(c.position(f))
        m.require(master and all(f[key] and f[key]==master[key] for key in ('release','recording','channels'))
                  and abs(master['seconds']-f['seconds'])<=2 and f['channels'] in (1,2)
                  and Path(f['rel']).suffix.lower()=='.'+f['codec'].lower(),
                  'Édition, piste, durée ou canaux incompatibles')
        good,reason=acoustic.verify(f,master)
        m.require(good,reason)
        tracks.append(dp.Track(f['disc'],f['n'],measured(c.checked(f),m.LIBRARY),
                               round(master['seconds']*1000),(measured(c.checked(master),m.ARCHIVE),),
                               metadata_bytes=512*1024))
    codecs=subprocess.check_output(['ffmpeg','-hide_banner','-encoders'],timeout=10).decode().split()
    plan=dp.simulate(profile,tracks,disc_counts=[sum(t.disc==d for t in tracks)
                     for d in range(1,copies[0]['discs']+1)],occupied=occupied(f['rel'] for f in copies),
                     library=volume(m.LIBRARY),state=volume(m.STATE),encoders=codecs,target=m.TARGET)
    m.require(not plan['errors'],' · '.join(plan['errors']))
    m.require(plan['events'],'Album déjà dans ce format')
    plan.update(albumId=album['id'],label=album['artist']+' · '+album['album'])
    return plan


def archive():
    folder=m.bulk()/'delivery'
    m.require(folder.resolve()==folder,'Dossier de sauvegarde lié')
    return folder


def save(folder,plan,status):
    tmp=folder/'journal.tmp'
    tmp.write_text(json.dumps(dict(plan,status=status)))
    tmp.replace(folder/'journal.json')


def journal(folder):
    m.require(folder.resolve()==folder and not (folder/'journal.json').is_symlink(),'Journal lié')
    return json.loads((folder/'journal.json').read_text())


def restoration(folder,plan):
    rows=plan['rows']
    backups={r['old']:measured(folder/str(i),m.STATE) for i,r in enumerate(rows)}
    actual={r['new']:(r['newHash'],measured(c.resolve('library',r['new']),m.LIBRARY)) for r in rows}
    check=dp.simulate_restore(plan,backups=backups,installed=actual,library=volume(m.LIBRARY),
                              occupied=occupied(r['new'] for r in rows))
    m.require(not check['errors'],' · '.join(check['errors']))


def install(folder,plan,undo=False):
    """Prepare and verify every copy before moving any original. Never overwrite."""
    rows=plan['rows']
    old,new=('new','old') if undo else ('old','new')
    if undo:
        restoration(folder,plan)
    else:
        folder.mkdir(parents=True,exist_ok=False)
        plan.update(time=time.time(),id=folder.name)
    with tempfile.TemporaryDirectory(dir=m.bulk()) as scratch:
        stage=Path(scratch)
        if not undo:
            for i,r in enumerate(rows):
                state.update(message=f'Encodage depuis le FLAC · {i+1} / {len(rows)}')
                master=c.resolve('archive',r['source'])
                m.require(m.digest(master)==r['sourceHash'],'FLAC modifié')
                delivery.encode(master,stage/(str(i)+Path(r['new']).suffix),plan['profile'])
            m.run(['rsgain','easy',stage])
            for i,r in enumerate(rows):
                output=stage/(str(i)+Path(r['new']).suffix)
                master=c.resolve('archive',r['source'])
                delivery.verify(output,master)
                m.require(m.digest(master)==r['sourceHash'],'FLAC modifié')
                r['newHash']=m.digest(output)
                shutil.copyfile(c.resolve('library',r['old']),folder/str(i))
                m.require(measured(folder/str(i),m.STATE).sha256==r['oldHash'],'Sauvegarde incomplète')
        paths=[]
        moved=[]
        added=[]
        try:
            for i,r in enumerate(rows):
                src,dst=[c.resolve('library',r[k]) for k in (old,new)]
                tmp=Path(tempfile.mkdtemp(prefix='.delivery-',dir=dst.parent))
                paths.append((src,dst,tmp,r))
                copy=folder/str(i) if undo else stage/(str(i)+dst.suffix)
                shutil.copyfile(copy,tmp/'ready')
                (tmp/'ready').chmod(0o664)
                m.require(m.digest(tmp/'ready')==r[new+'Hash'],'Copie incomplète')
            if undo:
                restoration(folder,plan)
            else:
                m.require(plan['profile']==dp.Profile.from_settings(preferences.values()).describe(),
                          'Profil modifié')
            names={dp._name(p) for p in occupied(r[old] for r in rows)}
            m.require(not any(dp._name(r[new]) in names for r in rows),'Destination occupée')
            if not undo:
                for r in rows:
                    m.require(m.digest(c.resolve('archive',r['source']))==r['sourceHash'],'FLAC modifié')
            save(folder,plan,'restoring' if undo else 'installing')
            for src,dst,tmp,r in paths:
                m.require(measured(c.resolve('library',r[old]),m.LIBRARY).sha256==r[old+'Hash'],
                          'Copie modifiée depuis la simulation')
                organize.rename(src,tmp/'original')
                moved.append((tmp/'original',src))
                m.require(m.digest(tmp/'original')==r[old+'Hash'],'Copie modifiée pendant le déplacement')
                organize.rename(tmp/'ready',dst)
                added.append((dst,tmp/'ready',r[new+'Hash']))
            m.require(all(m.digest(dst)==digest for dst,_,digest in added),'Copie installée altérée')
            save(folder,plan,'restored' if undo else 'installed')
        except Exception:
            for dst,ready,digest in added:
                if dst.is_file() and not dst.is_symlink() and m.digest(dst)==digest:
                    organize.rename(dst,ready)
            for original,src in moved:
                organize.rename(original,src)
            save(folder,plan,'installed' if undo else 'cancelled')
            raise
        else:
            for original,_ in moved:
                original.unlink()
        finally:
            for _,_,tmp,_ in paths:
                (tmp/'ready').unlink(missing_ok=True)
                if not any(tmp.iterdir()):
                    tmp.rmdir()
    deleted=[p[0] for p in paths]
    created=[p[1] for p in paths]
    lib.notify_changes(deleted,'Deleted')
    lib.notify_changes(created,'Created')
    try:
        lib._install(c.imported(lib.data,created,deleted))
        lib._resume()
    except Exception:
        logging.exception('Index diffusion')
        return 'Fichiers installés. Relance l’indexation.'
    return 'Restauration terminée' if undo else 'Migration terminée · sauvegarde conservée'


def work(action,key):
    import batch
    try:
        with lib.operations:
            m.require(m.TARGET=='direct' and not lib.plan and not batch.running and
                      not (batch.active and batch.active['status'] in ('review','paused')),
                      'Termine la maintenance. Publication directe requise.')
            if action=='preview':
                plan=preview(lib.albums[key])
                plan['token']=uuid.uuid4().hex
                state.update(plan=plan,message='Simulation prête')
            elif action=='apply':
                plan=state['plan']
                m.require(plan and key==plan['token'],'Simulation périmée')
                state.update(plan=None)
                fresh=preview(lib.albums[plan['albumId']])
                m.require(fresh['rows']==plan['rows'] and fresh['profile']==plan['profile'],
                          'Fichiers ou profil modifiés. Relance la simulation.')
                state.update(message=install(archive()/uuid.uuid4().hex,fresh))
            else:
                folder=archive()/key
                plan=journal(folder)
                m.require(plan['status']=='installed' and plan['id']==key,'Sauvegarde indisponible')
                state.update(plan=None,message=install(folder,plan,True))
    except ValueError as exc:
        state.update(message='Opération bloquée · '+str(exc)[:240])
    except Exception:
        logging.exception('Migration diffusion')
        state.update(message='Opération interrompue. Vérifie le journal et actualise l’index.')
    finally:
        state.update(running=False)


@bp.route('/admin/delivery',methods=['GET','POST'])
def endpoint():
    with guard:
        if request.method=='POST':
            body=request.get_json(silent=True)
            if not isinstance(body,dict) or body.get('action') not in ('preview','apply','restore'):
                abort(400)
            action,key=body['action'],body.get('key')
            if not isinstance(key,str) or not re.fullmatch('[a-f0-9]{32}',key):
                abort(400)
            if action!='preview' and body.get('confirm') is not True:
                abort(400)
            if state['running']:
                abort(409)
            if action=='preview':
                state.update(plan=None)
            state.update(running=True,message='En attente des autres traitements')
            threading.Thread(target=work,args=(action,key),daemon=True).start()
            return '',202
        history=[]
        for path in archive().glob('*/journal.json'):
            try:
                entry=journal(path.parent)
                if entry['status']=='installed':
                    history.append({k:entry[k] for k in ('label','id','time')})
            except (OSError,ValueError,KeyError):
                continue
        return jsonify(**state,history=sorted(history,key=lambda j:-j['time']),
                       profile=dp.Profile.from_settings(preferences.values()).describe())
