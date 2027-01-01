"""Read the indexed Opus library. Only disposable copies are ever tagged."""
import json
import logging
import math
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time

from flask import Blueprint, abort, jsonify, request
from mutagen.ogg import OggPage
from mutagen.oggopus import OggOpus

import batch_audio
import catalog
import library_ui as lib
import maintenance
import pipeline as m

bp = Blueprint('gain_audit', __name__)
lock = threading.Lock()
cancel = threading.Event()
state = dict(running=False, done=0, total=0, message='')
SCOPES = ('track', 'album')


def read_tags(path):
    with path.open('rb') as src:
        head = OggPage(src).packets[0]
    m.require(head.startswith(b'OpusHead') and len(head) >= 19, 'OpusHead')
    tags = OggOpus(path)
    result = dict(header=int.from_bytes(head[16:18], 'little', signed=True)/256, invalid=[])
    for scope in SCOPES:
        row = result[scope] = {}
        for field, key in [('rg', 'replaygain_'+scope+'_gain'), ('peak', 'replaygain_'+scope+'_peak'),
                           ('r128', 'r128_'+scope+'_gain')]:
            values = tags.get(key, [])
            row[field] = None
            if not values:
                continue
            try:
                value, = values
                if field == 'r128':
                    if not re.fullmatch(r'[+-]?[0-9]{1,5}', value) or not -32768 <= int(value) <= 32767:
                        raise ValueError
                    row[field] = int(value)/256
                else:
                    pattern = r'([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))'
                    match = re.fullmatch(pattern + (r'\s*dB' if field == 'rg' else ''), value.strip(), re.I)
                    if not match:
                        raise ValueError
                    number = float(match[1])
                    if not math.isfinite(number) or abs(number) > 1e9 or (field == 'peak' and number < 0):
                        raise ValueError
                    row[field] = number
            except ValueError:
                result['invalid'].append(key)
        if row['rg'] is not None and row['r128'] is not None:
            row['delta'] = round(row['rg'] - row['r128'] - 5, 3)
    return result


def checkpoint():
    if cancel.is_set():
        raise InterruptedError


def measure(paths):
    # Same profile as batch_audio. -O gives ungained loudness even when
    # clipping prevention limits the proposed correction.
    command = ['rsgain','custom','-a','-l','-18','-c','p','-s','i','-o','d','-O',*paths]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True) as proc:
        deadline = time.monotonic() + 1800
        try:
            while True:
                checkpoint()
                try:
                    output, _ = proc.communicate(timeout=.5)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise ValueError('Délai dépassé')
        finally:
            if proc.poll() is None:
                proc.kill()
    rows = {}
    for line in output.splitlines()[1:]:
        name, loudness, _, peak, _, kind, limited = line.split('\t')
        level, amplitude = float(loudness), float(peak)
        m.require(math.isfinite(level) and level > -70 and math.isfinite(amplitude)
                  and amplitude > 0 and kind == 'Sample' and name not in rows, 'Mesure inexploitable')
        rows[name] = dict(level=level, peak=amplitude, limited=limited == 'Y')
    m.require(proc.returncode == 0 and set(rows) == {'Album', *(p.name for p in paths)}, 'Mesure incomplète')
    return rows


def simulate(files, rows, directory):
    m.require(shutil.disk_usage(directory).free > sum(f['stamp'][0] for f in files) + 64*1024**2,
              'Espace insuffisant')
    paths = []
    for i, f in enumerate(files):
        checkpoint()
        path = directory / f'{i}.opus'
        shutil.copyfile(catalog.checked(f), path)
        audio = OggOpus(path)
        for key in list(audio.keys()):
            if key.lower().startswith(('replaygain_', 'r128_')):
                del audio[key]
        audio.save(padding=lambda _: 0)
        paths.append(path)
    measured = measure(paths)
    proofs = []
    for f, path in zip(files, paths):
        checkpoint()
        before = batch_audio.stream(catalog.checked(f))
        after = batch_audio.stream(path)
        catalog.checked(f)
        proposed = read_tags(path)
        m.require(before[:2] == after[:2] and not after[2] and not proposed['invalid']
                  and all(proposed[s][k] is not None for s in SCOPES for k in ('rg','peak')),
                  'Simulation non vérifiée')
        proofs.append(dict(sha256=after[0], proposed=proposed, measured=measured[path.name]))
    for row, proof in zip(rows, proofs):
        row.update(proof)
    return measured['Album']


def audit(album, files):
    rows = []
    result = dict(artist=album['artist'], album=album['album'], rows=rows, notes=[])
    for f in files:
        checkpoint()
        row = dict(path=f['rel'])
        try:
            row.update(read_tags(catalog.checked(f)))
        except Exception:
            row['error'] = 'Opus illisible ou index à actualiser'
        rows.append(row)
        with lock:
            state.update(done=state['done']+1)
    if any('error' in row for row in rows):
        result['notes'].append('Lecture incomplète')
        return result
    for field, label in [('rg','ReplayGain'), ('r128','R128')]:
        gains = [r['album'][field]+r['header'] for r in rows if r['album'][field] is not None]
        if gains and max(gains)-min(gains) > .05:
            result['notes'].append(label+' album variable')
            result.setdefault('variable', []).append(field)
    return result

