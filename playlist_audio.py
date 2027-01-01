"""Local playlist estimates. Interactive callers only read completed measurements."""
from array import array
from contextlib import closing
import json
import logging
import math
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading

from flask import Blueprint, abort, has_request_context, jsonify, request
import mutagen

import acoustic
import catalog
import performance
import pipeline as m

VERSION = 'v1'
WINDOW = 40
FORMATS = {'.flac': 'FLAC', '.opus': 'Opus', '.mp3': 'MP3'}
bp = Blueprint('playlist_audio', __name__)
_lock = threading.Lock()
_decode = threading.Lock()
_cancel = threading.Event()
_state = dict(running=False, done=0, total=0, cached=0, unknown=0, errors=0, cancelled=False)


def _unknown(reason):
    return dict(energy=None, bpm=None, traits=[], reason=reason)


def _tempo(envelope):
    """Match positive attacks in two halves, allowing 10 ms timing jitter."""
    events = [0.0] * len(envelope)
    for i in range(5, len(events)):
        rise = envelope[i] - sum(envelope[i-5:i])/5
        if rise > .12:
            events[i] = min(1., rise)
    middle = len(events)//2

    def scores(part):
        points = [(i, v) for i, v in enumerate(part) if v]
        if len(points)<6 or len(points)>.22*len(part):
            return {}
        power = sum(v*v for _, v in points)
        return {lag: sum(v*part[i-lag] for i,v in points if i>=lag)/power
                for lag in range(32, 102)}

    halves = [scores(part) for part in (events[:middle],events[middle:])]
    if not all(halves):
        return None
    # Prefer the shortest strong period over equally strong integer multiples.
    values = {lag:min(max(s[lag-1],s[lag],s[lag+1]) for s in halves)
              for lag in range(33,101)}
    peak = max(values.values())
    if peak < .42:
        return None
    candidates = [lag for lag,v in values.items() if v>=peak*.94]
    first = candidates[0]
    lag = max(range(first,min(first+3,101)),key=lambda k:sum(s[k] for s in halves))
    if any(abs(k-lag)>3 and abs(k-2*lag)>3 and abs(k-3*lag)>3 for k in candidates):
        return None
    return round(6000/lag)


def _pulse_grid(envelope, samples):
    """Confirm a pulse in both halves using repeated low and high frequency attacks."""
    # First differences expose percussion even on a sustained bass or vocal.
    highs = []
    for i in range(0, len(envelope)*80, 80):
        frame = samples[i:i+80]
        highs.append(math.sqrt(sum((a-b)**2 for a,b in zip(frame,frame[1:]))))
    scale = sorted(highs)[int(.95*len(highs))] or 1
    bands = (envelope, [min(1.5,x/scale) for x in highs])
    attacks = [0.]*len(envelope)
    for band in bands:
        for i in range(5,len(band)):
            attacks[i] += max(0.,band[i] - sum(band[i-5:i])/5 - .025)

    def scores(section):
        # Sparse autocorrelation of local maxima with 10–20 ms timing tolerance.
        limit = max(.055,sorted(section)[int(.83*len(section))])
        peaks = [(i,math.sqrt(x)) for i,x in enumerate(section)
                 if x>limit and x==max(section[max(0,i-3):i+4])]
        if len(peaks)<8:
            return None
        bins = [0.]*305
        for j,(i,v) in enumerate(peaks):
            for k in range(j-1,-1,-1):
                lag = i-peaks[k][0]
                if lag>=len(bins):
                    break
                bins[lag] += v*peaks[k][1]
        power = sum(v*v for _,v in peaks)
        baseline = sum(v for _,v in peaks)**2 / (len(section)*power)
        def strength(lag):
            signal = bins[lag]+.72*(bins[lag-1]+bins[lag+1])+.25*(bins[lag-2]+bins[lag+2])
            return signal/power - 2.94*baseline
        curve = [strength(i) for i in range(2,303)]
        def support(lag):
            return sum(weight*curve[round(lag*k)-2] for k,weight in ((1,.55),(2,.3),(3,.15)))
        return {b:support(6000/b) for b in range(60,181)}

    mid = len(attacks)//2
    halves = [scores(attacks[:mid]),scores(attacks[mid:])]
    if not all(halves):
        return None
    # Require a common strong period relative to the best score in each half.
    best = [max(h.values()) for h in halves]
    common = {b:min(h[b] for h in halves) for b in halves[0]}
    peak = max(common.values())
    if peak < .095:
        return None
    candidates = [b for b,v in common.items() if v>=peak*.93 and
                  all(h[b]>=.66*p for h,p in zip(halves,best))]
    if not candidates:
        return None
    beat = max(candidates,key=lambda b:sum(h[b] for h in halves))
    if any(abs(b-beat)>4 and abs(max(b,beat)-2*min(b,beat))>5 for b in candidates):
        return None
    return beat


