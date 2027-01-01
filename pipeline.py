from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
from concurrent.futures import ThreadPoolExecutor, wait
import hashlib
import json
import os
import secret_store
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import uuid
import unicodedata
import zipfile
from reuse import audio_key, reusable, recover, commit

import libarchive
import import_tasks
import bulk_import
from import_tasks import ArchiveLayoutError, check_archive_roots
import import_lossless
from mutagen.flac import FLAC, Picture
from mutagen.oggopus import OggOpus
from PIL import Image
import yaml

import tags as metadata_tags
from tags import clean_tags, write_opus, verify_opus, playback, retag_fields, best_picture, delivery_pictures
from checks import snapshot, value, verify, mac_sidecar
import lidarr
from comparison import comparison, thumbnail

INBOX, ARCHIVE, EXPORT, LIBRARY, STATE = map(Path, ('/inbox','/archive','/export','/library','/state'))
def bulk():
    return Path(os.environ['SUPRABOX_BULK_DIR']) if 'SUPRABOX_BULK_DIR' in os.environ else STATE


TARGET = os.getenv('TARGET','direct')
MODE=os.getenv('ACOUSTID_MODE','fallback').lower()
if MODE not in ('off','fallback','always'):
    raise ValueError('ACOUSTID_MODE doit valoir off, fallback ou always')
AUTO = os.getenv('AUTO_PUBLISH') == 'true'
DELETE_ZIP = os.getenv('DELETE_ZIP_AFTER_EXTRACT','false') == 'true'
CLEAN = os.getenv('CLEAN_INPUT') == 'true'
KBPS = int(os.getenv('OPUS_KBPS','256'))
assert TARGET in ('direct','lidarr') and 96 <= KBPS <= 320
AUDIO_INPUTS = {'.flac', *import_lossless.FORMATS}
INPUT_FILES = {'.zip','.rar','.7z'} | AUDIO_INPUTS
MB = 'musicbrainz_albumid'


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def run(args, timeout=3600):
    p = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    if p.returncode:
        reason = (p.stderr or p.stdout).decode(errors='replace')[-500:]
        raise ValueError(f'{args[0]} : {reason}')
    if args[0]=='beet' and b'error loading plugin' in p.stderr:
        raise ValueError('Module Beets indisponible')


def digest(p):
    with p.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def job_source(job):
    return bulk_import.Source(INBOX,job) if job.get('bulk') else INBOX/job['name']


def stamp(src):
    if isinstance(src,bulk_import.Source):
        return src.stamp()
    require(not src.is_symlink() and src.parent == INBOX, 'Entrée non autorisée')
    if src.is_dir():
        info = snapshot(src)
    else:
        require(src.is_file() and src.suffix.lower() in INPUT_FILES,'Source inconnue')
        st = src.stat()
        info = (st.st_size,st.st_mtime_ns,st.st_ino)
    return hashlib.sha256(json.dumps(info).encode()).hexdigest()


def normalize_discs(groups):
    # Only temporary copies. MusicBrainz still verifies each position after identification.
    offset=0
    total=sum(map(len,groups.values()))
    releases=set()
    for disc,paths in sorted(groups.items()):
        tracks={}
        for path in paths:
            tags=FLAC(path)
            releases.update(v.lower() for v in tags.get(MB,[]) if v)
            require(len(releases)<=1,'Plusieurs éditions MusicBrainz dans le ZIP.')
            for keys,allowed in [(('discnumber',),{disc}), (('disctotal','totaldiscs'),{len(groups)}),
                                 (('tracktotal','totaltracks'),{len(paths),total})]:
                for key in keys:
                    for raw in tags.get(key,[]):
                        require(raw.strip().isdecimal() and int(raw) in allowed,
                                f'{path.name} · {key.upper()} incompatible avec les dossiers CD')
            numbers=tags.get('tracknumber',[])
            require(len(numbers)==1 and numbers[0].strip().isdecimal(),
                    f'{path.name} · TRACKNUMBER absent ou ambigu')
            n=int(numbers[0])
            require(n not in tracks,f'Disque {disc} · numéro de piste en double')
            tracks[n]=path
        local=list(range(1,len(paths)+1))
        require(sorted(tracks) in (local,[offset+n for n in local]),
                f'Disque {disc} · numérotation incomplète ou incohérente')
        for n,(_,path) in enumerate(sorted(tracks.items()),1):
            tags=FLAC(path)
            for key in ('totaldiscs','totaltracks'):
                if key in tags:
                    del tags[key]
            tags.update(discnumber=str(disc),disctotal=str(len(groups)),
                        tracknumber=str(n),tracktotal=str(len(paths)))
            tags.save()
        offset+=len(paths)


def source_count(src):
    if not src.is_dir():
        return int(src.suffix.lower() in AUDIO_INPUTS)
    return sum(not mac_sidecar(p) and p.suffix.lower() in AUDIO_INPUTS for p in src.iterdir())


def convert_source(source, folder, reports, save):
    if save:
        save(phase=f'Conversion FLAC et contrôle PCM · {source.name}', progress=6)
    target=folder/source.with_suffix('.flac').name
    result=import_lossless.convert(source,target)
    if reports is not None:
        reports.append({key:result[key] for key in ('source','codec','bits','rate','pcmSha256')})
        reports[-1]['unmapped']=len(result['unmapped'])
    return target


def source_folder(src, scratch, discs=None, reports=None, save=None):
    """Expose FLAC copies to identification. Never convert or normalize in the inbox."""
    if isinstance(src,bulk_import.Source):
        return src.stage(scratch)
    if src.is_dir() and not any(k.suffix.lower() in import_lossless.FORMATS and not mac_sidecar(k)
                                for k in src.iterdir()):
        return src
    scratch.mkdir()
    if not src.is_dir():
        unpack(src,scratch,discs,reports,reports_save=save)
        return scratch
    files=snapshot(src)
    for name in files:
        p=src/name
        if p.suffix.lower() in import_lossless.FORMATS:
            convert_source(p,scratch,reports,save)
        elif p.suffix.lower() in ('.flac','.lrc','.jpg','.jpeg','.png'):
            require(not (scratch/name).exists(),'Noms identiques après conversion FLAC.')
            shutil.copyfile(p,scratch/name)
    return scratch


