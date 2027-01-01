"""Standalone conversion of one local source to a new, verified working FLAC.

inspect_source(path) returns a JSON-ready inventory. convert(path, destination,
expected_sha256=...) adds a PCM proof and output hash. Both raise ValueError on
refusal. No queue, network, automatic publication, retag of originals or cleanup.
"""
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import selectors
import subprocess
from tempfile import TemporaryDirectory
import time

from PIL import Image
from mutagen import MutagenError
from mutagen.aiff import AIFF
from mutagen.flac import FLAC, Picture
from mutagen.mp4 import MP4
from mutagen.wave import WAVE

FORMATS = {'.m4a': ('mov', MP4, {'alac'}),
           '.wav': ('wav', WAVE, {'pcm_s16le','pcm_s24le'}),
           '.aif': ('aiff', AIFF, {'pcm_s16be','pcm_s24be'})}
FORMATS['.aiff'] = FORMATS['.aif']
MP4_FIELDS = {'©nam':'title','©ART':'artist','aART':'albumartist','©alb':'album',
              '©day':'date','©gen':'genre','©wrt':'composer','©lyr':'lyrics',
              '©cmt':'comment','soar':'artistsort','soal':'albumsort','sonm':'titlesort'}
ID3_FIELDS = {'TIT2':'title','TPE1':'artist','TPE2':'albumartist','TALB':'album',
              'TDRC':'date','TDOR':'originaldate','TCON':'genre','TCOM':'composer',
              'TEXT':'lyricist','TSRC':'isrc','TSOP':'artistsort','TSOA':'albumsort',
              'TSOT':'titlesort','TPUB':'label'}
EXTRA = {'musicbrainz album id':'musicbrainz_albumid','musicbrainz track id':'musicbrainz_trackid',
         'musicbrainz release track id':'musicbrainz_releasetrackid',
         'musicbrainz release group id':'musicbrainz_releasegroupid',
         'musicbrainz artist id':'musicbrainz_artistid','musicbrainz album artist id':'musicbrainz_albumartistid',
         'originalyear':'originalyear','originaldate':'originaldate','isrc':'isrc'}
MAX_BYTES = 12 * 1024**3


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def stamp(path):
    st = path.stat()
    require(path.is_file() and not path.is_symlink() and 0 < st.st_size <= MAX_BYTES,
            'Source absente, liée, vide ou trop volumineuse.')
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def run(*args, timeout=3600):
    result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=timeout)
    require(result.returncode == 0, f'{args[0]} · fichier invalide ou opération interrompue.')
    return result.stdout


def probe(path, fmt, codecs):
    raw = run('ffprobe','-v','error','-protocol_whitelist','file','-f',fmt,
              '-show_entries','stream=codec_type,codec_name,bits_per_raw_sample,bits_per_sample,'
              'sample_rate,channels,channel_layout,duration_ts,time_base,start_pts:stream_disposition=attached_pic',
              '-of','json',path,timeout=30)
    streams = json.loads(raw)['streams']
    audio = [s for s in streams if s['codec_type']=='audio']
    require(len(audio)==1 and all(s in audio or (s['codec_type']=='video' and
            s['disposition']['attached_pic']) for s in streams),
            'Un seul flux audio et des pochettes intégrées sont acceptés.')
    s = audio[0]
    codec = s['codec_name']
    require(codec in codecs, f'Codec refusé · {codec}. ALAC ou PCM entier 16/24 bits requis.')
    bits = int(s.get('bits_per_raw_sample') or s['bits_per_sample'])
    rate, channels = int(s['sample_rate']), s['channels']
    require(bits in (16,24) and channels in (1,2) and 0 < rate <= 655350,
            'Résolution non prise en charge · mono ou stéréo, 16 ou 24 bits.')
    layout = 'mono' if channels==1 else 'stereo'
    require(s.get('channel_layout',layout)==layout, 'Ordre des canaux non pris en charge.')
    frames = s.get('duration_ts',0)
    require(s.get('start_pts',0)==0 and s.get('time_base')==f'1/{rate}' and
            0 < frames*channels*4 <= MAX_BYTES, 'Durée PCM inconnue, décalée ou excessive.')
    return dict(codec=codec, bits=bits, rate=rate, channels=channels, frames=frames)


