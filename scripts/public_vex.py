"""Review the public AMD64 candidate and emit evidence bound to its archive."""
import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import sys
import tarfile

UTC = dt.timezone.utc
CHECKS = {
    'CVE-2026-115490': ('libmbedcrypto16', 'tls', 'CRITICAL'),
    'CVE-2026-116375': ('libmbedcrypto16', 'tls', 'CRITICAL'),
    'CVE-2026-52490': ('libtiff6', 'tiffcrop', 'HIGH'),
    'CVE-2026-119586': ('libsqlite3-0', 'sqlite3', 'HIGH'),
    'CVE-2026-74860': ('libxml2', 'xml_python', 'HIGH'),
}
VEX_SOURCES = {
    'libmbedcrypto16': 'mbedtls',
    'libtiff6': 'tiff',
    'libsqlite3-0': 'sqlite3',
    'libxml2': 'libxml2',
}
PUBLIC_PROFILES = (
    'Dockerfile',
    'deploy/compose.ecoute.yaml',
    'deploy/compose.organisation.yaml',
    'deploy/compose.complet.yaml',
)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def recent(value, now, days):
    stamp = dt.datetime.fromisoformat(value.split('.')[0] + '+00:00' if '.' in value and value.endswith('Z')
                                     else value.replace('Z', '+00:00'))
    return -dt.timedelta(minutes=5) <= now - stamp <= dt.timedelta(days=days)


def evidence(archive, image):
    # Inspect all layers, including deleted files. A false positive keeps the gate closed.
    files, present = {}, set()
    with tarfile.open(archive) as outer:
        manifest, = json.load(outer.extractfile('manifest.json'))
        config = outer.extractfile(manifest['Config']).read()
        require('sha256:' + hashlib.sha256(config).hexdigest() == image, 'image mismatch')
        for layer in manifest['Layers']:
            with tarfile.open(fileobj=outer.extractfile(layer), mode='r|*') as inner:
                for member in inner:
                    name = member.name.lower()
                    base = name.split('/')[-1]
                    if not member.isdir():
                        for marker in ('krb5kdc','kadmind','libkdb5','systemd-homed','dpkg-source','archive/tar.pm'):
                            if marker in name:
                                present.add(marker)
                    if not member.isdir() and base in ('tiffcrop', 'sqlite3'):
                        present.add(base)
                    if 'libmbedtls' in base or 'libmbedx509' in base:
                        present.add('tls')
                    if ('libxml2mod' in base or base.startswith(('libxml2.py', 'libxml2.cpython'))
                            or 'packages/libxml2/' in name):
                        present.add('xml_python')
                    if member.isfile() and base.startswith(('libmbedcrypto.so.', 'libxml2.so.', 'libsqlite3.so.', 'libtiff.so.')):
                        files[name] = hashlib.sha256(inner.extractfile(member).read()).hexdigest()
    return (files, present), json.loads(config)