def zip_discs(path):
    return import_tasks.inspect(path)[0]


def extract_zip(src, folder, discs, *, durable=False):
    import worker_client
    layout, plan=import_tasks.inspect(src)
    require(discs is None or layout==discs,'Structure du ZIP modifiée pendant la copie')
    if worker_client.enabled():
        # The client owns transport and staging under /jobs. Never retry locally on failure.
        result=worker_client.submit('extract',src,folder,{})
    else:
        result=import_tasks.extract(src,folder,{})
    files=result.get('files') if isinstance(result,dict) else None
    require(isinstance(files,list) and len(files)==len(plan) and
            all(isinstance(name,str) for name in files) and set(files)==set(plan),
            'Extraction ZIP non confirmée. ZIP conservé.')
    import_tasks.verify(folder,plan,durable)
    return layout,plan


def unpack(src, folder, discs=None, reports=None, reports_save=None):
    if src.suffix.lower() in import_lossless.FORMATS:
        convert_source(src,folder,reports,reports_save)
        return
    if src.suffix.lower()=='.flac':
        target=folder/src.name
        shutil.copyfile(src,target)
        run(['flac','-t','--silent',target])
        return
    if src.suffix.lower()=='.zip':
        discs,plan=extract_zip(src,folder,discs)
        groups={d:[] for d in discs.values()}
        for name,entry in plan.items():
            target=folder/name
            if target.suffix.lower() not in AUDIO_INPUTS:
                continue
            if target.suffix.lower() in import_lossless.FORMATS:
                converted=convert_source(target,folder,reports,reports_save)
                target.unlink()
                target=converted
            if discs:
                groups[discs[Path(entry.filename).parent]].append(target)
        if discs:
            normalize_discs(groups)
        return
    require(not zipfile.is_zipfile(src),'Extension incorrecte. Utilise .zip pour cette archive.')
    total = 0
    roots = set()
    with libarchive.file_reader(str(src)) as archive:
        for i, entry in enumerate(archive):
            name = Path(entry.pathname)
            require(i < 1000 and not name.is_absolute() and '..' not in name.parts and
                    not entry.linkpath, 'Archive non prise en charge')
            if entry.isdir or '__MACOSX' in name.parts or name.name.startswith('._') or name.name in ('.DS_Store','Thumbs.db'):
                continue
            require(entry.isfile, 'Entrée spéciale dans l’archive')
            if name.suffix.lower() not in AUDIO_INPUTS | {'.lrc','.jpg','.png','.jpeg'}:
                require(name.suffix.lower() in ('.txt','.log','.nfo','.pdf','.sfv','.cue','.m3u','.m3u8','.md5','.accurip','.url'), 'Contenu à vérifier')
                continue
            if name.suffix.lower() in AUDIO_INPUTS:
                roots.add(name.parent)
            target=folder/name.name
            require(not target.exists(), 'Noms identiques dans l’archive. Prépare un dossier par album.')
            with target.open('xb') as f:
                for block in entry.get_blocks():
                    total += len(block)
                    require(total <= 12*1024**3, 'Archive supérieure à 12 Gio')
                    f.write(block)
            if name.suffix.lower() in import_lossless.FORMATS:
                converted=convert_source(target,folder,reports,reports_save)
                # The extracted native file is temporary. Keep the original archive intact.
                target.unlink()
                target=converted
    check_archive_roots(roots)


