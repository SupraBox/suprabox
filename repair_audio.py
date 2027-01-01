"""Read-only comparison for FLAC repairs. No catalog or tag changes."""
from pathlib import Path
import math
import subprocess

from mutagen import MutagenError
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus

import acoustic

MAX_DELTA = 2.0


def _inspect(path, codec):
    if path.is_symlink() or not path.is_file():
        raise ValueError('Fichier absent ou lien symbolique')
    if codec == 'FLAC':
        info = FLAC(path).info
        command = ['flac', '--test', '--silent', '--', path]
    else:
        # A decoder can report clean EOF after a whole final page was lost.
        with path.open('rb') as stream:
            stream.seek(max(0, path.stat().st_size - 65307))
            tail = stream.read()
        last = tail.rfind(b'OggS')
        if last < 0 or len(tail)-last < 27 or not tail[last+5] & 4:
            raise ValueError('Fin du flux Opus absente')
        info = OggOpus(path).info
        command = ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', path,
                   '-map', '0:a:0', '-f', 'null', '-']
    if not math.isfinite(info.length) or info.length <= 0 or info.channels < 1:
        raise ValueError('Durée ou canaux invalides')
    subprocess.run(command, check=True, timeout=300, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)
    return info


def _quality(info):
    return f'FLAC · {info.bits_per_sample} bits · {info.sample_rate} Hz · {info.channels} ch'


def _fingerprints(source, path, codec):
    try:
        left = acoustic.calculate(source, 'FLAC')
        right = acoustic.calculate(path, codec)
        return acoustic.check({'fp': left}, {'fp': right})
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return 'missing', None


def compare(source: Path, old: Path, opus: Path | None) -> dict:
    """Absolute delta in seconds. A match identifies audio, not an upgrade."""
    try:
        incoming = _inspect(source, 'FLAC')
    except (OSError, ValueError, MutagenError, subprocess.SubprocessError) as exc:
        raise ValueError('FLAC entrant illisible ou contrôle d’intégrité échoué.') from exc

    result = dict(healthy=False, reference='', match=False, delta=None,
                  oldQuality='FLAC indisponible', newQuality=_quality(incoming),
                  reason='Ancien FLAC illisible, aucune référence Opus exploitable.')
    try:
        ref = _inspect(old, 'FLAC')
    except (subprocess.TimeoutExpired, PermissionError) as exc:
        # A failed check is not evidence that the file needs replacing.
        raise ValueError('Impossible de terminer le contrôle de l’ancien FLAC.') from exc
    except (FileNotFoundError, ValueError, MutagenError, subprocess.CalledProcessError):
        if opus is None:
            return result
        try:
            ref = _inspect(opus, 'Opus')
        except (OSError, ValueError, MutagenError, subprocess.SubprocessError):
            return result
        path = opus
        result.update(reference='Opus', oldQuality='FLAC illisible')
    else:
        path = old
        result.update(healthy=True, reference='FLAC', oldQuality=_quality(ref))

    delta = abs(incoming.length - ref.length)
    result['delta'] = round(delta, 6)
    if delta > MAX_DELTA:
        result['reason'] = 'Écart de durée supérieur à 2 s.'
    elif incoming.channels != ref.channels:
        result['reason'] = 'Nombre de canaux différent.'
    else:
        status, score = _fingerprints(source, path, result['reference'])
        result['match'] = status == 'ok'
        result['reason'] = acoustic.LABELS[status] + (f' · {score:g} %' if score is not None else '')
        if result['healthy'] and (incoming.sample_rate < ref.sample_rate or
                                  incoming.bits_per_sample < ref.bits_per_sample):
            result['reason'] += ' · Fréquence ou profondeur inférieure.'
    return result
