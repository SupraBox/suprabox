"""Non-blocking Linux cgroup resource sampling."""
import os
import time

_maintenance = {}


def _read(path):
    try:
        with open(path, encoding='ascii') as f:
            value = f.read().strip()
        return value if value and value != 'max' else None
    except (OSError, ValueError):
        return None


def _mounts():
    """Return likely cgroup directories, including common Docker layouts."""
    paths = []
    for path in ('/sys/fs/cgroup', '/sys/fs/cgroup/cpu', '/sys/fs/cgroup/cpuacct', '/sys/fs/cgroup/cpu,cpuacct', '/sys/fs/cgroup/memory'):
        if path not in paths:
            paths.append(path)
    try:
        with open('/proc/self/cgroup', encoding='ascii') as f:
            rows = f.read().splitlines()
        for row in rows:
            _, controllers, rel = row.split(':', 2)
            rel = rel.lstrip('/')
            base = '/sys/fs/cgroup'
            if not controllers:
                paths.insert(0, os.path.join(base, rel))
            else:
                for controller in controllers.split(','):
                    paths.insert(0, os.path.join(base, controller, rel))
    except (OSError, ValueError):
        pass
    return list(dict.fromkeys(paths))


def _first(paths):
    for path in paths:
        value = _read(path)
        if value is not None:
            try:
                return int(value)
            except ValueError:
                continue
    return None


def sample(baseline=None):
    """Return current cgroup CPU and memory usage/limits without waiting."""
    if baseline is None:
        baseline = _maintenance
    previous = baseline.get('last')
    dirs = _mounts()
    now = time.monotonic()
    usage = None
    # cpu.stat is key/value on v2; extract usage_usec explicitly.
    for d in dirs:
        try:
            with open(os.path.join(d, 'cpu.stat'), encoding='ascii') as f:
                fields = dict(line.split() for line in f if len(line.split()) == 2)
            if 'usage_usec' in fields:
                usage = int(fields['usage_usec']) * 1000
                break
        except (OSError, ValueError):
            continue
    if usage is None:
        usage = _first([os.path.join(d, 'cpuacct.usage') for d in dirs])
    limit = None
    for d in dirs:
        quota = _read(os.path.join(d, 'cpu.max'))
        if quota:
            try:
                q, period = map(int, quota.split())
                if q > 0 and period > 0:
                    limit = q / period
                    break
            except (ValueError, TypeError):
                pass
    if limit is None:
        q = _first([os.path.join(d, 'cpu.cfs_quota_us') for d in dirs])
        p = _first([os.path.join(d, 'cpu.cfs_period_us') for d in dirs])
        if q and q > 0 and p and p > 0:
            limit = q / p
    cpu = None
    if usage is not None:
        if previous is not None:
            old_usage, old_time = previous
            elapsed = now - old_time
            if elapsed > 0 and usage >= old_usage:
                cpu = (usage - old_usage) / 1e9 / elapsed
        baseline['last'] = (usage, now)
    memory = _first([os.path.join(d, 'memory.current') for d in dirs])
    memory_limit = _first([os.path.join(d, 'memory.max') for d in dirs])
    if memory is None:
        memory = _first([os.path.join(d, 'memory.usage_in_bytes') for d in dirs])
    if memory_limit is None:
        memory_limit = _first([os.path.join(d, 'memory.limit_in_bytes') for d in dirs])
        if memory_limit is not None and memory_limit >= 2**60:
            memory_limit = None
    return {'cpu': cpu, 'cpuLimit': limit, 'memory': memory, 'memoryLimit': memory_limit}
