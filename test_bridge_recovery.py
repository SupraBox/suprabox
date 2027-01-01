"""Read-only reattachment, isolated from real receivers and accounts."""
from pathlib import Path
import time
import unittest
from unittest.mock import patch

import accounts
import dlna


class Recovery(unittest.TestCase):
    def test_owner_session_and_live_projection_required(self):
        now=time.monotonic()
        dev=dict(id='speaker',owner='user',relay='pi',receiver='0'*32,name='Salon',
                 ip='192.0.2.1',until=now+120)
        item=dict(device=dev,display_sid=accounts._sid('cookie'),key='f'*32,
                  duration=200,resource=Path('demo.flac'),until=now+100,
                  projection=(now,34000,True))
        body=dict(key=item['key'],projectionId=dlna._projection_id('handle'))
        def read(owner='user'):
            return dlna._recover_hdmi(body,owner,True)
        with patch.dict(dlna.sessions,{'handle':item},clear=True), patch.dict(
                dlna.devices,{'speaker':dev},clear=True), patch.object(
                accounts,'_raw',return_value='cookie'), patch.object(dlna,'soap') as transport:
            live=read()
            self.assertEqual(live['session'],'handle')
            self.assertEqual(live['receiver']['ip'],'')
            self.assertGreaterEqual(live['time'],34)
            self.assertEqual(read('guest'),{'ended':True})
            with patch.object(accounts,'_raw',return_value='another-cookie'):
                self.assertEqual(read(),{'ended':True})
            with patch.dict(body,projectionId='0'*64):
                self.assertEqual(read(),{'ended':True})
            for changed in (dict(autonomous=True),dict(revoked=True),dict(until=now-20),dict(key='other')):
                with patch.dict(item,changed):
                    self.assertEqual(read(),{'ended':True})
            with patch.dict(item,projection=(now-20,34000,False)):
                self.assertEqual(read(),{'waiting':True})
            with patch.dict(item,projection=(now,42000,False)):
                self.assertEqual(read()['time'],42)
            transport.assert_not_called()


if __name__=='__main__':
    unittest.main()
