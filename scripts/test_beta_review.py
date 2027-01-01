"""Approval tests use an ephemeral test signer and no real archive or credentials."""
import datetime as dt
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest

api=runpy.run_path(str(Path(__file__).with_name('verify-beta.py')))
verify=api['verify']
root=api['ROOT']
sha=api['sha']


class Review(unittest.TestCase):
    def test_signed_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)
            for path in api['PROFILES'][1:]:
                (out/Path(path).name).write_bytes((root/path).read_bytes())
            archive=out/'suprabox-amd64.tar'
            archive.write_bytes(b'local test only')
            now=dt.datetime.now(dt.timezone.utc)
            exp=(now.date()+dt.timedelta(days=1)).isoformat()
            rows=[dict(status='risk_needs_review',review=['scope_changed'],severity='HIGH',expires=exp)]
            subject=dict(version=1,image='sha256:'+'1'*64,archive=sha(archive),rootfs='2'*64,
                         profiles={p:sha(root/p) for p in api['PROFILES']},pending=rows,expires=exp,
                         registries={f:sha(root/'scripts'/f) for f in ('public-risk.json','public-vex.json')})
            data=out/'subject'
            data.write_text(json.dumps(subject,sort_keys=True))
            d=dict(blocked=[],image=subject['image'],archive=subject['archive'],rootfs=subject['rootfs'],
                   actual_profiles=subject['profiles'],pending=rows,db=now.isoformat(),
                   prepare=True,distributable=False,approval_request=dict(subject=subject,sha256=sha(data)))
            report=out/'decision.json'
            report.write_text(json.dumps(d))
            tag='v1.4.4-beta.2'
            with self.assertRaises(ValueError):
                verify(out,tag)
            key=out/'dummy'
            subprocess.run(['ssh-keygen','-q','-t','ed25519','-N','','-f',str(key)],check=True)
            allow=out/'allowed'
            allow.write_text('suprabox-security '+(out/'dummy.pub').read_text())
            subprocess.run(['ssh-keygen','-q','-Y','sign','-f',str(key),'-n','suprabox-beta-review',str(data)],check=True)
            args=(out,tag,allow,out/'subject.sig')
            verify(*args)
            for changes in (dict(blocked=[['CRITICAL']]),dict(pending=[]),dict(image='sha256:'+'3'*64),
                            dict(db=(now-dt.timedelta(days=3)).isoformat())):
                report.write_text(json.dumps(dict(d,**changes)))
                with self.assertRaises(ValueError):
                    verify(*args)
            report.write_text(json.dumps(d))
            with self.assertRaises(ValueError):
                verify(out,'v1.4.4',allow,out/'subject.sig')
            archive.write_bytes(b'other archive')
            with self.assertRaises(ValueError):
                verify(*args)


if __name__=='__main__':
    unittest.main()
