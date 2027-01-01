"""Move complete album folders within their original mount, without replacing anything."""
import ctypes
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from flask import Blueprint, jsonify, request
import mutagen
import batch
import catalog
import jelly
import library_ui as lib
import pipeline as m
import preferences

bp = Blueprint('organize', __name__, url_prefix='/organize')
formats = {'archive': 'FLAC', 'library': 'Opus'}
sidecars = {'.jpg', '.jpeg', '.png', '.webp', '.lrc', '.cue', '.log', '.txt', '.nfo', '.pdf'}


def inventory(folder):
    result = {}
    def fail(error):
        raise error
    for parent, dirs, names in os.walk(folder, onerror=fail):
        for name in dirs + names:
            path = Path(parent) / name
            m.require(not path.is_symlink() and (path.is_dir() or path.is_file()),
                      'Lien ou fichier spécial dans le dossier.')
            result[str(path.relative_to(folder))] = catalog.stamp(path)
    return result


def change_kind(source, dest):
    if m.folded(str(source)) == m.folded(str(dest)):
        return 'case'
    if m.folded(str(source.parent)) == m.folded(str(dest.parent)):
        return 'name'
    return 'tree'


def propose(files, root, layout, spellings=None, staged=None):
    paths = [catalog.checked(f) for f in files]
    folder = Path(os.path.commonpath([p.parent for p in paths]))
    base = catalog.ROOTS()[root]
    m.require(folder != base, 'Pistes dispersées ou à la racine du volume.')
    if len({p.parent for p in paths}) > 1:
        discs = {}
        for path, f in zip(paths, files):
            discs.setdefault(f['disc'], set()).add(path.parent)
        m.require(len(discs)>1 and all(len(v)==1 for v in discs.values())
                  and len({p.parent for p in paths})==len(discs)
                  and all(p.parent.parent==folder for p in paths),
                  'Plusieurs dossiers pour un même disque ou disposition ambiguë.')
    m.require(len({f['release'] for f in files if f['release']}) <= 1,
              'Tags ou éditions incompatibles dans ce format.')
    future = [staged.get(f['id'], path) if staged else path for f,path in zip(files,paths)]
    rel = m.album_folder((mutagen.File(path, easy=True) for path in future), layout)
    if spellings is not None:
        rel = m.canonical_folder(rel,spellings)
    dest = catalog.resolve(root, str(rel))
    m.require(not m.case_conflict(dest,folder), 'Deux dossiers album ne diffèrent que par la casse. Vérifie les éditions.')
    if dest == folder:
        return None
    m.require(not dest.is_relative_to(folder) and not os.path.lexists(dest),
              f'Destination occupée ou imbriquée · {dest}')
    m.require(not dest.parent.exists() or dest.parent.is_dir(), 'Dossier artiste indisponible.')
    contents = inventory(folder)
    tracks = {str(p.relative_to(folder)) for p in paths}
    m.require(tracks <= contents.keys(), 'Dossier modifié pendant la simulation.')
    for extra in contents.keys() - tracks:
        p = folder / extra
        if p.is_dir():
            m.require(any(Path(t).is_relative_to(extra) for t in tracks), f'Sous-dossier étranger · {extra}')
        else:
            m.require(p.suffix.lower() in sidecars or p.name == '.DS_Store',
                      f'Fichier étranger au lot · {extra}')
    m.require(all(contents[str(p.relative_to(folder))] == f['stamp'] for p,f in zip(paths,files)),
              'Pistes modifiées. Actualise l’index.')
    source = folder.relative_to(base)
    kind = change_kind(source, rel)
    return dict(root=root, source=str(source), dest=str(rel), kind=kind, casing=kind=='case',
                tracks=sorted(tracks), contents=contents, inode=folder.stat().st_ino,
                extras=sorted(r for r in contents.keys()-tracks if (folder/r).is_file()))


