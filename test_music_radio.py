import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from flask import Flask
import accounts
import catalog
import library_ui
import listen_history
import music_radio as radio
import shared_playlists as shared

SHARED = '/api/playlists/shared'
RADIO = '/api/music/radio'
RECS = '/api/music/recommendations'
A,B,C,D,E = [c*32 for c in 'abcde']


class Music(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.user = 'alice'
        self.app = Flask(__name__)
        self.app.testing = True
        for bp in (listen_history.bp,radio.bp,shared.bp):
            self.app.register_blueprint(bp)
        self.client = self.app.test_client()
        self.rows = [dict(fileId=k,recordingId=rec,artist=artist,title=k,genres={style},
                          playable=True,energy=60,traits=set(),durationMs=120000)
                     for k,rec,artist,style in [(A,'a','Alice','rap'),(B,'b','Bob','rock'),
                        (C,'c','Caro','rock'),(D,'a','Alice','rap'),(E,'e','Eve','jazz')]]
        self.files = {t['fileId']:dict(id=t['fileId'],codec='Opus',album='Rivages',root='library',rel=t['fileId']+'.opus',stamp=[1]) for t in self.rows}
        for change in (patch.object(accounts,'current_user',lambda:dict(id=self.user) if self.user else None),
                       patch.object(listen_history.pipeline,'STATE',Path(tmp.name)),
                       patch.object(library_ui,'data',dict(files=self.files)),
                       patch.object(radio,'get_features',None),
                       patch.object(radio.playlist_profiles,'inventory',lambda:self.rows),
                       patch.object(listen_history.playlist_catalog,'tracks',lambda ids:[t for t in self.rows if t['fileId'] in ids])):
            change.start()
            self.addCleanup(change.stop)

    def test_radio(self):
        def page(**body):
            return self.client.post(RADIO,json=body).json
        first = page(fileId=B,count=1)
        self.assertEqual(first['tracks'][0]['fileId'],C)
        later = page(fileId=B,seen=first['seen'])
        self.assertEqual({t['fileId'] for t in later['tracks']},{A,E})
        self.assertTrue(later['exhausted'])
        self.assertEqual(page(artist='bob',count=1)['tracks'][0]['fileId'],B)
        self.assertEqual(page(artist='bob',count=1)['tracks'][0]['album'],'Rivages')
        self.assertEqual(self.client.post(RADIO,json=dict(artist='unknown')).status_code,404)
        self.assertEqual(self.client.post(RADIO,json=dict(artist='Bob',fileId=B)).status_code,400)
        self.rows[0]['playable']=False
        self.assertEqual(self.client.post(RADIO,json=dict(fileId=A)).status_code,404)
        self.user=None
        self.assertEqual(self.client.post(RECS,json={}).status_code,401)

    def test_radio_sources(self):
        def add(codec,root,recording='c'):
            rel='song.'+codec.lower()
            fid=catalog.key(root+'/'+rel)
            self.files[fid]=dict(id=fid,root=root,codec=codec,rel=rel,stamp=[1],
                                 release='album',recording=recording,disc=1,n=3,seconds=120)
            return fid
        opus=add('Opus','library')
        flac=add('FLAC','archive')
        self.rows[2]['fileId']=opus
        with patch('source_selection._readable',return_value=True):
            for url,body in ((RADIO,dict(fileId=B)),(RECS,{})):
                result=self.client.post(url,json=body).json
                track,=[t for t in result['tracks'] if t['fileId']==opus]
                self.assertEqual([x['id'] for x in track['files']],[flac,opus])
                self.assertTrue(track['files'][0]['automatic'])
                self.assertNotIn(flac,result['seen'])
                self.assertNotIn('rel',track['files'][0])
            self.assertIn(opus,self.client.post(RADIO,json=dict(fileId=flac)).json['seen'])
            self.files[flac]['recording']='other'
            track=self.client.post(RADIO,json=dict(fileId=B,count=1)).json['tracks'][0]
            self.assertEqual([x['id'] for x in track['files']],[opus])
            self.assertEqual(self.client.post(RADIO,json=dict(fileId=flac)).status_code,404)

    def test_signals(self):
        def ids():
            return [r['fileId'] for r in self.client.post(RECS,json={}).json['tracks']]
        self.assertEqual(ids()[0],A)
        self.client.post('/api/listens/consent',json=dict(service='history',enabled=True))
        for fid,played,reason in [(A,1000,'skip'),(B,100000,'ended')]:
            self.client.post('/api/listens',json=dict(id=fid,eventId=fid,playedMs=played,durationMs=120000,reason=reason))
        self.assertEqual(ids()[0],C)
        self.assertNotIn(A,ids())
        self.assertNotIn(D,ids())
        self.user='bob'
        self.assertEqual(ids()[0],A)
        self.user='alice'
        self.files[A]['stamp']=[2]
        self.assertIn(A,ids())

    def test_features(self):
        for confidence,energy,expected in [(None,None,60),(.3,.4,60),(.9,.4,40),(.9,0,0),(.9,1.3,60)]:
            with patch.object(radio,'get_features',return_value=dict(confidence=confidence,energy=energy,bpm=123)):
                self.assertEqual(radio.enrich(self.rows[0])['energy'],expected)
        self.assertEqual(self.rows[0]['energy'],60)

    def setup_list(self,family=False,right='editor'):
        self.user='bob'
        self.member = self.client.get(SHARED).json['memberId']
        self.user='alice'
        self.ref = self.client.post(SHARED,json=dict(action='create',name='Nos titres',family=family)).json
        self.path = SHARED+'/'+self.ref['id']
        self.change('invite',memberId=self.member,role=right)
        self.user='bob'
        self.assertEqual(self.client.get(self.path).status_code,403)
        self.change('add',403,fileId=B)
        self.change('accept')

    def change(self,action,status=200,**body):
        response = self.client.post(SHARED,json=dict(self.ref,action=action,**body))
        self.assertEqual(response.status_code,status,action)
        if status==200:
            self.ref=response.json

    def test_rights(self):
        self.setup_list()
        self.change('invite',403,memberId=self.member,role='editor')
        self.change('add',fileId=A)
        self.change('add',409,fileId=D)
        self.assertEqual(len(self.client.get(self.path).json['tracks']),1)
        self.user='alice'
        self.change('remove',409,fileId=A,revision=1)
        self.change('invite',memberId=self.member,role='viewer')
        self.user='bob'
        self.change('accept')
        self.change('remove',403,fileId=A)
        self.user='alice'
        self.change('revoke',memberId=self.member)
        self.user='bob'
        self.assertEqual(self.client.get(self.path).status_code,404)
        self.change('add',404,fileId=C)

    def test_family(self):
        self.setup_list(True)
        self.rows[0]['explicit']=True
        self.rows[2]['energy']=None
        self.rows[4]['energy']=81
        for fid in (A,C,E):
            self.change('add',409,fileId=fid)
        self.change('add',fileId=B)
        self.change('approve',403,fileId=B,confirm=True)
        self.assertFalse(self.client.get(self.path).json['tracks'])
        self.user='alice'
        self.assertEqual(len(self.client.get(self.path).json['proposals']),1)
        self.change('approve',400,fileId=B)
        self.change('approve',fileId=B,confirm=True)
        self.user='bob'
        self.assertEqual(len(self.client.get(self.path).json['tracks']),1)
        self.files[B]['stamp']=[2]
        self.assertFalse(self.client.get(self.path).json['tracks'])
        self.change('leave')
        self.assertFalse(self.client.get(SHARED).json['lists'])


if __name__=='__main__':
    unittest.main()
