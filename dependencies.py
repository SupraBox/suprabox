"""Read-only inventory. Fetch signed APT indexes in a disposable directory."""
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time

import requests
from flask import Blueprint, jsonify
from packaging.version import Version

bp=Blueprint('dependencies',__name__)
DEB={'ffmpeg':'FFmpeg','rsgain':'rsgain','libchromaprint-tools':'Chromaprint','flac':'FLAC',
     'libopus0':'libopus','libarchive-tools':'libarchive'}
PIP=['beets','mutagen','pyacoustid','Pillow','Flask','waitress','libarchive-c','requests','packaging']
lock=threading.Lock()
latest={}
checked=0


def installed():
    packages=subprocess.check_output(['dpkg-query','-W','-f=${Package} ${Version}\\n',*DEB],text=True,timeout=10)
    return dict([s.split() for s in packages.splitlines()],**{name:version(name) for name in PIP})


def debian():
    with tempfile.TemporaryDirectory() as tmp:
        base=Path(tmp)
        sources=base/'debian.sources'
        sources.write_text(Path('/etc/apt/sources.list.d/debian.sources').read_text().replace('http://','https://'))
        (base/'lists').mkdir()
        opts=['-o',f'Dir::State::lists={base}/lists','-o',f'Dir::Etc::sourcelist={sources}',
              '-o','Dir::Etc::sourceparts=-','-o','Dir::Cache::pkgcache=','-o','Dir::Cache::srcpkgcache=',
              '-o','Acquire::Languages=none','-o','Acquire::Retries=0','-o','Acquire::https::Timeout=12',
              '-o','APT::Update::Error-Mode=any']
        subprocess.run(['apt-get',*opts,'update'],check=True,capture_output=True,timeout=75)
        policy=subprocess.check_output(['apt-cache',*opts,'policy',*DEB],text=True,timeout=25)
        return dict(re.findall(r'^(\S+):\n\s*Installed: .*?\n\s*Candidate: (\S+)',policy,re.M))


def pypi(name):
    try:
        res=requests.get(f'https://pypi.org/pypi/{name}/json',timeout=10)
        res.raise_for_status()
        return str(Version(res.json()['info']['version']))
    except (requests.RequestException,KeyError,ValueError):
        return None


def refresh():
    global checked,latest
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            deb=pool.submit(debian)
            data=dict(zip(PIP,pool.map(pypi,PIP)))
            try:
                data.update(deb.result())
            except (subprocess.SubprocessError,OSError):
                pass
        latest=data
        checked=int(time.time())
    finally:
        lock.release()


@bp.route('/dependencies',methods=['GET','POST'])
def inventory():
    from flask import request
    if request.method=='POST':
        if lock.acquire(False):
            threading.Thread(target=refresh,daemon=True).start()
        return '',202
    rows=[]
    for name,current in installed().items():
        candidate=latest.get(name)
        upgrade=False
        if candidate and candidate!=current:
            upgrade=(subprocess.run(['dpkg','--compare-versions',candidate,'gt',current]).returncode==0
                     if name in DEB else Version(candidate)>Version(current))
        rows.append(dict(name=DEB.get(name,name),source='Debian 13' if name in DEB else 'PyPI',
                         current=current,candidate=candidate,upgrade=upgrade))
    return jsonify(rows=rows,time=checked,busy=lock.locked())
