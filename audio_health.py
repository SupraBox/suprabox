"""Read-only audio diagnostics. A sharp cutoff is only a clue, never provenance."""
import cmath
import io
import math
import struct
import subprocess
import tempfile
from pathlib import Path
from collections import Counter

import mutagen
from PIL import Image

import catalog
import worker_client


def _cover(path, audio, issues):
    try:
        data = catalog.picture(audio)
        source = 'Intégrée'
        if not data:
            for name in ('cover.jpg', 'folder.jpg', 'front.jpg', 'cover.png', 'Folder.jpg'):
                file = path.parent / name
                if not file.is_symlink() and file.is_file() and file.stat().st_size <= 16000000:
                    data = file.read_bytes()
                    source = 'Externe'
                    break
        if not data:
            issues.append('Pochette absente')
            return 'Absente'
        with Image.open(io.BytesIO(data)) as image:
            w, h = image.size
            if w * h > 40000000:
                issues.append('Pochette trop grande pour l’aperçu')
            else:
                image.load()
            if min(w, h) < 600:
                issues.append('Pochette de faible résolution (< 600 px)')
            if max(w, h) > 1.25 * min(w, h):
                issues.append('Pochette très rectangulaire')
            return f'{source} · {w} × {h}'
    except Exception:
        issues.append('Pochette illisible')
        return 'Illisible'


def _tags(path, issues):
    # Raw metadata, without the catalog's fallback to folder and file names.
    tags = mutagen.File(path, easy=True)
    def value(*keys):
        for key in keys:
            try:
                values = tags.get(key)
                if values:
                    return str(values[0]).strip()
            except (KeyError, TypeError):
                continue
        return ''
    missing = [label for label, keys in (
        ('titre', ('title', 'TIT2')), ('artiste', ('artist', 'TPE1')),
        ('album', ('album', 'TALB')), ('piste', ('tracknumber', 'TRCK'))
    ) if not value(*keys)]
    if catalog.generic_title(value('title','TIT2')):
        issues.append('Titre générique à vérifier')
    if missing:
        issues.append('Tags manquants · ' + ', '.join(missing))
    for label, key, alt, total, other in (
        ('piste', 'tracknumber', 'TRCK', 'tracktotal', 'totaltracks'),
        ('disque', 'discnumber', 'TPOS', 'disctotal', 'totaldiscs')
    ):
        number, sep, suffix = value(key, alt).partition('/')
        declared = value(total, other)
        try:
            if (number and int(number) < 1 or sep and int(suffix) < 1 or
                    declared and suffix and int(declared) != int(suffix) or
                    (declared or suffix) and not 1 <= int(number) <= int(declared or suffix)):
                raise ValueError
        except ValueError:
            issues.append('Numérotation incohérente · ' + label)


