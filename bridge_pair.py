"""One-shot Linux pairing helper. Standard library only, no listener or redirects."""
import argparse
import getpass
import http.client
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit


def announce(host, port, auth):
    """Update an existing enrollment after a client upgrade. Never follow redirects."""
    client = http.client.HTTPSConnection(host, port, timeout=4)
    try:
        client.request('POST','/api/v1/agents/status',json.dumps({'version':'1.4.4-alpha.3'}),
                       {'Authorization':auth,'Content-Type':'application/json'})
        return client.getresponse().status==200
    except (OSError,http.client.HTTPException):
        return False
    finally:
        client.close()


def pair(server, kind, version, path, code):
    origin = urlsplit(server)
    if (origin.scheme!='https' or not origin.hostname or origin.username is not None
            or origin.path not in ('','/') or origin.query or origin.fragment
            or kind not in ('bridge','display') or not re.fullmatch('[A-Z2-9]{10}',code.upper())):
        raise ValueError()
    # Reserve the destination before consuming a one-use code.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd,'w') as stream:
            client = http.client.HTTPSConnection(origin.hostname, origin.port, timeout=10)
            try:
                client.request('POST','/api/v1/agents/pair',
                               json.dumps(dict(kind=kind,version=version,code=code)),
                               {'Content-Type':'application/json'})
                response = client.getresponse()
                if response.status!=200:
                    raise ValueError()
                data = json.loads(response.read(2048))
                expected = 'display-read' if kind=='display' else 'dlna-relay'
                if (not isinstance(data,dict) or data.get('capabilities')!=[expected]
                        or not re.fullmatch(r'[0-9a-f]{32}\.[0-9a-f]{64}',data.get('credential',''))):
                    raise ValueError()
                stream.write(data['credential']+'\n')
                stream.flush()
                os.fsync(stream.fileno())
            finally:
                client.close()
    except BaseException:
        path.unlink(missing_ok=True)
        raise


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--server',required=True)
    parser.add_argument('--kind',choices=['bridge','display'],required=True)
    parser.add_argument('--version',required=True)
    parser.add_argument('--credential',type=Path,required=True)
    args = parser.parse_args()
    try:
        pair(args.server,args.kind,args.version,args.credential,getpass.getpass('Code : ').strip())
    except (ValueError,OSError,TypeError,http.client.HTTPException):
        parser.exit(1,'Association impossible. Vérifie le serveur, le code et le fichier de destination.\n')