def simulate(ids, scope, report=None):
    m.require(isinstance(ids,list) and 0 < len(ids) <= 300 and all(isinstance(i,str) for i in ids)
              and len(set(ids)) == len(ids) and scope in ('both','archive','library'), 'Sélection invalide.')
    rows, skipped, seen = [], [], set()
    layout = preferences.values()['FOLDER_LAYOUT']
    spellings=m.folder_spellings(lib.data['files'].values())
    for done, aid in enumerate(ids):
        album = lib.albums.get(aid)
        m.require(album, 'Album absent. Recharge la page.')
        name = album['artist'] + ' · ' + album['album']
        for root, codec in formats.items():
            files = [f for f in album['files'] if f['root']==root and f['codec']==codec]
            if not files or scope not in ('both',root):
                continue
            if report:
                report(f'Rangement · {name} · {codec}', done, len(ids))
            try:
                row = propose(files, root, layout, spellings)
            except (ValueError, OSError, mutagen.MutagenError) as e:
                skipped.append(name+' · '+codec+' · '+(str(e) if isinstance(e,ValueError) else 'Lecture impossible'))
                continue
            if row:
                key = (root, catalog.norm(row['dest']))
                m.require(key not in seen, 'Deux albums visent le même dossier. Réduis la sélection.')
                seen.add(key)
                rows.append(dict(row,name=name))
    signature = catalog.key(json.dumps([ids,scope,layout,rows,skipped],sort_keys=True))
    return dict(rows=rows, skipped=skipped, signature=signature, layout=layout)


def journal(job):
    return m.STATE/'organization'/(job['id']+'.json')


def save(job):
    path = journal(job)
    path.parent.mkdir(exist_ok=True)
    with path.with_suffix('.tmp').open('w') as stream:
        json.dump(job,stream)
        stream.flush()
        os.fsync(stream.fileno())
    path.with_suffix('.tmp').replace(path)


def rename(source, dest):
    # Linux RENAME_NOREPLACE also protects an empty directory created after preview.
    fn = ctypes.CDLL(None,use_errno=True).renameat2
    if fn(-100,os.fsencode(source),-100,os.fsencode(dest),1):
        err = ctypes.get_errno()
        raise OSError(err,os.strerror(err))


def locations(row, undo):
    a,b = (catalog.resolve(row['root'],row[k]) for k in ('source','dest'))
    return (b,a) if undo else (a,b)


def matches(path,row):
    return path.is_dir() and path.stat().st_ino == row['inode'] and inventory(path)==row['contents']


def idle(*args):
    pass


def move(job, undo=False, step=idle, *, persist=None, resume=False):
    persist = persist or save
    pending = []
    for i,row in enumerate(job['rows']):
        step('Contrôle des dossiers · '+row['name'],i,len(job['rows']))
        a,b = locations(row,undo)
        if (resume or (undo and job['status'] != 'applied')) and not os.path.lexists(a) and matches(b,row):
            continue
        m.require(matches(a,row) and not os.path.lexists(b), f'Contenu modifié ou destination occupée · {a}')
        pending.append(row)
    job['status'] = 'restoring' if undo else 'applying'
    persist(job)
    done = []
    try:
        for i,row in enumerate(pending):
            step(('Restauration' if undo else 'Déplacement')+' · '+row['name'],i,len(pending))
            a,b = locations(row,undo)
            if not b.parent.exists():
                b.parent.mkdir(parents=True)
                if not undo:
                    row['createdParent'] = b.parent.stat().st_ino
                    persist(job)
            m.require(locations(row,undo)==(a,b) and matches(a,row), 'Dossier modifié.')
            if not undo:
                m.require(not m.case_conflict(b,a),'Un dossier de même nom est apparu.')
            rename(a,b)
            done.append(row)
            m.require(matches(b,row), 'Dossier modifié pendant le déplacement.')
        job['status'] = 'restored' if undo else 'applied'
        persist(job)
    except Exception:
        for i,row in enumerate(reversed(done)):
            step('Annulation après erreur · '+row['name'],i,len(done))
            a,b = locations(row,undo)
            m.require(matches(b,row), 'Dossier modifié. Consulte l’historique.')
            rename(b,a)
        job['status'] = 'restoring' if undo else 'restored'
        persist(job)
        raise
    finally:
        if undo or job['status']=='restored':
            for row in job['rows']:
                if row.get('createdParent'):
                    parent = locations(row,False)[1].parent
                    try:
                        if parent.stat().st_ino == row['createdParent']:
                            parent.rmdir()  # Never remove a nonempty or pre-existing artist directory.
                    except OSError:
                        pass

    if not undo:
        # Only prune now-empty artist variants. Undo recreates the parent.
        for row in pending:
            a,b = locations(row,False)
            if (a.parent.parent==catalog.ROOTS()[row['root']] and a.parent!=b.parent
                    and m.folded(a.parent.name)==m.folded(b.parent.name)):
                try:
                    a.parent.rmdir()
                except OSError:
                    pass


