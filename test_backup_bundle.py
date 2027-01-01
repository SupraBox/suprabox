"""Cold backup and real startup using only synthetic offline fixtures."""
from contextlib import closing
import fcntl
import os
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet

import backup_bundle as b
import isolated_restore as r
import recovery_cli
import server
import community
import preferences
import personal_access
import playlist_ui


def boot_restored(root):
    """Run in a new interpreter, without any file handles or caches from setup."""
    import library_ui as lib
    for name in ('state','archive','library','inbox','export'):
        setattr(server.m,name.upper(),root/name)
    server.init()
    try:
        community.init()
        preferences.init()
        assert preferences.values()['OPUS_KBPS']==192
        assert server.jobs()[0]['id']=='demo'
        browser=server.app.test_client()
        assert browser.get('/auth/session').json['user'] is None
        csrf=browser.get('/auth/session').json['csrf']
        assert browser.post('/auth/login',headers={'X-SupraBox':csrf},
                            json=dict(username='listener',password='fixture local password only')).status_code==200
        assert browser.get('/admin/users').status_code==403
        lib.refresh()
        assert len(lib.data['files'])==2
        for key,row in lib.data['files'].items():
            track=root/row['root']/row['rel']
            with browser.get('/listen/stream/'+key,headers={'Range':'bytes=0-63'}) as response:
                assert response.status_code==206 and response.data==track.read_bytes()[:64]
            assert browser.get('/listen/signal/'+key+'?mode=track').json['db']==-6
    finally:
        server.db.close()
        server.guard_file.close()


