"""Offline Flask tests with synthetic identities, temporary SQLite and no network."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask
import requests

import access_policy
import accounts
import community
import external_links as links
import library_ui
import pipeline

UID = '12345678-1234-1234-1234-123456789012'
URL = '/collection/links/x?kind=album&resolve=1'


def relation(url):
    return {'target-type': 'url', 'url': {'resource': url}}


class ExternalLinks(unittest.TestCase):
    def setUp(self):
        def use(manager):
            obj = manager.__enter__()
            self.addCleanup(manager.__exit__, None, None, None)
            return obj
        use(patch.object(pipeline, 'STATE', Path(use(tempfile.TemporaryDirectory()))))
        use(patch.object(community, 'cache', {}))
        use(patch.object(community, 'KEY', ''))
        community.init()
        self.item = dict(artist='A & B', album='Été / 1', files=[dict(groupId=UID, artistId=UID)])
        use(patch.object(library_ui, 'albums', {'x': self.item}))
        self.user = use(patch.object(accounts, 'current_user', return_value=dict(
            id='alice', username='alice', role='user', provider='local')))
        self.csrf = use(patch.object(accounts, 'check_csrf', return_value=True))
        self.remote = use(patch.object(community, 'remote', return_value=dict(id=UID, relations=[])))
        app = Flask(__name__)
        app.testing = True
        app.before_request(access_policy.guard)
        app.register_blueprint(library_ui.bp)
        self.client = app.test_client()

    def test_direct_and_search(self):
        self.remote.return_value['relations'] = [
            relation('https://open.spotify.com/album/ABC?tracking=bad'),
            relation('https://www.discogs.com/master/123'),
            relation('https://www.deezer.com/fr/album/32'),
            relation('https://music.apple.com/fr/album/test/42'),
            relation('https://open.qobuz.com/album/abcdef'),
            relation('https://music.amazon.fr/albums/B012345678'),
            relation('https://music.youtube.com/playlist?list=OLAK5uy_ab-c&si=tracking'),
            relation('https://fr.wikipedia.org/wiki/Test')]
        self.assertEqual(self.client.get(URL.split('&')[0]).json['state'], 'pending')
        self.remote.assert_not_called()
        result = self.client.get(URL).json
        by_id = {s['id']: s for s in result['services']}
        self.assertIsNone(by_id['wikipedia']['url'])
        self.assertTrue(all(s['direct'] for s in result['services'] if s['url']))
        self.assertEqual(by_id['youtube']['url'], 'https://music.youtube.com/playlist?list=OLAK5uy_ab-c')
        self.assertEqual(result['services'][1]['url'], 'https://open.spotify.com/album/ABC')
        self.assertIn('/release-group/'+UID, self.remote.call_args.args[1])
        self.assertEqual(result, self.client.get(URL).json)
        self.remote.assert_called_once()
        artist = self.client.get(URL.replace('album', 'artist')).json
        self.assertIn('/artist/'+UID, self.remote.call_args.args[1])
        self.assertFalse(artist['services'][1]['direct'])
        self.assertIn('A%20%26%20B', artist['services'][1]['url'])

    def test_artist_providers(self):
        urls = ['https://music.amazon.com/artists/B012345678',
                'https://www.qobuz.com/fr-fr/interpreter/test/1234',
                'https://music.youtube.com/channel/UCabc123',
                'https://en.wikipedia.org/wiki/Test']
        self.assertEqual(links.relations(dict(relations=list(map(relation, urls))), 'artist'),
                         dict(zip(('amazon', 'qobuz', 'youtube', 'wikipedia'), urls)))
        bad = ['https://music.amazon.fr/dp/B012345678',
               'https://www.amazon.fr/albums/B012345678',
               'https://fr.wikipedia.org/wiki/Special%3ARedirect',
               'https://music.youtube.com/playlist?list=a&list=b',
               'https://open.qobuz.com.evil/album/123']
        for kind in ('album', 'artist'):
            self.assertFalse(links.relations(dict(relations=list(map(relation, bad))), kind))

    def test_amazon_cache(self):
        self.item['files'] = [dict(release=UID)]
        amazon = 'https://music.amazon.fr/albums/B012345678'
        community.store('mb:'+UID, dict(amazon=amazon))
        data = self.client.get(URL.split('&')[0]).json
        self.assertEqual([s['url'] for s in data['services'] if s['id'] == 'amazon'], [amazon])
        self.remote.assert_not_called()

    def test_verified_parent(self):
        rid = 'a'+UID[1:]
        self.item['files'][0]['release'] = rid
        self.remote.side_effect = [
            {'id': rid, 'release-group': {'id': UID}, 'relations': [
                relation('https://open.spotify.com/album/edition')]},
            {'id': UID, 'relations': [relation('https://open.spotify.com/album/group'),
                                     relation('https://www.discogs.com/master/42')]}]
        data = self.client.get(URL).json
        self.assertTrue(data['services'][1]['url'].endswith('/edition'))
        self.assertTrue(next(s for s in data['services'] if s['id'] == 'discogs')['direct'])
        self.item['files'][0]['groupId'] = 'b'+UID[1:]
        data = self.client.get(URL).json
        self.assertEqual(data['state'], 'conflict')
        self.assertFalse(any(s['direct'] for s in data['services'][1:]))
        self.assertEqual(self.remote.call_count, 2)

    def test_untrusted(self):
        bad = ['javascript:alert(1)', 'http://open.spotify.com/album/a',
               'https://open.spotify.com.evil/album/a', 'https://open.spotify.com@evil/album/a',
               'https://open.spotify.com/artist/123', 'https://open.spotify.com/redirect',
               'https://[bad', 'https://evil\\@open.spotify.com/album/a']
        self.assertEqual(links.relations(dict(relations=[relation(u) for u in bad]), 'album'), {})

    def test_offline_and_ambiguous(self):
        self.remote.side_effect = requests.Timeout()
        self.item['files'] = [dict(release=UID)]
        result = self.client.get(URL).json
        self.assertEqual(result['state'], 'offline')
        self.assertIn('/release/'+UID, result['services'][0]['url'])
        self.assertIn('%C3%89t%C3%A9%20%2F', result['services'][1]['url'])
        self.item['files'].append(dict(release='f'+UID[1:]))
        self.assertEqual(self.client.get(URL).json['state'], 'unknown')
        self.remote.assert_called_once()

    def test_private_order(self):
        path = '/collection/links'
        for bad in [['fake'], ['spotify']*2, {}, [[]]]:
            self.assertEqual(self.client.post(path, json=bad).status_code, 400)
        order = ['deezer', 'apple']
        self.assertEqual(self.client.post(path, json=order).json['order'], order)
        community.init()
        self.assertEqual(self.client.get(URL).json['order'], order)
        self.user.return_value['id'] = 'bob'
        self.assertEqual(self.client.get(URL).json['order'], list(links.SERVICES))
        self.client.post(path, json=[])
        self.assertEqual(self.client.get(URL).json['order'], [])
        self.csrf.return_value = False
        self.assertEqual(self.client.post(path, json=[]).status_code, 403)
        self.user.return_value = None
        self.assertEqual(self.client.get(URL).status_code, 401)