def reindex(job, undo, step=idle):
    # Folder renames preserve the file stamps, cached fingerprints and original addition dates.
    records = lib.data['files'].copy()
    pending = set(lib.data.get('pending',[]))
    for i,row in enumerate(job['rows']):
        step('Mise à jour de l’index · '+row['name'],i,len(job['rows']))
        root = row['root']
        a,b = locations(row,undo)
        for track in row['tracks']:
            old,new = [str((p/track).relative_to(catalog.ROOTS()[root])) for p in (a,b)]
            src,dst = [catalog.key(root+'/'+rel) for rel in (old,new)]
            item = records.pop(src,None)
            if not item or dst in records or item['stamp'] != catalog.stamp(b/track):
                step("Reconstruction de l’index")
                lib.refresh()
                return
            records[dst] = dict(item,id=dst,rel=new)
            if src in pending:
                pending.remove(src)
                pending.add(dst)
    step('Enregistrement du catalogue')
    lib._install(dict(lib.data,files=records,pending=sorted(pending),time=int(time.time())))


def summary(job):
    return {k:job[k] for k in ('id','time','status')} | dict(
        names=sorted({r['name'] for r in job['rows']}),
        folders=len(job['rows']), blocked=len(job.get('skipped',[])),
        harmonized=sum(bool(r.get('casing')) for r in job['rows']),
        tracks={root:sum(len(r['tracks']) for r in job['rows'] if r['root']==root) for root in formats})


@bp.get('/history')
def history():
    jobs = [summary(json.loads(p.read_text())) for p in (m.STATE/'organization').glob('*.json')]
    return jsonify(sorted(jobs,key=lambda j:j['time'],reverse=True))


# One serial worker, bounded snapshots. Refreshing a tab only reads its ticket.
_tasks = {}
_guard = threading.Lock()


@bp.get('/progress/<ticket>')
def progress(ticket):
    with _guard:
        snapshot = _tasks.get(ticket)
    if snapshot is None:
        return jsonify(error='Suivi indisponible. Consulte l’historique avant de relancer.'),404
    return jsonify(snapshot)


def release():
    with lib.mutex:
        lib.end_simulation()
        lib.state['busy'] = False
        lib.operations.release()


def background(ticket, action, body):
    started = time.monotonic()
    def report(label, done=0, total=0):
        with _guard:
            _tasks[ticket] = dict(running=True,label=label,done=done,total=total)
    try:
        result,code = execute(action,body,report)
    except Exception:
        logging.exception('Rangement interrompu')
        result,code = dict(error='Rangement interrompu. Consulte l’historique.'),500
    finally:
        release()
    with _guard:
        _tasks[ticket] = dict(running=False,result=result,seconds=round(time.monotonic()-started,1),code=code)


