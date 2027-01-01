"""Run without extra dependencies on any platform."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import resources_monitor as monitor

with patch.object(monitor,'_mounts',return_value=['/absent']):
    assert monitor.sample()==dict(cpu=None,cpuLimit=None,memory=None,memoryLimit=None)
with TemporaryDirectory() as tmp, patch.object(monitor,'_mounts',return_value=[tmp]):
    folder=Path(tmp)
    def write(name,n):
        (folder/name).write_text(str(n))
    write('cpu.stat','usage_usec 2000000')
    write('cpu.max','150000 100000')
    write('memory.current',1234)
    write('memory.max',4096)
    with patch('time.monotonic',side_effect=[1,3]):
        assert monitor.sample()==dict(cpu=None,cpuLimit=1.5,memory=1234,memoryLimit=4096)
        write('cpu.stat','usage_usec 4500000')
        assert monitor.sample()['cpu']==1.25
    for p in folder.iterdir():
        p.unlink()
    write('cpu.cfs_quota_us',50000)
    write('cpu.cfs_period_us',100000)
    write('cpuacct.usage',900000000)
    write('memory.usage_in_bytes',42)
    write('memory.limit_in_bytes',1024)
    assert monitor.sample()==dict(cpu=None,cpuLimit=.5,memory=42,memoryLimit=1024)
    write('memory.limit_in_bytes',2**62)
    write('cpu.cfs_quota_us',-1)
    result=monitor.sample()
    assert result['cpuLimit'] is None and result['memoryLimit'] is None
print('CPU and memory sampling cgroups v1/v2 OK')
