"""Fresh beta configuration without live credentials, jobs or personal data."""
import tempfile
from pathlib import Path
import json
import sqlite3
from contextlib import closing
from sandbox_seed import seed, OFF

with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp)
    live=root/'live'
    beta=root/'beta'
    live.mkdir()
    beta.mkdir()
    original=dict(THEME='light',ACCENT='red',OPUS_KBPS=192,MAINTENANCE_WORKERS=5,AUTO_PUBLISH=True,
                  JELLYFIN_ENABLED=True,CLEAN_INPUT=True,QUICK_CONNECT_LAN=True)
    with closing(sqlite3.connect(live/'community.sqlite')) as db:
        db.execute('CREATE TABLE stats(id TEXT PRIMARY KEY, updated INTEGER, body TEXT)')
        with db:
            db.executemany('INSERT INTO stats VALUES (?,0,?)',[('settings-v1',json.dumps(original)),('private','secret')])
    (live/'ollama.json').write_text(json.dumps(dict(model='demo',url='http://ollama:11434',enabled=True)))
    (live/'accounts.sqlite3').write_text('private')
    (live/'queue.sqlite').write_text('private')
    before={f.name:f.read_bytes() for f in live.iterdir()}
    seed(live,beta)
    seed(live,beta)
    assert before=={f.name:f.read_bytes() for f in live.iterdir()}
    assert {f.name for f in beta.iterdir()}=={'community.sqlite','ollama.json','.sandbox-v1'}
    with closing(sqlite3.connect(beta/'community.sqlite')) as db:
        rows=db.execute('SELECT id,body FROM stats').fetchall()
        assert len(rows)==1 and rows[0][0]=='settings-v1' and json.loads(rows[0][1])==original|OFF
    assert not json.loads((beta/'ollama.json').read_text())['enabled']
    try:
        seed(beta,live)
    except ValueError:
        pass
    else:
        raise AssertionError('État existant accepté')
