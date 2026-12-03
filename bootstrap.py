# AK980 Manager - control software for the AJAZZ AK980 (V2) PRO keyboard
# Copyright (C) 2026 j0p3s. GPL-3.0-or-later (see LICENSE). Not affiliated with or endorsed by AJAZZ.
"""First-run setup and automatic updates. Standard library only, so it can run before anything else is installed.

  ensure_dependencies()  installs missing Python packages (pip) on first run, and upgrades them (within bounded version ranges) only on request
  self_update()          downloads the newest version of this program from GitHub (checked every few hours)
  run_startup()          both, with a small "Setting up" window; called by the launchers before the app is imported

Everything fails quietly when offline (it simply tries again next start) and is logged to %APPDATA%\\AK980Manager\\bootstrap.log.
Self-update is skipped in a git checkout (a developer copy) and when the environment variable AK980_NO_UPDATE is set.
"""
import importlib
import importlib.util
import io
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile

FROZEN = bool(getattr(sys, 'frozen', False))      # running as the packaged .exe (PyInstaller)
APP_DIR = os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(os.environ.get('APPDATA') or os.path.expanduser('~'), 'AK980Manager')
STATE_FILE = os.path.join(DATA_DIR, 'update.json')
LOG_FILE = os.path.join(DATA_DIR, 'bootstrap.log')

REPO = 'j0p3s/AK980-Manager'
BRANCH = 'main'
# pip package -> module name to test. Pillow = screen tab, numpy + soundcard = Music Rhythm.
PACKAGES = {'pillow': 'PIL', 'numpy': 'numpy', 'soundcard': 'soundcard'}
# what pip is actually asked for: a bounded range per package, so a surprise new major version is never pulled in unattended
PACKAGE_SPECS = {'pillow': 'pillow>=10,<13', 'numpy': 'numpy>=1.26,<3', 'soundcard': 'soundcard>=0.4.6,<0.5'}
SELF_UPDATE_EVERY = 6 * 3600
# only these are ever replaced by a self-update; user settings live in %APPDATA% and are never touched
UPDATE_EXT = ('.py', '.pyw', '.md', '.txt', '.bat', '.ps1', '.ico', '.json')   # .json: web_keylist.json (firmware 769/770 key table)
UPDATE_DIRS = ('', 'docs', 'tools', 'assets')
NO_WINDOW = 0x08000000 if os.name == 'nt' else 0


def log(msg):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write('%s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), msg))
    except OSError:
        pass


def _state():
    try:
        with open(STATE_FILE, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_state(st):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(STATE_FILE, 'w', encoding='utf-8') as f:
            json.dump(st, f)
    except OSError:
        pass


def _have(module):
    importlib.invalidate_caches()
    return importlib.util.find_spec(module) is not None


def _pip(args, timeout=300):
    """Run `python -m pip ...`; returns True on success. Never raises."""
    cmd = [sys.executable.replace('pythonw.exe', 'python.exe'), '-m', 'pip'] + args + ['--disable-pip-version-check', '--quiet']
    if sys.prefix == getattr(sys, 'base_prefix', sys.prefix) and '--user' not in args and args[0] == 'install':
        cmd.append('--user')            # not in a virtualenv: install for the current user, no admin rights needed
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors='replace', timeout=timeout, creationflags=NO_WINDOW)
        if r.returncode != 0:
            log('pip %s failed: %s' % (' '.join(args), (r.stderr or r.stdout).strip()[-400:]))
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError) as e:
        log('pip %s error: %s' % (' '.join(args), e))
        return False


def ensure_dependencies(progress=None, force_upgrade=False):
    """Install what is missing (bounded versions); upgrade only when asked. Returns the list of packages still missing."""
    say = progress or (lambda m: None)
    if FROZEN:                          # the .exe carries its packages; they are updated with the program
        return []
    if not _have('pip'):
        say('Preparing the package installer...')
        try:
            import ensurepip
            ensurepip.bootstrap(user=sys.prefix == getattr(sys, 'base_prefix', sys.prefix))
        except Exception as e:
            log('ensurepip failed: %s' % e)
    missing = [p for p, m in PACKAGES.items() if not _have(m)]
    if missing:
        say('First run: installing %s...' % ', '.join(missing))
        if not _pip(['install'] + [PACKAGE_SPECS[p] for p in missing]):
            for p in missing:           # one by one, so a single failure does not block the others
                if not _have(PACKAGES[p]):
                    _pip(['install', PACKAGE_SPECS[p]])
        missing = [p for p, m in PACKAGES.items() if not _have(m)]
    st = _state()
    if force_upgrade and not missing:   # never on a timer: upgrades only on request, and only within the bounded ranges above
        say('Checking for updated components...')
        if _pip(['install', '--upgrade'] + list(PACKAGE_SPECS.values()), timeout=600):
            st['pip_upgraded'] = time.time()
            _save_state(st)
    if missing:
        log('still missing: %s' % ', '.join(missing))
    return missing


