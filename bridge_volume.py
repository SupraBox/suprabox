"""Serialized relative volume keys. Never retry a transmitted CEC press."""
import re
import subprocess


def _ctl(*args):
    return subprocess.run(['/usr/bin/cec-ctl','-d','/dev/cec0','--timeout','650',*args],
                          capture_output=True,text=True,timeout=1.6,check=True,env={'LC_ALL':'C'}).stdout


def _status(register=False):
    info=_ctl()
    if register and re.search(r'Logical Address Mask\s*:\s*0x0000',info):
        info=_ctl('--playback','--osd-name','SupraBox')
    if not re.search(r"OSD Name\s*:\s*'SupraBox'",info):
        return None
    status=_ctl('-t','5','--give-audio-status')
    if 'Received from Audio System (5)' not in status:
        return None
    match=re.search(r'aud-vol-status:\s*([0-9]+)\b',status)
    if match and int(match[1])<=100:
        return int(match[1])


def level(engine, steps, hdmi):
    if type(steps) is not int or not -3<=steps<=3:
        raise ValueError
    current=None
    if hdmi:
        try:
            current=_status(bool(steps))
        except (OSError,subprocess.SubprocessError):
            pass
    if current is None:
        current=engine.volume()
        for _ in range(abs(steps)):
            current=engine.volume(min(100,max(0,current+(5 if steps>0 else -5))))
        return dict(level=str(current),via='mpv')
    if steps:
        key='volume-up' if steps>0 else 'volume-down'
        try:
            for _ in range(abs(steps)):
                try:
                    sent=_ctl('-t','5','--user-control-pressed','ui-cmd='+key)
                finally:
                    _ctl('-t','5','--user-control-released')
                if 'NACK' in sent or 'Not Acknowledged' in sent:
                    break
            current=_status()
        except (OSError,subprocess.SubprocessError) as exc:
            raise ValueError('Confirmation CEC indisponible') from exc
        if current is None:
            raise ValueError('Confirmation CEC indisponible')
    return dict(level=str(current),via='CEC')


def _hdmi_ready():
    from pathlib import Path
    try:
        if not any(p.read_text().strip() == 'connected'
                   for p in Path('/sys/class/drm').glob('card*-HDMI-*/status')):
            return False
        # The Pi can report hotplug before the audio capabilities are available.
        elds = list(Path('/proc/asound/vc4hdmi').glob('eld*'))
        return not elds or any(re.search(r'^sad_count\s+[1-9]', p.read_text(errors='replace'), re.M)
                               for p in elds)
    except OSError:
        return False


def prepare_hdmi(tv, avr, *, clock=None, sleep=None):
    """Only invoked by an explicit HDMI start. Never toggle or broadcast power."""
    import time
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    end = clock() + 6.5

    def send(*args):
        remaining = end - clock()
        if remaining <= 0:
            return ''
        try:
            return subprocess.run(['/usr/bin/cec-ctl','-d','/dev/cec0','--timeout','500',*args],
                                  capture_output=True,text=True,timeout=min(1.3,remaining),
                                  check=True,env={'LC_ALL':'C'}).stdout
        except (OSError,subprocess.SubprocessError):
            return ''

    info = send()
    if re.search(r'Logical Address Mask\s*:\s*0x0000',info) and not re.search(
            r"OSD Name\s*:\s*'SupraBox'",info):
        info = send('--playback','--osd-name','SupraBox')
    ours = bool(re.search(r"OSD Name\s*:\s*'SupraBox'",info))
    if ours and tv:
        send('-t','0','--image-view-on')
    ours = ours and avr
    while clock() < end:
        if ours and re.search(r'Logical Address Mask\s*:\s*0x0*[1-9a-fA-F]',info):
            if end-clock() > 2.7:
                try:
                    send('-t','5','--user-control-pressed','ui-cmd=power-on-function')
                finally:
                    send('-t','5','--user-control-released')
            ours = False
        if _hdmi_ready() and (not ours or end-clock()<2.7):
            return True
        sleep(.25)
        if ours:
            info = send()
    return _hdmi_ready()
