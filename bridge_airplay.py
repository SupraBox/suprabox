"""One locally approved AirPlay Classic endpoint. No Core-supplied host or shell."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

import upnp
from bridge_audio import Local

ROOT = Path.home()/'.local/share/suprabox-prod144/airplay-root'
CONFIG = Path.home()/'.config/suprabox-prod144/airplay.json'


def resolve(rows, config):
    ip, port, mac = config['ip'],config['port'],config['id']
    upnp.lan('http://'+ip,ip)
    if (port!='auto' and (type(port) is not int or not 1024 <= port <= 65535)) or not re.fullmatch('[A-F0-9]{12}',mac):
        raise ValueError
    match=None
    for line in rows.splitlines():
        bits=line.split(';',9)
        if len(bits)!=10 or bits[0]!='=' or bits[2]!='IPv4' or bits[7]!=ip:
            continue
        if bits[4]!='_raop._tcp' or not re.fullmatch('[1-9][0-9]{3,4}',bits[8]):
            continue
        announced=int(bits[8])
        if not 1024<=announced<=65535 or (port!='auto' and announced!=port):
            continue
        name=re.sub(r'\\([0-9]{3})',lambda m:chr(int(m[1])),bits[3])
        if not name.startswith(mac+'@'):
            continue
        txt=dict(re.findall(r'"([a-z]+)=([^"]*)"',bits[9]))
        if (txt.get('pw','true').lower()!='false' or 'UDP' not in txt.get('tp','').split(',')
                or '1' not in txt.get('cn','').split(',') or '0' not in txt.get('et','').split(',')
                or any(txt.get(k,v)!=v for k,v in [('ch','2'),('sr','44100'),('ss','16')])):
            continue
        key=hashlib.sha256(('raop:'+mac+':'+ip+':'+str(port)).encode()).hexdigest()[:32]
        if match and match[1]['port']!=announced:
            return None
        match=key,dict(name='AirPlay · '+''.join(c for c in name[13:85] if c.isprintable()),
                        ip=ip,port=announced,manager=True,rendering=True,airplay=True)
    return match


def discover():
    if not CONFIG.is_file() or not ROOT.is_dir():
        return None
    try:
        config=json.loads(CONFIG.read_text())
        rows=subprocess.run([ROOT/'usr/bin/avahi-browse','-prkt','_raop._tcp'],timeout=4,
                            capture_output=True,check=True).stdout.decode(errors='replace')
        return resolve(rows,config)
    except (OSError,ValueError,TypeError,KeyError,subprocess.SubprocessError,upnp.Error):
        return None


class Sender:
    def __init__(self, ip, port, levels=None):
        self.levels=levels if levels is not None else dict(raw=19660,software=65,mute=False)
        self.fallback=False
        self.temp=tempfile.TemporaryDirectory(prefix='sb-raop-')
        self.pulse=self.local=None
        try:
            root=Path(self.temp.name)
            modules=next((ROOT/'usr/lib').glob('pulse-*/modules'),None)
            if modules is None:
                raise ValueError('Modules AirPlay absents')
            libs=ROOT/'usr/lib/arm-linux-gnueabihf'
            env=dict(os.environ, PULSE_RUNTIME_PATH=str(root), PULSE_STATE_PATH=str(root),
                     LD_LIBRARY_PATH=f'{modules}:{libs}/pulseaudio:{libs}')
            self.env=dict(env,LC_ALL='C',PULSE_SERVER='unix:'+str(root/'native'))
            script=root/'audio.pa'
            script.write_text(f'load-module module-raop-sink server=[{ip}]:{port} sink_name=suprabox protocol=UDP encryption=none codec=ALAC\n'
                              f"set-sink-volume suprabox {self.levels['raw']}\n"
                              f'load-module module-native-protocol-unix socket={root}/native auth-anonymous=1\n')
            self.pulse=subprocess.Popen([ROOT/'usr/bin/pulseaudio','--daemonize=no','--use-pid-file=no',
                '--exit-idle-time=-1','--disallow-exit','--disallow-module-loading','-n','-F',script,
                '-p',modules,'--log-target=stderr','--log-level=error'],env=env,stdin=subprocess.DEVNULL)
            deadline=time.monotonic()+2
            while not (root/'native').is_socket():
                if self.pulse.poll() is not None or time.monotonic()>deadline:
                    raise ValueError('AirPlay indisponible')
                time.sleep(.025)
            self.local=Local(str(root/'native'),0,'airplay')
            engine=self.local.engine
            if self.levels['mute']:
                engine.mute(True)
            delta=self.levels['software']-65
            for _ in range(abs(delta)//5):
                engine.volume(engine.volume()+(5 if delta>0 else -5))
        except BaseException:
            self.close()
            raise

    def _pactl(self, *args):
        return subprocess.run([ROOT/'usr/bin/pactl',*args],env=self.env,timeout=1.5,
                              check=True,capture_output=True,text=True).stdout

    def _read(self):
        out=self._pactl('get-sink-volume','suprabox')
        values=re.findall(r':\s*(\d+)\s*/',out)
        if len(values)!=2 or values[0]!=values[1] or int(values[0])>65536:
            raise ValueError('Niveau AirPlay indisponible')
        return int(values[0])

    def volume(self, steps):
        import bridge_volume
        if type(steps) is not int or not -3<=steps<=3:
            raise ValueError
        if not self.fallback:
            try:
                raw=self._read()
            except (OSError,ValueError,subprocess.SubprocessError):
                self.fallback=True
            else:
                self.levels['raw']=raw
                if steps:
                    target=max(0,min(65536,raw+steps*1311))
                    # Never replay an ambiguous write through a second volume path.
                    try:
                        self._pactl('set-sink-volume','suprabox',str(target))
                        raw=self._read()
                        self.levels['raw']=raw
                    except (OSError,ValueError,subprocess.SubprocessError) as exc:
                        self.fallback=True
                        raise ValueError('Volume AirPlay non confirmé') from exc
                    if abs(target-raw)>2:
                        self.fallback=True
                        raise ValueError('Volume AirPlay non confirmé')
                return dict(level=str(round(raw*100/65536)),via='AirPlay')
        result=bridge_volume.level(self.local.engine,steps,False)
        self.levels['software']=int(result['level'])
        return result

    def close(self):
        if self.local:
            self.local.close()
        if self.pulse and self.pulse.poll() is None:
            self.pulse.terminate()
            try:
                self.pulse.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.pulse.kill()
                self.pulse.wait()
        self.temp.cleanup()
