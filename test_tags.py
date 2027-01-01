"""Offline MusicBrainz tag checks using Beets' own metadata classes."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from beets.autotag.hooks import AlbumInfo, TrackInfo
from mpscore import SupraBoxScorePlugin
from tags import clean_tags,retag_fields


class Distance(float):
    tracks = {}


with TemporaryDirectory() as root:
    target = Path(root) / 'distance.json'
    plugin = SupraBoxScorePlugin()
    plugin.config['report'] = str(target)
    track = TrackInfo(index=1, title='Demo Song', isrc='ABC;DEF', composers=['Test'])
    album = AlbumInfo([track], original_year=2001, original_month=3, original_day=3,
                      genres=['Instrumental'], albumdisambig='remastered')
    match = SimpleNamespace(info=album, mapping={1:track}, distance=Distance(0.01))
    plugin.capture(SimpleNamespace(match=match))
    report = json.loads(target.read_text())
    source = {'GENRE':['TV Soundtrack'], 'DATE':['2020'], 'ORIGINALYEAR':['2020'],
              'MERCHANT':['Shop'], 'LABEL':['Obsolete'], 'ISRC':['Unknown']}
    result = clean_tags(source,report['albumTags'],report['trackTags']['1'])
    assert result['ORIGINALYEAR']==['2001'] and result['DATE']==['2020']
    assert result['GENRE']==['Instrumental'] and result['ISRC']==['ABC','DEF']
    assert 'MERCHANT' not in result and 'LABEL' not in result
    assert clean_tags(result)==result
    assert 'ORIGINALYEAR' not in clean_tags({'DATE':['2020']})
    print('Rapport Beets, priorité MusicBrainz et suppression des champs obsolètes OK')


original=dict(COMPOSER=['Alpha','Gamma'],COMPOSERSORT=['Alpha; Gamma'],ARRANGER=['A'],MERCHANT=['Shop'])
for empty in (None,[],['  '],''):
    proposed=dict(COMPOSER=['Wrong'],COMPOSERSORT=['Wrong sort'],ENCODER=['Vendor'])
    fields=retag_fields(original,proposed,{},dict(COMPOSER=empty,COMPOSERSORT=empty))
    assert fields=={k:v for k,v in original.items() if k!='MERCHANT'}
assert retag_fields({},proposed,{},dict(COMPOSER=None))=={}
changed=retag_fields(original,{}, {},dict(COMPOSER=['New']))
assert changed['COMPOSER']==['New'] and 'COMPOSERSORT' not in changed
changed=retag_fields(original,{}, {},dict(COMPOSER=['New'],COMPOSERSORT='New sort'))
assert changed['COMPOSERSORT']==['New sort']
print('Crédits locaux, référence vide, remplacement et clé de tri OK')

from unittest.mock import patch
from io import BytesIO
from PIL import Image
from mutagen.flac import Picture
import tags
import batch_audio

local=dict(original,GENRE=['Jazz','Soul'],LYRICS=['Local'],TITLE=['Local title'],
           MUSICBRAINZ_ALBUMID=['old'],TRACKNUMBER=['2'],LABEL=['Local label'])
proposal=dict(TITLE=['Album title'],LYRICS=['Replacement'],MUSICBRAINZ_ALBUMID=['new'],
              TRACKNUMBER=['1'],GENRE=['Stale'],COMPOSER=['Stale'])
album=dict(GENRE=['  ',None],LABEL=None)
track=dict(COMPOSER=[None,' ','One','Two','One'])
result=retag_fields(local,proposal,album,track)
assert result['COMPOSER']==['One','Two'] and 'COMPOSERSORT' not in result
assert result['GENRE']==local['GENRE'] and result['LYRICS']==local['LYRICS']
assert 'LABEL' not in result and result['TITLE']==proposal['TITLE']
opts=dict(ops=['clean'],threshold=160)
profile=batch_audio.profile(opts)
with patch.dict(tags.policy,META_NAMES='keep',META_EDITION='fallback',META_CREDITS='keep',
                META_GENRE='reference',META_VENDOR='keep'):
    result=retag_fields(local,proposal,album,track)
    assert result['TITLE']==local['TITLE'] and result['COMPOSER']==original['COMPOSER']
    assert result['LABEL']==local['LABEL'] and 'GENRE' not in result
    assert result['MUSICBRAINZ_ALBUMID']==['new'] and result['TRACKNUMBER']==['1']
    assert batch_audio.profile(opts)!=profile
    assert batch_audio.metadata(local,{'clean'},None)['merchant']==['Shop']
assert 'merchant' not in batch_audio.metadata(local,{'clean'},None)
assert local['TITLE']==['Local title'] and proposal['TITLE']==['Album title']

def picture(side,kind):
    buf=BytesIO()
    Image.new('RGB',(side,side),'green').save(buf,'PNG')
    pic=Picture()
    pic.type=kind
    pic.data=buf.getvalue()
    return pic

small,front,back=picture(12,3),picture(24,3),picture(48,4)
assert tags.best_picture([small,back,front]) is front
print('Modes de conservation, champs vides, profil de simulation et pochette OK')

assert tags.delivery_pictures([small,back],front)==[front,small,back]
assert tags.delivery_pictures([front,back],front)==[front,back]
with patch.dict(tags.policy,META_COVER='keep'):
    assert tags.delivery_pictures([small],front)==[small]
