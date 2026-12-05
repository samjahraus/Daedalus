"""Small status files for anyone asking "what's running?".

`live.json` is the current agent call (written at most once a second while it runs); `loop.json` is what
`daedalus run` is doing. Both live in `.daedalus/.cache/`.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .repo import Repo


def _write(path: Path, data: dict) -> None:
    """Best effort: on Windows the swap fails while anyone has the file open (a dashboard, a `cat`). A status
    file must never take down the run it describes (IvyFlow BP-011 died silently that way), so retry, then skip."""
    tmp = path.with_suffix(".tmp")
    for wait in (0.05, 0.2, 0.5, None):
        try:
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, path)
            return
        except OSError:
            if wait is None:
                return
            time.sleep(wait)


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


class LiveWriter:
    """Wraps a run view's on_act: passes every act through and snapshots the run at most once a second."""

    def __init__(self, repo: Repo, run, meta: dict, inner=None):
        self.path = repo.cache / "live.json"
        self.run, self.meta, self.inner = run, meta, inner
        self.last = 0.0
        self.snapshot(force=True)

    def __call__(self, act) -> None:
        if self.inner:
            self.inner(act)
        self.snapshot()

    def snapshot(self, force: bool = False, done: bool = False) -> None:
        now = time.time()
        if not force and not done and now - self.last < 1.0:
            return
        self.last = now
        u = self.run.usage()
        todo = self.run.todo
        _write(self.path, {
            "bp": self.meta.get("bp"), "role": self.meta.get("role"), "harness": self.meta.get("harness"),
            "pid": os.getpid(), "started": self.meta.get("started_epoch"), "updated": now, "done": done,
            "tokens": (u.get("in", 0) + u.get("out", 0)) if u else 0, "steps": len(self.run.rows),
            "files": len([f for f in self.run.files() if not f.startswith(".daedalus/")]),
            "plan": [sum(1 for x in todo if x.get("done")), len(todo)] if todo else None,
            "said": " ".join((self.run.said or "").split())[:160],
        })


def set_loop(repo: Repo, bp_id: str, phase: str, done: bool = False, note: str = "") -> None:
    p = repo.cache / "loop.json"
    cur = _read(p)
    started = cur.get("started") if cur.get("bp") == bp_id and not cur.get("done") else time.time()
    _write(p, {"bp": bp_id, "phase": phase, "pid": os.getpid(), "started": started, "updated": time.time(),
               "done": done, "note": note})


def _alive(pid) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False
