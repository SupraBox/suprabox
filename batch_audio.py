"""Generate verified Opus proposals. Only the private work directory is writable here."""
import threading
import subprocess
from array import array
import base64
import hashlib
import io
import json
from functools import lru_cache
import shutil
from PIL import Image
from mutagen.flac import FLAC,Picture
from mutagen.oggopus import OggOpus
import acoustic
import catalog
import maintenance
import pipeline as m
import tags
from tags import clean_tags, opus_cover, GAIN

mb_lock=threading.Lock()
ALIGN_OPS={'harmonize','numbering'}
OPS=ALIGN_OPS|{'gain','clean','year','cover','encode','musicbrainz'}
PROFILE='opus-vbr-10-48k-v1'
ART={'metadata_block_picture','coverart','coverartmime'}


def stream(path):
    """Count audio packet bytes only. Ignore OpusHead, comments and Ogg framing."""
    digest=hashlib.sha256()
    size=packet=0
    serial=None
    gain=0
    with path.open('rb') as f:
        while head:=f.read(27):
            m.require(len(head)==27 and head[:4]==b'OggS','Page Ogg incorrecte')
            if serial is None:
                serial=head[14:18]
            m.require(serial==head[14:18],'Flux Ogg multiples')
            table=f.read(head[26])
            data=f.read(sum(table))
            m.require(len(table)==head[26] and len(data)==sum(table),'Page Ogg incomplète')
            if not packet:
                m.require(data.startswith(b'OpusHead') and len(data)>=19,'En-tête Opus incorrect')
                gain=int.from_bytes(data[16:18],'little',signed=True)
            offset=0
            for n in table:
                if packet>=2:
                    digest.update(data[offset:offset+n])
                    size+=n
                offset+=n
                packet+=n<255
    m.require(packet>2 and size,'Opus vide')
    return digest.hexdigest(),size,gain


def target(f,masters,confirmed=False):
    if not f['n'] or (not confirmed and (not f['release'] or not f['recording'])):
        return None
    candidates=[g for g in masters if (confirmed or (g['release']==f['release'] and g['recording']==f['recording']))
                and (g['disc'],g['n'])==(f['disc'],f['n'])]
    if len(candidates)!=1:
        return None
    g=candidates[0]
    if (g['channels']!=f['channels'] or g['channels'] not in (1,2) or
        abs(g['seconds']-f['seconds'])>2 or g['rate']<44100 or g['bits']<16 or
        (not confirmed and g['trackid'] and f['trackid'] and g['trackid']!=f['trackid'])):
        return None
    return g


def single_source(album,fid):
    """One exact position only. Never infer a different edition from a short match."""
    tracks=[f for f in album['files'] if f['root']=='library' and f['codec']=='Opus']
    masters=[f for f in album['files'] if f['root']=='archive' and f['codec']=='FLAC']
    pairs=[]
    if not album['exact'] and not album['match'] and len(masters)>len(tracks):
        pairs=maintenance.replacement_pairs(album)
        m.require(pairs,'Édition ou numérotation à vérifier.')
        masters=[src for src,_ in pairs]
    m.require(not album['match'] and (album['exact'] or pairs) and not catalog.layout_issue(tracks)
              and not catalog.layout_issue(masters) and len(masters)==len(tracks)
              and {catalog.position(f) for f in masters}=={catalog.position(f) for f in tracks},
              'Édition ou numérotation à vérifier.')
    selected=[f for f in tracks if f['id']==fid]
    m.require(len(selected)==1,'Opus introuvable.')
    opus=selected[0]
    source=next(f for f in masters if catalog.position(f)==catalog.position(opus))
    m.require(all(opus.get(k) and opus[k]==source.get(k) for k in ('recording','release','trackid'))
              and source['channels']==opus['channels'] and source['channels'] in (1,2)
              and source['bits']>=16 and source['rate']>=44100 and source['seconds']>=15 and opus['seconds']>=5
              and source['seconds']>=opus['seconds']-2,
              'Identifiants, canaux ou durées incompatibles.')
    return opus,source


