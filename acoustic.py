"""Local Chromaprint comparisons. No network or tag writes."""
from functools import lru_cache
import hashlib
import json
import struct
import subprocess
import tempfile
from pathlib import Path
import pipeline as m

VERSION='cp1-120-v1'
LABELS={'ok':'Audio concordant','uncertain':'Audio incertain','different':'Audio différent','missing':'Empreinte indisponible'}


def identity(path,codec):
    if codec=='MP3':
        key=m.digest(path)
    elif codec=='Opus':
        from batch_audio import stream
        key=stream(path)[0]
    else:
        with path.open('rb') as src:
            m.require(src.read(4)==b'fLaC','FLAC non standard')
            digest=hashlib.sha256()
            while True:
                block=src.read(4)
                m.require(len(block)==4,'Bloc FLAC incomplet')
                size=int.from_bytes(block[1:],'big')
                if block[0]&127==0:
                    digest.update(src.read(size))
                else:
                    src.seek(size,1)
                if block[0]&128:
                    break
            for data in iter(lambda:src.read(1024*1024),b''):
                digest.update(data)
            key=digest.hexdigest()
    return VERSION+'-'+codec+'-'+key


def cache(key):
    return m.STATE/'fingerprints'/(key+'.bin')


def calculate(path,codec):
    key=identity(path,codec)
    dest=cache(key)
    if not dest.is_file():
        proc=subprocess.run(['fpcalc','-length','120','-raw','-json',path],capture_output=True,timeout=60)
        # Some FFmpeg versions report end-of-file with status 3 on short files.
        if proc.returncode and not (proc.returncode==3 and b'End of file' in proc.stderr):
            raise ValueError('Décodage impossible')
        values=json.loads(proc.stdout)['fingerprint']
        dest.parent.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=dest.parent,delete=False) as out:
            out.write(struct.pack('<%dI'%len(values),*values))
        Path(out.name).replace(dest)
    return key


@lru_cache(maxsize=2048)
def load(path):
    raw=path.read_bytes()
    if len(raw)<4*48 or len(raw)%4:
        return ()
    values=struct.unpack('<%dI'%(len(raw)//4),raw)
    if len(set(values))<len(values)*0.12:
        return ()
    return values


def short_pair(left,right):
    # Chromaprint v1 produces about 8 measurements/s after its initial window.
    # Require actual data for both files. Never infer a match from duration.
    try:
        if abs(left['seconds']-right['seconds'])>.25:
            return False
        for f in (left,right):
            if not 0<f['seconds']<8.6 or not f.get('fp'):
                return False
            count,remainder=divmod(cache(f['fp']).stat().st_size,4)
            if remainder or not 0<count<48 or abs(count-(f['seconds']-2.6)*8.075)>2:
                return False
        return True
    except (OSError,KeyError,TypeError):
        return False


def compare(x,y):
    if not x or not y:
        return 'missing',None
    # Compare 32-bit subfingerprints at ± ~0.5 s. Require sustained agreement.
    # Packed XOR avoids a Python loop over each sample at every offset.
    rawx,rawy=[struct.pack('<%dI'%len(v),*v) for v in (x,y)]
    def agreement(i):
        a,b=rawx[4*max(i,0):],rawy[4*max(-i,0):]
        n=min(len(a),len(b))
        diff=int.from_bytes(a[:n],'little')^int.from_bytes(b[:n],'little')
        return 1-diff.bit_count()/(8*n),n,diff
    mean,n,diff=max(agreement(i) for i in range(-4,5))
    raw=diff.to_bytes(n,'little')
    chunks=[raw[j:j+160] for j in range(0,n-159,160)]
    chunks.append(raw[-160:])
    worst=1-max(int.from_bytes(c,'little').bit_count() for c in chunks)/1280
    status='ok' if mean>=.90 and worst>=.80 and abs(len(x)-len(y))<=18 else 'different' if mean<.72 else 'uncertain'
    return status,round(mean*100,1)


def check(left,right):
    try:
        x,y=[load(cache(f['fp'])) if f.get('fp') else () for f in (left,right)]
        return compare(x,y)
    except (OSError,ValueError,struct.error):
        return 'missing',None


def verify(left,right):
    from catalog import checked
    copies=[]
    for f in (left,right):
        try:
            path=checked(f)
            key=f.get('fp') or calculate(path,f['codec'])
            copies.append(dict(f,fp=key))
        except (ValueError,OSError,subprocess.SubprocessError,KeyError):
            return False,LABELS['missing']
    state,score=check(*copies)
    return state=='ok',LABELS[state]+(f' · {score:g} %' if score is not None else '')
