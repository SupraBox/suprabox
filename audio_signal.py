"""Metadata-only description and gain policy for the local audio graph."""
from functools import lru_cache
import math
from pathlib import Path
import re

from mutagen import MutagenError
from mutagen.flac import FLAC
from mutagen.mp3 import MP3
from mutagen.ogg import OggPage
from mutagen.oggopus import OggOpus

import catalog
import library_ui as lib


MARGIN = 1.0
_FORMATS = {'.flac': ('FLAC', FLAC), '.opus': ('Opus', OggOpus), '.mp3': ('MP3', MP3)}
_PREVIEW = re.compile(r'[a-f0-9]{32}-[0-9]{1,6}')


class Unavailable(Exception):
    """Only fixed, path-free messages may reach the caller."""


@lru_cache(maxsize=512)
def _read(path, stamp):
    """Retain only small gain fields, never pictures or open files."""
    codec, reader = _FORMATS[path.suffix.lower()]
    audio = reader(path)
    info = audio.info
    header = 0.0
    if codec == 'Opus':
        with path.open('rb') as stream:
            head = OggPage(stream).packets[0]
        if len(head)<19 or not head.startswith(b'OpusHead'):
            raise Unavailable('En-tête Opus illisible.')
        header = int.from_bytes(head[16:18], 'little', signed=True)/256
    tags = {}
    for key, values in (audio.tags or {}).items():
        name = key.upper().removeprefix('TXXX:')
        if name.startswith(('REPLAYGAIN_', 'R128_')):
            tags.setdefault(name, []).extend(str(v).strip() for v in getattr(values, 'text', values))
    if tuple(catalog.stamp(path)) != stamp:
        raise Unavailable('Fichier modifié pendant la lecture.')
    return dict(codec=codec, rateHz=48000 if codec=='Opus' else info.sample_rate,
                bits=info.bits_per_sample if codec=='FLAC' else None,
                channels=info.channels, headerDb=header), tags


def _one(tags, key):
    values = tags.get(key)
    if values is None:
        return None
    if len(values)!=1 or len(values[0])>48:
        raise Unavailable('Valeurs de gain multiples ou invalides.')
    return values[0]


def _gain(tags, mode):
    rg = _one(tags, 'REPLAYGAIN_'+mode+'_GAIN')
    r128 = _one(tags, 'R128_'+mode+'_GAIN')
    if rg is None and r128 is None:
        raise Unavailable('Gain demandé absent.')
    if rg is not None:
        if not re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)\s*dB', rg, re.I):
            raise Unavailable('Gain ReplayGain invalide.')
        rg = float(rg[:-2])
    if r128 is not None:
        if not re.fullmatch(r'[+-]?[0-9]{1,5}',r128) or not -32768<=int(r128)<=32767:
            raise Unavailable('Gain R128 invalide.')
        r128 = int(r128)/256 + 5
        if rg is not None and abs(rg-r128)>.1:
            raise Unavailable('ReplayGain et R128 discordants.')
    value = rg if rg is not None else r128
    if not -60<=value<=30:
        raise Unavailable('Gain hors limites.')
    return value, 'ReplayGain' if rg is not None else 'R128'


def _peak(tags, mode):
    raw = _one(tags, 'REPLAYGAIN_'+mode+'_PEAK')
    if raw is None:
        return None
    if not re.fullmatch(r'(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)',raw) or not 0<float(raw)<=16:
        raise Unavailable('Crête invalide.')
    return float(raw)


def _album(path, key, codec):
    if _PREVIEW.fullmatch(key):
        raise Unavailable('Préécoute disponible en mode piste uniquement.')
    snapshot = lib.data
    files = snapshot['files']
    current = files.get(key)
    if not current or not current.get('release') or snapshot.get('partial'):
        raise Unavailable('Édition non identifiée ou index incomplet.')
    if current['codec']!=codec or catalog.checked(current)!=path:
        raise Unavailable('Source différente de l’index.')
    rows = [f for f in files.values() if f['root']==current['root'] and
            f['codec']==codec and f.get('release')==current['release']]
    if catalog.layout_issue(rows):
        raise Unavailable('Édition incomplète ou numérotation ambiguë.')
    values = []
    for row in rows:
        other = catalog.checked(row)
        meta, tags = _read(other, tuple(row['stamp']))
        if meta['codec']!=codec:
            raise Unavailable('Formats incohérents dans l’édition.')
        values.append((meta['headerDb'], tags))
    if lib.data is not snapshot:
        raise Unavailable('Index modifié pendant la lecture.')
    return values


def _policy(entries, mode):
    gains = [_gain(tags,mode) for _,tags in entries]
    db, origin = gains[0]
    if any(label!=origin or abs(value-db)>.00001 for value,label in gains):
        raise Unavailable('Gains album discordants.')
    if len({header for header,_ in entries})!=1:
        raise Unavailable('Gains d’en-tête différents dans l’album.')
    peaks = [_peak(tags,'TRACK') for _,tags in entries]
    if mode=='ALBUM':
        album = [_peak(tags,'ALBUM') for _,tags in entries]
        known = [p for p in album if p is not None]
        if known and max(known)-min(known)>.00001:
            raise Unavailable('Crêtes album discordantes.')
        if known and len(known)==len(entries):
            peaks = [p for p in peaks if p is not None] + known
    # A tag may already account for OpusHead. Never add it again in Web Audio.
    peak = None if entries[0][0] or None in peaks else max(peaks)
    ceiling = -MARGIN-20*math.log10(peak) if peak else 0.
    applied = min(db,ceiling)
    if peak is None:
        reason = 'Crête inconnue ou en-tête actif, aucune amplification positive.'
    elif applied < db:
        reason = 'Gain limité pour une marge estimée de 1 dB.'
    else:
        reason = 'Gain album commun.' if mode=='ALBUM' else 'Gain piste.'
    return dict(requestedDb=db, db=applied, peak=peak, origin=origin, reason=reason,
                effective='off' if db>0 and applied==0 else mode.lower())


def describe(path, key, mode):
    """Describe a previously authorized playback path. No decoding or writes."""
    if mode not in ('off','track','album'):
        raise ValueError('Mode de gain inconnu.')
    result = dict(codec=None,rateHz=None,bits=None,channels=None,headerDb=None,
                  requested=mode,effective='off',db=0.,requestedDb=None,peak=None,
                  origin=None,reason='Correction désactivée.')
    try:
        path = Path(path)
        if path.is_symlink() or not path.is_file():
            raise Unavailable('Source indisponible.')
        meta,tags = _read(path,tuple(catalog.stamp(path)))
        result.update(meta)
        if mode!='off':
            entries = (_album(path,key,meta['codec']) if mode=='album'
                       else [(meta['headerDb'],tags)])
            result.update(_policy(entries,mode.upper()))
    except Unavailable as exc:
        result['reason'] = str(exc)
    except (OSError,ValueError,RuntimeError,MutagenError,KeyError,IndexError,TypeError):
        result['reason'] = 'Source illisible ou index à actualiser.'
    return result
