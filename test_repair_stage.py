"""Synthetic album repair, including repeated track numbers and a failure after staging."""
import base64
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image
from mutagen.flac import FLAC,Picture
from mutagen.oggopus import OggOpus

from batch_audio import stream
from checks import audio_sig
import pipeline as m
from repair_stage import stage
import tags


def picture(color):
    data=BytesIO()
    Image.new('RGB',(16,16),color).save(data,'PNG')
    p=Picture()
    p.type=3
    p.mime='image/png'
    p.data=data.getvalue()
    return p


def reject(rows):
    before=set(folder.iterdir())
    try:
        stage(rows,folder,True,True,print)
    except ValueError:
        pass
    else:
        raise AssertionError('Refus attendu')
    assert set(folder.iterdir())==before


with TemporaryDirectory() as tmp:
    base=Path(tmp)
    folder=base/'private'
    rows=[]
    for d in (1,2):
        old=base/f'{d}.flac'
        opus=base/f'{d}.opus'
        source=base/'replacement.flac' if d==1 else None
        for path,hz,color in [(old,440*d,'red'),(source,441,'green')]:
            if path is None:
                continue
            m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',f'sine=frequency={hz}:duration=4',path])
            f=FLAC(path)
            f.update(dict(title=color,artist='Artist',album='Record',discnumber=str(d),tracknumber='1',
                          composer=['A','B'],replaygain_track_gain='-3 dB'))
            f.add_picture(picture(color))
            f.save()
        m.run(['ffmpeg','-loglevel','error','-i',old,'-map','0:a:0','-c:a','libopus',opus])
        op=OggOpus(opus)
        op.update(dict(title='Digital',lyrics='Original',r128_album_gain='-111',
                       metadata_block_picture=base64.b64encode(picture('blue').write()).decode()))
        op.save()
        rows.append(dict(old=old,source=source,opus=opus,selected=d==1,disc=d,n=1))
    originals={p:m.digest(p) for p in base.iterdir()}
    a,b=rows
    log=[]
    with patch.object(m,'KBPS',128),patch.object(m,'run',wraps=m.run) as calls:
        result=stage(rows,folder,True,True,log.append)
        commands=[c.args[0] for c in calls.call_args_list if 'libopus' in c.args[0]]
        assert len(commands)==1 and '128k' in commands[0]
    assert set(result)=={a['old'],a['opus'],b['opus']} and log
    assert all(p.is_relative_to(folder) for p in result.values())
    master=result[a['old']]
    assert audio_sig(master)==(audio_sig(a['source'])[0],audio_sig(a['old'])[1])
    assert FLAC(master)['title']==['red'] and FLAC(master)['composer']==['A','B']
    for row in rows:
        path=result[row['opus']]
        original=OggOpus(row['opus'])
        op=OggOpus(path)
        assert all(op[k]==original[k] for k in ('title','lyrics','metadata_block_picture'))
        assert all(k in op for k in tags.GAIN) and 'r128_album_gain' not in op
        assert (stream(path)[0]!=stream(row['opus'])[0])==row['selected']
    assert OggOpus(result[a['opus']])['replaygain_album_gain']==OggOpus(result[b['opus']])['replaygain_album_gain']
    result=stage([dict(a,opus=None)],folder,False,False,print)
    assert list(result)==[a['old']] and m.digest(result[a['old']])==originals[a['source']]
    result=stage(rows,folder,False,True,print)
    assert OggOpus(result[a['opus']])['title']==['green']
    assert OggOpus(result[b['opus']])['title']==['Digital']
    reject([a,dict(b,opus=None)])
    reject([a,dict(b,disc=1)])
    reject([a,dict(b,disc=1,n=3)])
    corrupt=base/'broken.flac'
    corrupt.write_bytes(a['source'].read_bytes()[:-1000])
    reject([dict(a,source=corrupt),b])
    link=base/'link.flac'
    link.symlink_to(a['source'])
    reject([dict(a,source=link),b])
    reject([dict(a,source=None)])
    reject([dict(a,source=a['old'])])
    real=m.run
    def fail_gain(args):
        if args[0]=='rsgain':
            raise ValueError('Interruption simulée')
        real(args)
    with patch.object(m,'run',fail_gain):
        reject(rows)
    assert all(m.digest(p)==digest for p,digest in originals.items())
    print('Réparation privée, FLAC et Opus, ReplayGain album, débit, intégrité, échec et nettoyage OK')