def materialize_zip(src, folder, expected, save):
    """Promote a verified copy only after successful preparation."""
    dest=src.with_suffix('')
    require(stamp(src)==expected and not dest.name.startswith('.') and not dest.exists()
            and not dest.is_symlink(),'Entrée modifiée ou dossier déjà présent. ZIP conservé.')
    from organize import rename
    rename(folder,dest)
    for d in (dest,INBOX):
        fd=os.open(d,os.O_RDONLY|os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    extracted=stamp(dest)
    # No fallible queue write after removing the original. If the final
    # check or unlink fails, keep the complete folder and report both copies.
    save(name=dest.name,stamp=extracted,zipStamp=extracted,fromZip=src.name,zipRemoved=True)
    try:
        require(stamp(src)==expected and stamp(dest)==extracted,
                'Archive ou extraction modifiée pendant le contrôle, ZIP conservé.')
        src.unlink()
    except Exception:
        save(zipRemoved=False)
        raise


def flacs(folder):
    return sorted(p for p in folder.iterdir() if not mac_sidecar(p) and p.suffix.lower()=='.flac')


def safe(text):
    name = re.sub(r'[\x00-\x1f/\\:*?"<>|]+','_',text).strip(' .')
    return name.encode()[:145].decode(errors='ignore') or 'Inconnu'


def folded(name):
    # Keep accents, punctuation and edition qualifiers distinct.
    return unicodedata.normalize('NFC', name).lower()


def folder_spellings(files):
    """Use one spelling per artist and album, independent of the selected batch."""
    from collections import defaultdict
    choices = defaultdict(lambda: defaultdict(set))
    identities = defaultdict(set)
    for f in files:
        parts = Path(f['rel']).parts
        if len(parts) < 3:
            continue
        artist, album = parts[:2]
        key = folded(artist)
        if key != folded(safe(f.get('artist') or '')):
            continue
        if f.get('artistId'):
            identities[key].add(f['artistId'])
        rank = 0 if f['root']=='library' else 1
        choices[key][rank,artist].add(album)
        title=safe(f.get('album') or '')
        preferred=title if rank and folded(album)==folded(title) else album
        choices[key,folded(album)][rank,preferred].add(artist)
    # First Jellyfin, then greatest number of albums, then stable lexical order.
    return {key:min(names,key=lambda k:(k[0],-len(names[k]),k[1]))[1]
            for key,names in choices.items()},identities


def canonical_folder(rel, spellings):
    choices, identities = spellings
    artist, album = rel.parts
    key = folded(artist)
    require(len(identities.get(key,()))<2, 'Artistes homonymes avec des identifiants MusicBrainz différents.')
    return Path(choices.get(key,artist))/choices.get((key,folded(album)),album)


def case_conflict(dest, source=None):
    if not dest.parent.is_dir():
        return False
    return any(p != source and p != dest and folded(p.name)==folded(dest.name)
               for p in dest.parent.iterdir())


FOLDER_LAYOUTS = ('album', 'year', 'prefix', 'artist_year', 'artist_prefix')


def album_folder(tracks, layout):
    """Shared by new imports and the maintenance preview."""
    require(layout in FOLDER_LAYOUTS, 'Classement inconnu.')
    values = {}
    for tags in tracks:
        artist = tags.get('albumartist') or tags.get('album artist') or tags.get('artist')
        album = tags.get('album')
        require(artist and album and artist[0].strip() and album[0].strip(), 'Artiste ou album absent des tags.')
        year = (tags.get('date') or tags.get('year') or [''])[0][:4]
        parts = (artist[0].strip(), album[0].strip(), year if layout != 'album' else '')
        key = tuple(map(folded,parts))
        values[key] = tuple(map(min,parts,values.get(key,parts)))
    require(len(values) == 1, 'Tags ou éditions incompatibles dans ce format.')
    artist, album, year = next(iter(values.values()))
    if layout != 'album':
        require(re.fullmatch('[0-9]{4}', year), 'Année de parution manquante. Corrige les dates ou choisis Artiste / Album dans Paramètres → Maintenance.')
        album = f'{album} ({year})' if layout in ('year', 'artist_year') else f'{year} - {album}'
        if layout in ('artist_year', 'artist_prefix'):
            album = f'{artist} - {album}'
    return Path(safe(artist)) / safe(album)


def label(tags):
    artist = safe(value(tags,'albumartist') or value(tags,'artist'))
    year = value(tags,'date')[:4]
    album = safe(value(tags,'album') + (f' ({year})' if year else ''))
    return artist, album


def edition_title(title, note):
    """Preserve the MusicBrainz release wording, without doubling an existing suffix."""
    note = ' '.join(note.split())
    if not note:
        return title
    if note.startswith('(') and note.endswith(')') and note.count('(')==1:
        note = note[1:-1].strip()
    if not note:
        return title
    if note.casefold()=='remastered':
        note='Remastered'
    def norm(text):
        return ' '.join(unicodedata.normalize('NFKC',text).casefold().split())
    existing=norm(title)
    key=norm(note)
    if any(fragment in existing for fragment in ('('+key+')','['+key+']')):
        return title
    if existing==key or existing.endswith(' '+key):
        return title
    if key=='remastered' and re.search(r'[(\[][^)\]]*\bremaster(?:ed)?\b[^)\]]*[)\]]',existing):
        return title
    return f'{title} ({note})'


def apply_edition(paths, release, report):
    # Only update the disposable FLAC copies, after Beets has scored the original tags.
    info=json.loads(report.read_text()) if report.exists() else {}
    if info.get('release')==release:
        note=info.get('edition','')
    else:
        notes={value(FLAC(p),'musicbrainz_albumcomment') for p in paths}-{''}
        require(len(notes)<=1,'Mentions de parution contradictoires dans les FLAC')
        note=next(iter(notes),'')
    if not note:
        return
    for p in paths:
        tags=FLAC(p)
        original=value(tags,'album')
        revised=edition_title(original,note)
        if original!=revised:
            tags['album']=revised
            tags.save()


def musicbrainz_enabled():
    import module_policy
    return module_policy.enabled('musicbrainz')


def require_musicbrainz():
    require(musicbrainz_enabled(),
            'MusicBrainz désactivé. Active le module pour identifier ou vérifier cette édition.')


def acoustid_mode():
    import module_policy
    return MODE if MODE!='off' and musicbrainz_enabled() and module_policy.enabled('acoustid') else 'off'


def beet_import(src,tmp,dest,choice):
    require_musicbrainz()
    mode=acoustid_mode()
    # Quiet Beets skips weak matches. Retry only when no album was selected.
    modes=[True] if mode=='always' else [False,True] if mode=='fallback' and not choice else [False]
    for chroma in modes:
        _attempt(src,tmp,dest,choice,chroma)
        report=tmp/'distance.json'
        if chroma and not choice and report.exists():
            result=json.loads(report.read_text())
            hits=result.get('acoustic',{})
            if result.get('distance',1)>.02:
                require(hits and len(hits)==len(result['trackTags']) and all(hits.values()),
                        'Métadonnées incertaines et identification acoustique incomplète. Choisis une édition.')
        if any(dest.rglob('*.flac')) or any(dest.rglob('*.opus')) or (tmp/'distance.json').exists():
            break


_retag_progress=ContextVar('retag_progress',default=None)


@contextmanager
def retag_lookup(progress):
    # Keep concurrent imports independent, including their cover art policy.
    token=_retag_progress.set(progress)
    try:
        yield
    finally:
        _retag_progress.reset(token)


def _track_beets(command,tmp,dest,progress,count,chroma):
    # mpscore writes the report at import_task_apply, before Beets copies the files.
    progress('Identification MusicBrainz et AcoustID' if chroma else 'Identification MusicBrainz avec Beets')
    report=tmp/'distance.json'
    last=-1
    with ThreadPoolExecutor(max_workers=1) as pool:
        task=pool.submit(run,command)
        while not wait([task],timeout=.35).done:
            if report.is_file():
                written=sum(p.suffix.lower() in ('.flac','.opus') for p in dest.iterdir())
                if written!=last:
                    progress(f'Écriture des copies Beets · {written} / {count}')
                    last=written
        task.result()


def _attempt(src,tmp,dest,choice,chroma):
    cfg = yaml.safe_load(Path('/app/beets.yaml').read_text())
    progress=_retag_progress.get()
    if progress is not None:
        # Retagging keeps the original artwork. Never query external art providers here.
        cfg['plugins']=' '.join(p for p in cfg['plugins'].split() if p!='fetchart')
        cfg.pop('fetchart',None)
    if chroma:
        cfg['plugins'] += ' chroma'
        cfg['chroma'] = {'auto':True}
        cfg['match']['strong_rec_thresh'] = 0.25
    cfg['plugins'] += ' mpscore'
    cfg['mpscore'] = {'report':str(tmp/'distance.json')}
    options = []
    if choice:
        options = ['-S', str(uuid.UUID(choice))]
        cfg['match']['strong_rec_thresh'] = 0.25
    config = tmp/'config.yaml'
    config.write_text(yaml.safe_dump(cfg))
    require_musicbrainz()
    if chroma:
        require(acoustid_mode()!='off','AcoustID désactivé. Relance l’analyse sans identification acoustique.')
    command=['beet','-c',config,'-l',tmp/('chroma.db' if chroma else 'beets.db'),'-d',dest,'import','-q',*options,src]
    if progress is None:
        run(command)
    else:
        _track_beets(command,tmp,dest,progress,sum(1 for _ in src.iterdir()),chroma)


def identify(src, tmp, files, choice=None, *, multidisc=False):
    dest = tmp/'tags'
    dest.mkdir()
    def tagged(p):
        a=FLAC(p)
        return all(value(a,k) for k in (MB,'musicbrainz_trackid','artist','album','title','tracknumber')) and (value(a,'tracktotal') or value(a,'totaltracks'))
    if acoustid_mode()!='always' and not choice and all(tagged(p) for p in files):
        for i,p in enumerate(files):
            shutil.copyfile(p,dest/f'{i}.flac')
    else:
        beet_import(src,tmp,dest,choice)
        if not flacs(dest):
            raise ValueError('Beets n’a retenu aucune édition. Vérifie les tags, la connexion à MusicBrainz ou indique une édition précise.')
    progress=_retag_progress.get()
    if progress is not None:
        progress('Vérification des flux et pochettes FLAC')
    release = verify(files,dest,multidisc=True) if multidisc else verify(files,dest)
    require(str(uuid.UUID(release)) == release.lower(),'Identifiant MusicBrainz incorrect')
    if choice:
        require(release.lower()==choice,'L’édition obtenue diffère de la sélection')
    apply_edition(flacs(dest),release,tmp/"distance.json")
    return dest, release


def art(src, tagged, first):
    candidates = [p for d in (src,tagged) for p in d.iterdir()
                  if p.stem.lower() in ('cover','folder','front') and p.suffix.lower() in ('.jpg','.jpeg','.png')]
    pictures=list(first.pictures)
    if pictures and metadata_tags.policy['META_COVER']=='keep':
        return best_picture(pictures)
    for file in sorted(set(candidates)):
        require(not file.is_symlink() and file.is_file(),'Pochette externe invalide')
        require(file.stat().st_size < 12*1024**2,'Pochette trop volumineuse')
        with Image.open(file) as im:
            require(im.format in ('JPEG','PNG'),'Pochette illisible')
            pic = Picture()
            pic.type, pic.mime, pic.data = 3, Image.MIME[im.format], file.read_bytes()
            pic.width, pic.height = im.size
            im.verify()
            pictures.append(pic)
    return best_picture(pictures)


def check_opus(p, ref):
    op = OggOpus(p)
    verify_opus(op,bool(ref.pictures))
    require(value(op,'originalyear')==value(ref,'originalyear'),'Année originale différente')
    require(abs(op.info.length-ref.info.length)<0.15 and op.info.channels==ref.info.channels,
            'Durée ou canaux incorrects')
    for key in (MB,'musicbrainz_trackid','title','album','artist'):
        require(value(op,key)==value(ref,key),f'Tag différent : {key}')
    for scope in ('track','album'):
        require(re.fullmatch(r'[+-]?\d+(\.\d+)? dB',value(op,'replaygain_'+scope+'_gain'),re.I),
                'ReplayGain absent ou invalide')
    run(['ffmpeg','-nostdin','-v','error','-xerror','-i',p,'-map','0:a:0','-f','null','-'])


def synced_lyrics(folder, files):
    # Match the source basename, then follow the audio through Beets renaming.
    lyrics = {}
    tracks = {p.stem:p for p in files}
    for path in folder.iterdir():
        if mac_sidecar(path) or path.suffix.lower()!='.lrc' or path.stem not in tracks or path.stat().st_size>1024**2:
            continue
        try:
            text=path.read_text(encoding='utf-8-sig').strip()
        except UnicodeDecodeError:
            continue
        if text and chr(0) not in text:
            lyrics[audio_key(tracks[path.stem])]=text
    return lyrics


def source_layout(files):
    from catalog import layout_issue
    # Keep only comments in memory, not all embedded album artwork.
    sources=[(p,FLAC(p).tags or {}) for p in files]
    if all(v.strip().lstrip('0')=='1' for _,a in sources
           for key in ('discnumber','disctotal','totaldiscs') for v in a.get(key,[])):
        return {}
    rows={}
    for path,a in sources:
        def number(*keys):
            values={v.strip() for k in keys for v in a.get(k,[])}
            require(values and all(v.isdecimal() for v in values) and len(set(map(int,values)))==1,
                    f'{path.name} · {keys[0].upper()} absent ou ambigu')
            return int(next(iter(values)))
        for field in (MB,'musicbrainz_trackid','musicbrainz_releasetrackid'):
            require(len(set(a.get(field,[])))<=1,f'{path.name} · {field} ambigu')
        key=audio_key(path)
        require(key not in rows,f'Flux audio en double · {path.name}')
        rows[key]=dict(disc=number('discnumber'),n=number('tracknumber'),
                       discs=number('disctotal','totaldiscs'),total=number('tracktotal','totaltracks'),
                       recording=value(a,'musicbrainz_trackid'))
    issue=layout_issue(list(rows.values()))
    require(not issue,issue)
    return rows


def continuous_layout(files, paths):
    """Match a flat 1..N source to the disc breaks proposed by Beets, by audio."""
    from collections import Counter
    counts=Counter(position(FLAC(p))[0] for p in paths)
    if len(counts)<2:
        return {}, ''
    ordered={}
    totals=set()
    for path in files:
        a=FLAC(path)
        numbers=a.get('tracknumber',[])
        match=re.fullmatch(r'([0-9]+)(?:/([0-9]+))?',numbers[0].strip()) if len(numbers)==1 else None
        require(match and 1<=int(match[1])<=len(files),
                f'{path.name} · numérotation continue de 1 à {len(files)} requise pour répartir les disques.')
        n=int(match[1])
        require(n not in ordered,f'Piste {n} en double. Vérifie les numéros de disque.')
        if match[2]:
            totals.add(int(match[2]))
        for field in ('tracktotal','totaltracks'):
            for total in a.get(field,[]):
                require(total.strip().isdecimal(),f'{path.name} · total ambigu')
                totals.add(int(total))
        for field in (MB,'musicbrainz_trackid','musicbrainz_releasetrackid'):
            require(len(set(a.get(field,[])))<=1,f'{path.name} · {field} ambigu')
        ordered[n]=(audio_key(path),value(a,'musicbrainz_trackid'))
    layout={}
    for i,p in enumerate(paths,1):
        key,recording=ordered[i]
        d,n=position(FLAC(p))
        require(key==audio_key(p) and key not in layout,
                f'Ordre incompatible · piste source {i} attendue en {d}-{n:02}. Vérifie les titres et les numéros.')
        layout[key]=dict(disc=d,n=n,discs=len(counts),total=counts[d],recording=recording)
    split=' + '.join(str(counts[d]) for d in sorted(counts))
    note=f'Numérotation continue répartie sur {len(counts)} disques ({split}).'
    if totals and totals!={len(files)}:
        note+=' Totaux indiqués dans les tags ('+', '.join(map(str,sorted(totals)))+f') différents des {len(files)} pistes reçues.'
    return layout,note


def check_release(paths,layout,release):
    from maintenance import track_index
    from editions import remote
    rows=list(layout.values())
    for i,path in enumerate(paths,1):
        a=FLAC(path)
        row=layout[audio_key(path)]
        require(track_index(a,row,rows)==i,'Ordre des pistes Beets incohérent')
        require(not row['recording'] or row['recording']==value(a,'musicbrainz_trackid'),
                f'Enregistrement modifié · disque {row["disc"]}, piste {row["n"]}')
    from requests import RequestException
    try:
        data=remote('/'+release,inc='recordings')
    except RequestException as exc:
        raise ValueError('Édition multidisque impossible à vérifier sur MusicBrainz. Relance l’analyse.') from exc
    media=data.get('media',[])
    require(data.get('id')==release and len(media)==rows[0]['discs'],
            'Édition MusicBrainz ou nombre de disques différent')
    expected={}
    for medium in media:
        d=medium['position']
        tracks=medium.get('tracks',[])
        require(tracks and medium.get('track-count',len(tracks))==len(tracks)
                and len(tracks)==sum(r['disc']==d for r in rows),
                f'MusicBrainz · total différent sur le disque {d}')
        for track in tracks:
            pos=d,track['position']
            require(pos not in expected,'Position MusicBrainz en double')
            expected[pos]=track
    for path in paths:
        a=FLAC(path)
        d,n=position(a)
        track=expected.get((d,n),{})
        require(track.get('recording',{}).get('id')==value(a,'musicbrainz_trackid') and
                (not value(a,'musicbrainz_releasetrackid') or
                 track.get('id')==value(a,'musicbrainz_releasetrackid')),
                f'MusicBrainz · enregistrement différent ou absent en {d}-{n:02}')


def position(a):
    return int(value(a,'discnumber') or 1),int(value(a,'tracknumber'))


def source_hint(path):
    tags=FLAC(path)
    return dict(artist=(value(tags,'albumartist') or value(tags,'artist'))[:180],
                album=value(tags,'album')[:180],date=value(tags,'date')[:10])


def prepare(job, save):
    import duplicates
    import import_review
    import preferences
    folder_layout=preferences.values()['FOLDER_LAYOUT']
    offline=not musicbrainz_enabled()
    no_chroma=MODE=='always' and acoustid_mode()=='off'
    paused=TARGET=='lidarr' and not lidarr.enabled()
    degraded=offline or no_chroma or paused
    previous_path=job.get('plannedPath')
    src = job_source(job)
    require(stamp(src)==job['stamp'],'Source modifiée, nouvelle analyse nécessaire')
    work = bulk()/'work'/job['id']
    work.parent.mkdir(parents=True,exist_ok=True)
    recover(work)
    resume=job.get('resumeCheck')
    save(phase='Contrôle des copies précédentes',progress=1,reused=None,resumeCheck=None,earlyMatches=[])
    import delivery
    from delivery_profiles import Profile
    spec=Profile.from_settings(dict(preferences.values(),OPUS_KBPS=KBPS)).describe()
    ext=spec['format']
    require(TARGET=='direct' or ext=='opus','Lidarr attend une copie Opus')
    cache=reusable(work,job,spec['kbps']) if job.get('delivery','opus')==ext else {}
    with ExitStack() as stack, tempfile.TemporaryDirectory(dir=bulk()) as temp:
        tmp = Path(temp)
        stage=tmp/'next'
        lossless, lossy = stage/'flac', stage/'opus'
        lossless.mkdir(parents=True)
        lossy.mkdir()
        reused=0
        converted=[]
        discs,entries=import_tasks.inspect(src) if src.is_file() and src.suffix.lower()=='.zip' else ({},{})
        save(phase='Contrôle des sources' if src.is_dir() or src.suffix.lower() in AUDIO_INPUTS
             else 'Extraction '+src.suffix[1:].upper(), progress=4,converted=[])
        materialize=(DELETE_ZIP and not degraded and not job.get('mapping') and not discs and src.is_file()
                     and src.suffix.lower()=='.zip' and os.access(INBOX,os.W_OK) and
                     not any(Path(k).suffix.lower() in import_lossless.FORMATS for k in entries))
        if materialize:
            require(not src.with_suffix('').exists(),'Dossier de destination déjà présent. ZIP conservé.')
            stage_dir=stack.enter_context(tempfile.TemporaryDirectory(prefix='.extract-',dir=INBOX))
            folder=Path(stage_dir)/'source'
            folder.mkdir()
            _,zip_plan=extract_zip(src,folder,{},durable=True)
            require(not any(Path(k).suffix.lower() in import_lossless.FORMATS for k in zip_plan),
                    'ZIP modifié, conservation requise.')
            snapshot(folder)
            for track in flacs(folder):
                run(['flac','-t','--silent',track])
        else:
            folder=source_folder(src,tmp/'extrait',discs,converted,save)
        if converted:
            save(converted=converted)
        files = flacs(folder)
        require(files,'Aucun FLAC dans ce dossier')
        save(phase='Analyse des tags et de l’édition',progress=8,count=len(files),discNotice='',
             sourceHint=source_hint(files[0]),suggestedRelease=None)
        save(titles=[value(FLAC(f),'title') or f.stem for f in files],comparison=None,
             comparisonWarning='',preview=False,release=None,artist=None,album=None,encoded=0,cover=False)
        if job.get('mapping'):
            import import_mapping
            tagged,release,layout,notice=import_mapping.prepare(files,tmp,job)
        else:
            layout=source_layout(files)
            # A flat album must prove its global order before accepting multiple discs.
            try:
                tagged,release=identify(folder,tmp,files,job.get('choice'),multidisc=True)
            except ValueError:
                # A weak Beets match is a suggestion, never a validated release.
                report=tmp/'distance.json'
                if report.is_file() and not job.get('choice'):
                    try:
                        suggestion=str(uuid.UUID(str(json.loads(report.read_text())['release'])))
                    except (ValueError,TypeError,KeyError):
                        pass
                    else:
                        save(suggestedRelease=suggestion)
                raise
            notice=''
        report=tmp/'distance.json'
        metadata=json.loads(report.read_text()) if report.exists() else {}
        require(not metadata or metadata.get('release')==release,'Édition des tags incohérente')
        lyrics=synced_lyrics(folder,files)
        paths = sorted(flacs(tagged), key=lambda p:position(FLAC(p)))
        if not layout and not notice:
            layout,notice=continuous_layout(files,paths)
        originals={audio_key(f):f for f in files} if metadata else {}
        for i,path in enumerate(paths,1):
            ref=FLAC(path)
            if metadata:
                original=FLAC(originals[audio_key(path)])
                fields=retag_fields(original,ref,metadata.get('albumTags',{}),metadata.get('trackTags',{}).get(str(i),{}))
            else:
                original=ref
                fields=clean_tags(ref)
            if lyrics and 'SYNCEDLYRICS' not in fields:
                text=lyrics.get(audio_key(path))
                if text and fields.get('LYRICS')!=[text]:
                    fields['SYNCEDLYRICS']=[text]
            fields.update(playback(original))
            ref.tags.clear()
            for key,values in fields.items():
                ref[key]=values
            ref.save()
        if layout:
            check_release(paths,layout,release)
        save(discNotice=notice)
        first = FLAC(paths[0])
        relative=album_folder((FLAC(path) for path in paths),folder_layout)
        import library_ui
        relative=canonical_folder(relative,folder_spellings(library_ui.data['files'].values()))
        artist,album=relative.parts
        selected_folder=duplicates.destination(dict(job,artist=artist,album=album,release=release))
        planned=str(Path(artist)/selected_folder)
        pic = art(folder,tagged,first)
        comparison_data=comparison(files,paths,release,tmp/'distance.json')
        preview=thumbnail(STATE,job['id'],pic)
        save(comparison=comparison_data,preview=preview,artist=artist,album=album,release=release,titles=[value(FLAC(p),'title') for p in paths],
             cover=bool(pic),discCount=len({position(FLAC(p))[0] for p in paths}))
        if TARGET=='direct' and preferences.values()['DUPLICATES']=='ask':
            if import_review.pause(job,save,tagged,planned,resume):
                return
        for i,p in enumerate(paths,1):
            previous=cache.get(audio_key(p)) if cache else None
            action='Mise à jour des tags' if previous else 'Encodage'
            save(phase=f'{action} · piste {i} sur {len(paths)}',progress=12+int(70*(i-1)/len(paths)))
            tag = FLAC(p)
            require(value(tag,'album')==value(first,'album') and tag.info.channels in (1,2),
                    'Albums distincts ou audio multicanal')
            d,n=position(tag)
            prefix=f'{d}-{n:02}' if layout else f'{i:02}'
            name = prefix+' - '+safe(value(tag,'title'))
            master = lossless/(name+'.flac')
            shutil.copyfile(p,master)
            ref = FLAC(master)
            pictures=delivery_pictures(ref.pictures,pic)
            if pictures!=ref.pictures:
                ref.clear_pictures()
                for picture in pictures:
                    ref.add_picture(picture)
                ref.save()
            dest = lossy/(name+'.'+ext)
            delivery.encode(master,dest,spec,previous)
            if previous:
                reused+=1
        save(phase='ReplayGain et vérification audio',progress=85)
        run(['rsgain','easy',lossy])
        result = {}
        for p in sorted(lossless.iterdir()):
            op = lossy/(p.stem+'.'+ext)
            delivery.verify(op,p)
            result[p.name] = digest(p)
            result[op.name] = digest(op)
        require(stamp(src)==job['stamp'],'Entrée modifiée pendant la conversion')
        automatic=AUTO and not job.get('bulk') and not degraded and not converted and not notice and not resume and not metadata.get('chroma') and not job.get('choice')
        changed=bool(previous_path and previous_path!=planned)
        phase='Nouvelle destination à valider' if changed else 'Édition à valider'
        if offline:
            phase+=' · MusicBrainz désactivé, tags locaux uniquement'
        elif no_chroma:
            phase+=' · AcoustID désactivé, sans identification acoustique'
        if paused:
            phase+=' · Lidarr désactivé, publication suspendue'
        commit(work,stage,save,reused=reused,kbps=spec['kbps'],delivery=ext,folderLayout=folder_layout,
             publishedFolder=selected_folder,plannedPath=planned,
             status='queued_publish' if automatic and not changed else 'review',
             phase=phase,progress=95,
             hashes=result,original=sum(p.stat().st_size for p in lossless.iterdir()),
             encoded=sum(p.stat().st_size for p in lossy.iterdir()))
        if materialize:
            import_tasks.verify(folder,zip_plan)
            materialize_zip(src,folder,job['stamp'],save)


def matches(folder,job,ext):
    expected = {k:v for k,v in job['hashes'].items() if k.endswith('.'+ext)}
    return (not folder.is_symlink() and folder.is_dir() and len(expected)==job['count']
            and {p.name for p in folder.iterdir() if not mac_sidecar(p) and p.suffix.lower()=='.'+ext}==set(expected)
            and all(not (folder/k).is_symlink() and digest(folder/k)==h for k,h in expected.items()))


@contextmanager
def stage_album(base, rel, job, ext):
    """Prepare on the destination volume. Keep existing verified copies intact."""
    dest = base/rel
    require(not base.is_symlink() and not dest.parent.is_symlink() and not dest.is_symlink(), 'Lien symbolique refusé')
    require(not case_conflict(dest), 'Une autre casse de ce dossier existe. Relance le rangement.')
    if not dest.parent.exists():
        require(not case_conflict(dest.parent), 'La casse du dossier artiste a changé. Vérifie le rangement.')
    dest.parent.mkdir(exist_ok=True)
    if dest.exists():
        require(matches(dest,job,ext),f'Album déjà présent ou différent dans {base}, aucun remplacement')
        yield None,dest
        return
    tmp = Path(tempfile.mkdtemp(prefix='.suprabox-',dir=base))
    try:
        # Keep the setgid bit inherited from the export directory for Lidarr.
        tmp.chmod(0o2775 if base==EXPORT else 0o755)
        for p in (bulk()/'work'/job['id']/('opus' if ext=='mp3' else ext)).iterdir():
            shutil.copyfile(p,tmp/p.name)
            (tmp/p.name).chmod(0o664)
        require(matches(tmp,job,ext),'Copie incomplète')
        yield tmp,dest
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)