def _open(url, timeout=8):
    req = urllib.request.Request(url, headers={'User-Agent': 'AK980-Manager-updater', 'Accept': 'application/vnd.github+json'})
    return urllib.request.urlopen(req, timeout=timeout)


def release_info(tag=None):
    """(tag, notes) of the latest GitHub release, or of release `tag`; None when offline or on any error."""
    try:
        url = 'https://api.github.com/repos/%s/releases/%s' % (REPO, ('tags/' + tag) if tag else 'latest')
        with _open(url) as r:
            rel = json.load(r)
        return str(rel.get('tag_name', '')), str(rel.get('body') or '')
    except Exception as e:                 # offline is normal; anything else is worth a line in bootstrap.log
        log('release lookup failed: %r' % (e,))
        return None


def notes_for_language(body, language):
    """The part of release notes in `language`. Notes may carry one section per language, each started by an HTML comment line such as
    <!-- lang: Português --> (invisible on GitHub); the text before the first marker is English. Without markers the whole text comes back.
    Markdown bold markers, heading marks and backticks are dropped, as the notes are shown in a plain message box."""
    parts, cur = {'English': []}, 'English'
    for line in (body or '').replace('\r\n', '\n').split('\n'):
        m = re.match(r'\s*<!--\s*lang:\s*(.+?)\s*-->\s*$', line)
        if m:
            cur = m.group(1)
            parts.setdefault(cur, [])
            continue
        parts.setdefault(cur, []).append(line)
    text = '\n'.join(parts.get(language) or parts['English']).strip() or (body or '').strip()
    text = re.sub(r'(?m)^#{1,6}\s*', '', text)          # '## Heading' -> 'Heading'
    return text.replace('**', '').replace('`', '')


def is_newer(tag, version):
    return _vtuple(tag) > _vtuple(version)


def is_dev_checkout():
    return os.path.exists(os.path.join(APP_DIR, '.git')) or bool(os.environ.get('AK980_NO_UPDATE'))


def updates_mode():
    """'Update automatically' (default), 'Let me know' or 'Off', from the program settings (read straight from the file)."""
    try:
        with open(os.path.join(DATA_DIR, 'settings.json'), encoding='utf-8') as f:
            v = json.load(f).get('updates')
        return v if v in ('Update automatically', 'Let me know', 'Off') else 'Update automatically'
    except (OSError, ValueError):
        return 'Update automatically'


