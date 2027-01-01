"""One set of canonical Vorbis comments for both delivery formats."""
import base64
from io import BytesIO
import re
from PIL import Image, ImageOps
from mutagen.flac import Picture

# Source-only vendor fields are excluded by construction. Keep playback data
# separate from descriptive tags: the Opus album is scanned after tagging.
FIELDS = set("""
TITLE ALBUM ARTIST ALBUMARTIST TRACKNUMBER TRACKTOTAL DISCNUMBER DISCTOTAL
DATE ORIGINALDATE ORIGINALYEAR GENRE LABEL CATALOGNUMBER BARCODE ISRC
COMPOSER COMPOSERSORT LYRICIST ARRANGER REMIXER WORK DISCSUBTITLE
ARTISTSORT ALBUMARTISTSORT ALBUMSORT TITLESORT COMPILATION
MEDIA RELEASECOUNTRY RELEASESTATUS RELEASETYPE LANGUAGE SCRIPT
MUSICBRAINZ_ALBUMID MUSICBRAINZ_ARTISTID MUSICBRAINZ_ALBUMARTISTID
MUSICBRAINZ_TRACKID MUSICBRAINZ_RELEASEGROUPID MUSICBRAINZ_RELEASETRACKID
MUSICBRAINZ_WORKID MUSICBRAINZ_ALBUMCOMMENT MUSICBRAINZ_TRACKCOMMENT
LYRICS SYNCEDLYRICS
""".split())
ALIASES = {
    'ALBUMARTIST': ('ALBUM ARTIST','ALBUM_ARTIST','ALBUMARTISTS','ALBUM_ARTISTS'),
    'ARTIST': ('ARTISTS',), 'LABEL': ('PUBLISHER',),
    'TRACKNUMBER': ('TRACK',), 'DISCNUMBER': ('DISC',),
    'TRACKTOTAL': ('TOTALTRACKS','TRACKC'), 'DISCTOTAL': ('TOTALDISCS','DISCC'),
    'DATE': ('YEAR',), 'ORIGINALDATE': ('ORIGINALRELEASEDATE',),
    'RELEASESTATUS': ('MUSICBRAINZ_ALBUMSTATUS',),
    'RELEASETYPE': ('MUSICBRAINZ_ALBUMTYPE',),
    'LYRICS': ('UNSYNCEDLYRICS',)
}
GAIN = {'REPLAYGAIN_'+scope+'_'+field for scope in ('TRACK','ALBUM') for field in ('GAIN','PEAK')}


# The first mode is the default. Positions and MusicBrainz IDs always
# come from the verified proposal, never from a previous edition.
MODES=('reference','fallback','keep')
RULES={
    'META_NAMES': ('Artiste, album et titre', MODES),
    'META_EDITION': ('Dates, label et détails de parution', MODES),
    'META_CREDITS': ('Crédits et œuvres', ('fallback','reference','keep')),
    'META_GENRE': ('Genre', ('fallback','reference','keep')),
    'META_LYRICS': ('Paroles et paroles synchronisées', ('keep','fallback')),
    'META_COVER': ('Pochette', ('best','keep')),
    'META_VENDOR': ('Provenance et publicité', ('remove','keep')),
}
DEFAULT_POLICY={key:modes[0] for key,(_,modes) in RULES.items()}
policy=DEFAULT_POLICY.copy()
VENDOR=set('MERCHANT VENDOR ENCODER ENCODEDBY ENCODED-BY COPYRIGHTURL WEBSITE URL PURCHASEURL SOURCE COMMENT DESCRIPTION'.split())
CREDITS=set('COMPOSER COMPOSERSORT LYRICIST ARRANGER REMIXER WORK CONDUCTOR PRODUCER ENGINEER PERFORMER MIXER'.split())
FIELDS.update(CREDITS)
NAMES=set('TITLE ALBUM ARTIST ALBUMARTIST TITLESORT ALBUMSORT ARTISTSORT ALBUMARTISTSORT'.split())
POSITIONS=set('TRACKNUMBER TRACKTOTAL DISCNUMBER DISCTOTAL'.split())


def category(key):
    if key in POSITIONS or key.startswith('MUSICBRAINZ_'):
        return None
    if key in NAMES:
        return 'META_NAMES'
    if key in CREDITS:
        return 'META_CREDITS'
    if key in ('LYRICS','SYNCEDLYRICS'):
        return 'META_LYRICS'
    return 'META_GENRE' if key=='GENRE' else 'META_EDITION'


def nonempty(value):
    items=value if isinstance(value,(list,tuple)) else [value]
    return [str(x) for x in items if x is not None and str(x).strip()]


def canonical(tags):
    raw={key.upper():nonempty(tags[key]) for key in tags.keys()
         if key.lower() not in ('metadata_block_picture','coverart')}
    return {key:next((raw[k] for k in (key,*ALIASES.get(key,())) if raw.get(k)),[])
            for key in FIELDS|VENDOR}


def playback(audio):
    return {k:audio[k] for k in audio.keys() if k.lower().startswith(('replaygain_','r128_'))}