# Short Hann-windowed FFTs, no optional numerical packages required.
_SIZE = 1024
_WINDOW = [0.5 - 0.5 * math.cos(math.tau * i / (_SIZE - 1)) for i in range(_SIZE)]
_ROOTS = [cmath.exp(-1j * math.tau * k / _SIZE) for k in range(_SIZE // 2)]
_ORDER = [int(f'{i:010b}'[::-1], 2) for i in range(_SIZE)]


def _spectrum(samples):
    x = [samples[i] * _WINDOW[i] for i in _ORDER]
    half = 1
    while half < _SIZE:
        step = half * 2
        for start in range(0, _SIZE, step):
            for i in range(half):
                j = start + i
                a = x[j]
                b = x[j + half] * _ROOTS[i * (_SIZE // step)]
                x[j], x[j + half] = a + b, a - b
        half = step
    return [abs(z) ** 2 for z in x[:_SIZE // 2]]


def _suspicion(path, rate, seconds):
    if not 44100 <= rate <= 96000 or seconds < 3:
        return None, 'Durée ou fréquence hors plage d’analyse'
    if seconds < 18:
        span = min(12, seconds - 0.5)
        starts = [(seconds - span) / 2]
    else:
        span = 4
        starts = [(seconds - span)*fraction for fraction in (.12,.5,.88)]
    return _consensus([_excerpt(path, rate, start, span) for start in starts])


def _consensus(samples):
    # Evidence score, never a probability or a publication condition.
    usable = [(edge,score) for edge,score in samples if score is not None]
    if not usable:
        return None, 'Signal trop pauvre en hautes fréquences pour conclure'
    edges = [edge for edge,score in usable if edge]
    if not edges:
        return 0, f'Aucune coupure franche sur {len(usable)}/{len(samples)} extraits exploitables'
    edge = sorted(edges)[len(edges)//2]
    agreeing = [score for freq,score in usable if freq and abs(freq-edge)<=500]
    score = round(sum(agreeing)/len(samples))
    if len(agreeing)<len(samples):
        score = min(score,49)
    return score, (f'Indice spectral {score}/100 · coupure vers {edge/1000:g} kHz sur '
                   f'{len(agreeing)}/{len(samples)} extraits, {len(usable)} exploitables. '
                   'Un filtrage au mastering peut produire le même effet. Origine non établie.')


def _excerpt(path, rate, start_time, span):
    pcm = subprocess.run(
        ['ffmpeg', '-nostdin', '-v', 'error', '-ss', str(start_time),
         '-i', path, '-map', '0:a:0', '-t', str(span), '-ac', '1', '-f', 'f32le', '-'],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60).stdout
    votes = Counter()
    usable = 0
    for i in range(16):
        start = (len(pcm) // 4 - _SIZE) * i // 15
        if start < 0:
            break
        power = _spectrum(struct.unpack_from('<1024f', pcm, start * 4))
        def band(lo, hi):
            return sum(power[round(lo * _SIZE / rate):round(hi * _SIZE / rate)])
        reference = band(1000, 10000) / 9
        if reference < 1e-4 or band(11000, 13500) < reference * 0.001:
            continue
        usable += 1
        for edge in range(14000, 19500, 500):
            before = band(edge - 1200, edge - 200)
            after = band(edge + 300, edge + 1300)
            if (before > reference * 0.001 and after < before * 0.001
                    and band(edge + 1300, 21000) < before * 0.005):
                votes[edge] += 1
                break
    if usable < 6:
        return None, None
    if not votes:
        return None, 0
    edge, hits = votes.most_common(1)[0]
    return edge, round((80 if edge <= 17000 else 60) * hits / usable)


def _integrity(path, flac):
    if worker_client.enabled():
        with tempfile.TemporaryDirectory() as tmp:
            report = worker_client.submit('probe', path, Path(tmp), {'deep':True, 'flac':flac})
        if report.get('integrity') not in ('ok', 'invalid'):
            raise worker_client.WorkerError('Réponse de contrôle audio invalide.')
        return report['integrity'] == 'ok'
    cmd = (['flac', '--silent', '--test', path] if flac else
           ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-err_detect', 'explode',
            '-i', path, '-map', '0:a:0', '-f', 'null', '-'])
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=900)
    except subprocess.CalledProcessError:
        return False
    return True


def inspect_file(f, deep=False):
    issues = []
    result = dict(issues=issues, suspicion=None, reason='', cover='Non vérifiée')
    try:
        path = catalog.checked(f)
    except (OSError, ValueError, KeyError):
        issues.append('Fichier absent ou modifié · actualiser l’index')
        return result
    try:
        audio = mutagen.File(path)
        if audio is None or not audio.info.length:
            raise ValueError
        result['cover'] = _cover(path, audio, issues)
        _tags(path, issues)
    except Exception:
        issues.append('En-tête audio ou tags illisibles')
    if deep:
        flac = f['codec'] == 'FLAC'
        try:
            valid = _integrity(path, flac)
        except (OSError, subprocess.TimeoutExpired):
            issues.append('Vérification d’intégrité indisponible ou interrompue')
        else:
            if not valid:
                issues.append('Échec du contrôle d’intégrité FLAC' if flac else 'Erreur de décodage audio')
            elif flac:
                try:
                    score, reason = _suspicion(path, f['rate'], f['seconds'])
                    result.update(suspicion=score, reason=reason)
                    if score is not None and score >= 50:
                        issues.append('Origine avec pertes possible · indice spectral à vérifier')
                except (OSError, subprocess.SubprocessError, KeyError, ValueError):
                    result['reason'] = 'Analyse spectrale indisponible'
    try:
        catalog.checked(f)
    except (OSError, ValueError):
        return dict(issues=['Fichier modifié pendant le contrôle'], suspicion=None,
                    reason='', cover='Non vérifiée')
    return result
