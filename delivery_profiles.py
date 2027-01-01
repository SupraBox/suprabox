"""Pure per-album previews. No filesystem, application settings or encoder access.

Paths are relative to their own mount. The inventory provider must supply all
occupied library names (including links), verified edition/position matches
and effective rights for every involved directory. Recheck before any write.
"""
from dataclasses import dataclass
from pathlib import PurePosixPath
import re
import unicodedata

MARGIN = 64 * 1024**2


@dataclass(frozen=True)
class Profile:
    format: str = 'opus'
    opus_kbps: int = 256
    mp3_kbps: int = 320

    def __post_init__(self):
        if self.format not in ('opus', 'mp3'):
            raise ValueError('Format de diffusion inconnu.')
        if type(self.opus_kbps) is not int or not 96 <= self.opus_kbps <= 320:
            raise ValueError('Débit Opus invalide.')
        if type(self.mp3_kbps) is not int or self.mp3_kbps not in (192, 256, 320):
            raise ValueError('Débit MP3 invalide.')

    @classmethod
    def from_settings(cls, values):
        return cls(values.get('DELIVERY_FORMAT', 'opus'), values.get('OPUS_KBPS', 256),
                   values.get('MP3_KBPS', 320))

    def describe(self):
        if self.format == 'opus':
            return dict(format='opus', encoder='libopus', kbps=self.opus_kbps, mode='vbr')
        return dict(format='mp3', encoder='libmp3lame', kbps=self.mp3_kbps, mode='cbr')


@dataclass(frozen=True)
class File:
    path: str
    size: int
    sha256: str
    # True only after checking readability, regular file and link-free ancestry.
    verified: bool


@dataclass(frozen=True)
class Track:
    disc: int
    number: int
    current: File
    duration_ms: int
    # Only verified matches for this edition, position, duration and channels.
    masters: tuple
    metadata_bytes: int = 0


@dataclass(frozen=True)
class Volume:
    identity: tuple  # storage.measure identity
    total: int
    used: int
    available: int  # after system reservations and parallel allocations
    writable: bool


def _space(library, state, library_bytes, state_bytes, margin):
    if type(margin) is not int or margin < 0:
        raise ValueError('Marge invalide.')
    groups, errors = {}, []
    for name, volume, amount in [('library', library, library_bytes), ('state', state, state_bytes)]:
        if not amount:
            continue
        if volume.writable is not True:
            errors.append(f'Écriture impossible sur /{name}.')
        if (not volume.identity or any(type(n) is not int or n < 0 for n in
                (volume.total, volume.used, volume.available)) or not volume.total
                or volume.used + volume.available > volume.total):
            raise ValueError('Mesure de stockage invalide.')
        group = groups.setdefault(volume.identity, dict(mounts=[], peakBytes=0, total=volume.total,
                                                       used=volume.used, available=volume.available))
        if group['total'] != volume.total:
            raise ValueError('Mesures incompatibles sur un volume commun.')
        group['mounts'].append(name)
        group['peakBytes'] += amount
        group['available'] = min(group['available'], volume.available)
        group['used'] = max(group['used'], volume.used)
    for group in groups.values():
        required = group['peakBytes'] + margin
        group['requiredBytes'] = required
        group['missingBytes'] = max(0, required - group['available'])
        used = (group['used'] + group['peakBytes']) * 100
        group['alert'] = next((p for p in (95, 85) if used >= p * group['total']), None)
        if group['missingBytes']:
            errors.append('Espace insuffisant sur ' + ', '.join(group['mounts']) + '.')
    return list(groups.values()), errors


def _name(path):
    if (not isinstance(path, str) or path in ('', '.') or '\\' in path or '\0' in path
            or path.startswith('/') or '..' in path.split('/') or str(PurePosixPath(path)) != path):
        raise ValueError('Chemin relatif invalide.')
    return unicodedata.normalize('NFC', path).casefold()


def _check(file):
    _name(file.path)
    if (file.verified is not True or type(file.size) is not int or file.size <= 0
            or not isinstance(file.sha256, str) or not re.fullmatch('[0-9a-f]{64}', file.sha256)):
        raise ValueError('Fichier absent, lié ou non vérifié.')


def _events(old, new):
    return [dict(type='Deleted', path=old), dict(type='Created', path=new)]


