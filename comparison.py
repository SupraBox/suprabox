"""Associate metadata by FLAC stream, independently of filenames and track order."""
import json
import io
import os
from collections import Counter
from pathlib import Path
import tempfile
from PIL import Image, ImageOps
from mutagen.flac import FLAC
from checks import audio_sig, value


def similarity(distance):
    if distance is None:
        return None
    return round(max(0, min(1, 1 - distance)) * 100, 1)


def metadata(p):
    tags = FLAC(p)
    return {k:value(tags,k) for k in ('title','artist','album','albumartist','date','discnumber','disctotal','tracknumber')}


def indexed(paths):
    data = {audio_sig(p)[0]:p for p in paths}
    if len(data)!=len(paths):
        raise ValueError('Des flux identiques empêchent une comparaison fiable')
    return data


def comparison(originals, prepared, release, report, reference=None):
    before = indexed(originals)
    after = indexed(prepared)
    if before.keys()!=after.keys():
        raise ValueError('Les copies ne correspondent plus aux FLAC d’origine')
    scores = {}
    if report.exists():
        scores=json.loads(report.read_text())
        if scores.get('release') != release:
            scores={}
    if reference is not None:
        checked=indexed(reference)
        keys=('musicbrainz_trackid','musicbrainz_albumid','discnumber','tracknumber')
        if checked.keys()!=after.keys() or any(
                any(value(FLAC(checked[key]),k)!=value(FLAC(after[key]),k) for k in keys)
                for key in after):
            scores={}
    rows=[]
    for signature,p in after.items():
        src=before[signature]
        rows.append(dict(source=metadata(src),output=metadata(p),file=src.name,
                         delta=scores.get("durations",{}).get(src.name),
                         audio=scores.get("acoustic",{}).get(src.name),score=similarity(scores.get('tracks',{}).get(src.name))))
    rows.sort(key=lambda r:(int(r['output']['discnumber'] or 1),int(r['output']['tracknumber'])))
    from difflib import SequenceMatcher
    def pct(field):
        values=[(r['source'][field],r['output'][field]) for r in rows]
        if all(a and b for a,b in values):
            return round(100*sum(SequenceMatcher(None,a.casefold(),b.casefold()).ratio() for a,b in values)/len(values))
    return dict(rows=rows,chroma=scores.get('chroma',False),criteria={k:pct(k) for k in ('artist','album','title')},score=similarity(scores.get('distance')))


def thumbnail(state,job_id,pic):
    if not pic or len(pic.data)>24*1024**2:
        return False
    directory=state/'covers'
    try:
        directory.mkdir(exist_ok=True)
        with Image.open(io.BytesIO(pic.data)) as im:
            if im.width*im.height>40000000:
                return False
            im.thumbnail((660,660), Image.Resampling.LANCZOS)
            with tempfile.NamedTemporaryFile(dir=directory,delete=False) as handle:
                ImageOps.exif_transpose(im).convert('RGB').save(handle,'JPEG',quality=90)
            os.replace(handle.name,directory/(job_id+'.jpg'))
        return True
    except (OSError,ValueError,Image.DecompressionBombError):
        return False
