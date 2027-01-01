"""Bounded ZIP extraction shared by the standalone worker and local imports."""
from pathlib import Path
import os
from contextlib import contextmanager
import re
import stat
import unicodedata
import zipfile
import zlib

MAX_BYTES = 12 * 1024**3
MAX_ENTRIES = 1000
AUDIO = {'.flac', '.m4a', '.wav', '.aif', '.aiff'}
EXTRAS = {'.lrc', '.jpg', '.jpeg', '.png', '.txt', '.log', '.nfo', '.pdf',
          '.sfv', '.cue', '.m3u', '.m3u8', '.md5', '.accurip', '.url'}


def require(ok, message):
    if not ok:
        raise ValueError(message)


class ArchiveLayoutError(ValueError):
    pass


def check_archive_roots(roots,allow_discs=False):
    if not roots:
        raise ArchiveLayoutError('Aucune piste sans perte dans l’archive. Vérifie le format des fichiers.')
    if len(roots)==1:
        return {}
    discs={}
    for root in roots:
        match=re.fullmatch(r'(?:cd|disc|disk|disque)[ _-]*([0-9]{1,3})',root.name,re.I)
        if match:
            discs[root]=int(match[1])
    if not allow_discs or len({p.parent for p in roots})!=1 or sorted(discs.values())!=list(range(1,len(roots)+1)):
        names=', '.join(sorted('racine' if p==Path('.') else str(p)[:90] for p in roots)[:3])
        raise ArchiveLayoutError(f'Pistes audio dans {len(roots)} dossiers ({names}). Regroupe les pistes d’une même édition dans un dossier ou sépare les albums.')
    return discs


def _plan(archive):
    entries = archive.infolist()
    require(len(entries) <= MAX_ENTRIES and sum(e.file_size for e in entries) <= MAX_BYTES,
            'Limite de 1 000 fichiers ou 12 Gio décompressés dépassée.')
    roots, files = set(), []
    for entry in entries:
        raw = entry.orig_filename
        name = Path(raw)
        kind = stat.S_IFMT(entry.external_attr >> 16)
        require(raw == entry.filename and name.parts and not name.is_absolute()
                and '..' not in name.parts and not re.search(r'[\\:\x00-\x1f]', raw)
                and not entry.flag_bits & 1 and kind in (0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG),
                'Chemin, lien ou chiffrement non pris en charge.')
        if entry.is_dir():
            continue
        ext = name.suffix.lower()
        if '__MACOSX' in name.parts or name.name.startswith('._') or name.name in ('.DS_Store','Thumbs.db'):
            require(ext not in AUDIO or name.name.startswith('._'), 'Piste cachée dans un dossier macOS. ZIP conservé.')
            continue
        require(ext in AUDIO | EXTRAS, 'Contenu à vérifier dans le ZIP.')
        require(entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED),
                'Compression ZIP non prise en charge.')
        if ext in AUDIO:
            roots.add(name.parent)
        files.append((entry, name))
    discs = check_archive_roots(roots, allow_discs=True)
    plan, seen = {}, set()
    for entry, name in files:
        disc = discs.get(name.parent)
        target = f'CD{disc} - {name.name}' if disc else name.name
        key = unicodedata.normalize('NFC', target).casefold()
        require(key not in seen and len(target.encode()) <= 255, 'Nom trop long ou noms identiques dans le ZIP.')
        seen.add(key)
        plan[target] = entry
    return discs, plan


@contextmanager
def _archive(source):
    require(not source.is_symlink() and source.is_file(), 'ZIP absent ou lié.')
    with source.open('rb') as stream:
        info = os.fstat(stream.fileno())
        require(info.st_size <= MAX_BYTES and info.st_nlink == 1, 'ZIP lié ou supérieur à 12 Gio.')
        # CPython loads the entire central directory in ZipFile.__init__.
        # Check its declared size (including ZIP64) before that allocation.
        end = zipfile._EndRecData(stream)
        require(end, 'ZIP incomplet ou invalide. Vérifie la fin de la copie.')
        require(end[zipfile._ECD_ENTRIES_TOTAL] <= MAX_ENTRIES
                and end[zipfile._ECD_SIZE] <= 8 * 1024**2, 'Répertoire ZIP trop volumineux.')
        with zipfile.ZipFile(stream) as archive:
            yield archive


def inspect(source):
    try:
        with _archive(source) as archive:
            return _plan(archive)
    except zipfile.BadZipFile as exc:
        raise ValueError('ZIP incomplet ou invalide. Vérifie la fin de la copie.') from exc


def verify(destination, plan, durable=False):
    """Check actual files against the original directory, never a worker-supplied path."""
    require(not destination.is_symlink() and destination.is_dir()
            and {p.name for p in destination.iterdir()} == set(plan), 'Extraction ZIP inattendue ou incomplète.')
    for name, entry in plan.items():
        path = destination/name
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == entry.file_size,
                'Fichier ZIP lié ou taille incorrecte.')
        crc = 0
        with path.open('rb') as stream:
            for block in iter(lambda: stream.read(1024*1024), b''):
                crc = zlib.crc32(block, crc)
            if durable:
                os.fsync(stream.fileno())
        require(crc == entry.CRC, 'Échec du contrôle ZIP.')


def extract(source, destination, options):
    """One job, one empty private output directory. Never remove the input."""
    require(type(options) is dict and not options, 'Options ZIP invalides.')
    require(not destination.is_symlink() and destination.is_dir() and not any(destination.iterdir()),
            'Destination ZIP non vide ou liée.')
    total = 0
    created = []
    try:
        with _archive(source) as archive:
            _, plan = _plan(archive)
            for name, entry in plan.items():
                target = destination/name
                with archive.open(entry) as reader, target.open('xb') as writer:
                    created.append(target)
                    for block in iter(lambda: reader.read(1024*1024), b''):
                        total += len(block)
                        require(total <= MAX_BYTES, 'Archive supérieure à 12 Gio.')
                        writer.write(block)
                    require(writer.tell() == entry.file_size, 'Extraction ZIP incomplète.')
        return {'files': list(plan)}
    except Exception:
        for path in created:
            path.unlink(missing_ok=True)
        raise