def simulate(profile, tracks, *, disc_counts, occupied, library, state, encoders,
             target='direct', margin=MARGIN):
    """Estimate a format change, never a bitrate-only rewrite. Reject the whole
    album on any conflict. Estimates exclude unreported tags and VBR variance.
    """
    if not disc_counts or any(type(n) is not int or n <= 0 for n in disc_counts):
        raise ValueError('Nombre de pistes invalide.')
    errors, rows, events = [], [], []
    paths = list(occupied)
    names_exact = set(paths)
    names = [_name(path) for path in paths]
    taken = set(names)
    if len(taken) != len(names):
        errors.append('Noms ambigus dans la bibliothèque.')
    positions, sources, originals = set(), set(), set()
    old = new = 0
    spec = profile.describe()
    if target != 'direct':
        errors.append('Migration réservée aux bibliothèques directes.')
    for track in tracks:
        disc, number = track.disc, track.number
        try:
            if (type(disc) is not int or type(number) is not int or not 1 <= disc <= len(disc_counts)
                    or not 1 <= number <= disc_counts[disc-1] or (disc, number) in positions):
                raise ValueError('Position invalide ou dupliquée.')
            positions.add((disc, number))
            current = track.current
            _check(current)
            name = _name(current.path)
            if name in originals or current.path not in names_exact:
                raise ValueError('Copie absente ou dupliquée.')
            originals.add(name)
            path = PurePosixPath(current.path)
            if path.suffix.lower() not in ('.opus', '.mp3'):
                raise ValueError('Format source non pris en charge.')
            if path.suffix.lower() == '.' + profile.format:
                rows.append(dict(action='keep', path=current.path))
                continue
            if len(track.masters) != 1:
                raise ValueError('Archive FLAC absente ou ambiguë.')
            master = track.masters[0]
            _check(master)
            source = _name(master.path)
            if not source.endswith('.flac') or source in sources:
                raise ValueError('Archive FLAC invalide ou réutilisée.')
            sources.add(source)
            dest = str(path.with_suffix('.' + profile.format))
            if _name(dest) in taken:
                raise ValueError('Destination déjà occupée.')
            taken.add(_name(dest))
            if (type(track.duration_ms) is not int or track.duration_ms <= 0
                    or type(track.metadata_bytes) is not int or track.metadata_bytes < 0):
                raise ValueError('Durée ou taille des métadonnées invalide.')
            size = (track.duration_ms * spec['kbps'] + 7) // 8 + track.metadata_bytes
            rows.append(dict(action='convert', source=master.path, sourceHash=master.sha256,
                             old=current.path, oldHash=current.sha256, oldBytes=current.size,
                             new=dest, estimatedBytes=size))
            events.extend(_events(current.path, dest))
            old += current.size
            new += size
        except ValueError as exc:
            errors.append(f'{disc}/{number} · {exc}')
    if len(positions) != sum(disc_counts):
        errors.append('Album incomplet.')
    if new and spec['encoder'] not in encoders:
        errors.append('Encodeur indisponible.')
    volumes, issues = _space(library, state, new, old + new, margin)
    errors.extend(issues)
    return dict(profile=spec, rows=rows, errors=errors, volumes=volumes, estimatedBytes=new,
                backupBytes=old, libraryDeltaBytes=new-old, events=[] if errors else events)


def simulate_restore(plan, *, backups, installed, occupied, library, margin=MARGIN):
    """Check all private backups and installed copies against a trusted journal.
    backups maps old paths to measured state files. installed maps new paths
    to (recorded SHA-256 after installation, freshly verified library file).
    """
    if plan['errors']:
        raise ValueError('Simulation bloquée.')
    names = list(occupied)
    taken = {_name(p) for p in names}
    errors, events, rows = [], [], []
    if len(names) != len(taken):
        errors.append('Noms ambigus dans la bibliothèque.')
    exact = set(names)
    size = 0
    for row in plan['rows']:
        if row['action'] == 'keep':
            continue
        old, new = row['old'], row['new']
        size += row['oldBytes']
        try:
            if _name(old) in taken or new not in exact:
                raise ValueError('Chemin initial occupé ou nouvelle copie absente.')
            if old not in backups or new not in installed:
                raise ValueError('Sauvegarde ou journal manquant.')
            backup = backups[old]
            digest, current = installed[new]
            _check(backup)
            _check(current)
            if backup.sha256 != row['oldHash'] or backup.size != row['oldBytes']:
                raise ValueError('Sauvegarde altérée.')
            if current.path != new or digest != current.sha256:
                raise ValueError('Copie installée modifiée.')
            rows.append(dict(backup=backup.path, restore=old, remove=new))
            events.extend(_events(new, old))
        except ValueError as exc:
            errors.append(f'{old} · {exc}')
    volumes, issues = _space(library, None, size, 0, margin)
    errors.extend(issues)
    return dict(errors=errors, volumes=volumes, rows=[] if errors else rows,
                events=[] if errors else events)
