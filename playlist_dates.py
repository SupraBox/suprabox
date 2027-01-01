"""Chronological constraints for indexed recordings. No media or index writes."""
from datetime import date
import re
import unicodedata

TRAITS = ('instrumental','aggressive','heavy','steady','groove','classic','modern','disco','trap','drill')
FILTERS = {'bpmMin','bpmMax','yearMin','yearMax','energyMin','energyMax','include','exclude','artists','avoidArtists','clean'}


def _key(value):
    return ' '.join(''.join(c for c in unicodedata.normalize('NFD',value.casefold())
                            if not unicodedata.combining(c)).split())



def normalize(value):
    """Accept an indexed year or a valid ISO year, month or day."""
    if isinstance(value, str):
        text = value.strip()
        if not re.fullmatch(r'[0-9]{4}(?:-[0-9]{2}(?:-[0-9]{2})?)?', text):
            return None
        try:
            value = date.fromisoformat(text + '-01' * (2 - text.count('-'))).year
        except ValueError:
            return None
    # Recording dates, not composition dates or announced future releases.
    if type(value) is int and 1877 <= value <= date.today().year:
        return value
    return None


def year(track):
    return (normalize(track.get('originalYear')) or normalize(track.get('releaseYear'))
            or normalize(track.get('year')))


def filter_tracks(tracks, plan):
    """Preserve order and metadata, applying inclusive date and energy bounds."""
    for key, low, high in (('count',1,100), ('bpmMin',1,400), ('bpmMax',1,400), ('yearMin',1000,9999),
                           ('yearMax',1000,9999), ('energyMin',0,100), ('energyMax',0,100)):
        value = plan.get(key)
        if value is not None and (type(value) is not int or not low <= value <= high):
            raise ValueError('Nombre, année, tempo ou énergie invalide.')
    low, high, minimum = (plan.get(k) for k in ('yearMin','yearMax','energyMin'))
    if low is not None and high is not None and low > high:
        raise ValueError('Années inversées.')
    maximum = plan.get('energyMax')
    if maximum is not None and maximum < (minimum or 0):
        raise ValueError('Énergies inversées.')
    slow, fast = plan.get('bpmMin'), plan.get('bpmMax')
    if (slow or 1) > (fast or 400):
        raise ValueError('Bornes de tempo inversées.')
    if type(plan.get('clean',False)) is not bool:
        raise ValueError('Filtre explicite invalide.')
    groups = []
    for field in ('include','exclude','artists','avoidArtists'):
        values = plan.get(field,[])
        if not isinstance(values,list) or len(values)>6 or any(
                not isinstance(v,str) or not v.strip() or len(v)>80 or not v.isprintable() for v in values):
            raise ValueError('Filtre musical invalide.')
        groups.append(set(map(_key,values)))
    include,exclude,artists,avoid = groups
    result = []
    for track in tracks:
        if low is not None or high is not None:
            value = year(track)
            if value is None or not (low or 1000) <= value <= (high or 9999):
                continue
        if slow is not None or fast is not None:
            bpm = track.get('bpm')
            if type(bpm) not in (int,float) or not (slow or 1) <= bpm <= (fast or 400):
                continue
        if plan.get('clean') and track.get('explicit') is not False:
            continue
        if include or exclude:
            labels = {_key(v) for k in ('styles','genres','traits') for v in track.get(k,())}
            if (include and not labels & include) or labels & exclude:
                continue
        if artists or avoid:
            artist = _key(track.get('artist') or '')
            def matches(values):
                return any(re.search(r'(?<!\w)'+re.escape(v)+r'(?!\w)',artist) for v in values)
            if (artists and not matches(artists)) or matches(avoid):
                continue
        if minimum is not None or maximum is not None:
            energy = track.get('energy')
            if type(energy) not in (int,float) or not (minimum or 0) <= energy <= (100 if maximum is None else maximum):
                continue
        result.append(track)
    return result
