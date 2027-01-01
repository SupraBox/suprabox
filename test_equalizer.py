"""Equalizer hints on a disposable index. No network or audio files."""
from array import array
import math
from unittest.mock import patch
from flask import Flask
import equalizer as eq

app=Flask(__name__)
app.register_blueprint(eq.bp)
client=app.test_client()
for genres,expected in [(['Rock alternatif'],'rock'),(['French Touch'],'electro'),
                        (['HIP-HOP'],'rap'),(['Rock','Metal'],'metal'),(['Classique'],'acoustic'),
                        (['rock','dance'],'neutral'),(['Électro'],'electro'),([], 'neutral'),
                        (['Reggae'],'reggae'),(['Variété française'],'variety'),(['French Music'],'variety'),
                        (['Reggaeton'],'latin'),(['Afrobeat'],'afro'),(['World Music'],'world'),
                        (['Celtic','Folk','Néo-Trad'],'acoustic'),(['Rockabilly'],'neutral'),(['Chanson française'],'voice')]:
    assert eq.classify(dict(genres=genres))[0]==expected,genres

for hz,key in ((65,'bass'),(3000,'upper')):
    samples=array('h',(int(18000*math.sin(2*math.pi*hz*i/8000)) for i in range(80000)))
    balance=eq.playlist_audio._estimate(samples.tobytes())['balance']
    assert balance[key]>.6,balance
a='1'*32
b='2'*32
files={a:dict(root='archive',id=a,fp='A',release='r'),b:dict(root='library',id=b,fp='B',genre='jazz')}
path='/api/player/eq/'+a
with patch.object(eq.library_ui,'data',dict(files=files)),patch.object(eq.module_policy,'enabled') as active, \
        patch.object(eq.playlist_audio,'cached_many') as cache:
    active.return_value=False
    assert client.get(path).status_code==404
    active.return_value=True
    assert client.get(path+'0').status_code==404
    cache.assert_not_called()
    cache.return_value={b:dict(energy=73,bpm=120,balance={'bass':.7,'upper':.1})}
    result=client.get(path).json
    assert result['preset']=='neutral' and result['energy'] is None
    assert cache.call_args.args[0]==[files[a]]
    for raw,expected in [('Alternatif','alternative'),('Alternative & Indie','alternative'),
                         ('Indie rock','rock'),('Alternative pop','pop'),('Électropop','pop'),
                         ('R&B','rnb'),('Neo Soul','rnb'),('Alternative R&B','rnb')]:
        assert eq.classify(dict(genre=raw))[0]==expected,raw
    for i in range(5):
        uid=str(i+1)*32
        files[uid]=dict(id=uid,codec='FLAC',root='archive',artist='A',album='B',release='r',
                        disc=1 if i<2 else 2,n=i+1,genre='Jazz' if i==0 else 'Indie')
    files['6'*32]=dict(files[a],id='6'*32,codec='Opus',genre='Pop')
    files['7'*32]=dict(files[a],id='7'*32,release='other')
    cache.return_value={uid:dict(energy=99 if uid==a else 51,balance={'bass':.8 if uid==a else .21}) for uid in files}
    result=client.get(path+'?scope=album').json
    assert result['tracks']==5 and result['preset']=='alternative' and result['confidence']=='medium'
    assert result['energy']==51 and result['bass']==.21 and '6'*32 not in result['members']
    assert client.get(path).json['preset']=='acoustic'
    files[a]['genre']='unknown'
    assert client.get(path).json['preset']=='spectral'
    cache.return_value={}
    assert client.get(path).json['preset']=='neutral'
    files[b]['n']=1
    assert client.get(path+'?scope=album').json['tracks']==1
print('Genre, confidence, fallback, format isolation and multidisc medians OK')