def digest_json(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def profile_hashes(root):
    hashes = {}
    for name in PUBLIC_PROFILES:
        path = root / name
        regular = not path.parent.is_symlink() and not path.is_symlink() and path.is_file()
        hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest() if regular else None
    return hashes


def runtime_profile(config):
    runtime = config['config']
    return (runtime['User'] == '1000:1000'
            and runtime['Cmd'] == ['python', 'server.py'] and not runtime.get('Entrypoint')
            and 'LANG=C.UTF-8' in runtime['Env']
            and not any(k.startswith(('DISPLAY=', 'LC_', 'XAUTHORITY=', 'LANGUAGE=', 'WAYLAND_DISPLAY=',
                                      'LOCPATH=', 'GCONV_PATH=', 'TERMINFO=', 'TERMINFO_DIRS='))
                        for k in runtime['Env']))


def profile_matches(policy, config, profiles):
    return (runtime_profile(config) and all(profiles.values())
            and digest_json(config['rootfs']) == policy['scope'] and profiles == policy['profiles'])


def review_current(record, now):
    start, end = (dt.date.fromisoformat(record[key]) for key in ('reviewed', 'expires'))
    return start <= now.date() < end <= start + dt.timedelta(days=14)


def debian_open(debian, source, cve):
    entry = debian.get(source, {}).get(cve, {}).get('releases', {}).get('trixie', {})
    return entry if entry.get('status') == 'open' and not entry.get('fixed_version') else None


def contextual(policy, debian, matches, v, present, now):
    cve = v['VulnerabilityID']
    purl = v['PkgIdentifier']['PURL']
    for group in policy['groups'].values():
        if purl not in group['advisories'].get(cve, []) or not group['reason']:
            continue
        entry = debian_open(debian, group['source'], cve)
        if entry is None:
            return None
        flags = []
        if not matches:
            flags.append('scope_changed')
        if not policy['owner'] or not review_current(policy, now):
            flags.append('review_outside_window')
        if group['status'] == 'absent' and group['missing'] and present.isdisjoint(group['missing']):
            return ('absence_needs_review' if flags else 'absent'), group, flags
        if group['status'] == 'low' and entry.get('nodsa','').startswith('Minor issue'):
            return ('risk_needs_review' if flags else 'conditional'), group, flags
    return None


def decide(report, db, kev, rules, proof, now, context=None):
    meta = report['Metadata']
    os = meta['OS']
    noble = (os['Family'], os['Name']) == ('ubuntu', '24.04')
    require(report['SchemaVersion'] == 2 and report['ArtifactType'] == 'container_image'
            and meta['ImageConfig']['architecture'] == 'amd64' and (noble or
            (os['Family'],os['Name']) == ('debian','13.8')) and not os.get('EOSL'), 'unexpected target')
    require(db['Version'] == 2 and recent(db['UpdatedAt'], now, 2)
            and recent(report['CreatedAt'], now, 1), 'stale scan')
    known = {k['cveID'] for k in kev['vulnerabilities']}
    require(known and len(known) == kev['count'] and recent(kev['dateReleased'], now, 10), 'invalid KEV')
    results = report['Results']
    if noble:
        # Never borrow Debian VEX entries or Debian vendor risk classifications.
        context, rules = None, {}
        require(all(r.get('Type') == 'ubuntu' for r in results if r.get('Class') == 'os-pkgs'),
                'unexpected OS inventory')
        require(all(v.get('DataSource', {}).get('ID') == 'ubuntu' for r in results
                    if r.get('Type') == 'ubuntu' for v in r.get('Vulnerabilities', [])),
                'unexpected OS advisory source')
    require({os['Family'], 'python-pkg'} <= {r.get('Type') for r in results if r.get('Packages')}, 'missing inventory')
    files, present = proof
    blocked, accepted = [], []
    for r in results:
        require(not r.get('Secrets') and not r.get('Error'), 'unsafe scan')
        packages = {p['Identifier']['PURL'] for p in r.get('Packages', []) if 'PURL' in p.get('Identifier', {})}
        for v in r.get('Vulnerabilities', []):
            cve, level = v['VulnerabilityID'], v['Severity']
            if level in ('LOW', 'MEDIUM', 'UNKNOWN') and cve not in known and not v.get('FixedVersion'):
                continue
            rule = rules.get(cve)
            purl = v.get('PkgIdentifier', {}).get('PURL')
            eligible = (cve not in known and not v.get('FixedVersion') and purl in packages
                        and r.get('Class') == 'os-pkgs' and r.get('Type') == v.get('DataSource', {}).get('ID') == 'debian')
            if context and eligible and level == 'HIGH' and v.get('Status') in ('affected', 'fix_deferred'):
                policy, debian, matches, decisions = context
                finding = contextual(policy, debian, matches, v, present, now)
                if finding:
                    state, group, flags = finding
                    decisions.append(dict(cve=cve, purl=purl, status=state, reason=group['reason'],
                                          expires=policy['expires'], severity=level, review=flags,
                                          package=v['PkgName'], version=v['InstalledVersion']))
                    continue
            if (rule and cve in CHECKS and eligible and v.get('Status') == 'affected'
                    and (v['PkgName'], rule['check'], level) == CHECKS[cve]
                    and rule['purl'] == purl and v['InstalledVersion'] == rule['version']
                    and rule['check'] not in present and files.get(rule['path']) == rule['sha256']
                    and rule['status'] == 'not_affected' and rule['reviewer'] and rule['reason']
                    and (not context or debian_open(context[1], VEX_SOURCES[v['PkgName']], cve))):
                if review_current(rule, now):
                    accepted.append(cve)
                    continue
                if context:
                    context[3].append(dict(cve=cve, purl=purl, status='absence_needs_review',
                                           reason=rule['reason'], expires=rule['expires'], severity=level,
                                           review=['review_outside_window'], package=v['PkgName'],
                                           version=v['InstalledVersion']))
                    continue
            blocked.append([level, cve, v['PkgName'], v['InstalledVersion']])
    return blocked, accepted


def decision_summary(image, digest, db, kev, policy, config, profiles, registries, blocked, accepted, decisions, prepare):
    matches = profile_matches(policy, config, profiles)
    pending = sorted((item for item in decisions if item['status'] != 'absent'),
                     key=lambda item: (item['cve'], item['purl']))
    absent = [item for item in decisions if item['status'] == 'absent']
    summary = dict(image=image, archive=digest, db=db['UpdatedAt'], kev=kev['catalogVersion'],
                   blocked=blocked, not_affected=sorted(set(accepted + [item['cve'] for item in absent])),
                   profile_matches=matches, decisions=decisions, profiles=policy['profiles'],
                   actual_profiles=profiles, pending=pending, prepare=prepare,
                   rootfs=digest_json(config['rootfs']), reviewed_rootfs=policy['scope'],
                   distributable=not (blocked or pending or prepare),
                   requires_signed_profile=any(item['status'] in ('conditional', 'risk_needs_review') for item in pending),
                   approval_request=None)
    current = all('review_outside_window' not in item['review'] for item in pending)
    if pending and not blocked and current and runtime_profile(config) and all(profiles.values()):
        # A request describes what to verify in the protected release stage.
        # It never enables distribution in this process.
        subject = dict(version=1, image=image, archive=digest, rootfs=summary['rootfs'],
                       profiles=profiles, registries=registries, pending=pending,
                       expires=min(item['expires'] for item in pending))
        summary['approval_request'] = dict(subject=subject, sha256=digest_json(subject))
    return summary


def noble_review(report, kev, profiles, now):
    # Medium findings stay in the raw scan. This register grants no VEX exceptions.
    review = json.loads(Path(__file__).with_name('noble-review.json').read_text())
    require(review_current(review, now), 'expired Noble review')
    require(profiles == review['profiles'], 'unreviewed profiles')
    require(len(set(review['monitor'])) == 7 and
            set(review['monitor']).isdisjoint(x['cveID'] for x in kev['vulnerabilities']),
            'Noble advisory needs review')
    pkgs = [p for r in report['Results'] if r['Type'] == 'ubuntu' for p in r['Packages']]
    for name, version in review['packages'].items():
        require([p['Version'] + '-' + p['Release'] for p in pkgs if p['Name'] == name] == [version],
                'review package version: ' + name)
    return review


def main(folder, archive, out, *, prepare=False):
    def read(name):
        return json.loads((folder / name).read_text())

    source = read('source.json')
    require(source.get('SchemaVersion') == 2 and
            all(not row.get('Secrets') and not row.get('Error') for row in source.get('Results') or []),
            'unsafe source scan')
    report, db, kev = read('image.json'), read('db/metadata.json'), read('kev.json')
    rules = json.loads(Path(__file__).with_name('public-vex.json').read_text())
    now = dt.datetime.now(UTC)
    image = report['Metadata']['ImageID']
    policy = json.loads(Path(__file__).with_name('public-risk.json').read_text())
    root = Path(__file__).resolve().parents[1]
    proof, config = evidence(archive, image)
    require(config.get('architecture') == report['Metadata']['ImageConfig']['architecture'], 'image architecture mismatch')
    profiles = profile_hashes(root)
    require(report['Metadata']['OS']['Family'] == 'ubuntu', 'expected Ubuntu release')
    review = noble_review(report, kev, profiles, now)
    require(runtime_profile(config) and all(profiles.values()), 'unsafe runtime or profiles')
    require(config.get('os') == 'linux', 'expected Linux')
    registries = {name: hashlib.sha256((root / 'scripts' / name).read_bytes()).hexdigest()
                  for name in ('public-risk.json', 'public-vex.json')}
    decisions = []
    context = None
    blocked, accepted = decide(report, db, kev, rules, proof, now, context)
    sha = hashlib.sha256()
    with archive.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            sha.update(chunk)
    digest = sha.hexdigest()
    product = {'@id': 'urn:sha256:' + digest, 'hashes': {'sha-256': digest}}
    statements = []
    absent = [item for item in decisions if item['status'] == 'absent']
    for rule in [dict(rules[cve], cve=cve) for cve in sorted(set(accepted))] + absent:
        cve = rule['cve']
        statements.append(dict(vulnerability={'@id': 'https://security-tracker.debian.org/tracker/' + cve, 'name': cve},
                               products=[dict(product, subcomponents=[{'@id': rule['purl']}])],
                               status='not_affected', justification='vulnerable_code_not_present',
                               impact_statement=rule['reason'] + ' Review before ' + rule['expires']))
    out.mkdir()
    # Do not export the raw scanner output (may include sensitive material).
    for level in ('CRITICAL', 'HIGH'):
        print(level, 'blocked:', sum(row[0] == level for row in blocked))
    if statements:
        vex = {'@context': 'https://openvex.dev/ns/v0.2.0', '@id': 'urn:sha256:' + digest + '#vex',
               'author': 'SupraBox', 'timestamp': now.isoformat(), 'version': 1, 'statements': statements}
        (out / 'openvex.json').write_text(json.dumps(vex, indent=2))
    summary = decision_summary(image, digest, db, kev, policy, config, profiles, registries,
                               blocked, accepted, decisions, prepare)
    summary.update(profile_matches=True, profiles=review['profiles'], noble_review=review,
                   reviewed_rootfs=None)
    (out / 'decision.json').write_text(json.dumps(summary, indent=2))
    print('VEX:', summary['not_affected'], 'Pending:', len(summary['pending']),
          'Blocked:', len(blocked), 'Distinct:', len({b[1] for b in blocked}))
    if blocked:
        return 1
    return 0 if summary['distributable'] else 2


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--prepare', action='store_true', help='review only; never authorizes distribution')
    parser.add_argument('folder', type=Path)
    parser.add_argument('archive', type=Path)
    parser.add_argument('out', type=Path)
    args = parser.parse_args()
    sys.exit(main(args.folder, args.archive, args.out, prepare=args.prepare))