class Backup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.state, self.target, self.dest = root/'state', root/'blank', root/'snapshot'
        self.media = {k:root/k for k in ('archive','library','inbox')}
        for path in (self.state, self.target, *self.media.values()):
            path.mkdir(mode=0o700)
        self.key = Fernet.generate_key()
        self.password = 'fixture local password only'
        self.browser = server.app.test_client()
        self.fixture = patch.object(server.m, 'STATE', self.state)
        self.fixture.start()
        self.addCleanup(self.fixture.stop)
        (self.state/'worker.lock').touch()
        env=patch.dict('os.environ',SUPRABOX_PASSWORD=self.password)
        env.start()
        self.addCleanup(env.stop)
        server.accounts.init(self.password)
        self.login(self.browser)
        csrf = self.browser.get('/auth/session').json['csrf']
        created = self.browser.post('/admin/users',headers={'X-SupraBox':csrf},
                                    json=dict(action='create',username='listener',password=self.password))
        self.assertEqual(created.status_code,200)
        community.init()
        community.store('settings-v1', dict(OPUS_KBPS=192))
        with closing(sqlite3.connect(self.state/'queue.sqlite')) as db, db:
            db.execute('CREATE TABLE jobs(id TEXT PRIMARY KEY,data TEXT)')
            db.execute('INSERT INTO jobs VALUES(?,?)', ('demo', json.dumps(dict(id='demo', status='review'))))
        with patch.object(playlist_ui,'access',return_value=dict(accountKey=personal_access.INITIAL)):
            with playlist_ui.database() as (db,actor):
                db.execute("INSERT INTO notes VALUES(?,?,?,?)",(actor,'one','1','demo playlist'))
        (self.state/'jellyfin-connection.json').write_text('{"key":"private-demo-only"}')
        for folder in ('work','history','backups','trash','queue-resume'):
            (self.state/folder).mkdir()
            (self.state/folder/'record').write_bytes(b'journal')
        (self.media['archive']/'track.flac').write_bytes(b'X'*(b.BLOCK+7))
        (self.media['library']/'track.opus').write_bytes(b'encoded')

    def login(self, browser):
        csrf = browser.get('/auth/session').json['csrf']
        res = browser.post('/auth/login', headers={'X-SupraBox':csrf},
                           json=dict(username='admin', password=self.password))
        self.assertEqual(res.status_code,200)

    def save(self, full=False):
        return b.create(self.state,self.media,self.dest,self.key,include_media=full)['id']

    def restore(self, ident, **kw):
        return r.restore(self.dest,self.key,self.target,confirm_id=ident,**kw)

    def test_split(self):
        import split_storage as split
        fast,slow=self.state.parent/'fast',self.state.parent/'slow'
        fast.mkdir()
        slow.mkdir()
        (self.state/'work').mkdir(exist_ok=True)
        (self.state/'work'/'audio').write_bytes(b"fixture")
        split.migrate(self.state,fast,slow)
        self.assertFalse(list(fast.iterdir()) or list(slow.iterdir()))
        split.migrate(self.state,fast,slow,True)
        self.assertFalse((fast/'work').exists())
        self.assertEqual((slow/'work'/'audio').read_bytes(),b"fixture")
        with self.assertRaises(ValueError):
            split.validate(fast,fast)
        with patch.dict('os.environ',SUPRABOX_BULK_DIR=str(slow)):
            result=b.create(fast,self.media,self.dest,self.key)
            self.restore(result['id'])
            self.assertTrue(list(self.target.rglob('bulk/work/audio')))

    def test_connection_key_separate(self):
        import secret_store
        secret_store.migrate(self.state)
        path = self.state / 'jellyfin-connection.json'
        self.assertNotIn('private-demo-only',path.read_text())
        state = self.restore(self.save())/'state'
        self.assertFalse((state/secret_store.KEY).exists())
        with self.assertRaises(RuntimeError):
            secret_store.migrate(state)
        with patch.dict(os.environ, SUPRABOX_KEY_FILE=str(self.state/secret_store.KEY)):
            secret_store.migrate(state)
            self.assertEqual(secret_store.read(state/path.name)['key'],'private-demo-only')

    def test_blank_install(self):
        plan = b.preview(self.state,self.media,self.dest)
        self.assertFalse(plan['volumes']['archive']['included'])
        self.assertEqual(plan['volumes']['archive']['bytes'],b.BLOCK+7)
        (self.state/'jelly-link.key').write_bytes(b'test-key')
        with server.accounts._db(True) as db:
            db.execute("INSERT INTO jelly_links VALUES ('local-admin','account',x'AB')")
        ident = self.save()
        for file in self.dest.iterdir():
            self.assertNotIn(b'private-demo-only',file.read_bytes())
            self.assertEqual(file.stat().st_mode & 0o777,0o600)
        self.assertEqual(r.preview(self.dest,self.key,self.target)['id'],ident)
        installed = self.restore(ident)
        self.assertEqual(installed,r.current(self.target))
        self.assertFalse((installed/'archive').exists())
        state = installed/'state'
        self.assertFalse((state/'jelly-link.key').exists())
        with closing(sqlite3.connect(state/'accounts.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM jelly_links').fetchone()[0],0)
        self.assertEqual((state/'jellyfin-connection.json').stat().st_mode & 0o777,0o600)
        self.assertEqual((state/'backups/record').read_bytes(),b'journal')
        for folder,count in ((self.state,1),(state,0)):
            with closing(sqlite3.connect(folder/'accounts.sqlite3')) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM sessions').fetchone()[0],count)
        with patch.object(server.m,'STATE',state), patch.object(community,'cache',{}):
            server.init()
            try:
                self.assertEqual(server.jobs()[0]['id'],'demo')
                community.init()
                preferences.init()
                self.assertEqual(preferences.values()['OPUS_KBPS'],192)
                self.assertIsNone(self.browser.get('/auth/session').json['user'])
                fresh = server.app.test_client()
                self.login(fresh)
                self.assertEqual(fresh.get('/admin/users').status_code,200)
                with self.assertRaises(BlockingIOError):
                    r.rollback(self.target,confirm_id=ident)
                member = server.app.test_client()
                csrf = member.get('/auth/session').json['csrf']
                logged = member.post('/auth/login', headers={'X-SupraBox':csrf},
                                     json=dict(username='listener',password=self.password))
                self.assertEqual(logged.status_code,200)
                self.assertEqual(member.get('/api').json['jobs'],[])
                for path in ['/admin/users','/admin/oidc','/api/backups','/api/storage','/api/activity']:
                    self.assertEqual(member.get(path).status_code,403)
                self.assertEqual(member.post('/admin/users',headers={'X-SupraBox':logged.json['csrf']},
                                             json=dict(action='role',id='local-admin',role='user')).status_code,403)
                with patch.object(playlist_ui,'access',return_value=dict(accountKey=personal_access.INITIAL)):
                    with playlist_ui.database() as (db,actor):
                        self.assertEqual(db.execute('SELECT body FROM notes WHERE actor=?',(actor,)).fetchone()[0],
                                         'demo playlist')
            finally:
                server.db.close()
                server.guard_file.close()

    def test_media_resume_and_rollback(self):
        first = self.restore(self.save())
        self.dest = self.dest.with_name('full')
        ident = self.save(True)
        def stop(done,total):
            if done == total-2:
                raise InterruptedError
        with self.assertRaises(InterruptedError):
            self.restore(ident,progress=stop)
        self.assertEqual(r.current(self.target),first)
        self.assertGreater(r.preview(self.dest,self.key,self.target)['alreadyVerified'],0)
        second = self.restore(ident)
        for k,f in [('archive','track.flac'),('library','track.opus')]:
            self.assertEqual((second/k/f).read_bytes(),(self.media[k]/f).read_bytes())
        self.assertEqual(r.rollback(self.target,confirm_id=ident),first)
        self.assertTrue(second.is_dir())

    def test_integrity(self):
        ident = self.save()
        with self.assertRaises(ValueError):
            b.inspect(self.dest,Fernet.generate_key())
        with self.assertRaises(ValueError):
            self.restore('not-confirmed')
        path = self.dest/'payload'
        path.write_bytes(path.read_bytes()[:-3])
        with self.assertRaises(ValueError):
            self.restore(ident)
        self.assertIsNone(r.current(self.target))

    def test_abandon_untrusted_resume(self):
        ident = self.save()
        def stop(done,total):
            if done == total:
                raise InterruptedError
        with self.assertRaises(InterruptedError):
            self.restore(ident,progress=stop)
        stage = self.target/ident
        (stage/'state/history/record').write_bytes(b'changed')
        with self.assertRaises(ValueError):
            self.restore(ident)
        self.assertIsNone(r.abandon(self.target,confirm_id=ident))
        self.assertTrue(stage.is_dir())
        self.dest = self.dest.with_name('replacement')
        self.assertEqual(self.restore(self.save()),r.current(self.target))

    def test_operator(self):
        main = recovery_cli.main
        key = str(self.target.parent/'key')
        main(['keygen',key])
        with self.assertRaises(FileExistsError):
            main(['keygen',key])
        mounts = ['--state',str(self.state)]
        for name, path in self.media.items():
            mounts.extend(['--'+name,str(path)])
        bundle = str(self.dest)
        args = [bundle,'--key',key]
        target = ['--target',str(self.target)]
        self.assertEqual(main(['preview',bundle,*mounts])['space']['missing'],0)
        ident = main(['create',*args,*mounts])['id']
        self.assertEqual(main(['inspect',*args])['id'],ident)
        self.assertEqual(main(['check',*args,*target])['space']['missing'],0)
        confirm = ['--confirm-id',ident]
        self.assertEqual(main(['restore',*args,*target,*confirm])['active'],ident)
        self.assertEqual(main(['current',*target])['active'],ident)
        self.assertIsNone(main(['rollback',*target,*confirm])['active'])

    def test_manifest(self):
        self.save()
        doc = b.manifest(self.dest,self.key)
        path = self.dest/'manifest'
        forbidden = dict(path='state/jelly-link.key',directory=False,mtime=0,size=0,sha256='0'*64)
        for change in (dict(version=99),dict(entries=doc['entries']*2),
                       dict(entries=[*doc['entries'],forbidden]),
                       dict(entries=[dict(path='../escape',directory=True,mtime=0)])):
            path.write_bytes(Fernet(self.key).encrypt(json.dumps(dict(doc,**change)).encode()))
            with self.assertRaises(ValueError):
                b.manifest(self.dest,self.key)
            with self.assertRaises(ValueError):
                r.preview(self.dest,self.key,self.target)
        self.assertFalse((self.target.parent/'escape').exists())

    def test_locks_rights_and_capacity(self):
        with (self.state/'worker.lock').open() as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.save()
        with patch.object(b.shutil,'disk_usage') as disk:
            disk.return_value.free = 1
            with self.assertRaises(OSError):
                self.save()
        self.assertFalse(self.dest.exists())
        ident = self.save()
        with patch.object(b.shutil,'disk_usage') as disk:
            disk.return_value.free = 1
            with self.assertRaises(OSError):
                self.restore(ident)
        self.target.chmod(0o755)
        with self.assertRaises(ValueError):
            self.restore(ident)
        self.target.chmod(0o700)
        (self.target/'existing').touch()
        with self.assertRaises(ValueError):
            self.restore(ident)

    def test_link_and_corruption(self):
        link = self.state/'link'
        link.symlink_to(self.media['archive'])
        with self.assertRaises(ValueError):
            self.save()
        link.unlink()
        (self.state/'corrupt.sqlite').write_bytes(b'not a database')
        with self.assertRaises(ValueError):
            self.save()
        self.assertFalse(self.dest.exists())

    def test_full_clean_process(self):
        import listen_history
        import shared_playlists
        self.media['export']=self.state.parent/'export'
        self.media['export'].mkdir()
        (self.media['export']/'empty').mkdir()
        (self.media['export']/'delivery.txt').write_bytes(b'delivery')
        (self.media['inbox']/'incoming.txt').write_bytes(b'incoming')
        for volume,ext in [('archive','flac'),('library','opus')]:
            server.m.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','sine=d=1',
                          '-metadata','REPLAYGAIN_TRACK_GAIN=-6 dB',self.media[volume]/('track.'+ext)])
        with listen_history.database() as db:
            db.execute("INSERT INTO consent VALUES ('a','jellyfin','profile')")
            db.execute("INSERT INTO outbox VALUES ('a','1','jellyfin','profile','pending')")
            db.execute("INSERT INTO listens VALUES ('a','1','song','stamp',5,10,'skip',0,1)")
        with shared_playlists.database() as db:
            db.execute("INSERT INTO lists VALUES ('x','a','Demo',1,5)")
            db.execute("INSERT INTO songs VALUES ('x','file','stamp',1)")
            db.executemany("INSERT INTO members VALUES ('x',?,?,1)",[('a','owner'),('b','editor')])
        with closing(sqlite3.connect(self.state/'listens.sqlite')) as db:
            db.execute('PRAGMA journal_mode=WAL')
        (self.state/'jelly-link.key').write_bytes(b'excluded')
        self.assertFalse(any(self.target.iterdir()))
        ident=self.save(True)
        report=b.inspect(self.dest,self.key)
        self.assertTrue(all(v['included'] for v in report['volumes'].values()))
        installed=self.restore(ident)
        self.assertEqual(installed,r.current(self.target))
        for name,volume in report['volumes'].items():
            files=[p for p in (installed/name).rglob('*') if p.is_file()]
            self.assertEqual(volume['savedFiles'],len(files))
            self.assertEqual(volume['savedBytes'],sum(p.stat().st_size for p in files))
        self.assertGreaterEqual(report['volumes']['state']['databases'],5)
        for volume,source in self.media.items():
            for path in source.iterdir():
                restored=installed/volume/path.name
                if path.is_dir():
                    self.assertTrue(restored.is_dir())
                else:
                    self.assertEqual(restored.read_bytes(),path.read_bytes())
        state=installed/'state'
        for name in b.OMIT:
            self.assertFalse((state/name).exists())
        for folder,live in ((state,False),(self.state,True)):
            with closing(sqlite3.connect(folder/'listens.sqlite')) as db:
                for table in ('consent','outbox'):
                    self.assertEqual(db.execute('SELECT count(*) FROM '+table).fetchone(),(int(live),))
                self.assertEqual(db.execute('SELECT owner FROM listens').fetchall(),[('a',)])
            with closing(sqlite3.connect(folder/'shared-playlists.sqlite')) as db:
                self.assertEqual(db.execute('SELECT approved FROM songs').fetchone(),(int(live),))
                self.assertEqual(db.execute('SELECT count(*) FROM members').fetchone(),(1+int(live),))
                self.assertEqual(db.execute('SELECT revision FROM lists').fetchone(),(5 if live else 6,))
        subprocess.run([sys.executable,'-c',
                        'import sys, test_backup_bundle as t; t.boot_restored(t.Path(sys.argv[1]))',
                        str(installed)],check=True,timeout=30)

    def test_closed_wal(self):
        path=self.state/'closed.sqlite'
        with closing(sqlite3.connect(path)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE records(v)')
        installed=self.restore(self.save())
        self.assertFalse(list(self.state.glob('closed.sqlite-*')))
        self.assertFalse(list((installed/'state').glob('closed.sqlite-*')))

    def test_committed_wal(self):
        with closing(sqlite3.connect(self.state/'wal.sqlite')) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE records(v)')
            db.execute('INSERT INTO records VALUES (42)')
            db.commit()
            installed = self.restore(self.save())
        with closing(sqlite3.connect(installed/'state/wal.sqlite')) as db:
            self.assertEqual(db.execute('SELECT v FROM records').fetchone(),(42,))
        self.assertFalse((installed/'state/wal.sqlite-wal').exists())


if __name__ == '__main__':
    unittest.main()
