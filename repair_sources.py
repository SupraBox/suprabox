"""Read-only FLAC candidates from an internal import job, never from client paths."""
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from subprocess import TimeoutExpired

from mutagen import MutagenError
from mutagen.flac import FLAC

import pipeline as m
from checks import value
from reuse import audio_key


def _component(name):
    m.require(isinstance(name, str) and name and not name.startswith('.')
              and Path(name).name == name, 'Chemin d’import invalide.')
    return name


def _track(path, single=False):
    audio = FLAC(path)
    m.require(audio.info.length > 0, f'Durée FLAC invalide · {path.name}')

    def number(key, default):
        values = {v.strip() for v in audio.get(key, [])}
        if not values and default:
            return default
        m.require(len(values) == 1, f'{key.upper()} absent ou ambigu · {path.name}')
        raw = values.pop().split('/', 1)[0].strip()
        m.require(raw.isdecimal() and int(raw) > 0, f'{key.upper()} invalide · {path.name}')
        return int(raw)

    return dict(path=path, disc=number('discnumber', 1), n=number('tracknumber', 1 if single else None),
                title=value(audio, 'title') or path.stem, seconds=float(audio.info.length))


def _prepared(job, src):
    folder = m.bulk() / 'work' / _component(job.get('id')) / 'flac'
    m.require(folder.resolve() == folder and folder.is_dir(), 'Préparation FLAC indisponible.')
    paths = m.flacs(folder)
    m.require(paths and isinstance(job.get('hashes'), dict) and job.get('count') == len(paths)
              and all(not p.is_symlink() and p.is_file() for p in paths),
              'Préparation FLAC absente ou incomplète.')
    rows = [_track(p) for p in paths]
    m.require(len({(r['disc'], r['n']) for r in rows}) == len(rows), 'Position FLAC en double.')
    if job['status'] == 'error':
        # A failed retry can retain hashes and work from a previous input version.
        with TemporaryDirectory(dir=m.bulk()) as tmp:
            source = m.source_folder(src, Path(tmp)/'extrait')
            m.require(Counter(map(audio_key, m.flacs(source))) == Counter(map(audio_key, paths)),
                      'Les FLAC préparés ne correspondent plus à la source.')
    m.require(m.matches(folder, job, 'flac'), 'Préparation FLAC modifiée. Relance l’analyse.')
    return sorted(rows, key=lambda row: (row['disc'], row['n']))


def sources(job):
    """Return checked candidates in disc/track order or raise ValueError, never a partial set.

    Call under the import operations lock with a fresh queue record. Recheck before
    use if the lock is released. Missing single positions default to disc 1, track 1.
    """
    m.require(isinstance(job, dict) and job.get('status') in ('review', 'error')
              and not job.get('submitted'), 'Import indisponible pour la réparation.')
    src = m.job_source(job) if job.get('bulk') else m.INBOX / _component(job.get('name'))
    stamp = job.get('stamp')
    try:
        m.require(m.stamp(src) == stamp, 'Source modifiée. Relance l’analyse.')
        if src.is_file() and src.suffix.lower() == '.flac':
            m.run(['flac', '-t', '--silent', src])
            rows = [_track(src, single=True)]
        else:
            rows = _prepared(job, src)
        m.require(m.stamp(src) == stamp, 'Source modifiée pendant la vérification.')
        return rows
    except (OSError, MutagenError, TimeoutExpired, RuntimeError) as exc:
        raise ValueError('Source FLAC illisible ou indisponible. Relance l’analyse.') from exc
