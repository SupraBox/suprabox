"""Private queue integration with temporary indexed files and fake profile snapshots."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from threading import Barrier
from concurrent.futures import ThreadPoolExecutor
import time
import unittest

import catalog
import community
import library_ui
import pipeline
import playlist_profiles
import queue_resume
import session_fixture
import server

URL = '/api/playlists/resume'
AUTH = ('admin','synthetic')
HEADERS = {'X-SupraBox':server.token}
A, B = 'a'*32, 'b'*32
if queue_resume.bp.name not in server.app.blueprints:
    server.app.register_blueprint(queue_resume.bp)


class Resume(unittest.TestCase):
    def use(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.use(patch.multiple(pipeline, STATE=self.root, LIBRARY=self.root))
        self.use(patch.object(server,'password',AUTH[1].encode()))
        self.use(patch.object(playlist_profiles.jelly_config,'connection',
                              return_value=dict(url='fake',key='fake',users={A:'Alice',B:'Bob'})))
        self.scope = dict(actor=A,profileIds=[A],serverId='fiction',expiresAt=time.time()+3600)
        self.use(patch.dict(server.app.config,QUEUE_RESUME_ACCESS=lambda:self.scope))
        self.client = server.app.test_client()
        self.files = {}
        self.items = {}
        for label in 'abc':
            path = self.root/(label+'.opus')
            path.write_bytes(b'fake')
            fid = catalog.key('library/'+path.name)
            self.files[fid] = dict(id=fid,title='Secret-'+label,artist='Studio',album='Rivages',root='library',
                                   seconds=120,rel=path.name,stamp=catalog.stamp(path))
            self.items[label] = dict(occurrenceId=label,fileId=fid)
        self.use(patch.dict(library_ui.data,files=self.files))
        self.cache = {u:dict(updated=time.time(),server='fake',files={
            fid:dict(itemId=fid,plays=0,favorite=False,rejected=False) for fid in self.files}) for u in (A,B)}
        self.use(patch.dict(community.cache,{'account:'+__import__('personal_access').INITIAL+':user:'+u+':playlistTracks':(0,self.cache[u]) for u in (A,B)},clear=True))
        self.body = dict(action='save',revision=self.get()['revision'],queue=list(self.items.values()),
                         currentId='b',positionMs=78000)

    def get(self):
        r = self.client.get(URL,auth=AUTH)
        self.assertEqual(r.status_code,200)
        self.assertIn('no-store',r.headers['Cache-Control'])
        self.assertTrue(r.json['paused'])
        return r.json

    def post(self, **kw):
        return self.client.post(URL,json=dict(self.body,**kw),auth=AUTH,headers=HEADERS)

    def save(self):
        response = self.post()
        self.assertEqual(response.status_code,200)
        self.assertTrue(response.json['paused'])
        self.body['revision'] = response.json['revision']

    def test_tab_reload(self):
        def reload():
            return self.client.post(URL,json=dict(self.body,action='reload',revision=None),
                                    auth=AUTH,headers=HEADERS)
        self.client.delete_cookie('supra_resume',path=URL)
        response=reload()
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json['positionMs'],78000)
        self.assertNotIn('Set-Cookie',response.headers)
        self.assertIn('no-store',response.headers['Cache-Control'])
        self.scope['allowedFileIds']=[self.items['c']['fileId']]
        restored=reload().json
        self.assertIsNone(restored['currentId'])
        self.assertEqual(restored['suggestedId'],'c')
        self.assertEqual(restored['unavailable'],2)
        self.assertFalse(self.get()['queue'])

    def test_duplicates_and_forget(self):
        self.body['queue'].append(dict(self.items['a'],occurrenceId='repeat'))
        self.save()
        row = self.get()
        self.assertEqual([x['occurrenceId'] for x in row['queue']],['a','b','c','repeat'])
        self.assertEqual((row['currentId'],row['positionMs']),('b',78000))
        self.assertNotIn('rel',row['queue'][0])
        self.assertEqual(row['queue'][0]['album'],'Rivages')
        db = self.root/'queue-resume/private.sqlite'
        self.assertNotIn(b'Secret-',db.read_bytes())
        self.assertNotIn(A.encode(),db.read_bytes())
        r = self.client.post(URL,json=dict(action='forget',revision=row['revision']),auth=AUTH,headers=HEADERS)
        self.assertEqual(r.status_code,200)
        self.assertEqual(self.post().status_code,409)
        self.assertEqual(self.get()['queue'],[])

    def test_isolation(self):
        self.save()
        self.assertFalse(server.app.test_client().get(URL,auth=AUTH).json['queue'])
        for changes in (dict(serverId='other'),dict(actor=B,profileIds=[B]),dict(actor='local',profileIds=['local'])):
            with patch.dict(self.scope,changes):
                self.assertFalse(self.get()['queue'])
                self.assertEqual(self.post().status_code,409)
        self.assertEqual(self.get()['currentId'],'b')
        for changes in (dict(expiresAt=0),dict(actor=B),dict(profileIds=[A,B])):
            with patch.dict(self.scope,changes):
                self.assertEqual(self.client.get(URL,auth=AUTH).status_code,403)
        self.cache[A]['updated']=0
        self.assertEqual(self.client.get(URL,auth=AUTH).status_code,403)

    def test_restricted_inventory(self):
        self.save()
        self.scope['allowedFileIds'] = []
        self.assertEqual(self.get()['unavailable'],3)
        self.assertEqual(self.post().status_code,409)
        self.scope['allowedFileIds'] = list(self.files)
        self.cache[A]['files'][self.items['b']['fileId']]['rejected']=True
        self.assertEqual(self.get()['suggestedId'],'c')
        self.assertNotIn('Secret-b',str(self.get()))
        self.scope['allowedFileIds']=None
        self.assertEqual(self.client.get(URL,auth=AUTH).status_code,403)

    def test_group_and_family(self):
        self.scope.update(profileIds=[A,B],consents={A:[A,B],B:[A,B]},family=True,
                          familyApproved={fid:f['stamp'] for fid,f in self.files.items()})
        self.body['revision']=self.get()['revision']
        self.save()
        self.cache[B]['files'].pop(self.items['a']['fileId'])
        self.scope['familyApproved'].pop(self.items['b']['fileId'])
        row=self.get()
        self.assertEqual((row['unavailable'],row['suggestedId'],row['currentId']),(2,'c',None))
        self.assertNotIn('Secret-b',str(row))
        self.assertEqual(self.post().status_code,409)
        self.scope['consents'].pop(A)
        self.assertEqual(self.client.get(URL,auth=AUTH).status_code,403)

    def test_indexed_checkpoint_and_strict_restore(self):
        with patch.object(catalog,'checked',side_effect=AssertionError('unexpected disk check')):
            self.save()
            self.save()
        with patch.object(catalog,'checked',wraps=catalog.checked) as checked:
            self.assertEqual(len(self.get()['queue']),3)
            self.assertEqual(checked.call_count,3)
        self.scope['allowedFileIds']=set()
        self.assertEqual(self.post().status_code,409)
        with patch.object(catalog,'checked',side_effect=AssertionError('denied file')):
            self.assertFalse(self.get()['queue'])

    def test_expired_during_restore(self):
        self.save()
        def expire(record):
            self.scope['expiresAt']=0
            return True
        with patch.object(queue_resume.playlist_catalog,'readable',side_effect=expire):
            self.assertEqual(self.client.get(URL,auth=AUTH).status_code,403)

    def test_local_files(self):
        self.scope = dict(actor='local',profileIds=['local'])
        self.body['revision']=self.get()['revision']
        self.save()
        (self.root/'b.opus').unlink()
        row=self.get()
        self.assertEqual((row['positionMs'],row['suggestedId']),(0,'c'))
        path=self.root/'b.opus'
        path.write_bytes(b'changed')
        self.files[self.items['b']['fileId']]['stamp']=catalog.stamp(path)
        self.assertEqual(self.post().status_code,409)
        (self.root/'c.opus').unlink()
        self.assertIsNone(self.get()['suggestedId'])
        (self.root/'a.opus').unlink()
        self.assertEqual(self.get()['unavailable'],3)

    def test_guard_and_inputs(self):
        self.assertEqual(self.client.get(URL).status_code,401)
        self.assertEqual(self.client.post(URL,auth=AUTH,json=self.body).status_code,403)
        for changes in (dict(action='preview'),dict(action='compare'),dict(positionMs=True),
                        dict(positionMs=-1),dict(positionMs=120000),dict(currentId='missing'),
                        dict(queue=[self.items['b']]*2),dict(queue=[]),dict(profileIds=['local']),
                        dict(queue=[dict(self.items['b'],fileId='a'*32+'-0')])):
            self.assertEqual(self.post(**changes).status_code,400)
        self.scope=None
        self.assertEqual(self.client.get(URL,auth=AUTH).status_code,403)

    def test_concurrent_writes(self):
        gate=Barrier(2)
        original=queue_resume._checkpoint
        def simultaneous(*args):
            row=original(*args)
            gate.wait(timeout=5)
            return row
        token=self.client.get_cookie('supra_resume',path=URL).value
        def write(pos):
            client=server.app.test_client()
            client.set_cookie('supra_resume',token,path=URL)
            return client.post(URL,auth=AUTH,headers=HEADERS,json=dict(self.body,positionMs=pos)).status_code
        with patch.object(queue_resume,'_checkpoint',simultaneous), ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(write,[3000,5000])),[200,409])
        self.assertIn(self.get()['positionMs'],(3000,5000))


if __name__=='__main__':
    unittest.main()