def summarize(result):
    notes = result['notes']
    for row in result['rows']:
        if 'error' in row:
            continue
        if row['invalid']:
            notes.append('Tags invalides')
        if row['header']:
            notes.append('Gain d’en-tête actif')
        for s in SCOPES:
            tags = row[s]
            if tags['rg'] is None or tags['peak'] is None:
                notes.append('ReplayGain incomplet')
            if abs(tags.get('delta', 0)) > .1:
                notes.append('Écart de convention')
            measured = row.get('measured') if s == 'track' else result.get('measured')
            # In album mode the track peak gives the risk for this track,
            # even if the effective gain varies across the album.
            peak = row['measured']['peak'] if measured else tags['peak']
            # Tagged peaks alone may already include OpusHead.
            if peak and (measured or not row['header']):
                for key in ('rg','r128'):
                    if tags[key] is not None:
                        db = 20*math.log10(peak)+row['header']+tags[key]
                        tags[key+'Peak'] = round(db, 2)
                        if db > .05:
                            notes.append('Risque de saturation')
            if measured:
                for key, target in [('rg', -18), ('r128', -23)]:
                    if s == 'album' and key in result.get('variable', []):
                        continue
                    if tags[key] is not None:
                        residual = measured['level']+row['header']+tags[key]-target
                        tags[key+'Offset'] = round(residual, 2)
                        if abs(residual) > 1:
                            notes.append('Écart à la cible > 1 LU')
    result['notes'] = list(dict.fromkeys(notes))


def run(deep):
    message = 'Échec du contrôle. Rapport précédent conservé.'
    try:
        with tempfile.TemporaryDirectory(dir=m.STATE) as work:
            path = Path(work)/'audit.db'
            db = sqlite3.connect(path)
            try:
                db.execute('CREATE TABLE albums (flag INTEGER, report TEXT)')
                db.execute('CREATE TABLE summary (info TEXT)')
                groups = []
                for album_id, album in lib.albums.items():
                    files = [f for f in album['files'] if f['root']=='library' and f['codec']=='Opus']
                    if files:
                        groups.append((album_id, album, files))
                total = sum(len(files) for _, _, files in groups)
                with lock:
                    state.update(total=total)
                verified = flagged = 0
                low = high = album_low = album_high = None
                for album_id, album, files in groups:
                    with lock:
                        state.update(message='Lecture · '+album['album'])
                    result = audit(album, files)
                    result['id'] = album_id
                    if deep and all('error' not in row for row in result['rows']):
                        with lock:
                            state.update(message='Simulation · '+album['album'])
                        try:
                            issue = catalog.layout_issue(files)
                            if issue or not catalog.can_retag(files) or len({f.get('release') for f in files if f.get('release')}) > 1:
                                result['notes'].append(issue or 'Dossiers ou éditions ambigus')
                            else:
                                maintenance.check_folders(files, '.opus')
                                with tempfile.TemporaryDirectory(dir=work) as directory:
                                    result['measured'] = simulate(files, result['rows'], Path(directory))
                                verified += len(files)
                        except InterruptedError:
                            raise
                        except ValueError as exc:
                            result['notes'].append('Simulation impossible · '+str(exc)[:180])
                        except Exception:
                            logging.exception('ReplayGain simulation')
                            result['notes'].append('Simulation non vérifiée · dossier, espace, mesure ou flux à contrôler')
                    summarize(result)
                    for row in result['rows']:
                        offset = row.get('track', {}).get('rgOffset')
                        if offset is not None:
                            low = offset if low is None else min(low, offset)
                            high = offset if high is None else max(high, offset)
                        offset = row.get('album', {}).get('rgOffset')
                        if offset is not None:
                            album_low = offset if album_low is None else min(album_low, offset)
                            album_high = offset if album_high is None else max(album_high, offset)
                    flag = bool(result['notes'])
                    flagged += flag
                    db.execute('INSERT INTO albums VALUES (?,?)', (flag, json.dumps(result, ensure_ascii=False)))
                info = dict(indexed=lib.data['time'], time=time.time(), deep=deep, total=total,
                            albums=len(groups), verified=verified, flagged=flagged, low=low, high=high,
                            albumLow=album_low, albumHigh=album_high, partial=lib.data.get('partial', False),
                            errors=len(lib.data.get('errors', [])))
                db.execute('INSERT INTO summary VALUES (?)', (json.dumps(info),))
                db.commit()
            finally:
                db.close()
            with lock:
                checkpoint()
                path.replace(m.STATE/'gain-audit.db')
            message = 'Contrôle terminé'
    except InterruptedError:
        message = 'Arrêt demandé. Rapport précédent conservé.'
    except Exception:
        logging.exception('ReplayGain audit')
    finally:
        lib.operations.release()
        with lock:
            state.update(running=False, message=message)


@bp.post('/maintenance/gain')
def start():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400)
    with lock:
        if set(body) == {'cancel'} and body['cancel'] is True:
            if not state['running']:
                abort(409)
            cancel.set()
            return '', 202
        if set(body) != {'deep'} or type(body['deep']) is not bool:
            abort(400)
        if state['running'] or not lib.data['time'] or not lib.operations.acquire(blocking=False):
            abort(409)
        cancel.clear()
        state.update(running=True, done=0, total=0, message='Préparation')
        try:
            threading.Thread(target=run, args=(body['deep'],), daemon=True).start()
        except Exception:
            state.update(running=False)
            lib.operations.release()
            raise
    return '', 202


@bp.get('/maintenance/gain')
def status():
    page = request.args.get('page', 0, type=int)
    if not 0 <= page <= 10**8:
        abort(400)
    with lock:
        snapshot = dict(state, indexed=lib.data['time'], report=None)
    path = m.STATE/'gain-audit.db'
    if not snapshot['running'] and path.exists():
        db = sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)
        try:
            report = json.loads(db.execute('SELECT info FROM summary').fetchone()[0])
            sql = 'SELECT report FROM albums'
            if request.args.get('flag') == '1':
                sql += ' WHERE flag=1'
            report['items'] = [json.loads(row[0]) for row in db.execute(
                sql+' ORDER BY rowid LIMIT 10 OFFSET ?', (page*10,))]
            snapshot['report'] = report
        finally:
            db.close()
    return jsonify(snapshot)
