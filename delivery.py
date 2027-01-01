"""Encode from a verified FLAC. The caller scans the entire album before verify()."""
import base64
import shutil
from pathlib import Path
import tempfile
import worker_client
from mutagen.flac import FLAC, Picture
from mutagen.easyid3 import EasyID3
from mutagen.id3 import APIC, ID3, TXXX, USLT
from mutagen.mp3 import EasyMP3
import pipeline as m
import tags


def mp3_tags(dest, fields, pictures):
    easy=EasyID3()
    extra=ID3()
    for name,values in fields.items():
        key=name.lower()
        if key in ('tracktotal','disctotal'):
            continue
        if key in ('tracknumber','discnumber'):
            total=fields.get(name.replace('NUMBER','TOTAL'))
            if total:
                values=[values[0].split('/')[0]+'/'+total[0]]
        if key=='lyrics':
            extra.add(USLT(encoding=3,text=values[0]))
        elif key in EasyID3.valid_keys.keys() and key!='musicbrainz_trackid':
            easy[key]=values
        elif key=='musicbrainz_trackid':
            easy[key]=values[:1]
        else:
            extra.add(TXXX(encoding=3,desc=name,text=values))
    easy.save(dest)
    output=ID3(dest)
    output.update(extra)
    cover=tags.opus_cover(pictures)
    if cover:
        output.add(APIC(encoding=3,mime='image/jpeg',type=3,data=Picture(base64.b64decode(cover)).data))
    output.save(dest)


def encode(master,dest,spec,previous=None):
    ref=FLAC(master)
    m.require(ref.info.channels in (1,2),'Audio multicanal non pris en charge')
    fields=tags.clean_tags(ref)
    fields={k.upper():v for k,v in fields.items() if not k.lower().startswith(('replaygain_','r128_'))}
    m.run(['flac','-t','--silent',master])
    mp3=spec['format']=='mp3'
    if previous:
        shutil.copyfile(previous,dest)
    elif worker_client.enabled():
        # Keep album-wide ReplayGain and metadata policy with the caller.
        options=dict(format=spec['format'],kbps=spec['kbps'])
        with tempfile.TemporaryDirectory(dir=Path(dest).parent) as tmp:
            result=worker_client.submit('encode',master,tmp,options)
            m.require(result['codec']==spec['format'] and result.get('kbps')==spec['kbps'],
                      'Format ou débit inattendu du traitement audio')
            with (Path(tmp)/result['file']).open('rb') as src, Path(dest).open('xb') as output:
                shutil.copyfileobj(src,output)
    else:
        options=['-ar','44100' if ref.info.sample_rate%44100==0 else '48000'] if mp3 else [
            '-vbr','on','-compression_level','10','-ar','48000']
        m.run(['ffmpeg','-v','error','-nostdin','-xerror','-i',master,'-map','0:a:0',
               '-map_metadata','-1','-c:a',spec['encoder'],'-b:a',str(spec['kbps'])+'k',*options,dest])
    if mp3:
        ID3().delete(dest)
        mp3_tags(dest,fields,ref.pictures)
    else:
        tags.write_opus(m.OggOpus(dest),fields,ref.pictures)


def verify(path,master):
    ref=FLAC(master)
    if path.suffix=='.opus':
        m.check_opus(path,ref)
        op=m.OggOpus(path)
        for key in ('discnumber','tracknumber','disctotal','tracktotal'):
            m.require(m.value(op,key)==m.value(ref,key),f'Position Opus différente · {key}')
        return
    mp3=EasyMP3(path)
    m.require(abs(mp3.info.length-ref.info.length)<.15 and mp3.info.channels==ref.info.channels,
              'Durée ou canaux MP3 incorrects')
    for key in (m.MB,'musicbrainz_trackid','title','album','artist'):
        m.require(m.value(mp3,key)==m.value(ref,key),f'Tag MP3 différent · {key}')
    for key in ('tracknumber','discnumber'):
        pos=m.value(ref,key)
        total=m.value(ref,key.replace('number','total'))
        m.require(m.value(mp3,key)==(pos.split('/')[0]+'/'+total if total and pos else pos),'Position MP3 différente')
    raw=ID3(path)
    m.require(bool(raw.getall('APIC'))==bool(ref.pictures),'Pochette MP3 incorrecte')
    gains={f.desc.lower() for f in raw.getall('TXXX')}
    m.require({'replaygain_track_gain','replaygain_album_gain'}<=gains,'ReplayGain MP3 absent')
    m.run(['ffmpeg','-nostdin','-v','error','-xerror','-i',path,'-map','0:a:0','-f','null','-'])
