import os
import unittest
from unittest.mock import patch

import dlna
import server
import preferences


class Ports(unittest.TestCase):
    def test_listener(self):
        with patch.dict(os.environ):
            os.environ.pop('WEB_PORT',None)
            self.assertEqual(server.listen_port(),8787)
            for value in ('80','8787','65535'):
                os.environ['WEB_PORT']=value
                self.assertEqual(server.listen_port(),int(value))
            for value in ('','0','65536','-1','80:8787',' 80','8.0'):
                os.environ['WEB_PORT']=value
                with self.assertRaises(ValueError):
                    server.listen_port()

    def test_vlan_origin(self):
        with patch.dict(os.environ,DLNA_BASE_URL='http://192.168.1.10:80',SUPRABOX_PLAYLIST_ORIGIN=''):
            self.assertEqual(dlna.base(),'http://192.168.1.10')
            self.assertEqual(preferences.local_origin(),'http://192.168.1.10')
            self.assertEqual(dlna.base('http://192.168.1.10:8787'),'http://192.168.1.10:8787')


if __name__=='__main__':
    unittest.main()
