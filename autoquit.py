"""关掉网页，鼓谱工坊就自动退出。

Every open page says "still here" every 5 s and "bye" when it closes. Once no page
is left the server quits after GRACE seconds (a reload says hello again well within
that). Work in progress — a video being processed, a batch running — finishes first.
A page that goes silent without saying bye (browser crashed) counts as closed after
SILENT seconds; Chrome slows timers in hidden tabs to once a minute, so SILENT stays
well above that. After the Mac wakes from sleep the clocks are reset instead of
treating the long silence as everyone having left."""
from __future__ import annotations
import os, subprocess, sys, threading, time
from pathlib import Path

GRACE = 15
SILENT = 150
TICK = 2
PAGES: dict[str, float] = {}
LOCK = threading.Lock()
_state = {'started': time.time(), 'bye_at': None}


def beat(pid: str) -> None:
    with LOCK:
        PAGES[pid or 'page'] = time.time();_state['bye_at'] = None


def bye(pid: str) -> None:
    with LOCK:
        PAGES.pop(pid or 'page', None)
        if not PAGES:_state['bye_at'] = time.time()


def should_quit(now: float, busy: bool) -> bool:
    with LOCK:
        for k, t in list(PAGES.items()):
            if now - t > SILENT:PAGES.pop(k)
        if PAGES or busy:return False
        if _state['bye_at'] is not None:return now - _state['bye_at'] > GRACE
        return now - _state['started'] > SILENT  # never opened, or every page went silent


def _woke_up(now: float) -> None:
    with LOCK:
        for k in PAGES:PAGES[k] = now
        if _state['bye_at'] is not None:_state['bye_at'] = now
        _state['started'] = now


def start(busy, root: Path) -> None:
    """busy() -> True while work must not be cut off."""
    def watch():
        last = time.time()
        while True:
            time.sleep(TICK);now = time.time()
            if now - last > 30:_woke_up(now)
            last = now
            try:b = bool(busy())
            except Exception:b = True
            if should_quit(now, b):
                print(f'{time.strftime("%Y-%m-%d %H:%M:%S")} 网页已关闭，鼓谱工坊自动退出', flush=True)
                # the hidden Chrome used to fetch Douyin / Xiaohongshu videos would outlive us
                subprocess.run(['/usr/bin/pkill', '-f', str(root / 'data' / 'viewer-chrome')], capture_output=True)
                sys.stdout.flush();sys.stderr.flush();os._exit(0)
    threading.Thread(target=watch, name='autoquit', daemon=True).start()
