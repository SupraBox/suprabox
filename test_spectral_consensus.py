from unittest.mock import patch
import audio_health as h

cut=(16000,80)
blank=(None,None)
full=(None,0)
assert h._consensus([blank]*3)[0] is None
assert h._consensus([full]*3)[0]==0
for samples in ([cut,cut,full],[cut,blank,blank],[cut,(19000,80),cut]):
    assert h._consensus(samples)[0]<50
with patch.object(h,'_excerpt',side_effect=[cut,(16500,70),cut]) as measure:
    score,reason=h._suspicion('fiction.flac',48000,180)
    assert score==77 and '3/3' in reason and 'mastering' in reason
    assert len({c.args[2] for c in measure.call_args_list})==3
    assert h._suspicion('fiction.flac',22050,180)[0] is None
print('Indice spectral, cohérence temporelle et incertitude OK')
