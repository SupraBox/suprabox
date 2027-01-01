"""Per-album folder plans. The batch coordinator owns locking, indexing and notifications.

Persist plan() intact next to rows.json, expose only moves and blockedMoves.
Run validate_many on the confirmed subset, then validate each fresh entry before
audio writes. After installing audio, call apply with the changed file hashes.
On recovery with folder-moves.json, resume apply directly (old paths may be gone).
Restore folders before audio. Deduplicate returned absolute Opus pairs in the
batch notification ledger, including when recovering a completed rename.
"""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import tempfile

import mutagen
import catalog
import library_ui as lib
import organize as mover
import pipeline as m
import preferences


def _signature(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _check(plan):
    m.require(plan['signature'] == _signature({k:v for k,v in plan.items() if k!='signature'}),
              'Simulation de rangement modifiée.')


def _rights(row):
    a,b = mover.locations(row, False)
    m.require(not b.parent.exists() or b.parent.is_dir(), 'Dossier artiste indisponible.')
    m.require(lib.writable('retag' if row['root']=='archive' else 'opus')
              and all(os.access(p.parent, os.W_OK | os.X_OK) for p in (a,b) if p.parent.exists()),
              'Dossier en lecture seule.')


def plan(album, organize, staged):
    """staged maps catalog IDs to future copies. Persist this whole result server-side."""
    options = organize
    layout = preferences.values()['FOLDER_LAYOUT']
    result = dict(layout=layout, moves=[], blockedMoves=[], rows=[])
    if options is not None and options != {}:
        m.require(isinstance(options,dict), 'Options de rangement invalides.')
        scope, kinds = options.get('scope'), options.get('kinds')
        m.require(scope in ('archive','library','both') and isinstance(kinds,list) and kinds
                  and all(k in ('case','name','tree') for k in kinds) and len(set(kinds))==len(kinds),
                  'Sélection de rangement invalide.')
        spellings = m.folder_spellings(lib.data['files'].values())
        for root,codec in mover.formats.items():
            files = [f for f in album['files'] if f['root']==root and f['codec']==codec]
            if not files or scope not in ('both',root):
                continue
            try:
                future = {f['id']:Path(staged[f['id']]) for f in files if f['id'] in staged}
                m.require(all(p.is_file() and not p.is_symlink() for p in future.values()),
                          'Copie préparée indisponible.')
                hashes = {key:m.digest(p) for key,p in future.items()}
                row = mover.propose(files,root,layout,spellings,future)
                if not row or row['kind'] not in kinds:
                    continue
                _rights(row)
                row.update(name=album['album'], ids={}, future=hashes, newIds={})
                for f in files:
                    track = str(Path(f['rel']).relative_to(row['source']))
                    row['ids'][track] = f['id']
                    row['newIds'][track] = catalog.key(root+'/'+str(Path(row['dest'])/track))
                result['rows'].append(row)
                result['moves'].append({k:row[k] for k in ('root','source','dest','kind','extras')})
            except (ValueError,OSError,mutagen.MutagenError) as exc:
                result['blockedMoves'].append(codec+' · '+str(exc))
    result['signature'] = _signature(result)
    return result


def validate_many(plans):
    """Call on the final selection before starting any parallel writes."""
    claimed = set()
    sources = set()
    for item in plans:
        _check(item)
        for row in item['rows']:
            key = row['root'], m.folded(row['dest'])
            m.require(key not in claimed,'Deux albums visent le même dossier · '+row['dest'])
            source = row['root'],row['source']
            m.require(source not in sources,'Dossier source partagé · '+row['source'])
            sources.add(source)
            claimed.add(key)


def _available(row):
    _rights(row)
    src,dest = mover.locations(row,False)
    m.require(not os.path.lexists(dest) and not m.case_conflict(dest,src),
              'Destination occupée · '+row['dest'])
    return src


def validate(plan):
    _check(plan)
    m.require(not plan['rows'] or preferences.values()['FOLDER_LAYOUT']==plan['layout'],
              'Modèle de rangement modifié. Relance la simulation.')
    for row in plan['rows']:
        m.require(mover.matches(_available(row),row),'Dossier modifié depuis la simulation.')
    return True


def _after_audio(row, expected):
    src = _available(row)
    contents = mover.inventory(src)
    m.require(src.stat().st_ino==row['inode'] and contents.keys()==row['contents'].keys(),
              'Contenu du dossier modifié.')
    changed_dirs = set()
    for track,key in row['ids'].items():
        if key in expected:
            m.require(row['future'].get(key)==expected[key] and m.digest(src/track)==expected[key],
                      'Audio différent de la simulation · '+track)
            changed_dirs.update(str(p) for p in Path(track).parents)
        elif key in row['future']:
            m.require(m.digest(src/track)==row['future'][key],'Audio simulé non installé · '+track)
    for name,old in row['contents'].items():
        if name in row['ids'] and row['ids'][name] in expected:
            continue
        if name in changed_dirs and (src/name).is_dir():
            m.require(contents[name][2]==old[2],'Sous-dossier remplacé.')
        else:
            m.require(contents[name]==old,'Fichier modifié · '+name)
    row['contents'] = contents


def _save(path,job):
    with tempfile.NamedTemporaryFile('w',dir=path.parent,delete=False) as out:
        json.dump(job,out)
        out.flush()
        os.fsync(out.fileno())
    Path(out.name).replace(path)
    fd = os.open(path.parent,os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _run(plan,folder,expected,undo):
    _check(plan)
    journal = folder/'folder-moves.json'
    if not plan['rows'] or (undo and not journal.exists()):
        return []
    resume = journal.exists()
    if resume:
        job = json.loads(journal.read_text())
        m.require(job['signature']==plan['signature'],'Journal d’un autre rangement.')
        m.require(undo or (job['expected']==expected and not job.get('undo')),
                  'Restauration engagée ou audio différent.')
    else:
        job = dict(rows=deepcopy(plan['rows']),signature=plan['signature'],expected=expected,status='ready')
        for row in job['rows']:
            _after_audio(row,expected)
    for row in job['rows']:
        _rights(row)
    job['undo'] = undo
    mover.move(job,undo,persist=lambda state:_save(journal,state),resume=resume)
    return [(a/track,b/track) for row in job['rows'] if row['root']=='library'
            for a,b in [mover.locations(row,undo)] for track in row['tracks']]


def apply(plan,folder,expected):
    return _run(plan,folder,expected,False)


def restore(plan,folder):
    return _run(plan,folder,None,True)
