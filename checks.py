from collections import Counter
import hashlib
from mutagen.flac import FLAC



def mac_sidecar(p):
    return p.name.startswith('._') or p.name=='.DS_Store'


def snapshot(folder):
    result = {}
    for p in sorted(folder.iterdir()):
        if p.is_symlink() or not p.is_file():
            raise ValueError(f'Fichier, lien ou sous-dossier non pris en charge : {p.name}')
        if mac_sidecar(p):
            continue
        if p.suffix.lower() not in {
                '.flac', '.m4a', '.wav', '.aiff', '.aif', '.lrc', '.jpg', '.jpeg', '.png', '.log', '.txt', '.pdf', '.nfo', '.sfv', '.cue', '.m3u', '.m3u8', '.md5', '.accurip', '.url'}:
            raise ValueError(f'Fichier, lien ou sous-dossier non pris en charge : {p.name}')
        s = p.stat()
        result[p.name] = (s.st_size, s.st_mtime_ns, s.st_ino)
    return result


def audio_sig(path):
    # Compare compressed frames byte for byte, excluding FLAC metadata blocks.
    with path.open('rb') as f:
        if f.read(4) != b'fLaC':
            raise ValueError('En-tête FLAC non standard')
        while True:
            header = f.read(4)
            if len(header) != 4:
                raise ValueError('Métadonnées incomplètes')
            f.seek(int.from_bytes(header[1:], 'big'), 1)
            if header[0] & 128:
                break
        if not f.peek(1):
            raise ValueError('Flux vide')
        digest = hashlib.file_digest(f, 'sha256').digest()
    tags = FLAC(path)
    art = tuple(sorted(hashlib.sha256(pic.data).digest() for pic in tags.pictures))
    return digest, art


def value(tags, key):
    return tags.get(key, [''])[0].strip()


def verify(originals, output, multidisc=False):
    copies = [p for p in output.glob('*.[fF][lL][aA][cC]') if not mac_sidecar(p)]
    if len(copies) != len(originals) or not copies:
        raise ValueError(f'Pistes retenues par Beets : {len(copies)} sur {len(originals)}. Vérifie la liste de l’édition.')
    signatures = {audio_sig(p): value(FLAC(p), 'musicbrainz_albumid') for p in originals}
    staged = {p:audio_sig(p) for p in copies}
    if len(signatures) != len(originals) or Counter(staged.values()) != Counter(signatures.keys()):
        raise ValueError('Audio identique en double, flux modifié ou pochette différente')
    releases, tracks = set(), set()
    layout=[]
    for p in copies:
        tags = FLAC(p)
        mbid = value(tags, 'musicbrainz_albumid')
        old = signatures[staged[p]]
        if not mbid or (old and old != mbid) or not value(tags, 'musicbrainz_trackid'):
            raise ValueError('Identifiants MusicBrainz absents ou édition différente de Picard')
        if not all(value(tags, k) for k in ('artist', 'album', 'title')):
            raise ValueError('Tags incomplets')
        disc=int(value(tags,'discnumber') or 1)
        discs=int(value(tags,'disctotal') or value(tags,'totaldiscs') or 1)
        total=int(value(tags,'tracktotal') or value(tags,'totaltracks') or 0)
        if not multidisc and (disc!=1 or discs!=1):
            raise ValueError('Édition multidisque ou incomplète')
        layout.append((disc,discs,total))
        tracks.add((disc,int(value(tags,'tracknumber'))))
        releases.add(mbid)
    counts=Counter(d for d,_,_ in layout)
    if len(tracks)!=len(copies):
        raise ValueError('Numéro de piste en double. Vérifie TRACKNUMBER et DISCNUMBER sur chaque piste.')
    for d,_,total in layout:
        if total>counts[d]:
            raise ValueError(f'Disque {d} incomplet · {counts[d]} piste(s) sur {total}. Regroupe toutes les pistes dans le même ZIP ou vérifie TRACKTOTAL.')
    if (len(releases)!=1 or sorted(counts)!=list(range(1,len(counts)+1)) or
        any(ds!=len(counts) or total!=counts[d] for d,ds,total in layout) or
        tracks!={(d,i+1) for d,count in counts.items() for i in range(count)}):
        raise ValueError('Numérotation ou édition ambiguë')
    return releases.pop()
