"""Read-only API for authorized catalog IDs. Analysis is an explicit admin job."""
import math

import library_ui
import playlist_audio


def _number(value, low, high):
    if type(value) in (float, int) and low <= value <= high and math.isfinite(value):
        return value


def _normalize(row):
    row = row if isinstance(row, dict) else {}
    bpm = _number(row.get('bpm'), 1, 400)
    energy = _number(row.get('energy'), 0, 100)
    # Evidence coverage, not a calibrated probability. Tempo requires agreement
    # across both halves of the sampled window in playlist_audio._tempo.
    confidence = None if energy is None else (0.8 if bpm is not None else 0.4)
    return dict(bpm=bpm, energy=None if energy is None else energy/100, confidence=confidence)


def get_many(file_ids):
    """One bulk SQLite read. Invalidation follows the current index snapshot."""
    index = library_ui.data['files']
    ids = dict.fromkeys(file_ids)
    records = [index[k] for k in ids if k in index]
    hits = playlist_audio.cached_many(records)
    return {k:_normalize(hits.get(k)) for k in ids}


def get_features(file_id):
    return get_many([file_id])[file_id]


def analyze(file_ids):
    """Explicit asynchronous launch. Caller enforces admin rights before use."""
    index = library_ui.data['files']
    ids = list(dict.fromkeys(file_ids))
    if not ids or any(k not in index or index[k]['codec'] not in playlist_audio.FORMATS.values()
                      for k in ids):
        raise ValueError('Sélection audio absente ou incompatible.')
    return playlist_audio.start(index[k] for k in ids)
