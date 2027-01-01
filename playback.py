"""Authenticated streaming of indexed audio or explicitly staged imports."""
from collections import OrderedDict
import math
import hmac
import secrets
import subprocess
from threading import BoundedSemaphore, Lock
import re
from flask import abort, jsonify, send_file, request, g
import performance
import audio_signal
import listen_lyrics
import catalog
import dlna
import dlna_queue
import pipeline as m
import library_ui as lib

TYPES={'.opus':'audio/ogg', '.flac':'audio/flac', '.mp3':'audio/mpeg'}


# Limit decoding to a single worker. Playback and seeking do not depend on it.
_wave_worker = BoundedSemaphore(1)
_wave_lock = Lock()
_waves = OrderedDict()
_WAVE_LIMIT = 128


def waveform(path):
    # Measure 50 ms blocks without transferring the PCM to Python. Reject partial
    # results for recordings longer than an hour rather than misaligning the seek bar.
    filters = ('aresample=16000,asetnsamples=n=800:p=0,'
               'astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=Peak_level,'
               'ametadata=mode=print:key=lavfi.astats.Overall.Peak_level:file=-')
    result = subprocess.run(
        ['ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-filter_threads', '1',
         '-t', '3601', '-i', str(path), '-map', '0:a:0', '-af', filters, '-f', 'null', '-'],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=12)
    levels = [float(line.split(b'=')[1]) for line in result.stdout.splitlines()
              if line.startswith(b'lavfi.astats.Overall.Peak_level=')]
    if not levels or len(levels) > 72000:
        return []
    bins = min(len(levels), 512)
    peaks = []
    for i in range(bins):
        db = max(levels[i*len(levels)//bins:(i+1)*len(levels)//bins])
        peaks.append(round(255 * 10**(min(0, db)/20)) if math.isfinite(db) else 0)
    return peaks


def _peaks(path, owner):
    # The caller has already checked the account, preview token and path.
    with performance.measure('disk'):
        stamp = tuple(catalog.stamp(path))
    key = owner, path, stamp
    with _wave_lock:
        cached = _waves.get(key)
        performance.cache('Formes d’onde', cached is not None)
        if cached is not None:
            _waves.move_to_end(key)
            return cached
        if not _wave_worker.acquire(blocking=False):
            return None
    try:
        # FFmpeg includes CPU time. Keep that in the total waveform route
        # duration, separate from the file identity checks.
        peaks = waveform(path)
        with performance.measure('disk'):
            if tuple(catalog.stamp(path)) != stamp:
                abort(409)
        with _wave_lock:
            _waves[key] = peaks
            if len(_waves) > _WAVE_LIMIT:
                _waves.popitem(last=False)
        return peaks
    finally:
        _wave_worker.release()


def gain(path):
    tags={k.upper().removeprefix('TXXX:'):v[0] for k,v in catalog.tags(path).items() if v}
    try:
        if 'REPLAYGAIN_TRACK_GAIN' in tags:
            db=float(tags['REPLAYGAIN_TRACK_GAIN'].lower().replace('db','').strip())
        else:
            db=int(tags['R128_TRACK_GAIN'])/256 + 5
        peak=float(tags.get('REPLAYGAIN_TRACK_PEAK',0))
        if not math.isfinite(db) or not -60<=db<=30:
            return None
        return min(db,-20*math.log10(peak)) if peak>0 and math.isfinite(peak) else db
    except (ValueError, KeyError, OverflowError):
        return None


def staged(jobs, jid):
    if not re.fullmatch('[a-f0-9]{32}',jid):
        abort(404)
    job=next((j for j in jobs() if j['id']==jid and j['status']=='review'),None)
    if not job:
        abort(404)
    return _names(job)


def _names(job):
    return sorted(name for name in job.get('hashes',{}) if name.endswith(('.opus','.mp3')) and m.Path(name).name==name)


_preview_secret = secrets.token_bytes(32)


def _user(admin=False):
    from accounts import current_user
    user = current_user()
    if not user or not isinstance(user.get('id'),str) or not user['id']:
        abort(401)
    if user.get('role') not in ('admin','user') or (admin and user['role']!='admin'):
        abort(403)
    return user['id']


def _preview_id(owner,jid):
    return hmac.digest(_preview_secret,(owner+'\0'+jid).encode(),'sha256').hex()[:32]


def register(app,jobs):
    def read_jobs():
        with performance.measure('sqlite'):
            return jobs()

    @app.before_request
    def capture_audio_logout():
        if request.method=='POST' and request.path=='/auth/logout':
            from accounts import current_user
            user=current_user()
            if user:
                g.audio_logout=user['id']

    @app.after_request
    def audio_logout(response):
        if g.get('audio_logout') and 200<=response.status_code<400:
            dlna.revoke_account(g.audio_logout)
        return response

    def resolve(key):
        if re.fullmatch('[a-f0-9]{32}-[0-9]{1,6}',key):
            # A renderer cannot fetch work files, even with a valid media ticket.
            if request.endpoint=='cast_media' or request.endpoint=='cast_control':
                abort(403)
            owner=_user(admin=True)
            token,i=key.split('-')
            job=next((j for j in read_jobs() if j['status']=='review' and
                      hmac.compare_digest(token,_preview_id(owner,j['id']))),None)
            if not job or not re.fullmatch('[a-f0-9]{32}',job['id']):
                abort(404)
            jid=job['id']
            names=_names(job)
            if int(i)>=len(names):
                abort(404)
            path=m.bulk()/'work'/jid/'opus'/names[int(i)]
            with performance.measure('disk'):
                if path.resolve()!=path or not path.is_file():
                    abort(409)
        else:
            f=lib.data['files'].get(key)
            if not f:
                abort(404)
            try:
                with performance.measure('disk'):
                    path=catalog.checked(f)
            except (ValueError,RuntimeError,OSError):
                abort(409)
        mime=TYPES.get(path.suffix.lower())
        if not mime:
            abort(415)
        return path,mime

    dlna.register(app,resolve,lambda: _user(admin=True),require_member=_user)
    app.extensions['dlna_queue'] = dlna_queue.Player(resolve)
    app.register_blueprint(dlna_queue.bp)

    @app.get('/listen/preview/<jid>')
    def preview(jid):
        token=_preview_id(_user(admin=True),jid)
        return jsonify([dict(title=m.Path(name).stem,codec='MP3' if name.endswith('.mp3') else 'Opus',id=token+'-'+str(i))
                        for i,name in enumerate(staged(read_jobs,jid))])

    @app.get('/listen/<operation>/<key>')
    def audio(operation,key):
        owner=_user()
        if operation not in ('stream','gain','waveform','signal','lyrics'):
            abort(404)
        path,mime=resolve(key)
        if operation=='lyrics':
            with performance.measure('disk'):
                return listen_lyrics.response(path)
        if operation=='signal':
            mode=request.args.get('mode','off')
            if mode not in ('off','track','album'):
                abort(400)
            with performance.measure('disk'):
                info=audio_signal.describe(path,key,mode)
            return jsonify(info),200,{'Cache-Control':'no-store'}
        if operation=='waveform':
            try:
                peaks=_peaks(path,owner)
            except (OSError,ValueError,subprocess.SubprocessError):
                return '', 204
            if peaks is None:
                return '', 503, {'Retry-After':'2'}
            return jsonify(peaks=peaks),200,{'Cache-Control':'private, no-store'}
        with performance.measure('disk'):
            if operation=='gain':
                return jsonify(db=gain(path))
            # Response preparation only. WSGI streams the body after this point.
            return send_file(path,mimetype=mime,conditional=True)
