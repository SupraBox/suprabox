"""Immediate album visibility and serialized background analysis."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import threading
import session_fixture
import server
import library_ui as lib
import pipeline as m
import catalog


def test_pair_reuse():
    a,b={'fp':'a'},{'fp':'b'}
    with patch('acoustic.check',return_value=('ok',99)) as compare:
        with catalog.reuse_pairs({}) as first:
            assert catalog.compare_pair(a,b)==('ok',99)
        with catalog.reuse_pairs(first) as second:
            assert catalog.compare_pair(a,b)==('ok',99)
            compare.assert_called_once()
            compare.return_value=('missing',None)
            assert catalog.compare_pair(a,{'fp':'other'})==('missing',None)
        assert second==first
        assert catalog.compare_pair(a,b)==('missing',None)
        with catalog.reuse_pairs({}) as fresh:
            assert catalog.compare_pair(a,b)==('missing',None)
        assert not fresh


test_pair_reuse()
with TemporaryDirectory() as tmp:
    for name in ('STATE','LIBRARY','ARCHIVE','INBOX'):
        path=Path(tmp)/name
        setattr(m,name,path)
        path.mkdir()
    import community, discovery
    community.init()
    bookmark='account:demo:mark:'+catalog.key('studio/a')
    community.store(bookmark,'later')
    master=m.ARCHIVE/'A'
    dest=m.LIBRARY/'A'
    master.mkdir()
    dest.mkdir()
    old=m.LIBRARY/'old.opus'
    retained=m.LIBRARY/'retained.opus'
    m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=frequency=443:d=8',old])
    retained.write_bytes(old.read_bytes())
    lib.refresh()
    old.unlink()
    flac=master/'track.flac'
    opus=dest/'track.opus'
    m.run(['ffmpeg','-loglevel','error','-i',retained,'-metadata','album_artist=Studio','-metadata','artist=Studio','-metadata','album=A',flac])
    opus.write_bytes(retained.read_bytes())
    order=[]
    def notify(paths,kind):
        files=lib.data['files'].values()
        assert {f['rel'] for f in files}=={'A/track.opus','A/track.flac','retained.opus'}
        assert any(a['album']=='A' for a in lib.albums.values())
        assert len(json.loads((m.STATE/'catalog.json').read_text())['pending'])==2
        order.append((paths,kind))
    calculate=catalog.acoustic.calculate
    def track(path,codec):
        assert len(order)>=2 and lib.state['indexing'].startswith('Empreintes en arrière-plan')
        order.append(path)
        return calculate(path,codec)
    worker=threading.Thread(target=lib._finish_import)
    with patch('jelly.notify',notify),patch('acoustic.calculate',track),patch('catalog.scan',side_effect=AssertionError):
        with lib.operations:
            with patch('threading.Thread.start'):
                lib.imported(master,dest,removed=[old])
            assert community.get(bookmark) is None
            worker.start()
            assert order==[([old],'Deleted'),([opus],'Created')]
        worker.join(timeout=15)
        assert not worker.is_alive()
        assert order[2:]==[flac,opus]
        assert not lib.data['pending'] and not lib.state['indexing']
        assert all(f.get('fp') for f in lib.data['files'].values())
    # A full scan can overtake a pending job. Never republish stale files.
    with lib.operations,patch('threading.Thread.start'),patch('jelly.notify'):
        opus.touch()
        lib.imported(master,dest)
        assert lib.data['pending']
        opus.unlink()
        lib.refresh()
    lib._finish_import()
    assert len(lib.data['files'])==2 and not lib.state['indexing']
    assert json.loads((m.STATE/'catalog.json').read_text())==lib.data
print('Index ciblé, notification, reprise et concurrence OK')
