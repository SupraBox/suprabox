import datetime as dt
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest

import public_vex as gate


class Policy(unittest.TestCase):
    def setUp(self):
        self.rules = json.loads(Path(gate.__file__).with_name('public-vex.json').read_text())
        self.cve = 'CVE-2026-115490'
        r = self.rules[self.cve]
        self.files = {r['path']: r['sha256']}
        self.present = set()
        self.v = dict(VulnerabilityID=self.cve, PkgName='libmbedcrypto16', Severity='CRITICAL',
                      InstalledVersion=r['version'], Status='affected', FixedVersion='', DataSource=dict(ID='debian'),
                      PkgIdentifier=dict(PURL=r['purl']))
        self.result = dict(Type='debian', Class='os-pkgs', Packages=[dict(Identifier=self.v['PkgIdentifier'])],
                           Vulnerabilities=[self.v])
        self.now = dt.datetime.fromisoformat(r['reviewed']+'T12:00:00+00:00')
        self.report = dict(SchemaVersion=2, ArtifactType='container_image', CreatedAt=self.now.isoformat(),
                           Metadata=dict(OS=dict(Family='debian', Name='13.8'), ImageConfig=dict(architecture='amd64')),
                           Results=[self.result, dict(Type='python-pkg', Packages=[{}])])
        self.db = dict(Version=2, UpdatedAt=self.now.isoformat())
        self.kev = dict(count=1, vulnerabilities=[dict(cveID='CVE-2020-0001')], dateReleased=self.now.isoformat())

    def review(self):
        return gate.decide(self.report, self.db, self.kev, self.rules, (self.files,self.present), self.now)

    def test_exact(self):
        self.assertEqual(self.review(), ([], [self.cve]))

    def test_changes_block(self):
        for k, value in dict(FixedVersion='4', Status='unknown', InstalledVersion='other',
                             PkgName='other', VulnerabilityID='CVE-2026-6653', PkgIdentifier={}).items():
            with self.subTest(k=k):
                before = self.v[k]
                self.v[k] = value
                self.assertTrue(self.review()[0])
                self.v[k] = before

    def test_missing_proof(self):
        self.files.clear()
        self.assertTrue(self.review()[0])

    def test_component_present(self):
        self.present.add('tls')
        self.assertTrue(self.review()[0])

    def test_expired(self):
        self.rules[self.cve]['expires'] = self.now.date().isoformat()
        self.assertTrue(self.review()[0])

    def test_exploited(self):
        self.kev['vulnerabilities'][0]['cveID'] = self.cve
        self.v['Severity'] = 'LOW'
        self.assertTrue(self.review()[0])

    def test_fixable_medium_is_blocked(self):
        self.v.update(Severity='MEDIUM', FixedVersion='4')
        self.assertTrue(self.review()[0])

    def test_debian_fix_revokes_vex(self):
        vendor = {'mbedtls': {self.cve: {'releases': {'trixie': dict(status='resolved', fixed_version='4')}}}}
        policy = json.loads(Path(gate.__file__).with_name('public-risk.json').read_text())
        blocked, accepted = gate.decide(self.report, self.db, self.kev, self.rules, (self.files,self.present),
                                        self.now, (policy, vendor, True, []))
        self.assertTrue(blocked)
        self.assertFalse(accepted)

    def test_secret(self):
        self.result['Secrets'] = [{}]
        self.assertRaises(ValueError, self.review)

    def test_incomplete(self):
        self.report['Results'].pop()
        self.assertRaises(ValueError, self.review)

    def test_stale(self):
        self.db['UpdatedAt'] = (self.now - dt.timedelta(days=3)).isoformat()
        self.assertRaises(ValueError, self.review)