def place(base, rel, job, ext):
    from organize import rename
    with stage_album(base,rel,job,ext) as (tmp,dest):
        if tmp:
            rename(tmp,dest)
        return dest


def publish_pair(rel,job,save):
    from organize import rename
    with stage_album(ARCHIVE,rel,job,'flac') as (lossless,master), \
         stage_album(LIBRARY,rel,job,job.get('delivery','opus')) as (lossy,dest):
        save(phase='Publication des fichiers audio',progress=98)
        if lossless:
            rename(lossless,master)
        try:
            if lossy:
                rename(lossy,dest)
        except OSError:
            # Only withdraw our own new, unchanged directory on a late collision.
            if lossless and matches(master,job,'flac') and set(master.iterdir())=={
                    master/k for k in job['hashes'] if k.endswith('.flac')}:
                rename(master,lossless)
            raise
        return master,dest


def send_lidarr(job,save):
    lidarr.require_enabled()
    dest = place(EXPORT,Path(job['release']),job,'opus')
    require(secret_store.option('LIDARR_API_KEY'),'Clé Lidarr absente')
    files = lidarr.snapshot(dest)
    root = Path('/downloads/ready')/dest.name
    body = lidarr.plan(root,{str(root/Path(k).name):v for k,v in files.items()})
    release = body['files'][0]['albumReleaseId']
    album = body['files'][0]['albumId']
    info = lidarr.api('album/'+str(album))
    require(any(r['id']==release and r.get('foreignReleaseId')==job['release'] for r in info['releases']),
            'Édition Lidarr différente de MusicBrainz')
    require(matches(dest,job,'opus'),'Export modifié')
    lidarr.require_enabled()
    save(submitted=True,phase='Import Lidarr demandé')
    cmd = lidarr.api('command',data=body)['id']
    save(command=cmd)
    for _ in range(90):
        status = lidarr.api('command/'+str(cmd))['status']
        if status=='completed':
            tracks = lidarr.tracks(release)
            require(len(tracks)==job['count'] and all(t.get('trackFileId') for t in tracks),
                    'Import partiel, contrôler Lidarr')
            actual = []
            for t in tracks:
                path = Path(lidarr.api('trackfile/'+str(t['trackFileId']))['path'])
                file = LIBRARY / path.relative_to('/music')
                require(file.resolve().is_relative_to(LIBRARY),'Chemin inattendu')
                actual.append(digest(file))
            require(sorted(actual)==sorted(v for k,v in job['hashes'].items() if k.endswith('.opus')),
                    'Fichiers modifiés par Lidarr, vérifier le retag')
            return
        require(status in ('queued','started'),'Commande Lidarr à vérifier')
        time.sleep(5)
    raise ValueError('Délai dépassé, vérifier la commande Lidarr')


