import os
from pathlib import Path
import tempfile
import json
import unittest
from unittest.mock import patch
from cryptography.fernet import Fernet
import secret_store as store


class Storage(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)/'state'
        self.root.mkdir()
        self.env = patch.dict(os.environ, SUPRABOX_KEY_FILE='')
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_upgrade(self):
        for name, field in store.FILES.items():
            (self.root/name).write_text(json.dumps({field:'sensitive+%test'}))
        store.migrate(self.root)
        for name, field in store.FILES.items():
            path = self.root/name
            original = path.read_bytes()
            self.assertNotIn(b'sensitive',original)
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            store.migrate(self.root)
            self.assertEqual(path.read_bytes(),original)
            self.assertEqual(store.read(path)[field],'sensitive+%test')
        key = self.root/store.KEY
        self.assertEqual(key.stat().st_mode & 0o777,0o600)
        key.unlink()
        with self.assertRaises(RuntimeError):
            store.migrate(self.root)
        self.assertFalse(key.exists())

    def test_external(self):
        key = self.root.parent/'key'
        os.environ['SUPRABOX_KEY_FILE'] = str(key)
        path = self.root/'oidc.json'
        with self.assertRaises(RuntimeError):
            store.write(path,{'clientSecret':'demo'})
        key.write_bytes(Fernet.generate_key())
        store.write(path,{'clientSecret':'demo'})
        self.assertFalse((self.root/store.KEY).exists())
        other = self.root/'jellyfin-connection.json'
        other.write_bytes(path.read_bytes())
        with self.assertRaises(RuntimeError):
            store.read(other)
        original = path.read_bytes()
        key.write_bytes(Fernet.generate_key())
        with self.assertRaises(RuntimeError):
            store.write(path,{'clientSecret':'other'})
        self.assertEqual(original,path.read_bytes())

    def test_file(self):
        path = self.root.parent/'secret'
        path.write_text('fiction+%$123\n')
        for name in ('SUPRABOX_PASSWORD','JELLYFIN_API_KEY','LIDARR_API_KEY'):
            with patch.dict(os.environ,{name:'previous',name+'_FILE':str(path)}):
                self.assertEqual(store.option(name),'fiction+%$123')
                self.assertEqual(os.environ[name],'previous')


if __name__ == '__main__':
    unittest.main()
