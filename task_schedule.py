"""Persistent interval scheduler. Only register synchronous, trusted handlers.
Call tick() periodically. Pass the application's shared maintenance lock as gate.
"""
from contextlib import contextmanager, closing
from dataclasses import dataclass
import fcntl
import json
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Callable


@dataclass(frozen=True)
class Operation:
    # First callable must be read-only. Never pass an apply callback as preview.
    preview: Callable
    apply: Callable = None
    default_interval: int = 0


class Scheduler:
    def __init__(self, state, registry, gate, clock=time.time):
        self.state = Path(state)
        self.registry = dict(registry)
        self.gate = gate
        self.clock = clock
        self.path = self.state/'task-schedule.json'

    @contextmanager
    def _locked(self):
        fd = os.open(self.state/'task-schedule.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def _admin(self, uid):
        path = (self.state/'accounts.sqlite3').resolve(strict=True)
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
            return bool(db.execute("SELECT 1 FROM users WHERE id=? AND enabled=1 AND role='admin'",
                                   (uid,)).fetchone())

    def _read(self):
        if self.path.is_symlink():
            raise ValueError('Fichier de planification invalide.')
        try:
            doc = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        if doc['version'] != 1 or not isinstance(doc['tasks'], dict):
            raise ValueError('Planification non prise en charge.')
        return doc['tasks']

    def _write(self, tasks):
        with tempfile.NamedTemporaryFile(dir=self.state, mode='w', delete=False) as out:
            try:
                json.dump(dict(version=1, tasks=tasks), out)
                out.flush()
                os.fsync(out.fileno())
                os.replace(out.name, self.path)
                fd = os.open(self.state, os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                Path(out.name).unlink(missing_ok=True)

    def install_defaults(self):
        # Only explicitly opted-in, read-only built-ins can run without an admin owner.
        with self._locked():
            tasks=self._read()
            changed=False
            for name,op in self.registry.items():
                if op.default_interval>=60 and op.apply is None and name not in tasks:
                    tasks[name]=dict(owner=None,interval=op.default_interval,
                                     next=int(self.clock())+op.default_interval,
                                     enabled=True,mode='simulate',status='waiting')
                    changed=True
            if changed:
                self._write(tasks)

    def list(self, actor):
        if not self._admin(actor):
            raise PermissionError
        return self._read()

    def configure(self, actor, name, interval, first, *, enabled=False, apply=False, confirm=False):
        """One schedule per operation. first is Unix time, interval in seconds."""
        with self._locked():
            if not self._admin(actor):
                raise PermissionError
            if (not isinstance(name, str) or not re.fullmatch('[a-z][a-z0-9_-]{0,63}', name)
                    or name not in self.registry or type(interval) is not int or interval < 60
                    or type(first) is not int or first < 0
                    or any(type(v) is not bool for v in (enabled, apply, confirm))):
                raise ValueError('Planification invalide.')
            if apply and (not confirm or self.registry[name].apply is None):
                raise ValueError('Application indisponible ou non confirmée.')
            tasks = self._read()
            tasks[name] = dict(owner=actor, interval=interval, next=first, enabled=enabled,
                               mode='apply' if apply else 'simulate', status='waiting')
            self._write(tasks)
            return tasks[name]

    def tick(self, allowed=None):
        """At most one run. A crash or failure requires explicit rearming."""
        with self._locked():
            tasks = self._read()
            for item in tasks.values():
                if item['status'] == 'running':
                    item.update(enabled=False, status='interrupted')
                    self._write(tasks)
            now = int(self.clock())
            due = [(item['next'], name) for name, item in tasks.items()
                   if item['enabled'] is True and item['next'] <= now and (allowed is None or allowed(name))]
            if not due or not self.gate.acquire(blocking=False):
                return None
            try:
                _, name = min(due)
                item = tasks[name]
                op = self.registry.get(name)
                callback = None
                if (op and item['owner'] is None and op.default_interval>=60
                        and op.apply is None and item['mode']=='simulate'):
                    callback=op.preview
                elif op and item['owner'] is not None and self._admin(item['owner']):
                    callback = {'simulate': op.preview, 'apply': op.apply}.get(item['mode'])
                if not callable(callback):
                    item.update(status='blocked', enabled=False)
                else:
                    item.update(status='running', started=now)
                    self._write(tasks)
                    try:
                        callback()
                    except Exception:
                        # Exception text may include service credentials.
                        item.update(status='error', enabled=False)
                    else:
                        item.update(status='done')
                    end = max(now, int(self.clock()))
                    interval = item['interval']
                    item['next'] += ((end-item['next'])//interval + 1)*interval
                    item['finished'] = end
                self._write(tasks)
                return dict(item, name=name)
            finally:
                self.gate.release()