def check_chunks(path, fmt, info):
    # A truncated PCM container can still decode successfully up to the last byte.
    endian = 'little' if fmt=='wav' else 'big'
    with path.open('rb') as f:
        header = f.read(12)
        length = int.from_bytes(header[4:8],endian)+8
        require(header[:4]+header[8:] == (b'RIFFWAVE' if fmt=='wav' else b'FORMAIFF')
                and length==path.stat().st_size, 'En-tête WAV/AIFF incohérent ou tronqué.')
        sizes = []
        while f.tell()<length:
            chunk = f.read(8)
            size = int.from_bytes(chunk[4:],endian)
            end = f.tell()+size
            require(len(chunk)==8 and end<=length, 'Bloc WAV/AIFF tronqué.')
            if chunk[:4]==b'data' and fmt=='wav':
                sizes.append(size)
            if chunk[:4]==b'SSND' and fmt=='aiff':
                sizes.append(size-8-int.from_bytes(f.read(4),'big'))
            f.seek(end+size%2)
        require(sizes==[info['frames']*info['channels']*(info['bits']//8)],
                'Longueur audio WAV/AIFF incohérente.')


def picture(data, kind=3, description=''):
    require(0 < len(data) <= 12*1024**2, 'Taille de pochette refusée.')
    with Image.open(BytesIO(data)) as im:
        require(im.format in ('PNG','JPEG') and im.width*im.height<=40_000_000,
                'Pochette invalide ou trop grande.')
        pic = Picture()
        pic.type, pic.desc, pic.mime = int(kind),description,Image.MIME[im.format]
        pic.width, pic.height, pic.data = im.width, im.height, bytes(data)
        im.verify()
    return pic


def images(pictures):
    return [dict(type=p.type, description=p.desc, mime=p.mime, width=p.width, height=p.height,
                 bytes=len(p.data), sha256=hashlib.sha256(p.data).hexdigest()) for p in pictures]


def metadata(audio):
    fields, pictures, unknown = {}, [], []
    tags = audio.tags or {}
    for key, entry in tags.items():
        field = None
        values = []
        if isinstance(audio,MP4):
            if key=='covr':
                pictures.extend(picture(blob) for blob in entry)
                continue
            if key.startswith('----:com.apple.iTunes:'):
                field = EXTRA.get(key.split(':',2)[2].lower())
                if field:
                    values = [bytes(v).decode('utf-8') for v in entry]
            elif key in ('disk','trkn'):
                field = 'disc' if key=='disk' else 'track'
                values = [f'{n}/{total}' for n,total in entry]
            else:
                field,values = MP4_FIELDS.get(key),entry
        elif entry.FrameID=='APIC':
            pictures.append(picture(entry.data,entry.type,entry.desc))
            continue
        elif entry.FrameID in ('TRCK','TPOS'):
            field = 'track' if entry.FrameID=='TRCK' else 'disc'
            values = entry.text
        elif entry.FrameID=='USLT':
            field,values = 'lyrics',[entry.text]
        elif entry.FrameID=='TXXX':
            field,values = EXTRA.get(entry.desc.lower()),entry.text
        elif entry.FrameID=='UFID' and entry.owner=='http://musicbrainz.org':
            field,values = 'musicbrainz_trackid',[entry.data.decode('ascii')]
        elif entry.FrameID in ID3_FIELDS:
            field,values = ID3_FIELDS[entry.FrameID],entry.text
        if not field:
            unknown.append(key)
        elif field in ('track','disc'):
            require(len(values)==1, 'Position ambiguë.')
            parts = str(values[0]).split('/')
            require(len(parts)<=2 and all(v.isdecimal() for v in parts),'Position invalide.')
            for suffix,v in zip(('number','total'),parts):
                if int(v):
                    fields[field+suffix] = [str(int(v))]
        else:
            fields.setdefault(field,[]).extend(str(v) for v in values)
    return fields,pictures,sorted(unknown)


def ff_input(path, fmt):
    return ['ffmpeg','-nostdin','-v','error','-xerror','-n','-protocol_whitelist','file',
            '-err_detect','explode','-f',fmt,'-i',path,'-map','0:a:0']


def pcm_hash(path, fmt, info, *, ignore_edits=False):
    args = ff_input(path,fmt)
    if ignore_edits:
        args[args.index('-i'):args.index('-i')] = ['-ignore_editlist','1']
    args += ['-c:a','pcm_s32le','-f','s32le','pipe:1']
    expected = info['frames']*info['channels']*4
    checksum = hashlib.sha256()
    size = 0
    deadline = time.monotonic()+3600
    with subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc, selectors.DefaultSelector() as selector:
        try:
            selector.register(proc.stdout,selectors.EVENT_READ)
            while True:
                left = deadline-time.monotonic()
                require(left>0 and selector.select(left),'Délai de vérification PCM dépassé.')
                block = os.read(proc.stdout.fileno(),262144)
                if not block:
                    break
                size += len(block)
                require(size<=expected,'Flux PCM plus long que prévu.')
                checksum.update(block)
            require(proc.wait(timeout=max(0,deadline-time.monotonic()))==0 and size==expected,
                    'Décodage PCM incomplet ou invalide.')
        finally:
            if proc.poll() is None:
                proc.kill()
    return checksum.hexdigest()


def _inspect(source, expected):
    spec = FORMATS.get(source.suffix.lower())
    require(spec, 'Format refusé. Sélectionne un M4A ALAC, WAV, AIF ou AIFF.')
    fmt,reader,codecs = spec
    version = stamp(source)
    original = digest(source)
    require(expected is None or original==expected,'Source différente de l’inventaire.')
    info = probe(source,fmt,codecs)
    if fmt!='mov':
        check_chunks(source,fmt,info)
    audio = reader(source)
    fields,pictures,unknown = metadata(audio)
    require(stamp(source)==version,'Source modifiée pendant l’inventaire.')
    report = dict(source=source.name,sourceSha256=original,**info,tags=fields,
                  nativeKeys=sorted(audio.keys()),unmapped=unknown,images=images(pictures))
    return report,pictures,version,fmt


ERRORS = (OSError, KeyError, TypeError, MutagenError, Image.DecompressionBombError,
          subprocess.TimeoutExpired, SyntaxError)


def inspect_source(source):
    """Probe stream and tags without creating output. PCM proof requires convert()."""
    try:
        return _inspect(Path(source).absolute(),None)[0]
    except ERRORS as exc:
        raise ValueError('Inventaire impossible. Vérifie le fichier et ses métadonnées.') from exc


def convert(source, destination, *, expected_sha256=None):
    """Create a new FLAC beside its temporary stage, never replacing any existing path."""
    source, dest = Path(source).absolute(), Path(destination).absolute()
    require(dest.suffix.lower()=='.flac' and not os.path.lexists(dest) and
            dest.parent.is_dir() and dest.parent.resolve()==dest.parent,
            'Destination FLAC occupée ou dossier non autorisé.')
    try:
        report,pictures,version,fmt = _inspect(source,expected_sha256)
        proof = pcm_hash(source,fmt,report)
        if fmt=='mov':
            require(pcm_hash(source,fmt,report,ignore_edits=True)==proof,
                    'Montage temporel M4A ambigu.')
        with TemporaryDirectory(dir=dest.parent,prefix='.lossless-') as tmp:
            out = Path(tmp)/'track.flac'
            run(*ff_input(source,fmt),'-map_metadata','-1','-map_chapters','-1','-c:a','flac',
                '-sample_fmt','s16' if report['bits']==16 else 's32',out)
            audio = FLAC(out)
            audio.clear()
            audio.update(report['tags'])
            for pic in pictures:
                audio.add_picture(pic)
            audio.save()
            run('flac','-t','--silent',out)
            checked = FLAC(out)
            require(dict(checked)==report['tags'] and images(checked.pictures)==report['images'],
                    'Métadonnées ou images différentes après conversion.')
            result = probe(out,'flac',{'flac'})
            require(all(result[k]==report[k] for k in ('rate','channels','frames','bits')),
                    'Résolution ou durée FLAC différente.')
            require(pcm_hash(out,'flac',result)==proof,'Échantillons PCM différents.')
            report.update(pcmSha256=proof,pcmFormat='s32le',flacSha256=digest(out),
                          decoder=run('ffmpeg','-version',timeout=10).decode().splitlines()[0])
            require(digest(source)==report['sourceSha256'] and stamp(source)==version,
                    'Source modifiée pendant la conversion.')
            os.link(out,dest)
        return report
    except ERRORS as exc:
        raise ValueError('Conversion interrompue. Vérifie la source et la destination FLAC.') from exc