def _estimate(raw):
    # Mono signed 16-bit samples at 8 kHz, grouped in 10 ms frames.
    samples = array('h', raw)
    if sys.byteorder!='little':
        samples.byteswap()
    if len(samples)<8*8000:
        return _unknown('Extrait trop court')
    levels = []
    for i in range(0,len(samples)-79,80):
        frame = samples[i:i+80]
        levels.append(math.sqrt(sum(x*x for x in frame)/80))
    typical = sorted(levels)[int(.95*len(levels))]
    if typical<32:
        return _unknown('Silence ou signal insuffisant')
    # Relative levels avoid equating gain/mastering volume with intensity.
    envelope = [min(1.5,x/typical) for x in levels]
    active = [x for x in envelope if x>.05]
    if len(active)<200:
        return _unknown('Signal trop intermittent')
    bpm = _tempo(envelope) if len(levels)>=1200 else None
    if bpm is None and len(levels)>=1200:
        bpm = _pulse_grid(envelope,samples)
    gap = longest = 0
    for level in envelope:
        gap = gap+1 if level<.03 else 0
        longest = max(longest,gap)
    traits = []
    if longest>=200:
        traits.append('breaks')
    elif bpm is not None:
        traits.append('steady')

    # Heuristic: sustained level, attack density, relative high-frequency
    # activity and a regular pulse. No inference about lyrics, genre or mood.
    density = sum(min(1.,x) for x in envelope)/len(envelope)
    attacks = sum(max(0.,b-a-.04) for a,b in zip(envelope,envelope[1:]))
    activity = min(1.,attacks*100/len(levels)/3)
    difference = sum((b-a)**2 for a,b in zip(samples,samples[1:]))
    brightness = min(1.,math.sqrt(difference/(80*sum(x*x for x in levels))))
    # Coarse spectral ratios from the same 8 kHz mono window. No extra decode.
    # A 32-sample boxcar favours sub-125 Hz content. The first difference
    # emphasises upper mids. These are relative hints, not a calibrated spectrum.
    power = sum(x*x for x in levels)*80
    bass = sum(sum(samples[i:i+32])**2 for i in range(0,len(samples)-31,32))/(32*power)
    balance = dict(bass=round(min(1,bass),4), upper=round(min(1,difference/(4*power)),4))
    energy = round(35*density + 30*activity + 20*brightness + 15*int(bpm is not None))
    return dict(energy=energy,bpm=bpm,traits=traits,balance=balance,tempoVersion=2,
                reason='' if bpm is not None else 'Pulsation non établie')


def _measure(path):
    audio = mutagen.File(path)
    if audio is None or not math.isfinite(audio.info.length) or audio.info.length<=0:
        raise ValueError('Duration unavailable')
    start = max(0., (audio.info.length-WINDOW)/2)
    result = subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-threads','1',
                             '-filter_threads','1','-protocol_whitelist','file','-ss',str(start),
                             '-i',path,'-map','0:a:0','-t',str(WINDOW),'-ac','1','-ar','8000',
                             '-f','s16le','pipe:1'],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                            check=True,timeout=20)
    return _estimate(result.stdout)


def _key(stamp):
    return VERSION+':'+':'.join(map(str,stamp))


def _database():
    return m.STATE/'playlist-audio.sqlite3'


def cached_many(records, *, strict=False):
    """Read an index snapshot in bulk, without opening any music files."""
    path = _database()
    keys = {f['id']:(_key(f['stamp']), f.get('fp') if f.get('codec') in ('FLAC','Opus') else None)
            for f in records if f.get('stamp')}
    if not keys or not path.is_file():
        return {}
    values = {}
    try:
        with performance.measure('sqlite'), closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=.1)) as db:
            stamps = list({stamp for stamp,fp in keys.values()})
            for i in range(0,len(stamps),500):
                chunk = stamps[i:i+500]
                placeholders = ','.join('?'*len(chunk))
                sql = f'SELECT stamp,audio,value FROM features WHERE stamp IN ({placeholders})'
                for stamp,audio,value in db.execute(sql,chunk):
                    values[stamp] = (audio,json.loads(value))
    except (sqlite3.Error,ValueError):
        if strict:
            raise
        return {}
    return {key:values[stamp][1] for key,(stamp,fp) in keys.items() if stamp in values
            and (not fp or values[stamp][0]==VERSION+':'+fp)}


def complete(value):
    # A legitimate inconclusive measurement should not be retried on every check.
    return isinstance(value,dict) and 'energy' in value and (
        value['energy'] is None or ('balance' in value and value.get('tempoVersion')==2))


def pending():
    import library_ui as lib
    records=[f for f in lib.data['files'].values() if f['codec'] in FORMATS.values()]
    hits=cached_many(records,strict=True)
    return [f for f in records if not complete(hits.get(f['id']))]


