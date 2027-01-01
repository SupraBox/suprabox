"""Validate the public Compose files. --smoke IMAGE runs isolated local fixtures only."""
import argparse
import os
import sys
import json
from pathlib import Path
import tempfile
import uuid
from smoke_install import ROOT, docker, fixture, probe

PRESETS = {'ecoute':'listening', 'organisation':'management', 'complet':'full'}


def check(profile, image=None):
    template=ROOT/'deploy'/f'compose.{profile}.yaml'
    project='sb-beta-'+uuid.uuid4().hex[:12]
    with tempfile.TemporaryDirectory(prefix=project) as folder:
        root=Path(folder).resolve()
        env=root/'test.env'
        access=profile!='ecoute'
        with env.open('w') as f:
            print('SUPRABOX_PASSWORD='+uuid.uuid4().hex,file=f)
            # Linux bind mounts retain the caller's ownership, including on hosted runners.
            if sys.platform == 'linux' and os.getuid() and os.getgid():
                print(f'PUID={os.getuid()}', file=f)
                print(f'PGID={os.getgid()}', file=f)
            for name in ('inbox','state','archive','library'):
                (root/name).mkdir()
                print(f'{name.upper()}_PATH={root/name}',file=f)
        args=['compose','--env-file',str(env),'-p',project,'-f',str(template)]
        config=json.loads(docker(*args,'config','--format','json',capture=True))['services']
        assert set(config)=={'app','audio-worker','init-jobs','init-state'}
        assert {v['image'] for v in config.values()}=={'ghcr.io/suprabox/suprabox:1.4.4-beta.2'}
        assert all(v['read_only'] and v['cap_drop']==['ALL'] and 'build' not in v for v in config.values())
        worker=config['audio-worker']
        assert worker['network_mode']=='none' and [v['target'] for v in worker['volumes']]==['/jobs']
        app=config['app']
        assert app['environment']['SUPRABOX_INITIAL_PROFILE']==PRESETS[profile]
        assert all(app['environment'][key]=='false' for key in ('AUTO_PUBLISH','CLEAN_INPUT','DELETE_ZIP_AFTER_EXTRACT'))
        assert app['ports'][0]['host_ip']=='127.0.0.1'
        assert {v['target']:not v.get('read_only') for v in app['volumes']}=={
            '/inbox':False,'/state':True,'/jobs':True,'/archive':access,'/library':access}
        if not image:
            return
        # Reset the port in Compose YAML and pin every service to the local image ID.
        digest=docker('image','inspect','--format','{{.Id}}',image,capture=True).decode().strip()
        assert digest.startswith('sha256:') and len(digest)==71
        override=root/'offline.yaml'
        override.write_text('services:\n'+''.join(
            f'  {s}:\n    image: {digest}\n    restart: "no"\n    network_mode: none\n' +
            ('    ports: !reset []\n' if s=='app' else '') for s in config))
        args+=['-f',str(override)]
        def run(mode,script):
            docker(*args,'exec','-T','app','python','-',mode,code=script)
        try:
            docker(*args,'up','--no-build','--pull','never','-d')
            run('first',probe.split("if mode=='first':")[0]+"""
actual=s.get(base+'/admin/operating-profile').json()
assert actual['profile']==os.environ['SUPRABOX_INITIAL_PROFILE'],actual
assert actual['modules']['imports']==(actual['profile']=='full')
assert actual['modules']['metadata']==(actual['profile']!='listening')
assert all(os.access(path,os.W_OK)==(actual['profile']!='listening') for path in ('/archive','/library'))
post('/preferences',json=dict(changes={},previous={},finishSetup=True)).raise_for_status()
""")
            if profile=='complet':
                blob=docker('run','--rm','--pull=never','--network=none','-i',digest,
                            'python','-',code=fixture,capture=True)
                src=root/'inbox'/'demo.zip'
                (root/'ready').write_bytes(blob)
                (root/'ready').rename(src)
                run('publish',probe)
                assert src.read_bytes()==blob
        except Exception:
            docker(*args,'logs','--no-color','init-state','init-jobs')
            raise
        finally:
            docker(*args,'down','--volumes','--timeout','2')


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--smoke',metavar='IMAGE')
    opts=parser.parse_args()
    for profile in PRESETS:
        check(profile,opts.smoke)
        print(profile,'OK',flush=True)
