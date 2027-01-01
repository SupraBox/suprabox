"""Verify the exact staging directory and an optional independent risk approval."""
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[1]
PROFILES=['Dockerfile',*['deploy/compose.'+name+'.yaml' for name in ('ecoute','organisation','complet')]]


def sha(path):
    with path.open('rb') as stream:
        h=hashlib.sha256()
        for block in iter(lambda:stream.read(1024*1024),b''):
            h.update(block)
        return h.hexdigest()


def require(value):
    if not value:
        raise ValueError('Preuve de publication bêta absente ou incohérente')


def verify(folder,tag,signers=None,signature=None):
    require(re.fullmatch(r'v1\.4\.4-beta\.1',tag))
    d=json.loads((folder/'decision.json').read_text())
    require(d['blocked']==[] and re.fullmatch('sha256:[a-f0-9]{64}',d['image']))
    require(sha(folder/'suprabox-amd64.tar')==d['archive'])
    profiles={name:sha(ROOT/name) for name in PROFILES}
    require(profiles==d['actual_profiles'])
    for path in PROFILES[1:]:
        require(sha(folder/Path(path).name)==profiles[path])
    now=dt.datetime.now(dt.timezone.utc)
    age=now-dt.datetime.fromisoformat(re.sub(r'(\.\d+)Z$', '+00:00', d['db']).replace('Z','+00:00'))
    require(dt.timedelta()<=age<dt.timedelta(days=2))
    if d['pending']==[]:
        require(d['distributable'] is True and d['prepare'] is False)
        return
    require(d['prepare'] is True and d['distributable'] is False and signers and signature)
    request=d['approval_request']
    subject=request['subject']
    payload=json.dumps(subject,sort_keys=True).encode()
    require(hashlib.sha256(payload).hexdigest()==request['sha256'])
    require(subject==dict(version=1,image=d['image'],archive=d['archive'],rootfs=d['rootfs'],
                          profiles=profiles,pending=d['pending'],
                          expires=min(x['expires'] for x in d['pending']),
                          registries={f:sha(ROOT/'scripts'/f) for f in ('public-risk.json','public-vex.json')}))
    require(now.date()<dt.date.fromisoformat(subject['expires']))
    require(all(x['status'] in ('absence_needs_review','risk_needs_review','conditional')
                and set(x['review'])<={'scope_changed'} and x['severity']=='HIGH' for x in d['pending']))
    subprocess.run(['ssh-keygen','-Y','verify','-f',str(signers),'-I','suprabox-security',
                    '-n','suprabox-beta-review','-s',str(signature)],input=payload,check=True)


if __name__=='__main__':
    verify(Path(sys.argv[1]),*sys.argv[2:])