def clean_extracted(src, master, job):
    """Only retire the unchanged, flat extraction, never unrelated inbox files."""
    import discarded
    if not (job.get('zipRemoved') and job.get('fromZip') and
            Path(job['fromZip']).with_suffix('').name==src.name and
            job.get('zipStamp')==job['stamp'] and not src.is_mount()):
        return False
    require(stamp(src)==job['stamp'],'Extraction modifiée')
    # Sidecars are outside the verified source manifest. Never delete or archive them.
    if any(mac_sidecar(p) for p in src.iterdir()):
        return False
    extras=[p for p in src.iterdir() if p.suffix.lower() in ('.jpg','.jpeg','.png','.lrc')]
    if extras:
        embedded={hashlib.sha256(pic.data).hexdigest()
                  for f in flacs(master) for pic in FLAC(f).pictures}
        for extra in extras:
            checksum=digest(extra)
            if extra.suffix.lower()!='.lrc' and checksum in embedded:
                continue
            # Retain original lyrics and alternate artwork without overwriting.
            target=master/extra.name
            if not os.path.lexists(target):
                with tempfile.NamedTemporaryFile(dir=master) as tmp:
                    with extra.open('rb') as reader:
                        shutil.copyfileobj(reader,tmp)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    os.chmod(tmp.name,0o644)
                    os.link(tmp.name,target)
            require(not target.is_symlink() and target.is_file() and digest(target)==checksum,
                    'Fichier annexe différent ou non vérifié, entrée conservée')
    require(matches(master,job,'flac'),'Archive modifiée, entrée conservée')
    discarded.remove(src,job)
    return True


