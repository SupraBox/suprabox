"""Fresh SSO sessions for the installed application's launch URL and shortcuts."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests
import server
from test_oidc_auth import Provider, CONFIG, SITE, oidc

with TemporaryDirectory() as tmp, patch.object(server.m,'STATE',Path(tmp)), patch.dict(os.environ):
    os.environ.pop('SUPRABOX_PASSWORD',None)
    server.accounts.init('only-for-this-offline-test')
    provider=Provider()
    provider.profile['groups']=['listeners']
    with patch.object(requests.Session,'send',side_effect=provider.send):
        oidc.write(dict(oidc.DEFAULTS,**CONFIG))
        manifest=server.app.test_client().get('/static/app.webmanifest',base_url=SITE)
        plan=json.loads(manifest.data)
        for page in [plan['start_url'],*(item['url'] for item in plan['shortcuts'])]:
            client=server.app.test_client()
            def get(path):
                return client.get(path,base_url=SITE,headers={'Accept':'text/html','Sec-Fetch-Dest':'document'})
            login=get(page)
            assert login.status_code==302 and login.location.startswith('/login')
            start=get(login.location)
            assert start.location.startswith('/auth/oidc/start')
            flow=get(start.location)
            provider.query=parse_qs(urlsplit(flow.location).query)
            back=client.get(oidc.CALLBACK,base_url=SITE,query_string=dict(code='grant',state=provider.query['state'][0]))
            assert back.location==page,(page,back.location)
            session=get('/auth/session').json
            assert not session['localEnabled'] and session['user']['provider']=='oidc'
            assert session['user']['role']=='user'
            shell=get(page)
            assert shell.status_code==200 and b'rel="manifest"' in shell.data
            assert get('/static/install.js').status_code==200
            assert get(page+'?embedded=1').status_code==200
            print('PWA · connexion simulée et retour',page,'OK')