def self_update(progress=None, force=False):
    """Replace the program files with the newest version from GitHub. Returns 'updated', 'current', 'skipped' or 'offline'."""
    say = progress or (lambda m: None)
    if is_dev_checkout():
        return 'skipped'
    if not force and updates_mode() != 'Update automatically':
        return 'skipped'
    st = _state()
    if not force and time.time() - st.get('checked', 0) < SELF_UPDATE_EVERY:
        return 'skipped'
    if FROZEN:
        return _update_exe(st, say)
    # Only published releases are installed (never the moving head of the branch): a stray or malicious push to `main` is not shipped.
    info = release_info()
    if not info or not re.fullmatch(r'[A-Za-z0-9._-]{1,40}', info[0]):
        log('update check failed: no usable release tag')
        return 'offline'
    sha = info[0]                                          # the release tag; kept in the state file under the old 'sha' key
    st['checked'] = time.time()
    if sha == st.get('sha'):
        _save_state(st)
        return 'current'
    say('Downloading the newest version...')
    tmp = tempfile.mkdtemp(prefix='ak980_upd_')
    try:
        with _open('https://github.com/%s/archive/refs/tags/%s.zip' % (REPO, sha), timeout=60) as r:
            data = r.read()
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            root = z.namelist()[0].split('/')[0] + '/'
            files = {}
            for n in z.namelist():
                if not n.startswith(root):
                    raise ValueError('unexpected entry outside the archive root: %r' % n)
                rel = n[len(root):]
                d = os.path.dirname(rel)
                if rel and not n.endswith('/') and d in UPDATE_DIRS and rel.lower().endswith(UPDATE_EXT) and safe_member(rel):
                    blob = z.read(n)
                    if rel.lower().endswith(('.bat', '.cmd')):      # cmd.exe needs CRLF line endings (the zip has LF)
                        blob = blob.replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
                    files[rel] = blob
        if 'ak980.py' not in files or 'ak980_gui.py' not in files:
            raise ValueError('archive does not look like AK980 Manager')
        for rel, blob in files.items():                    # and every data file must be valid JSON
            if rel.endswith('.json'):
                json.loads(blob.decode('utf-8'))
        # every Python file must at least compile before anything is replaced
        for rel, blob in files.items():
            if rel.endswith(('.py', '.pyw')):
                p = os.path.join(tmp, os.path.basename(rel) + '.chk')
                with open(p, 'wb') as f:
                    f.write(blob)
                py_compile.compile(p, cfile=p + 'c', doraise=True)
        backup = os.path.join(tmp, 'backup')
        done = []
        try:
            for rel, blob in files.items():
                dst = confined_path(APP_DIR, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if os.path.exists(dst):
                    os.makedirs(os.path.dirname(os.path.join(backup, rel)), exist_ok=True)
                    shutil.copy2(dst, os.path.join(backup, rel))
                with open(dst, 'wb') as f:
                    f.write(blob)
                done.append(rel)
        except Exception:
            for rel in done:            # roll back
                b = os.path.join(backup, rel)
                if os.path.exists(b):
                    shutil.copy2(b, os.path.join(APP_DIR, rel))
            raise
        st['sha'] = sha
        _save_state(st)
        log('updated to %s (%d files)' % (sha[:7], len(files)))
        return 'updated'
    except Exception as e:
        log('update failed: %s' % e)
        _save_state(st)
        return 'offline'
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


_RELAUNCH_CODE = 'import subprocess, sys, time; time.sleep(3); subprocess.Popen(sys.argv[1:], close_fds=True)'


def relaunch_later(argv, delay_ping=4):
    """Start `argv` again a few seconds from now, detached from this process. No shell string is ever built from the arguments:
    from source a tiny Python helper receives them as a list; the packaged exe (which cannot run `-c`) passes its path to cmd
    through an environment variable that is expanded late (!VAR!), so characters like & ^ % in a path stay inert."""
    flags = NO_WINDOW | 0x00000200
    if FROZEN:
        env = dict(os.environ, AK980_RELAUNCH=argv[0])
        subprocess.Popen(['cmd', '/v:on', '/c', 'ping -n %d 127.0.0.1 >nul & start "" "!AK980_RELAUNCH!"' % int(delay_ping)],
                         env=env, creationflags=flags, close_fds=True)
    else:
        subprocess.Popen([argv[0], '-c', _RELAUNCH_CODE] + list(argv), creationflags=flags, close_fds=True)


def safe_member(name):
    """True when an archive entry name is a plain relative path: no drive, absolute or UNC part, no '..' component, no backslash, no NUL."""
    if not name or '\x00' in name or '\\' in name or name.startswith('/') or ':' in name:
        return False
    return not any(part in ('..', '.') for part in name.split('/'))


def confined_path(base, rel):
    """os.path.join(base, rel), refusing anything that resolves outside `base`."""
    base_r = os.path.realpath(base)
    dst = os.path.realpath(os.path.join(base_r, rel))
    if os.path.commonpath([base_r, dst]) != base_r:
        raise ValueError('path escapes the target folder: %r' % rel)
    return dst


def _vtuple(v):
    out = []
    for p in v.lstrip('vV').split('.'):
        digits = ''.join(ch for ch in p if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out)


def _update_exe(st, say):
    """Packaged .exe: look for a newer GitHub Release, download its zip, and let a helper script swap the folder after we exit.
    Returns 'current', 'offline' or 'staged' (the caller must exit now: the helper restarts the new version)."""
    try:
        from version import VERSION
        with _open('https://api.github.com/repos/%s/releases/latest' % REPO) as r:
            rel = json.load(r)
        st['checked'] = time.time()
        if _vtuple(rel['tag_name']) <= _vtuple(VERSION):
            _save_state(st)
            return 'current'
        assets = {a['name']: a['browser_download_url'] for a in rel.get('assets', [])}
        zname = next((n for n in assets if n.lower().endswith('-windows.zip')), None)
        if not zname:
            _save_state(st)
            return 'current'
        say('Downloading version %s...' % rel['tag_name'])
        tmp = tempfile.mkdtemp(prefix='ak980_exe_')
        with _open(assets[zname], timeout=120) as r:
            data = r.read()
        if zname + '.sha256' not in assets:     # the checksum is mandatory: no checksum, no update (fail closed)
            raise ValueError('release has no %s.sha256; refusing to install an unverified download' % zname)
        import hashlib
        with _open(assets[zname + '.sha256']) as r:
            want = r.read().decode().split()[0].lower()
        if hashlib.sha256(data).hexdigest() != want:
            raise ValueError('checksum mismatch')
        new = os.path.join(tmp, 'new')
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for info in z.infolist():
                if not safe_member(info.filename):
                    raise ValueError('unsafe path in archive')
                if (info.external_attr >> 16) & 0o170000 == 0o120000:      # a symlink entry
                    raise ValueError('symlink in archive')
            for info in z.infolist():
                confined_path(new, info.filename)
            z.extractall(new)
        root = new
        entries = os.listdir(new)
        if len(entries) == 1 and os.path.isdir(os.path.join(new, entries[0])):
            root = os.path.join(new, entries[0])
        exe = os.path.basename(sys.executable)
        if not os.path.exists(os.path.join(root, exe)):
            raise ValueError('archive does not contain %s' % exe)
        bat = os.path.join(tmp, 'apply.bat')
        lines = ['@echo off', ':wait',
                 'tasklist /FI "PID eq %d" 2>nul | find "%d" >nul && (ping -n 2 127.0.0.1 >nul & goto wait)' % (os.getpid(), os.getpid()),
                 'robocopy "%s" "%s" /E /R:3 /W:1 /NFL /NDL /NJH /NJS >nul' % (root, APP_DIR),
                 'start "" "%s"' % sys.executable, 'rmdir /S /Q "%s"' % tmp, '']
        with open(bat, 'w', newline='') as f:
            f.write(''.join(l + chr(13) + chr(10) for l in lines))     # CRLF line endings
        subprocess.Popen(['cmd', '/c', bat], creationflags=NO_WINDOW | 0x00000200, close_fds=True)   # hidden console + own process group, outlives us
        st['tag'] = rel['tag_name']
        _save_state(st)
        log('staged update to %s' % rel['tag_name'])
        return 'staged'
    except Exception as e:
        log('exe update failed: %s' % e)
        if 'tmp' in locals():
            shutil.rmtree(tmp, ignore_errors=True)
        _save_state(st)
        return 'offline'


def run_startup(gui=True):
    """Everything the launchers need before importing the app. Shows a small window only if there is real work to do.
    Returns the self-update result ('updated' means the program files changed: restart before importing them)."""
    work = {'msg': None, 'done': False, 'update': 'skipped'}

    def job():
        try:
            work['update'] = self_update(lambda m: work.update(msg=m))
            ensure_dependencies(lambda m: work.update(msg=m))
        except Exception as e:
            log('startup error: %s' % e)
        work['done'] = True

    t = threading.Thread(target=job, daemon=True)
    t.start()
    root = None
    if gui:
        t.join(1.0)                      # quick checks finish silently; a window only appears when something is being installed
        if not work['done']:
            try:
                import tkinter as tk
                from tkinter import ttk
                root = tk.Tk()
                root.title('Ajazz AK980 V2 Manager')
                root.resizable(False, False)
                ttk.Label(root, text='Setting up Ajazz AK980 V2 Manager (first run or update)...', padding=(20, 14, 20, 4)).pack()
                lab = tk.StringVar(value=work['msg'] or 'Please wait...')
                ttk.Label(root, textvariable=lab, padding=(20, 0, 20, 6)).pack()
                bar = ttk.Progressbar(root, mode='indeterminate', length=320)
                bar.pack(padx=20, pady=(0, 16))
                bar.start(12)

                def tick():
                    if work['done']:
                        root.destroy()
                        return
                    lab.set(work['msg'] or 'Please wait...')
                    root.after(150, tick)
                root.after(150, tick)
                root.mainloop()
            except Exception as e:
                log('splash error: %s' % e)
    t.join()
    return work['update']


if __name__ == '__main__':
    force = '--force' in sys.argv
    print('self-update:', self_update(print, force=force))
    print('still missing:', ensure_dependencies(print, force_upgrade=force) or 'nothing')
