"""Read-only library audit. Only a complete report replaces the previous one."""
from collections import defaultdict
from contextlib import nullcontext
import json
import logging
import os
from pathlib import Path
import unicodedata

import catalog
import mutagen
import preferences
import performance
import threading
import time

from flask import Blueprint, Response, abort, jsonify, request
import library_ui as lib
import pipeline as m
import insights
import worker_client

bp = Blueprint('library_health', __name__)
lock = threading.Lock()
cancel = threading.Event()
state = dict(running=False, message='', done=0, total=0)


def inconsistencies(files):
    """Check each rendition separately. A FLAC and its Opus are not two tracks."""
    errors = set()
    editions = defaultdict(list)
    for f in files:
        editions[f['root'], f['codec']].append(f)
    for (_, codec), rows in editions.items():
        for key, label in [('album','album'), ('artist','artiste'), ('release','édition'),
                           ('year','année'), ('discs','nombre de disques')]:
            if len({r.get(key) for r in rows if r.get(key)}) > 1:
                errors.add(f'{codec} · {label} incohérent')
        discs = defaultdict(list)
        for row in rows:
            discs[row['disc']].append(row)
        if max(max(discs), max(r['discs'] for r in rows)) > len(discs):
            errors.add(f'{codec} · disque manquant')
        for disc, tracks in discs.items():
            label = f'{codec} · disque {disc}'
            positions = [f['n'] for f in tracks if f['n'] > 0]
            totals = {f['total'] for f in tracks if f['total'] > 0}
            if len(totals) > 1 or (totals and max(positions, default=0) > min(totals)):
                errors.add(label+' · total de pistes incohérent')
            if len(positions) != len(tracks):
                errors.add(label+' · numérotation absente')
            unique = set(positions)
            if len(unique) != len(positions):
                errors.add(label+' · numéro de piste répété')
            expected = max([*totals, *positions], default=0)
            if expected > len(unique) and len(positions) == len(tracks):
                # Cap the detail even for malformed track totals.
                missing = [str(n) for n in range(1, min(500, expected)+1) if n not in unique]
                errors.add(label+' · album incomplet'+(' · pistes '+', '.join(missing) if expected <= 500 else ''))
    return sorted(errors)


def normalized(name):
    return unicodedata.normalize('NFC',name)


def loose_files(root,base,album_dirs,progress):
    """Walk the actual tree, including unindexed audio, without following links."""
    import organize
    empty, orphan, errors = [], [], []
    music = set()
    lyrics = []
    album_stems = defaultdict(set)
    annexes = []
    def failed(exc):
        errors.append(str(exc.filename))
    if base.is_symlink() or not base.is_dir():
        return [], [], [root]
    for parent,dirs,names in os.walk(base,onerror=failed):
        folder=Path(parent)
        rel=folder.relative_to(base)
        progress(f'Contrôle des dossiers · {root}/{rel}')
        if folder!=base and not dirs and not names:
            empty.append(f'{root}/{rel}')
        visible=[d for d in dirs if not d.startswith('.')]
        dirs[:]=[d for d in visible if not (folder/d).is_symlink()]
        if len(visible)!=len(dirs):
            music.update((folder,*folder.parents))
        stems={normalized(Path(n).stem).casefold() for n in names if Path(n).suffix.lower() in catalog.EXT}
        if stems:
            if folder.parent in album_dirs:
                album_stems[folder.parent].update(stems)
            music.update((folder,*folder.parents))
        for name in names:
            path=folder/name
            ext=path.suffix.lower()
            if name.startswith('.') or ext not in organize.sidecars or path.is_symlink() or not path.is_file():
                continue
            if ext=='.lrc':
                if normalized(path.stem).casefold() not in stems:
                    lyrics.append(path)
            elif folder!=base and not stems:
                annexes.append(path)
    # A booklet or cover may belong to a parent album or its disc subfolders.
    unreadable=[Path(name) for name in errors]
    for path in lyrics:
        if normalized(path.stem).casefold() not in album_stems.get(path.parent,()):
            orphan.append(f'{root}/{path.relative_to(base)}')
    for path in annexes:
        if path.parent in music or any(p in album_dirs for p in path.parents):
            continue
        if not any(folder.is_relative_to(path.parent) for folder in unreadable):
            orphan.append(f'{root}/{path.relative_to(base)}')
    return empty,orphan,errors


