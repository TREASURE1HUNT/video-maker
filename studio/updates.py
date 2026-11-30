"""Is there a newer PeakCut? Compares the version running here with the latest on GitHub, once a minute.

The version here is the git commit this folder was on when PeakCut started (read straight from .git, no git
program needed). Each minute, in the background, PeakCut asks GitHub which commit the project is on now: one small
request to the same address `git` itself uses, which has no hourly allowance to run out of. Only when that commit
changes does it ask GitHub's API what was added, to show the list. Nothing about this computer or its users is
sent. The owner sees a notice in the dashboard within a minute or two, with no restart.

    PEAKCUT_UPDATE_REPO     where to look (default: the project's own repository; a fork points at itself)
    PEAKCUT_UPDATE_BRANCH   which branch (default: main)
    PEAKCUT_UPDATE_CHECK=0  never look"""
import os
import re
import secrets
import subprocess
import threading
import time

import httpx

from . import config

def _configured_repo():
    try:
        return (config.INSTALL_ROOT / "update-repo.txt").read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""


REPO = (config.env("PEAKCUT_UPDATE_REPO") or _configured_repo() or "haziqahmedqasmi/peakcut").strip().strip("/")
BRANCH = (config.env("PEAKCUT_UPDATE_BRANCH") or "main").strip()
ON = config.env("PEAKCUT_UPDATE_CHECK", "1") != "0" and bool(re.fullmatch(r"[\w.\-]+/[\w.\-]+", REPO))
EVERY = 60
UA = {"User-Agent": "PeakCut-update-check"}
_state = {"checked": 0.0, "result": None, "seen": "", "notes": None}
_lock = threading.Lock()
_started = False