@bp.post('/<action>')
def process(action):
    body = request.get_json()
    if not isinstance(body,dict) or action not in ('simulate','apply','restore'):
        return jsonify(error='Action invalide.'),400
    ticket=request.headers.get('X-Organization')
    if ticket and not re.fullmatch('[a-f0-9]{32}',ticket):
        return jsonify(error='Identifiant de suivi invalide.'),400
    with lib.mutex:
        if lib.state['busy'] or not lib.operations.acquire(blocking=False):
            return jsonify(error='Traitement en cours. Réessaie après sa fin.'),409
        lib.state['busy'] = True
    if ticket:
        with _guard:
            repeated=ticket in _tasks
            if not repeated:
                while len(_tasks)>=4:
                    del _tasks[next(iter(_tasks))]
                _tasks[ticket]=dict(running=True,label='Préparation du lot')
        if repeated:
            release()
            return jsonify(error='Lot déjà lancé.'),409
        try:
            threading.Thread(target=background,args=(ticket,action,body),daemon=True).start()
        except RuntimeError:
            with _guard:
                _tasks.pop(ticket,None)
            release()
            raise
        return jsonify(running=True),202
    try:
        result,code=execute(action,body,lib.simulation_step)
        return jsonify(result),code
    finally:
        release()


def execute(action,body,step):
    try:
        undo = action=='restore'
        if undo:
            key = body.get('id')
            m.require(isinstance(key,str) and re.fullmatch('[a-f0-9]{32}',key),'Identifiant invalide.')
            job = json.loads((m.STATE/'organization'/(key+'.json')).read_text())
            m.require(job['id']==key and job['status'] in ('applying','applied','restoring'),'Lot déjà annulé.')
        else:
            def check(label,done,total):
                step(label if action=='simulate' else 'Validation · '+label,done,total)
            job = simulate(body.get('ids'),body.get('scope'),check)
            if action=='simulate':
                return {**job,'rows':[{k:v for k,v in r.items() if k!='contents'} for r in job['rows']]},200
            m.require(job['rows'] and job['signature']==body.get('signature'),'Simulation périmée. Recommence.')
            # Revalidate the full signed preview before limiting the journal and moves.
            if 'kinds' in body:
                kinds = body['kinds']
                available = {r['kind'] for r in job['rows']}
                m.require(isinstance(kinds, list) and kinds and
                          all(isinstance(k, str) and k in available for k in kinds) and
                          len(set(kinds)) == len(kinds), 'Types de correction invalides.')
                job['rows'] = [r for r in job['rows'] if r['kind'] in kinds]
            job.update(id=uuid.uuid4().hex,time=time.time(),status='pending')
        m.require(body.get('confirm') is True,'Confirmation requise.')
        m.require(not lib.plan and not batch.running and not (batch.active and batch.active['status'] in ('paused','review')),
                  'Termine ou écarte la préparation en attente.')
        m.require(all(lib.writable('retag' if r['root']=='archive' else 'opus') for r in job['rows']),
                  'Volume en lecture seule.')
        try:
            move(job,undo,step)
        except Exception:
            step('Vérification de l’index après interruption')
            lib.refresh()
            raise
        warnings = []
        try:
            reindex(job,undo,step)
        except Exception:
            logging.exception('Indexation après déplacement')
            warnings.append('Actualise l’index depuis le tableau de bord.')
        pairs = [(a/t,b/t) for r in job['rows'] if r['root']=='library'
                 for a,b in [locations(r,undo)] for t in r['tracks']]
        if pairs:
            for i,kind in enumerate(('Deleted','Created')):
                try:
                    step('Jellyfin · '+('anciens chemins' if not i else 'nouveaux chemins'),i,2)
                    jelly.notify([pair[i] for pair in pairs],kind)
                except OSError:
                    warnings.append('Notification impossible. Actualise Jellyfin.')
        step('Finalisation du bilan')
        notification='Sans objet'
        if pairs:
            status=jelly.status()
            notification='Désactivé' if not status['enabled'] else ('En attente' if status['pending'] or any('Notification' in w for w in warnings) else 'Notifié')
            if status['enabled']:
                try:
                    step('Jellyfin · analyse de la bibliothèque musicale',2,2)
                    notification=jelly.request_music_scan()
                except OSError:
                    notification='Analyse non confirmée'
                    warnings.append('Relance une analyse musicale dans Jellyfin.')
        return dict(**summary(job),warning=' '.join(warnings),jelly=notification),200
    except ValueError as e:
        return dict(error=str(e)),409
    except OSError:
        return dict(error='Vérifie les droits et l’historique avant de réessayer. Actualise l’index.'),409