def organization(albums,progress):
    import organize
    layout=preferences.values()['FOLDER_LAYOUT']
    report=dict(layout=layout,moves=[],blocked=[],names=[],trees=[],empty=[],orphan=[],errors=[])
    candidates=defaultdict(list)
    spellings=m.folder_spellings(f for a in albums.values() for f in a['files'])
    album_dirs=defaultdict(set)
    for album in albums.values():
        progress('Contrôle du rangement · '+album['album'])
        info=dict(id=album['id'],name=album['artist']+' · '+album['album'])
        trees={}
        for root,codec in organize.formats.items():
            files=[f for f in album['files'] if f['root']==root and f['codec']==codec]
            if not files:
                continue
            paths={Path(f['rel']).parent for f in files}
            trees[root]=sorted(normalized(str(path)) for path in paths)
            disc_folders=defaultdict(set)
            for f in files:
                disc_folders[f['disc']].add(Path(f['rel']).parent)
            separate=len(paths)>1 and len(paths)==len(disc_folders) and all(len(v)==1 for v in disc_folders.values())
            parent=Path(os.path.commonpath(list(paths)))
            if parent!=Path('.') and (len(paths)==1 or separate and all(p.parent==parent for p in paths)):
                album_dirs[root].add(catalog.ROOTS()[root]/parent)
            for f in files:
                path=Path(f['rel'])
                if not f['n'] or not f.get('title'):
                    continue
                if f['title']==path.stem:
                    # The index substitutes the stem when the title tag is absent.
                    try:
                        tags=mutagen.File(catalog.checked(f),easy=True)
                        if not tags or not (tags.get('title') or [''])[0].strip():
                            continue
                    except (ValueError,OSError,mutagen.MutagenError,KeyError):
                        continue
                prefix=f"{f['disc']}-" if max(f['disc'],f['discs'])>1 else ''
                short=f"{f['n']:02} - "+m.safe(f['title'])
                if separate and normalized(path.stem)==normalized(short):
                    continue
                expected=prefix+short
                if normalized(path.stem)!=normalized(expected):
                    report['names'].append(dict(info,path=root+'/'+f['rel'],expected=expected+path.suffix))
            try:
                row=organize.propose(files,root,layout,spellings)
                if row:
                    item=dict(info,root=root,source=row['source'],dest=row['dest'])
                    candidates[root,catalog.norm(row['dest'])].append(item)
            except (ValueError,OSError,mutagen.MutagenError,KeyError,AttributeError) as exc:
                reason=str(exc) if isinstance(exc,ValueError) else 'Lecture impossible. Actualise l’index.'
                report['blocked'].append(dict(info,root=root,source=', '.join(trees[root]),reason=reason))
        if len(trees)==2 and trees['archive']!=trees['library']:
            report['trees'].append(dict(info,**trees))
    for (root,_),items in candidates.items():
        reason=''
        if len(items)>1:
            reason='Même destination pour plusieurs albums.'
        elif not lib.writable('retag' if root=='archive' else 'opus'):
            reason='Volume en lecture seule ou écriture désactivée.'
        for item in items:
            if reason:
                report['blocked'].append(dict(item,reason=reason))
            else:
                report['moves'].append(item)
    for root,base in catalog.ROOTS().items():
        empty,orphan,errors=loose_files(root,base,album_dirs[root],progress)
        report['empty'].extend(empty)
        report['orphan'].extend(orphan)
        report['errors'].extend(errors)
    return report