def retire_disc_zip(src, master, job):
    import discarded
    from checks import audio_sig
    require(stamp(src)==job['stamp'] and not src.is_mount(),'ZIP modifié')
    discs=zip_discs(src)
    if not discs:
        return False
    with tempfile.TemporaryDirectory(dir=bulk()) as folder:
        unpack(src,Path(folder),discs)
        originals=flacs(Path(folder))
        require(len(originals)==job['count'] and
                sorted(audio_sig(p)[0] for p in originals)==sorted(audio_sig(p)[0] for p in flacs(master)),
                'Flux FLAC différents')
    require(matches(master,job,'flac') and stamp(src)==job['stamp'],'Archive ou ZIP modifié')
    discarded.move_to_trash(src,dict(job,publishedZip=True))
    return True


def publication_path(job):
    # Preparations from older releases already contain the original folder label.
    parts=(job['artist'],job.get('publishedFolder') or job['album'])
    require(all(p and p not in ('.','..') and Path(p).name==p for p in parts),
            'Chemin de publication invalide.')
    rel=Path(*parts)
    require(job.get('plannedPath',str(rel))==str(rel),'Destination modifiée. Relance l’analyse.')
    return rel


def publication_writable():
    if TARGET=='lidarr' and not lidarr.enabled():
        return False
    return all(path.is_dir() and os.access(path, os.W_OK | os.X_OK)
               for path in (ARCHIVE, LIBRARY if TARGET=='direct' else EXPORT))


