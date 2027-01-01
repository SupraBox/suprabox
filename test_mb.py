"""Optional online smoke test. Only use synthetic audio with public metadata."""
import pipeline as m, tempfile, requests, json
from pathlib import Path
from mutagen.flac import FLAC
import os
rid=os.environ['RELEASE_MBID']
r=requests.get('https://musicbrainz.org/ws/2/release/'+rid,params={'fmt':'json','inc':'recordings artist-credits'},headers={'User-Agent':'SupraBox/0.8.3 (local integration test)'},timeout=15)
r.raise_for_status()
release_data=r.json()
assert len(release_data['media'])==1
tracks=release_data['media'][0]['tracks']
artist=release_data['artist-credit'][0]['name']
n=len(tracks)
assert n and all(t.get('length') for t in tracks)
with tempfile.TemporaryDirectory() as root:
    t=Path(root)
    d=t/'test'
    d.mkdir()
    for i,track in enumerate(tracks,1):
        p=d/f'{n+1-i}.flac'
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','anullsrc=r=8000:cl=mono','-t',str(track['length']/1000),p])
        a=FLAC(p)
        a.update({'artist':artist,'albumartist':artist,'title':track['title'],'album':release_data['title'],'tracknumber':str(i),'tracktotal':str(n)})
        a.save()
    tagged,release=m.identify(d,t,m.flacs(d),rid)
    report=json.loads((t/'distance.json').read_text())
    print(report['albumTags'],report['trackTags']['1'])
    assert all(FLAC(p)['album'][0].startswith(release_data['title']) for p in m.flacs(tagged))
    assert report['release']==rid and len(report['tracks'])==n

    data=m.comparison(m.flacs(d),m.flacs(tagged),rid,t/'distance.json',m.flacs(tagged))
    assert data['rows'][0]['file']==f'{n}.flac'
    assert all(row['source']['title']==row['output']['title'] for row in data['rows'])
    print('Ordre inversé et comparaison Beets OK',data['score'])