class Context(unittest.TestCase):
    def setUp(self):
        self.policy = json.loads(Path(gate.__file__).with_name('public-risk.json').read_text())
        self.now = dt.datetime.fromisoformat(self.policy['reviewed']+'T12:00:00+00:00')
        self.entry = dict(status='open', nodsa='Minor issue')

    def check(self, key, present=(), match=True, purl=None):
        group = self.policy['groups'][key]
        cve, urls = next(iter(group['advisories'].items()))
        deb = {group['source']: {cve: {'releases': {'trixie': self.entry}}}}
        v = dict(VulnerabilityID=cve, PkgIdentifier=dict(PURL=purl or urls[0]))
        return gate.contextual(self.policy, deb, match, v, set(present), self.now)

    def test_scope_and_expiry(self):
        self.assertEqual(self.check('libx11-low')[0], 'conditional')
        state, _, flags = self.check('libx11-low', match=False)
        self.assertEqual((state, flags), ('risk_needs_review', ['scope_changed']))
        self.assertIsNone(self.check('libx11-low', purl='other'))
        self.now += dt.timedelta(days=14)
        state, _, flags = self.check('libx11-low')
        self.assertEqual((state, flags), ('risk_needs_review', ['review_outside_window']))

    def test_absence(self):
        self.assertEqual(self.check('krb5-absent')[0], 'absent')
        self.assertEqual(self.check('krb5-absent', match=False)[0], 'absence_needs_review')
        self.assertIsNone(self.check('krb5-absent', ['kadmind']))

    def test_status(self):
        self.assertIsNone(self.check('libxml2-block'))
        self.entry['nodsa'] = 'unclassified'
        self.assertIsNone(self.check('ncurses-low'))
        self.entry.update(nodsa='Minor issue', status='resolved')
        self.assertIsNone(self.check('ncurses-low'))

    def test_available_fix_blocks_even_with_open_vendor_status(self):
        self.entry['fixed_version'] = '4'
        self.assertIsNone(self.check('ncurses-low', match=False))

    def test_inventory(self):
        groups = self.policy['groups'].values()
        self.assertEqual(len({cve for g in groups for cve in g['advisories']}), 40)
        self.assertEqual(sum(len(items) for g in groups for items in g['advisories'].values()), 88)


def image_config():
    return dict(architecture='amd64', rootfs=dict(diff_ids=['sha256:fixture']),
                config=dict(User='1000:1000', Cmd=['python','server.py'], Env=['LANG=C.UTF-8']))


class ReleaseEvidence(unittest.TestCase):
    def setUp(self):
        self.config = image_config()
        self.profiles = {name: hashlib.sha256(name.encode()).hexdigest() for name in gate.PUBLIC_PROFILES}
        self.policy = dict(scope=gate.digest_json(self.config['rootfs']), profiles=dict(self.profiles))
        self.pending = dict(status='risk_needs_review', cve='CVE-2026-109089', purl='pkg:deb/debian/libxi6',
                            expires='2027-01-07', review=['scope_changed'])
        self.registries = {'public-risk.json': 'risk-hash', 'public-vex.json': 'vex-hash'}

    def summary(self, blocked=(), decisions=None, prepare=True, image='image-id', archive='archive-hash'):
        decisions = [self.pending] if decisions is None else decisions
        return gate.decision_summary(image, archive, {'UpdatedAt':'today'}, {'catalogVersion':'current'}, self.policy,
                                     self.config, self.profiles, self.registries, list(blocked), [], decisions, prepare)

    def test_legacy_profiles_do_not_match_public_scope(self):
        self.assertTrue(gate.profile_matches(self.policy, self.config, self.profiles))
        self.policy['profiles'] = {'Dockerfile':'old', 'compose.yaml':'old', 'compose.worker.yaml':'old'}
        self.assertFalse(gate.profile_matches(self.policy, self.config, self.profiles))

    def test_profile_hashes_cover_the_public_files_and_reject_links(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'deploy').mkdir()
            for name in self.profiles:
                (root/name).write_text(name)
            self.assertEqual(gate.profile_hashes(root), self.profiles)
            linked = root/'deploy/compose.complet.yaml'
            linked.unlink()
            linked.symlink_to(root/'Dockerfile')
            self.assertIsNone(gate.profile_hashes(root)['deploy/compose.complet.yaml'])

    def test_scope_change_keeps_proposal_and_requires_approval(self):
        self.config['rootfs']['diff_ids'].append('sha256:changed-interface')
        summary = self.summary(prepare=False)
        self.assertFalse(summary['profile_matches'])
        self.assertFalse(summary['distributable'])
        self.assertEqual(summary['pending'], [self.pending])
        request = summary['approval_request']
        self.assertEqual(request['sha256'], gate.digest_json(request['subject']))
        self.assertEqual(request['subject']['profiles'], self.profiles)

    def test_approval_is_bound_to_archive_image_profiles_and_registries(self):
        def approval(**changes):
            return self.summary(**changes)['approval_request']['sha256']
        initial = approval()
        self.assertNotEqual(initial, approval(archive='changed'))
        self.assertNotEqual(initial, approval(image='changed'))
        self.profiles['deploy/compose.ecoute.yaml'] = 'changed'
        self.assertNotEqual(initial, approval())
        previous = approval()
        self.registries['public-risk.json'] = 'changed'
        self.assertNotEqual(previous, approval())

    def test_blocker_or_unreviewable_scope_cannot_produce_approval_request(self):
        blocked = ['HIGH','CVE-2026-6653','libxml2','vulnerable']
        result = self.summary(blocked=[blocked])
        self.assertEqual(result['blocked'], [blocked])
        self.assertIsNone(result['approval_request'])
        self.pending['review'].append('review_outside_window')
        self.assertIsNone(self.summary()['approval_request'])
        self.pending['review'].pop()
        self.config['config']['Env'].append('DISPLAY=:1')
        self.assertIsNone(self.summary()['approval_request'])
        self.config['config']['Env'].pop()
        self.profiles['deploy/compose.complet.yaml'] = None
        self.assertIsNone(self.summary()['approval_request'])

    def test_proven_absence_does_not_count_as_a_risk_acceptance(self):
        proven = dict(self.pending, status='absent', review=[])
        result = self.summary(decisions=[proven], prepare=False)
        self.assertTrue(result['distributable'])
        self.assertEqual(result['not_affected'], [proven['cve']])
        self.assertFalse(result['pending'])
        self.assertIsNone(result['approval_request'])