def publish(job,save):
    if TARGET=='lidarr':
        lidarr.require_enabled()
    require(publication_writable(),'Vérifie les droits d’écriture sur l’archive FLAC et la destination audio.')
    require(job.get('target',TARGET)==TARGET,'Destination modifiée, nouvelle analyse nécessaire')
    src = job_source(job)
    require(stamp(src)==job['stamp'],'Entrée modifiée, publication interrompue')
    rel = publication_path(job)
    save(phase='Archivage des FLAC',progress=96)
    if TARGET=='direct':
        master,dest = publish_pair(rel,job,save)
        require(matches(dest,job,job.get('delivery','opus')),'Vérifier la bibliothèque')
    else:
        master = place(ARCHIVE,rel,job,'flac')
        save(phase='Publication des fichiers audio',progress=98)
        send_lidarr(job,save)
    require(matches(master,job,'flac'),'Vérifier les archives')
    note = 'Entrée conservée'
    if CLEAN and not job.get('bulk') and not job.get('converted') and DELETE_ZIP and TARGET=='direct' and src.is_file() and src.suffix.lower()=='.zip':
        save(phase='Vérification du ZIP avant mise en corbeille',progress=99)
        try:
            if retire_disc_zip(src,master,job):
                note='ZIP multidisque envoyé à la corbeille'
        except Exception as exc:
            note='Nettoyage du ZIP à vérifier · '+str(exc)[:180]
    if CLEAN and not job.get('bulk') and not job.get('converted') and src.is_dir() and stamp(src)==job['stamp'] and len(flacs(src))==job['count']:
        # Check the audio itself before removing any working files.
        from checks import audio_sig
        originals = flacs(src)
        require(sorted(audio_sig(p)[0] for p in originals)==sorted(audio_sig(p)[0] for p in flacs(master)),
                'Les flux sources ont changé')
        require(stamp(src)==job['stamp'],'Source modifiée')
        require(all(p.parent == src and not p.is_symlink() for p in originals),'Entrée inattendue')
        if clean_extracted(src,master,job):
            note = 'Dossier extrait du ZIP retiré'
        else:
            for p in originals:
                p.unlink()
            if not any(src.iterdir()):
                src.rmdir()
            note = 'FLAC de travail retirés'
    shutil.rmtree(bulk()/'work'/job['id'])
    save(status='done',phase='Publié · '+note,progress=100)