def run(deep, *, operations_held=False):
    def progress(message, **values):
        if cancel.is_set():
            raise InterruptedError
        with lock:
            state.update(message=message, **values)
    complete = False
    message = 'Analyse interrompue'
    try:
        import audio_health
        import duplicates
        with nullcontext() if operations_held else lib.operations:
            albums, data = lib.albums, lib.data
            progress('Recherche des doublons', total=sum(len(a['files']) for a in albums.values()))
            pairs = duplicates.collection(albums, progress)
            tracks_in_common = duplicates.repeated_tracks(albums, pairs, progress)
            savings = {}
            for pair in pairs:
                if pair['confirmed'] == pair['total'] and pair['total']:
                    savings.setdefault(pair.get('version',pair['oldId']),pair['bytes'])
            done = flagged = 0
            findings = []
            for album in albums.values():
                issues = inconsistencies(album['files'])
                tracks = []
                for f in album['files']:
                    progress(album['artist']+' · '+album['album'], done=done)
                    try:
                        result = audio_health.inspect_file(f, deep=deep)
                    except worker_client.WorkerError:
                        raise
                    except Exception:
                        result = dict(issues=['Contrôle impossible · actualise l’index'], suspicion=None,
                                      reason='', cover='')
                    if result['issues']:
                        flagged += 1
                    if result['issues'] or result['reason'] or result['suspicion'] is not None:
                        tracks.append(dict(result, path=f['root']+'/'+f['rel']))
                    done += 1
                if tracks or issues:
                    findings.append(dict(id=album['id'], artist=album['artist'], album=album['album'],
                                         issues=issues, tracks=tracks))
            folders=organization(albums,progress)
            progress('Enregistrement du rapport', done=done)
            report = dict(time=time.time(), indexed=data['time'], deep=deep, files=done, flagged=flagged,
                          errors=data['errors'], albums=len(albums), findings=findings, pairs=pairs, common=tracks_in_common,
                          savings=sum(savings.values()),folders=folders)
            tmp = m.STATE/'health.tmp'
            tmp.write_text(json.dumps(report, ensure_ascii=False))
            tmp.replace(m.STATE/'health.json')
            insights.record(data,albums)
            complete = True
            message = 'Analyse terminée'
    except worker_client.WorkerError:
        message = 'Worker audio indisponible ou réponse invalide. Dernier rapport conservé.'
    except InterruptedError:
        message = 'Analyse arrêtée. Dernier rapport conservé.'
    except Exception:
        logging.exception('Library health audit')
        message = 'Échec de l’analyse. Vérifie le journal de SupraBox.'
    finally:
        with lock:
            state.update(running=False, message=message)
    return complete


def live_report(report,albums,data):
    """Project saved evidence onto the current inventory, never re-date an old audit."""
    import duplicates
    import trash
    pairs=report['pairs']
    affected={p[k] for p in pairs for k in ('oldId','newId')}
    versions={(e['id'],trash.version(e)):e for e in duplicates.editions(
        {aid:a for aid,a in albums.items() if aid in affected})}
    remaining=[]
    savings={}
    for hit in pairs:
        old=versions.get((hit['oldId'],hit.get('version')))
        new=versions.get((hit['newId'],hit.get('newVersion')))
        if not old or not new:
            continue
        if hit.get('removable'):
            try:
                duplicates.removal({a:albums[a] for a in (hit['oldId'],hit['newId'])},hit,'A')
            except ValueError:
                continue
        remaining.append(dict(hit,current=True))
        if hit['total'] and hit['confirmed']==hit['total']:
            savings[hit['version']]=hit.get('oldSize',hit['bytes'])
    # Track inspections remain historical. Drop gone paths and recompute tag/position
    # findings for the surviving albums, including two copies under the same ID.
    paths={f['root']+'/'+f['rel'] for f in data['files'].values()}
    findings=[]
    flagged=0
    for row in report['findings']:
        album=albums.get(row['id'])
        if not album:
            continue
        tracks=[t for t in row['tracks'] if t['path'] in paths]
        issues=inconsistencies(album['files'])
        if tracks or issues:
            findings.append(dict(row,issues=issues,tracks=tracks))
            flagged+=sum(bool(t['issues']) for t in tracks)
    common=[t for t in report.get('common',[]) if all(t['root']+'/'+t[k] in paths for k in ('first','second'))]
    # A previous folder diagnosis can describe a pair that no longer exists.
    folders=report.get('folders')
    if folders:
        gone=affected-{p[k] for p in remaining for k in ('oldId','newId')}
        for field in ('blocked','moves','trees','names'):
            folders[field]=[item for item in folders[field] if item['id'] not in gone]
    return dict(report,pairs=remaining,savings=sum(savings.values()),findings=findings,
                common=common,flagged=flagged,errors=data['errors'],projected=True)