def _calculate(path, stamp, record=None):
    if path.suffix.lower() not in FORMATS or path.is_symlink() or not path.is_file():
        return _unknown('Format indisponible'), False
    if record is None:
        value = cached_many([dict(id='track',stamp=stamp)]).get('track')
        if value is not None:
            return value, True
    if has_request_context():
        return _unknown('Analyse à lancer'), False
    with _decode, closing(sqlite3.connect(_database())) as db:
        db.execute('CREATE TABLE IF NOT EXISTS features (stamp TEXT PRIMARY KEY, audio TEXT, value TEXT)')
        db.execute('CREATE INDEX IF NOT EXISTS audio_id ON features(audio)')
        codec = FORMATS[path.suffix.lower()]
        identity = _key(stamp)
        if codec in ('Opus','FLAC'):
            fp = (record or {}).get('fp') or acoustic.identity(path,codec)
            identity = VERSION+':'+fp
        entry = db.execute('SELECT value FROM features WHERE audio=? LIMIT 1',(identity,)).fetchone()
        value = json.loads(entry[0]) if entry else None
        if not complete(value):
            value = _measure(path)
            entry = None
        if catalog.stamp(path)!=stamp:
            raise ValueError('File changed during analysis')
        with db:
            db.execute('INSERT OR REPLACE INTO features VALUES (?,?,?)',
                       (_key(stamp),identity,json.dumps(value)))
        return value, bool(entry)


_ERRORS = (OSError,ValueError,RuntimeError,mutagen.MutagenError,subprocess.SubprocessError,sqlite3.Error)


def features(path: Path) -> dict:
    """Compute on a background caller, or only consult the cache in Flask requests."""
    try:
        path = Path(path)
        return _calculate(path,catalog.stamp(path))[0]
    except _ERRORS:
        return _unknown('Analyse indisponible')


def status():
    with _lock:
        return _state.copy()


def _run(records, background=False):
    import library_ui as lib
    try:
        for offset in range(0,len(records),500):
            if _cancel.is_set():
                break
            batch = records[offset:offset+500]
            hits = cached_many(batch)
            for record in batch:
                if _cancel.is_set():
                    break
                if background:
                    # Yield to manual operations without holding the library lock during decoding.
                    while lib.operations.locked() or lib.state['busy']:
                        if _cancel.wait(.5):
                            return
                    if lib.data['files'].get(record['id'],{}).get('stamp')!=record['stamp']:
                        with _lock:
                            _state['errors']+=1
                            _state['done']+=1
                        continue
                _process(record,hits)
    except Exception:
        logging.exception('Playlist audio analysis')
        with _lock:
            _state['errors'] += 1
    finally:
        with _lock:
            _state.update(running=False,cancelled=_cancel.is_set())


def _process(record,hits):
    try:
        path = catalog.checked(record)
        value = hits.get(record['id'])
        cached = complete(value)
        if not cached:
            value, cached = _calculate(path,record['stamp'],record)
            catalog.checked(record)
    except _ERRORS:
        with _lock:
            _state['errors'] += 1
            _state['done'] += 1
    else:
        with _lock:
            _state['cached'] += int(cached)
            _state['unknown'] += int(value['energy'] is None)
            _state['done'] += 1


def start(records, *, background=False):
    """Start one worker on a snapshot of authorized index records."""
    with _lock:
        if _state['running']:
            return False
        records = list(records)
        if not records:
            return False
        _cancel.clear()
        _state.update(running=True,total=len(records),done=0,errors=0,cached=0,unknown=0,cancelled=False)
        try:
            threading.Thread(target=_run,args=(records,background),daemon=True,name='playlist-audio').start()
        except RuntimeError:
            _state.update(running=False)
            raise
        return True


@bp.get('/api/playlists/audio')
def progress():
    state=status()
    if request.args.get('pending')=='1' and not state['running']:
        import library_ui as lib
        state['indexed']=bool(lib.data.get('time') or lib.data.get('files'))
        try:
            state['pending']=len(pending())
        except (sqlite3.Error,ValueError,OSError):
            abort(503)
    return jsonify(state)


@bp.post('/api/playlists/audio')
def launch():
    import library_ui as lib
    body = request.get_json(silent=True)
    if body=={'action':'pending'}:
        try:
            records=pending()
        except (sqlite3.Error,ValueError,OSError):
            abort(503)
        if not records:
            return '',204
        if not start(records,background=True):
            abort(409)
        return '',202
    if body=={'action':'cancel'}:
        with _lock:
            if not _state['running']:
                abort(409)
            _cancel.set()
        return '',202
    if not isinstance(body,dict) or body.get('action')!='start' or set(body)-{'action','fileIds'}:
        abort(400)
    files = lib.data['files']
    if 'fileIds' in body:
        ids = body['fileIds']
        if not isinstance(ids,list) or not ids or any(not isinstance(i,str) or i not in files for i in ids):
            abort(400)
        records = [files[i] for i in dict.fromkeys(ids)]
    else:
        records = files.values()
    if not start(f for f in records if f['codec'] in FORMATS.values()):
        abort(409)
    return '',202