def check_prefix(opus,source):
    # Short truncated copies cannot sustain a Chromaprint comparison. Require
    # matching decoded audio in three separate windows, away from both edges.
    duration=opus['seconds']
    samples=[]
    for f in (opus,source):
        raw=subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-i',catalog.checked(f),
            '-t',str(duration),'-map','0:a:0','-ac','1','-ar','4000','-f','s16le','-'],
            check=True,timeout=45,capture_output=True).stdout
        samples.append(array('h',raw))
    end=int((duration-.15)*4000)
    m.require(min(map(len,samples))>=end,'Extrait décodé incomplet.')
    width=(end-600)//3
    for i in range(3):
        start=600+i*width
        x,y=[a[start:start+width] for a in samples]
        def centered(v):
            mean=sum(v)/len(v)
            return [n-mean for n in v]
        x,y=centered(x),centered(y)
        energy=[sum(n*n for n in v) for v in (x,y)]
        m.require(min(energy)>width*32**2 and
                  sum(a*b for a,b in zip(x,y))>=.97*(energy[0]*energy[1])**.5,
                  'Extrait trop silencieux ou différent du début du FLAC.')
    return f"Début vérifié · {duration:.1f} s → {source['seconds']:.1f} s"


def check_single(opus,source):
    if opus['seconds']<15:
        return check_prefix(opus,source)
    vectors=[acoustic.load(acoustic.cache(acoustic.calculate(catalog.checked(f),f['codec'])))
             for f in (opus,source)]
    n=min(map(len,vectors))
    status,score=acoustic.compare(*(v[:n] for v in vectors))
    m.require(status=='ok' and score>=95,'Correspondance insuffisante sur la partie commune.')
    return f"Réencodage ciblé · {opus['seconds']:.1f} s → {source['seconds']:.1f} s · partie commune {score:g} %"


def profile(options):
    return catalog.key(json.dumps([sorted(options['ops']),options['threshold'],options.get('includeShort',False),m.KBPS,PROFILE,sorted(tags.policy.items())]))


def values(audio):
    return {k.lower():list(audio[k]) for k in audio.keys()}


def picture_fields(audio,source):
    pics=[Picture(base64.b64decode(x)) for x in audio.get('metadata_block_picture',[])]
    if not pics and audio.get('coverart'):
        pic=Picture()
        pic.type=3
        pic.data=base64.b64decode(audio['coverart'][0])
        pics=[pic]
    if source and (not pics or tags.policy['META_COVER']=='best'):
        masters=FLAC(catalog.checked(source)).pictures
        if masters:
            chosen=tags.best_picture(pics+masters)
            if chosen in masters and chosen not in pics:
                return [opus_cover([chosen])]
    if not pics:
        return None
    if len(pics)==1 and pics[0].type==3 and pics[0].mime=='image/jpeg':
        with Image.open(io.BytesIO(pics[0].data)) as im:
            if im.size==(1200,1200) and im.format=='JPEG' and im.quantization==jpeg_tables():
                return audio.get('metadata_block_picture') or [base64.b64encode(pics[0].write()).decode()]
    return [opus_cover(pics)]


@lru_cache(maxsize=1)
def jpeg_tables():
    buf=io.BytesIO()
    Image.new('RGB',(8,8)).save(buf,'JPEG',quality=90)
    return Image.open(buf).quantization


def metadata(audio,ops,source):
    old=values(audio)
    cleaned={k.lower():v for k,v in clean_tags(audio).items()}
    if 'clean' in ops:
        fields={**cleaned,**{k:v for k,v in old.items() if k in ART or k.startswith(('replaygain_','r128_'))}}
        if 'year' not in ops:
            fields.pop('originalyear',None)
            if 'originalyear' in old:
                fields['originalyear']=old['originalyear']
    else:
        fields=old.copy()
    if 'year' in ops and 'originalyear' in cleaned:
        fields['originalyear']=cleaned['originalyear']
    if 'cover' in ops:
        art=picture_fields(audio,source)
        if art:
            for k in ART:
                fields.pop(k,None)
            fields['metadata_block_picture']=art
    return fields