_report_lock=threading.Lock()
_report_key=None
_report=None
_rendered={}


def _read_report(path,data,albums):
    with performance.measure('disk'):
        report=json.loads(path.read_bytes())
    if not isinstance(report,dict):
        raise ValueError('Rapport invalide')
    if 'files' in data and (report['indexed']!=data['time'] or report['files']!=len(data['files'])):
        report=live_report(report,albums,data)
    # A single pass avoids quadratic membership checks on shared folders.
    shared=[]
    distinct=[]
    for pair in report['pairs']:
        if pair.get('folder') and pair['folder']==pair.get('otherFolder'):
            shared.append(pair)
        else:
            distinct.append(pair)
    if shared:
        report.update(pairs=distinct,sharedFolders=shared)
    return report


def _cached_status(info,summary):
    global _report_key,_report
    path=m.STATE/'health.json'
    with _report_lock:
        data,albums=lib.data,lib.albums
        with performance.measure('disk'):
            signature=catalog.stamp(path)
        key=(path,signature,lib.state['revision'],id(data),id(albums),data['time'],len(data.get('files',{})))
        hit=key==_report_key
        performance.cache('health',hit)
        if not hit:
            report=_read_report(path,data,albums)
            if signature!=catalog.stamp(path):
                raise ValueError('Rapport remplacé')
            _report_key,_report=key,report
            _rendered.clear()
        # Permissions and runtime flags are evaluated on every request.
        previous=_rendered.get(summary)
        if previous and previous[0]==info:
            return Response(previous[1],mimetype='application/json')
        report=_report
        if summary:
            report=dict(time=report['time'],indexed=report['indexed'],duplicates=len(report['pairs']),
                        files=report['files'],deep=report['deep'],flagged=report['flagged'],savings=report['savings'])
        response=jsonify(**info,report=report)
        _rendered[summary]=(info,response.get_data())
        return response


@bp.get('/maintenance/health')
def status():
    with lock:
        info=state.copy()
    info.update(indexed=lib.data['time'],layout=preferences.values()['FOLDER_LAYOUT'],trashDays=lib.trash.days,
                writable=[root for root,kind in [('library','opus'),('archive','retag')]
                          if lib.writable(kind) and not lib.data.get('partial')])
    if not info['running']:
        try:
            return _cached_status(info,request.args.get('summary')=='1')
        except FileNotFoundError:
            pass
        except (ValueError,OSError,KeyError,TypeError):
            info['message']='Rapport illisible. Relance une analyse.'
    return jsonify(**info,report=None)


@bp.post('/maintenance/health')
def start():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400)
    with lock:
        if body.get('cancel') is True:
            if not state['running']:
                abort(409)
            cancel.set()
            return '', 202
        if type(body.get('deep')) is not bool:
            abort(400)
        if state['running'] or not lib.data['time']:
            abort(409)
        cancel.clear()
        state.update(running=True, message='En attente des opérations en cours', done=0, total=0)
        threading.Thread(target=run, args=(body['deep'],), daemon=True).start()
    return '', 202


@bp.post('/maintenance/health/duplicate')
def remove_duplicate():
    import duplicates
    body=request.get_json(silent=True)
    if not isinstance(body,dict) or body.get('confirm') is not True:
        abort(400)
    try:
        report=json.loads((m.STATE/'health.json').read_text())
        m.require(not state['running'] and not lib.data.get('partial')
                  and report['time']==body.get('report')
                  and body.get('days')==lib.trash.days,'Rapport périmé.')
        hit=next(h for h in report['pairs'] if h.get('version')==body.get('a')
                 and h.get('newVersion')==body.get('b'))
        side=body.get('side')
        edition,_=duplicates.removal(lib.albums,hit,side)
        aid=edition['id']
        choice=dict(confirm=True,version=lib.trash.version(lib.albums[aid]),
                    files=[f['id'] for f in edition['files']],duplicate=hit,side=side)
    except (OSError,ValueError,KeyError,StopIteration):
        abort(409)
    lib.start('remove',aid,choice)
    return '',202