def current() -> str:
    """The commit this folder is on now, or "" when it was not installed with git (a downloaded zip, for example)."""
    g = config.ROOT / ".git"
    try:
        if g.is_file():                      # a worktree or submodule: .git points somewhere else
            g = (config.ROOT / g.read_text(encoding="utf-8").split(":", 1)[1].strip()).resolve()
        head = (g / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref:"):
            return head if re.fullmatch(r"[0-9a-f]{40}", head) else ""
        ref = head.split(":", 1)[1].strip()
        f = g / ref
        if f.is_file():
            return f.read_text(encoding="utf-8").strip()
        packed = g / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    return parts[0]
    except (OSError, IndexError):
        pass
    return ""


RUNNING = current()       # the code in memory: what PeakCut is actually running until it is restarted


def newest() -> str:
    """The commit the project is on right now, from the address git itself asks. "" if it cannot be told."""
    r = httpx.get(f"https://github.com/{REPO}.git/info/refs", params={"service": "git-upload-pack"}, headers=UA, timeout=15)
    if r.status_code != 200:
        return ""                            # a private repository, or GitHub is having a moment
    m = re.search(rb"([0-9a-f]{40}) refs/heads/" + re.escape(BRANCH).encode() + rb"[\x00\n]", r.content)
    return m.group(1).decode() if m else ""


# Brief Russian notes shipped with this build, still visible without GitHub or after a manual update.
RELEASE_NOTES = [
    {"kind": "added", "title": "В «Что нового» можно открыть список предыдущих версий."},
    {"kind": "added", "title": "В настройках каждого стримера можно выбрать каналы для его клипов."},
    {"kind": "fixed", "title": "Автопубликация эфира автора больше не уводит клипы в аккаунты, подобранные только по теме."},
]
_CHANGE = re.compile(r"^\s*(?:[-*]\s*)?(Добавлено|Исправлено|Added|Fixed)\s*:\s*(.+)$", re.I)
_KNOWN = {
    "967e980": ("fixed", "Восстанавливаем видео, потерянное при скачке времени после рекламы Twitch."),
    "027d589": ("added", "Списки «Добавлено» и «Исправлено» до и после установки обновления."),
    "acd4603": ("fixed", "Нарезка эфира продолжает работу после обновления; готовые клипы сохраняются."),
    "eb75bf8": ("fixed", "Предпросмотр Twitch пропускает рекламную заставку и возвращается к эфиру."),
    "956ac9d": ("added", "Оповещение о новой версии, подтверждение установки и статистика Cloudflare."),
    "6cf97db": ("fixed", "Нарезка эфира больше не ждёт загрузки модели распознавания речи."),
    "d392bc8": ("fixed", "Запись переподключается, если поток перестал передавать данные."),
    "82bb8dd": ("added", "Групповая публикация и разделение нарезаемых видео и готовых клипов."),
    "b77e3a4": ("added", "Локальный предпросмотр Twitch и фильтр рекламной заставки в клипах."),
    "cbca956": ("added", "Черновики из эфира при сбое ИИ и настройка доставки жалоб в Telegram."),
    "efac378": ("fixed", "Установщик обновляет свой CMD-файл и не блокируется из-за посторонних файлов."),
    "64b2483": ("fixed", "YouTube переключается на HLS при зависании или ошибке загрузки."),
    "041bf8b": ("fixed", "Нарезка продолжается при сбое ИИ; временные ошибки загрузки повторяются."),
    "4a775c4": ("added", "Обновление из меню с подтверждением только при активной обработке."),
    "b01c1ed": ("fixed", "Читаемые кнопки в тёмной теме и повтор записи эфира."),
    "c110b03": ("added", "Ручной выбор угла веб-камеры и опциональная публикация клипов без ИИ."),
    "dee23d0": ("added", "Нарезка видео и эфиров без облачного ИИ."),
    "65347a7": ("added", "Подключение Cloudflare Workers AI."),
    "62777e6": ("added", "Очистка места от локальных файлов уже опубликованных клипов."),
}

RELEASE_HISTORY = [{"build": sha, "notes": [{"kind": kind, "title": title}]}
                   for sha, (kind, title) in _KNOWN.items()]



def _commit_notes(item):
    sha = str(item.get("sha") or "")[:7]
    commit = item.get("commit") or {}
    lines = str(commit.get("message") or "").strip().splitlines()
    meta = {"sha": sha, "date": str((commit.get("committer") or {}).get("date") or "")[:10]}
    out = []
    for line in lines:
        match = _CHANGE.match(line)
        if match:
            kind = "fixed" if match[1].lower() in ("исправлено", "fixed") else "added"
            out.append(dict(meta, kind=kind, title=match[2].strip()[:240]))
    if out:
        return out
    if sha in _KNOWN:
        kind, title = _KNOWN[sha]
    else:
        title = lines[0][:140] if lines else ""
        kind = ("added" if re.match(r"^(?:add|feat\b)", title, re.I)
                else "fixed" if re.match(r"^(?:fix\b|repair\b)", title, re.I) else "other")
    return [dict(meta, kind=kind, title=title)] if title else []


def _what_changed(here: str, top: str):
    """(how many commits newer, their first lines, newest first), or None if GitHub's API will not say right now."""
    r = httpx.get(f"https://api.github.com/repos/{REPO}/compare/{here}...{top}", timeout=20,
                  headers={"Accept": "application/vnd.github+json", **UA})
    if r.status_code != 200:
        return None
    d = r.json()
    notes = [note for c in reversed(d.get("commits") or []) for note in _commit_notes(c)]
    return int(d.get("ahead_by") or 0), notes[:20]


def check(force: bool = False):
    """Look once. Returns what the dashboard should say, or None when this copy is up to date (or it cannot be told)."""
    if not ON:
        return None
    with _lock:
        now = time.time()
        if not force and now - _state["checked"] < EVERY:
            return _state["result"]
        _state["checked"] = now
        here, on_disk = RUNNING, current()
        try:
            top = newest() if here else ""
        except Exception:  # noqa: BLE001 - offline: what was known stays, and it is asked again in a minute
            return _state["result"]
        if not top or top == here:
            _state.update(result=None, seen=top)
            return None
        if top != _state["seen"] or _state["notes"] is None:      # a commit not seen before: ask what it brought, once
            _state["seen"] = top
            try:
                _state["notes"] = _what_changed(here, top)
            except Exception:  # noqa: BLE001
                _state["notes"] = None
        got = _state["notes"]
        if got and got[0] == 0:
            _state["result"] = None          # this copy has its own newer commits: nothing to fetch
            return None
        _state["result"] = {"current": here[:7], "latest": top[:7], "behind": got[0] if got else None,
                            "notes": got[1] if got else [], "url": f"https://github.com/{REPO}/commits/{BRANCH}",
                            # the new files are already in the folder (git pull was run): only a restart is left
                            "restart": on_disk == top}
        return _state["result"]


def latest():
    """For the pages: what the last look found. Never waits on GitHub."""
    return _state["result"] if ON else None


def start():
    """Look every minute, in the background, for as long as PeakCut runs."""
    global _started
    if not ON or _started:
        return
    _started = True

    def loop():
        while True:
            try:
                check()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(EVERY)
    threading.Thread(target=loop, daemon=True).start()


# The in-app action is only available for a managed local Windows installation.
INSTANCE = secrets.token_hex(12)
_install_lock = threading.Lock()
_install = {"proc": None, "gate": None, "blocked": False}


def can_install():
    root = config.INSTALL_ROOT
    return (os.name == "nt" and config.PORT == 8765 and config.HOST in ("127.0.0.1", "localhost")
            and config.ROOT in (root, root / ".vm") and (config.ROOT / ".git").is_dir()
            and (root / "Start-video-maker.cmd").is_file()
            and (config.ROOT / "Update-video-maker.cmd").is_file()
            and (root / ".venv" / "Scripts" / "python.exe").is_file())


def active_work():
    from . import jobs, live
    return bool(live.active() or jobs.running_now() or any(
        j["status"] in ("queued", "running", "live")
        or any(c["status"] in ("queued", "rendering") for c in j.get("clips", ()))
        for j in jobs.all_jobs()
    ))


def install_status():
    with _install_lock:
        proc = _install["proc"]
        code = proc.poll() if proc else None
        state = ("busy" if _install["blocked"] else "failed" if code else "done") if code is not None else ("running" if proc else "idle")
        return {"state": state, "instance": INSTANCE, "available": can_install(), "build": RUNNING[:7]}


def begin_install(confirmed=False):
    with _install_lock:
        proc = _install["proc"]
        if proc and proc.poll() is None:
            return {"state": "running", "instance": INSTANCE, "build": RUNNING[:7]}
        if not can_install():
            return {"state": "unavailable"}
        if active_work() and not confirmed:
            return {"state": "busy"}
        root = config.INSTALL_ROOT
        gate = root / ".venv" / ("update-" + secrets.token_hex(16))
        log = root / ".venv" / "clip-maker-update.log"
        script = ("$c=[IO.File]::ReadAllText($env:VM_UPDATER); "
                  "& ([scriptblock]::Create(($c -split '(?m)^:PAYLOAD\\r?$',2)[1]))")
        env = dict(os.environ, VM_UPDATER=str(config.ROOT / "Update-video-maker.cmd"),
                   VM_UPDATE_MODE="--in-app", VM_UPDATE_ROOT=str(root), VM_UPDATE_GATE=str(gate),
                   VM_UPDATE_PID=str(os.getpid()))
        try:
            with log.open("wb") as out:
                proc = subprocess.Popen(["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
                                        cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                        stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError:
            return {"state": "failed"}
        _install.update(proc=proc, gate=gate, blocked=False)

        def gatekeeper():
            request, allow, deny = (gate.with_suffix("." + suffix) for suffix in ("request", "allow", "deny"))
            try:
                while proc.poll() is None:
                    if request.is_file():
                        if not confirmed and active_work():
                            with _install_lock:
                                _install["blocked"] = True
                            deny.touch()
                        else:
                            allow.touch()
                        break
                    time.sleep(.15)
                proc.wait()
            finally:
                for file in (request, allow, deny):
                    file.unlink(missing_ok=True)

        threading.Thread(target=gatekeeper, daemon=True, name="update-gate").start()
        return {"state": "running", "instance": INSTANCE, "build": RUNNING[:7]}