def differences(before,after):
    def show(k,v):
        if not v:
            return '—'
        if k in ART:
            if k=='metadata_block_picture':
                pic=Picture(base64.b64decode(v[0]))
                return f'{pic.mime} · {pic.width} × {pic.height} · {len(pic.data)//1000} ko'
            return 'Illustration intégrée'
        return ' · '.join(v)[:320]
    return {k:[show(k,before.get(k)),show(k,after.get(k))] for k in sorted(before.keys()|after.keys())
            if before.get(k)!=after.get(k)}


split_sources=catalog.split_sources


def harmonization(album):
    """Preflight from the index. Never treat acoustic approval as edition approval."""
    evidence=album.get('evidence') or {}
    same=not album.get('match') and album.get('exact') and (
        evidence.get('titleMismatches') or evidence.get('titleStyles') or evidence.get('album') is False)
    if not album.get('match') and evidence.get('titleMismatches') and not same:
        return 'blocked',album.get('issue') or 'Correspondance non vérifiée.'
    if not (album.get('match') or same) or album.get('audioConfirmed'):
        return 'blocked','Hors des éditions à confirmer.'
    if evidence.get('state')!='ok' or evidence.get('ok')!=album['flac'] or album['flac']!=album['opus']:
        return 'blocked','Pistes manquantes ou empreintes non concordantes.'
    masters=[f for f in album['files'] if f['root']=='archive' and f['codec']=='FLAC']
    tracks=[f for f in album['files'] if f['root']=='library' and f['codec']=='Opus']
    if any(catalog.layout_issue(side) or len({f.get('fp') for f in side})!=len(side) for side in (masters,tracks)):
        return 'blocked','Numérotation incomplète ou empreinte ambiguë.'
    if len({f['release'] for f in masters})!=1 or any(not f['release'] or not f['recording'] for f in masters):
        return 'blocked','Référence MusicBrainz FLAC incomplète.'
    if same:
        if (album.get('issue') or album.get('positionIssue') or len(masters)!=len(tracks)
                or len(masters)+len(tracks)!=len(album['files']) or not tracks
                or not all(f.get('fp') for f in masters+tracks)
                or not all(target(f,masters) for f in tracks)):
            return 'blocked',album.get('issue') or 'Correspondance non vérifiée.'
        return 'eligible',('Même édition · titres différents.' if evidence.get('titleMismatches') else 'Même édition · tags différents.')
    if set(map(catalog.position,masters))!=set(map(catalog.position,tracks)):
        if album.get('positionIssue') and album.get('audioVersion') and split_sources(album):
            return 'renumber','Renumérotation des Opus selon les disques FLAC.'
        return 'manual','Découpage différent · ordre, qualité ou correspondance unique à vérifier.'
    if not album.get('audioVersion'):
        return 'blocked',album.get('issue') or 'Correspondance non vérifiée.'
    return 'eligible','Toutes les pistes concordent par position.'


NUMBER_FIELDS={'tracknumber':'n','tracktotal':'total','discnumber':'disc','disctotal':'discs',
               'totaltracks':'total','totaldiscs':'discs'}


def numbered_fields(opus,source):
    fields=values(opus)
    for tag,key in NUMBER_FIELDS.items():
        if tag in ('totaltracks','totaldiscs') and tag not in fields:
            continue
        fields[tag]=[str(source[key])]
    return fields


def harmonized_fields(opus,source):
    ref=FLAC(catalog.checked(source))
    for field,expected in [('musicbrainz_albumid',source['release']),('musicbrainz_trackid',source['recording'])]:
        m.require(len(ref.get(field,[]))==1 and catalog.mbid(ref[field][0])==expected,'Référence FLAC ambiguë.')
    m.require(all(ref.get(k) and ref[k][0].strip() for k in ('artist','album','title')),'Tags FLAC incomplets.')
    fields=tags.retag_fields(opus,ref,{},tags.canonical(ref))
    fields.update(TRACKNUMBER=[str(source['n'])],TRACKTOTAL=[str(source['total'])],
                  DISCNUMBER=[str(source['disc'])],DISCTOTAL=[str(source['discs'])])
    return {**{k.lower():v for k,v in fields.items()},
            **{k:v for k,v in values(opus).items() if k in ART or k.startswith(('replaygain_','r128_'))}}