def clean_tags(tags, album=None, track=None):
    if album is not None or track is not None:
        return retag_fields(tags,tags,album or {},track or {})
    return normalize(canonical(tags))


def normalize(fields):
    result={k:v for k,v in fields.items() if v and (k in FIELDS or policy['META_VENDOR']=='keep')}
    for key,vals in list(result.items()):
        if key=='ISRC':
            vals=[x.strip() for val in vals for x in val.split(';')]
        result[key]=list(dict.fromkeys(x for x in vals if x and x.strip()))
        if not result[key]:
            del result[key]
    if result.get('LYRICS')==result.get('SYNCEDLYRICS'):
        result.pop('LYRICS',None)
    for name in ('ARTIST','ALBUMARTIST','COMPOSER','TITLE','ALBUM'):
        if result.get(name)==result.get(name+'SORT'):
            result.pop(name+'SORT',None)
    date=result.get('ORIGINALDATE',[''])[0]
    year=result.pop('ORIGINALYEAR',[''])[0]
    for v in (date,year):
        match=re.match(r'^([1-9][0-9]{3})(?![0-9])',v.strip())
        if match:
            result['ORIGINALYEAR']=[match.group(1)]
            break
    return result


def retag_fields(original,proposed,album,track):
    """Preserve credits only from the original matched by its audio stream."""
    local=canonical(original)
    candidate=canonical(proposed)
    reference={**album,**track}
    result={}
    for key in FIELDS:
        group=category(key)
        mode=policy[group] if group else 'reference'
        supplied=candidate[key]
        if key in reference or group in ('META_CREDITS','META_GENRE'):
            supplied=nonempty(reference.get(key))
        if (mode=='keep' and local[key]) or (mode=='fallback' and not supplied):
            supplied=local[key]
        result[key]=supplied
    for name in ('COMPOSER','TITLE','ALBUM','ARTIST','ALBUMARTIST'):
        sort=name+'SORT'
        if policy[category(name)]=='keep' and local[name]:
            result[sort]=local[sort]
        elif result[name]!=local[name] and result[sort]==local[sort] and not nonempty(reference.get(sort)):
            result.pop(sort,None)
    result.update({k:local[k] for k in VENDOR})
    return normalize(result)


def best_picture(pictures):
    def rank(pic):
        with Image.open(BytesIO(pic.data)) as im:
            area=im.width*im.height
            if area>40_000_000:
                raise ValueError('Pochette trop grande pour la conversion JPEG')
            im.verify()
            return pic.type==3, min(im.size), area, len(pic.data)
    return max(pictures,key=rank,default=None)


def delivery_pictures(embedded,album_cover):
    if not album_cover:
        return embedded
    if not embedded:
        return [album_cover]
    if policy['META_COVER']=='keep':
        return embedded
    best=best_picture([*embedded,album_cover])
    # Put the chosen cover first on the disposable archive copy. Retain
    # alternate artwork and avoid duplicating an existing image block.
    return [best,*(pic for pic in embedded if pic is not best)]


def opus_cover(pictures):
    if not pictures:
        return None
    cover=best_picture(pictures)
    with Image.open(BytesIO(cover.data)) as original:
        if original.width*original.height>40_000_000:
            raise ValueError('Pochette trop grande pour la conversion JPEG')
        image=ImageOps.exif_transpose(original).convert('RGBA')
        image=ImageOps.contain(image,(1200,1200),Image.Resampling.LANCZOS)
        canvas=Image.new('RGB',(1200,1200),'black')
        canvas.paste(image,((1200-image.width)//2,(1200-image.height)//2),image)
        out=BytesIO()
        canvas.save(out,format='JPEG',quality=90,optimize=True)
    pic=Picture()
    pic.data=out.getvalue()
    pic.mime='image/jpeg'
    pic.width=pic.height=1200
    pic.depth=24
    pic.type=3
    return base64.b64encode(pic.write()).decode('ascii')


def write_opus(op, metadata, pictures):
    op.tags.clear()
    for key,values in metadata.items():
        op[key]=values
    art=opus_cover(pictures)
    if art:
        op['METADATA_BLOCK_PICTURE']=[art]
    op.save(padding=lambda _:0)


def verify_opus(op, has_art):
    extra=set(k.upper() for k in op.keys())-FIELDS-GAIN-{'METADATA_BLOCK_PICTURE'}
    if policy['META_VENDOR']=='keep':
        extra-=VENDOR
    if extra:
        raise ValueError('Tags Opus inattendus : '+', '.join(sorted(extra)))
    covers=op.get('metadata_block_picture',[])
    if len(covers)!=int(has_art):
        raise ValueError('Nombre de pochettes Opus incorrect')
    for encoded in covers:
        pic=Picture(base64.b64decode(encoded))
        with Image.open(BytesIO(pic.data)) as im:
            if pic.type!=3 or pic.mime!='image/jpeg' or im.format!='JPEG' or im.size!=(1200,1200):
                raise ValueError('Pochette Opus incorrecte')
            im.verify()
