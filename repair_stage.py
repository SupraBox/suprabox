"""Private preparation only. The caller verifies the musical match and publishes."""
import hashlib
import json
from pathlib import Path
import shutil
import tempfile

from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus

import batch_audio
from checks import audio_sig
import pipeline as m
import tags


def metadata(audio):
    return {k:v for k,v in batch_audio.values(audio).items()
            if not k.startswith(('replaygain_', 'r128_'))}


def tag_digest(fields):
    # Avoid retaining all embedded album pictures until the end of the gain scan.
    return hashlib.sha256(json.dumps(fields,sort_keys=True).encode()).digest()


def prepare_flac(row, dest, keep):
    source=row['source']
    shutil.copyfile(source,dest)
    original=FLAC(row['old'] if keep else source)
    if keep:
        copy=FLAC(dest)
        if copy.tags is None:
            copy.add_tags()
        copy.tags.clear()
        copy.update(batch_audio.values(original))
        copy.clear_pictures()
        for picture in original.pictures:
            copy.add_picture(picture)
        copy.save()
    m.run(['flac','-t','--silent',dest])
    result=FLAC(dest)
    m.require(audio_sig(dest)[0]==audio_sig(source)[0], 'Flux FLAC modifié pendant la préparation.')
    m.require(batch_audio.values(result)==batch_audio.values(original) and
              [p.write() for p in result.pictures]==[p.write() for p in original.pictures],
              'Tags ou pochette FLAC modifiés.')
    return result


def prepare_opus(old, dest, master, keep, kbps, reviewed=False):
    previous=OggOpus(old)
    if master is None:
        shutil.copyfile(old,dest)
        audio=OggOpus(dest)
        for key in tags.playback(audio):
            del audio[key]
        audio.save()
        return tag_digest(metadata(previous)),batch_audio.stream(old)[0],previous.info

    m.require(master.info.channels==previous.info.channels in (1,2) and
              abs(master.info.length-previous.info.length)<=(10 if reviewed else 2), 'Durée ou canaux incompatibles avec l’Opus.')
    m.run(['ffmpeg','-nostdin','-v','error','-xerror','-i',master.filename,
           '-map','0:a:0','-map_metadata','-1','-c:a','libopus','-b:a',f'{kbps}k',
           '-vbr','on','-compression_level','10','-ar','48000',dest])
    audio=OggOpus(dest)
    if keep:
        fields=metadata(previous)
        audio.tags.clear()
        audio.update(fields)
        audio.save(padding=lambda _:0)
    else:
        tags.write_opus(audio,tags.clean_tags(master),master.pictures)
        fields=metadata(audio)
    return tag_digest(fields),batch_audio.stream(dest)[0],master.info


def stage(rows, folder:Path, keep:bool, encode:bool, progress, report=None):
    """Return original -> private copy. Only selected FLACs and, on encode, all Opus."""
    m.require(rows and any(r['selected'] for r in rows),'Aucune piste sélectionnée.')
    positions=set()
    inputs=set()
    for r in rows:
        pos=r['disc'],r['n']
        m.require(min(pos)>0 and pos not in positions,'Numérotation absente ou en double.')
        positions.add(pos)
        paths=[r['old']]
        if r['selected']:
            paths.append(r['source'])
        if encode:
            paths.append(r['opus'])
        for path in paths:
            m.require(path and not path.is_symlink() and path.is_file(),'Fichier manquant ou lien symbolique.')
            stat=path.stat()
            key=stat.st_dev,stat.st_ino
            m.require(key not in inputs,'Fichier réutilisé pour plusieurs pistes.')
            inputs.add(key)
    if encode:
        discs=sorted({d for d,_ in positions})
        m.require(discs==list(range(1,len(discs)+1)),'Disque manquant pour le gain album.')
        for disc in discs:
            tracks=sorted(n for d,n in positions if d==disc)
            m.require(tracks==list(range(1,len(tracks)+1)),f'Disque {disc} incomplet pour le gain album.')
    kbps=m.KBPS
    folder.mkdir(parents=True,exist_ok=True)
    m.require(not folder.is_symlink(),'Dossier de préparation non valide.')
    work=Path(tempfile.mkdtemp(prefix='repair-',dir=folder))
    prepared={}
    checks={}
    try:
        for i,r in enumerate(rows,1):
            name=f"{r['disc']}-{r['n']:02}"
            if report:
                report(f'Préparation · {name}',i-1,len(rows))
            else:
                progress(f'Préparation · {i}/{len(rows)} · {name}')
            master=None
            if r['selected']:
                dest=work/(name+'.flac')
                master=prepare_flac(r,dest,keep)
                prepared[r['old']]=dest
            if encode:
                dest=work/(name+'.opus')
                checks[dest]=prepare_opus(r['opus'],dest,master,keep,kbps,r.get('durationReview',False))
                prepared[r['opus']]=dest
        if checks:
            scan_gain(checks,progress,report)
        return prepared
    except BaseException:
        shutil.rmtree(work,ignore_errors=True)
        raise


def scan_gain(checks,progress,report=None):
    progress('ReplayGain piste et album · −18 LUFS')
    m.run(['rsgain','custom','-a','-l','-18','-c','p','-s','i','-o','d',*checks])
    gains=set()
    for i,(path,(fields,sig,info)) in enumerate(checks.items(),1):
        if report:
            report('Contrôle Opus',i-1,len(checks))
        else:
            progress(f'Contrôle Opus · {i}/{len(checks)}')
        audio=OggOpus(path)
        after,_,header=batch_audio.stream(path)
        m.require(after==sig and tag_digest(metadata(audio))==fields,'Paquets ou métadonnées Opus modifiés.')
        m.require(abs(audio.info.length-info.length)<.15 and audio.info.channels==info.channels,
                  'Durée ou canaux incorrects après encodage.')
        m.require(not header and all(audio.get(k) for k in tags.GAIN),'ReplayGain incomplet.')
        gains.add((audio['replaygain_album_gain'][0],audio['replaygain_album_peak'][0]))
        m.run(['ffmpeg','-nostdin','-v','error','-xerror','-i',path,'-map','0:a:0','-f','null','-'])
    m.require(len(gains)==1,'ReplayGain album incohérent.')