def simulate(album,options,work,ledger,progress):
    ops=set(options['ops'])
    tracks=[f for f in album['files'] if f['root']=='library' and f['codec']=='Opus']
    masters=[f for f in album['files'] if f['root']=='archive' and f['codec']=='FLAC']
    if not ops or (not tracks and options.get('organize')):
        return [],'Aucun Opus · rangement seul' if ops else ''
    m.require(tracks,'Aucun Opus')
    single=options.get('singleOpus')
    if single:
        m.require(ops=={'encode'} and not options.get('organize'),'Opération ciblée uniquement.')
        selected,master=single_source(album,single)
        maintenance.check_folders(tracks,'.opus')
        single_reason=check_single(selected,master)
    harmonize=bool(ALIGN_OPS & ops)
    numbering='numbering' in ops
    split={}
    if harmonize:
        m.require(len(ops)==1 and not options.get('organize'),'Harmonisation à simuler séparément.')
        status,reason=harmonization(album)
        if numbering and status=='eligible':
            return [],'Numérotation déjà identique.'
        if status=='renumber':
            split=split_sources(album)
            m.require(split,'Correspondances acoustiques à revérifier.')
        elif status!='eligible':
            return [],reason
        maintenance.check_folders(masters,'.flac')
        maintenance.check_folders(tracks,'.opus')
    out=work/'audio'
    out.mkdir()
    folder_files={catalog.checked(f) for f in tracks}
    complete=all(p in folder_files for directory in {p.parent for p in folder_files}
                 for p in directory.iterdir() if p.suffix.lower()=='.opus' and not p.name.startswith('.'))
    approved_split=album.get('audioConfirmed') and album.get('positionIssue')
    if approved_split:
        approved_sources=split_sources(album)
        m.require(approved_sources and catalog.approvals().get(album['id'])==album['audioVersion'],
                  'Confirmation audio périmée. Rouvre la fiche.')
    unsafe_multi=any(f['discs']>1 or f['disc']>1 for f in tracks+masters) and album['issue']
    rows=[]
    for i,f in enumerate(tracks):
        progress(f"Analyse {i+1}/{len(tracks)} · {f['title']}")
        path=catalog.checked(f)
        oldhash=m.digest(path)
        sig,size,header=stream(path)
        rate=size*8/OggOpus(path).info.length/1000
        confirmed=album.get('audioConfirmed',False)
        source=approved_sources[f['id']] if approved_split else target(f,masters,confirmed)
        if unsafe_multi or (album['match'] and not confirmed) or len([g for g in tracks if (g['disc'],g['n'])==(f['disc'],f['n'])])>1:
            source=None
        if harmonize:
            source=split.get(f['id']) if split else target(f,masters,bool(album.get('match')))
            m.require(source and acoustic.check(source,f)[0]=='ok','Correspondance audio à revérifier.')
        last=ledger.get(f['id'],{})
        previous=last.get('encoded') if last.get('audio')==sig else None
        reason=''
        if split:
            reason=f"Opus {f['disc']}-{f['n']:02} → FLAC {source['disc']}-{source['n']:02} · {source['title']}"
        encode=False
        if single:
            if f['id']==single:
                source=master
                encode=True
                reason=single_reason
            else:
                reason='Audio conservé · ReplayGain uniquement'
        elif 'encode' in ops:
            if rate>=m.KBPS and options['threshold']>m.KBPS:
                reason='Débit déjà supérieur ou égal à la cible'
            elif rate>=options['threshold']:
                reason='Débit suffisant'
            elif previous==[PROFILE,m.KBPS]:
                reason='Déjà encodé avec ce profil'
            elif not masters or (not album['match'] and not any(
                    (g['disc'],g['n'])==(f['disc'],f['n']) for g in masters)):
                reason='FLAC absent'
            elif not source:
                reason='FLAC non confirmé ou incompatible'
            elif not complete:
                reason='Dossier partagé ou incomplet'
            elif f['seconds']<15 and not options.get('includeShort',False):
                reason='Extrait protégé · moins de 15 s'
            else:
                encode,reason=acoustic.verify(source,f)
                if not encode:
                    reason='Bloqué · '+reason
        rows.append(dict(f=f,source=source,old=oldhash,sig=sig,rate=round(rate,2),header=header,
                         verified=encode,file=f'{i}.opus',encode=encode,reason=reason,previous=previous))
    recode=any(r['encode'] for r in rows)
    gain='gain' in ops or recode
    if gain:
        m.require(complete,'Dossier partagé. ReplayGain album incertain.')
    if not harmonize and not recode and not options['force'] and all(
            ledger.get(r['f']['id'],{}).get('done')==[profile(options),r['old'],r['source'] and r['source']['stamp']]
            for r in rows):
        return [],'Profil déjà appliqué'
    mb={}
    if 'musicbrainz' in ops:
        releases={f['release'] for f in tracks}
        m.require(len(releases)==1 and '' not in releases,'Identifiant de parution Opus à confirmer')
        progress('En attente de MusicBrainz')
        with mb_lock:
            plan=maintenance.stage_opus_tags(album,releases.pop(),progress,work/'mb')
        mb={r['source']['id']:work/'mb'/r['file'] for r in plan['items']}
    for i,r in enumerate(rows):
        f=r['f']
        path=catalog.checked(f)
        dst=out/r['file']
        if not gain and not (ops-{'encode'}):
            continue
        proposed=OggOpus(mb.get(f['id'],path))
        if numbering:
            fields=numbered_fields(proposed,r['source'])
        elif harmonize:
            fields=harmonized_fields(proposed,r['source'])
        else:
            fields=metadata(proposed,ops,r['source'])
        if gain:
            fields={k:v for k,v in fields.items() if not k.startswith(('replaygain_','r128_'))}
        if r['encode']:
            progress(f"Encodage {i+1}/{len(rows)} · {f['title']}")
            flac=catalog.checked(r['source'])
            m.run(['flac','-t','--silent',flac])
            m.run(['ffmpeg','-nostdin','-v','error','-xerror','-i',flac,'-map','0:a:0','-map_metadata','-1',
                   '-c:a','libopus','-b:a',f'{m.KBPS}k','-vbr','on','-compression_level','10','-ar','48000',dst])
        else:
            shutil.copyfile(path,dst)
        audio=OggOpus(dst)
        if values(audio)!=fields:
            audio.tags.clear()
            audio.update(fields)
            audio.save(padding=lambda _:0)
    if gain:
        progress('ReplayGain piste et album · −18 LUFS')
        m.run(['rsgain','custom','-a','-l','-18','-c','p','-s','i','-o','d',*[out/r['file'] for r in rows]])
    for r in rows:
        path=catalog.checked(r['f'])
        dst=out/r['file']
        r.update(changes={},new=r['old'],size=r['f']['stamp'][0],audio=r['sig'])
        if not dst.exists():
            continue
        new=OggOpus(dst)
        sig,size,header=stream(dst)
        if not r['encode']:
            m.require(sig==r['sig'],'Paquets Opus modifiés')
        else:
            m.require(abs(new.info.length-r['source']['seconds'])<0.15 and new.info.channels==r['f']['channels'],
                      'Durée ou canaux incorrects')
            if single:
                fp=acoustic.calculate(dst,'Opus')
                ref=acoustic.calculate(catalog.checked(r['source']),'FLAC')
                m.require(acoustic.check({'fp':fp},{'fp':ref})[0]=='ok','Nouvel Opus non concordant.')
        if gain:
            m.require(all(k in new for k in GAIN) and not header,'ReplayGain incomplet')
        changes=differences(values(OggOpus(path)),values(new))
        if numbering:
            m.require(values(new)==numbered_fields(OggOpus(path),r['source']),
                      'Modification hors numérotation détectée.')
        if harmonize:
            m.require(header==r['header'] and not any(k in ART or k.startswith(('replaygain_','r128_')) for k in changes),
                      'Pochette ou gain modifié.')
        if header!=r['header']:
            changes['OpusHead gain (dB)']=[r['header']/256,header/256]
        if r['encode'] or changes:
            m.run(['ffmpeg','-nostdin','-v','error','-xerror','-i',dst,'-map','0:a:0','-f','null','-'])
            r.update(changes=changes,new=m.digest(dst),size=dst.stat().st_size,audio=sig,
                     newrate=round(size*8/new.info.length/1000,2))
        else:
            dst.unlink()
    return rows,''
