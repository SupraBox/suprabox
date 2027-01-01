"""Opt-in local smoke test. Build suprabox:1.4.4-beta.2 first. No exposed ports."""
import os
from pathlib import Path
import subprocess
import tempfile
import uuid

IMAGE='suprabox:1.4.4-beta.2'
ROOT=Path(__file__).resolve().parents[1]
# Use only the Docker client environment. Never inherit music paths or credentials.
ENV={k:v for k,v in os.environ.items() if k in ('HOME','PATH','DOCKER_CONFIG','TMPDIR')}


def docker(*args,code=None,capture=False):
    return subprocess.run(['docker',*args],check=True,cwd=ROOT,env=ENV,timeout=100,
                          input=code.encode() if code else None,
                          stdout=subprocess.PIPE if capture else None).stdout


fixture="""
import subprocess,sys,zipfile,uuid
from mutagen.flac import FLAC
release=str(uuid.uuid4())
with zipfile.ZipFile(sys.stdout.buffer,'w') as archive:
    for i in (1,2):
        p=f'/tmp/{i}.flac'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i',f'sine=frequency={330*i}:duration=5',p],check=True)
        a=FLAC(p)
        a.update(artist='Demo',album='First',title=f'Test {i}',tracknumber=str(i),tracktotal='2',
                 musicbrainz_albumid=release,musicbrainz_trackid=str(uuid.uuid4()))
        a.save()
        archive.write(p,f'{i}.flac')
"""

probe="""
import requests,time,sys,os
from pathlib import Path
mode=sys.argv[1]
base='http://127.0.0.1:8787'
s=requests.Session()
for i in range(60):
    try:
        if s.get(base+'/health',timeout=2).ok: break
    except requests.ConnectionError: pass
    time.sleep(.5)
else: raise RuntimeError('health')
def post(path,**kw):
    return s.post(base+path,headers={'X-SupraBox':csrf},timeout=5,**kw)
csrf=s.get(base+'/auth/session').json()['csrf']
login=post('/auth/login',json=dict(username='admin',password=os.environ['SUPRABOX_PASSWORD']))
login.raise_for_status()
csrf=login.json()['csrf']
assert bool(login.json().get('setupPending'))==(mode=='first')
def api():
    return s.get(base+'/api',timeout=5).json()
assert not api()['uploadable']
if mode=='first':
    assert not api()['jobs'] and not api()['writable']
    assert s.get(base+'/settings?section=setup').ok
    profile='/admin/operating-profile'
    presets=s.get(base+profile).json()['presets']
    assert post(profile,json={'modules':presets['full']}).json()['profile']=='full'
    assert s.get(base+profile).json()['modules']['imports']
    post('/preferences',json=dict(changes={},previous={},finishSetup=True)).raise_for_status()
    assert not s.get(base+'/auth/session').json().get('setupPending')
    sys.exit(0)
def wait(status):
    for i in range(90):
        rows=api()['jobs']
        if rows:
            assert len(rows)==1 and rows[0]['status']!='error',rows[0]['phase']
            if rows[0]['status']==status: return rows[0]
        time.sleep(.5)
    raise RuntimeError(rows)
job=wait('review')
assert job['count']==2
assert api()['writable']==(mode=='publish'),mode
response=post('/action/publish/'+job['id'])
if mode!='publish':
    assert response.status_code==409 and api()['jobs'][0]['status']=='review'
else:
    assert response.status_code==204,response.text
    wait('done')
    assert len(list(Path('/archive').rglob('*.flac')))==2
    assert len(list(Path('/library').rglob('*.opus')))==2
print(mode,'OK')
"""


def smoke(template,tmp):
    project='suprabox-import-'+uuid.uuid4().hex[:12]
    volume=project+'-music'
    external=template=='portainer'
    for name in ('state','archive','library','inbox'):
        (tmp/name).mkdir()
    overrides=tmp/'isolated.yaml'
    overrides.write_text(f"""services:
  init-state:
    image: {IMAGE}
  app:
    image: {IMAGE}
    network_mode: none
    ports: !reset []
    restart: 'no'
""")
    env=tmp/'test.env'
    env.write_text(f"""SUPRABOX_PASSWORD={uuid.uuid4().hex}
GHCR_OWNER=fiction
LIBRARY_VOLUME={volume}
STATE_PATH={tmp}/state
ARCHIVE_PATH={tmp}/archive
INBOX_PATH={tmp}/inbox
LIBRARY_PATH={tmp}/library
""")
    extra=[] if external else ['-f','compose.worker.yaml']
    def compose(*args):
        return docker('compose','--env-file',str(env),'-p',project,'-f',template+'.yaml',*extra,'-f',str(overrides),*args)
    def up():
        compose('up','--no-build','--pull','never','-d')
    def check(mode):
        docker('compose','--env-file',str(env),'-p',project,'-f',template+'.yaml',*extra,'-f',str(overrides),
               'exec','-T','app','python','-',mode,code=probe)
    docker('compose','--env-file',str(env),'-p',project,'-f',template+'.yaml','config','--quiet')
    if external:
        docker('volume','create',volume)
    try:
        if external:
            docker('run','--rm','--pull=never','--network=none','--user=0:0','-v',volume+':/music',
                   IMAGE,'chown','1000:1000','/music')
        up()
        check('first')
        blob=docker('run','--rm','--pull=never','--network=none','-i',IMAGE,'python','-',code=fixture,capture=True)
        src=tmp/'inbox'/'demo.zip'
        (tmp/'ready').write_bytes(blob)
        (tmp/'ready').rename(src)
        check('review')
        with env.open('a') as f: f.write('LIBRARY_ACCESS=rw\n')
        up()
        check('mixed')
        with env.open('a') as f: f.write('ARCHIVE_ACCESS=rw\n')
        up()
        check('publish')
        assert src.read_bytes()==blob
        print(template,'OK')
    finally:
        compose('down','--volumes','--timeout','2')
        if external:
            docker('volume','rm',volume)


if __name__=='__main__':
    for name in ('compose','portainer'):
        with tempfile.TemporaryDirectory(prefix='suprabox-import-') as tmp:
            smoke(name,Path(tmp).resolve())