class CommandLine(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.archive = self.root/'image.tar'
        config = dict(image_config(), os='linux')
        review = json.loads(Path(gate.__file__).with_name('noble-review.json').read_text())
        pkgs = [dict(Name=k, Version=v.split('-',1)[0], Release=v.split('-',1)[1])
                for k,v in review['packages'].items()]
        data = json.dumps(config).encode()
        digest = hashlib.sha256(data).hexdigest()
        with tarfile.open(self.archive, 'w') as archive:
            for name, content in [('manifest.json', b'[{"Config":"config.json","Layers":[]}]'), ('config.json',data)]:
                entry = tarfile.TarInfo(name)
                entry.size = len(content)
                archive.addfile(entry, io.BytesIO(content))
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        self.report = dict(SchemaVersion=2, ArtifactType='container_image', CreatedAt=now,
                           Metadata=dict(OS=dict(Family='ubuntu', Name='24.04'), ImageConfig=config,
                                         ImageID='sha256:'+digest),
                           Results=[dict(Type='ubuntu', Class='os-pkgs', Packages=pkgs), dict(Type='python-pkg', Packages=[{}])])
        (self.root/'db').mkdir()
        (self.root/'db/metadata.json').write_text(json.dumps(dict(Version=2, UpdatedAt=now)))
        (self.root/'kev.json').write_text(json.dumps(dict(count=1, vulnerabilities=[dict(cveID='CVE-2020-0001')],
                                                          dateReleased=now, catalogVersion='current')))
        (self.root/'debian.json').write_text('{}')
        (self.root/'source.json').write_text('{"SchemaVersion":2}')

    def invoke(self, name, *options):
        out = self.root/name
        (self.root/'image.json').write_text(json.dumps(self.report))
        result = subprocess.run([sys.executable, '-I', gate.__file__, *options, str(self.root),
                                 str(self.archive), str(out)], capture_output=True, text=True, timeout=10)
        return result, out

    def run_gate(self, name, *options):
        result, out = self.invoke(name, *options)
        self.assertTrue((out/'decision.json').is_file(), result.stderr)
        return result.returncode, json.loads((out/'decision.json').read_text())

    def test_prepare_can_never_authorize_even_clean_image(self):
        result, review = self.run_gate('prepare', '--prepare')
        self.assertEqual(result, 2)
        self.assertFalse(review['distributable'])
        self.assertEqual(review['blocked'], [])
        self.assertEqual(set(review['actual_profiles']), set(gate.PUBLIC_PROFILES))
        result, review = self.run_gate('strict')
        self.assertEqual(result, 0)
        self.assertTrue(review['distributable'])

    def test_unhandled_findings_remain_blocked_in_prepare(self):
        self.report['Results'][0]['Vulnerabilities'] = [
            dict(DataSource={'ID':'ubuntu'}, VulnerabilityID='CVE-2026-6653', Severity='CRITICAL', PkgName='libxml2', InstalledVersion='vulnerable')
        ]
        result, review = self.run_gate('blocked', '--prepare')
        self.assertEqual(result, 1)
        self.assertEqual(review['blocked'], [['CRITICAL','CVE-2026-6653','libxml2','vulnerable']])
        self.assertIsNone(review['approval_request'])
        self.assertFalse(review['distributable'])

    def test_prepare_rejects_source_secret_without_exporting_it(self):
        (self.root/'source.json').write_text('{"SchemaVersion":2,"Results":[{"Secrets":[{"Match":"fixture-private"}]}]}')
        result, out = self.invoke('unsafe', '--prepare')
        self.assertEqual(result.returncode, 1)
        self.assertIn('unsafe source scan', result.stderr)
        self.assertNotIn('fixture-private', result.stdout + result.stderr)
        self.assertFalse(out.exists())


if __name__ == '__main__':
    unittest.main()