def enrich(job):
    # Recreate a missing report from v1.1 without altering any validated copy.
    src=job_source(job)
    require(stamp(src)==job['stamp'],'Le dossier source a changé')
    work=bulk()/'work'/job['id']/'flac'
    require(matches(work,job,'flac'),'Copies préparées indisponibles')
    paths=flacs(work)
    pic=art(work,work,FLAC(paths[0]))
    preview=thumbnail(STATE,job['id'],pic)
    with tempfile.TemporaryDirectory(dir=bulk()) as temp:
        tmp=Path(temp)
        folder=source_folder(src,tmp/'extrait')
        sources=flacs(folder)
        reference=None
        report=tmp/'distance.json'
        warning=''
        if job.get('choice') or not all(value(FLAC(p),MB) for p in sources):
            try:
                tagged,_=identify(folder,tmp,sources,job['release'],multidisc=bool(job.get('discNotice') or source_layout(sources)))
                reference=flacs(tagged)
            except Exception:
                warning='Score indisponible pour cette édition. Les copies préparées restent intactes.'
                report=tmp/'unavailable'
        result=comparison(sources,paths,job['release'],report,reference)
        require(stamp(src)==job['stamp'],'Le dossier source a changé')
        return dict(comparison=result,preview=preview,comparisonWarning=warning)
