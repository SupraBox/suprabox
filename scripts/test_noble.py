import unittest, datetime as dt
import public_vex as gate

class Noble(unittest.TestCase):
    def setUp(self):
        self.now=dt.datetime.now(dt.timezone.utc)
        self.v=dict(PkgName='x',InstalledVersion='1',VulnerabilityID='CVE-2026-115490',
                    Severity='HIGH',DataSource={'ID':'ubuntu'})
        self.report=dict(SchemaVersion=2,ArtifactType='container_image',
            Metadata=dict(OS=dict(Family='ubuntu',Name='24.04'),ImageConfig=dict(architecture='amd64')),
            CreatedAt=self.now.isoformat(), Results=[dict(Type='ubuntu',Class='os-pkgs',Packages=[{}],Vulnerabilities=[self.v]),
                dict(Type='python-pkg',Packages=[{}])])
    def check(self):
        return gate.decide(self.report,dict(Version=2,UpdatedAt=self.now.isoformat()),
            dict(count=1,vulnerabilities=[dict(cveID='KEV')],dateReleased=self.now.isoformat()),
            {'CVE-2026-115490':{}},({},set()),self.now)
    def test_strict(self):
        for v in [dict(Severity='HIGH'),dict(Severity='CRITICAL'),dict(Severity='LOW',VulnerabilityID='KEV'),
                  dict(Severity='MEDIUM',FixedVersion='2')]:
            self.v.update(v)
            self.assertTrue(self.check()[0])
        self.report['Results'][0]['Vulnerabilities']=[]
        self.assertEqual(self.check(),([],[]))
    def test_reject(self):
        for key,value in [('Name','26.04'),('EOSL',True)]:
            os=self.report['Metadata']['OS']
            orig=os.copy()
            os[key]=value
            with self.assertRaises(ValueError): self.check()
            self.report['Metadata']['OS']=orig
        self.v['DataSource']['ID']='debian'
        with self.assertRaises(ValueError): self.check()
        self.v['DataSource']['ID']='ubuntu'
        self.report['Results'].pop()
        with self.assertRaises(ValueError): self.check()

if __name__=='__main__': unittest.main()
