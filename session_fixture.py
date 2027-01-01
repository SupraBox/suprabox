"""Adapter for pre-session endpoint tests. Never packaged in the runtime image."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from flask.testing import FlaskClient
import accounts
import server

tmp = TemporaryDirectory()
accounts._path = lambda: Path(tmp.name)/'accounts.sqlite3'
password = 'test-suite-session-password'
os.environ['SUPRABOX_PASSWORD']=password
accounts.init(password)
server.token = 'fixture-csrf'
server.password = password.encode()

class Client(FlaskClient):
    csrf = None
    def open(self,*args,**kw):
        headers = dict(kw.get('headers') or {})
        authenticated = kw.pop('auth',None) or headers.pop('Authorization',None)
        if not authenticated:
            return FlaskClient(self.application).open(*args,**kw)
        if not self.csrf:
            token = super().open('/auth/session').json['csrf']
            login = super().open('/auth/login',method='POST',json=dict(username='admin',password=password),
                                 headers={'X-SupraBox':token})
            assert login.status_code==200,login.data
            self.csrf = login.json['csrf']
        if headers.get('X-SupraBox') == server.token:
            headers['X-SupraBox'] = self.csrf
        return super().open(*args,**dict(kw,headers=headers))

server.app.test_client_class = Client
