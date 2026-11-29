"""Shared pieces for the tests of updating, installing and upgrading (a plain module: no tests, no fixtures).

- A small Benchtop to update, run through the real launcher: LANG (the locale it runs in), make_program (the parts the launcher needs, as a Git
  repository), set_version and version_of, git, _attach_env (a copy's link to the test Python environment), Lab (a
  copy with its own data), run_in (./benchtop from any folder), stand_in (a stand-in command for the PATH),
  _free_port and needs_tools.
- Releases, as GitHub gives them: release (deploy/release.py), _zip_of (a release zip of a source copy) and
  _releases_file (the release list, with each zip's fingerprint).
- Data from past versions (tests/upgrades/): fixtures and chosen (which versions a run tries), place_backup,
  restore_and_upgrade, env_for and run (Python in backend/ on a data folder), tables (every row of a database) and
  server (Benchtop's own web server on a data folder).

The fixtures made from these (venv, git_hub, git_lab, zip_lab, zip_src) are in conftest.py. Nothing here imports the
app, so tests/crash_test.py and tests/smoke_browser.py can use it outside pytest.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import httpx
import pytest

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "backend"
UPGRADES = Path(__file__).resolve().parent / "upgrades"
HAVE_TOOLS = all(shutil.which(t) for t in ("git", "unzip", "curl", "bash"))
needs_tools = pytest.mark.skipif(not HAVE_TOOLS, reason="needs git, unzip, curl and bash")
# The locale the launcher and the shell scripts run in: C.UTF-8, unless BENCHTOP_TEST_LANG names another. GitHub's Mac
# job sets en_US.UTF-8, a Mac Terminal's (older macOS versions have no C.UTF-8, and bash there would fall back to plain
# C and miss what only goes wrong in a UTF-8 locale, as in 0.36.4).
LANG = os.environ.get("BENCHTOP_TEST_LANG") or "C.UTF-8"


def _load_release():
    spec = importlib.util.spec_from_file_location("benchtop_release", REPO / "deploy/release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


release = _load_release()

# ---------------------------------------------------------------- a small Benchtop to update


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                               "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.invalid"}).stdout


def set_version(root: Path, v: str) -> None:
    p = root / "backend/app/__init__.py"
    p.write_text(re.sub(r'^__version__ = ".*"', f'__version__ = "{v}"', p.read_text(), flags=re.M))
    pkg = root / "frontend/package.json"
    pkg.write_text(re.sub(r'"version": "[^"]+"', f'"version": "{v}"', pkg.read_text(), count=1))


def version_of(root: Path) -> str:
    return re.search(r'^__version__ = "([^"]+)"', (root / "backend/app/__init__.py").read_text(), re.M).group(1)


def _built_ui(root: Path) -> None:
    dist = root / "frontend/dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<!doctype html><title>Benchtop</title>")
    later = time.time() + 60  # built after the sources, as a release's is
    os.utime(dist / "index.html", (later, later))


def make_program(dest: Path, v: str) -> Path:
    """The parts of Benchtop the launcher needs, as a Git repository at version v."""
    dest.mkdir(parents=True)
    ign = shutil.ignore_patterns("__pycache__", "*.pyc")
    for f in ("benchtop", "Benchtop.command", ".gitignore", "backend/requirements.txt", "backend/requirements-pdfa.txt",
              "frontend/package.json"):
        (dest / f).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / f, dest / f)
    for d in ("backend/app", "frontend/src", "deploy", "docs"):
        shutil.copytree(REPO / d, dest / d, ignore=ign)
    (dest / ".github/workflows").mkdir(parents=True)
    shutil.copy2(REPO / "deploy/github-tests.yml", dest / ".github/workflows/tests.yml")
    set_version(dest, v)
    git(dest, "init", "-q", "-b", "main")
    git(dest, "add", "-A")
    git(dest, "commit", "-qm", f"v{v}: the version you have")
    git(dest, "tag", f"v{v}")
    return dest


def _attach_env(root: Path, venv: Path, build_ui: bool = True) -> None:
    (root / "backend/.venv").symlink_to(venv)
    want = subprocess.run("cksum < requirements.txt", shell=True, cwd=root / "backend", capture_output=True, text=True).stdout.strip()
    (venv / ".requirements-installed").write_text(want)  # the same requirements everywhere: "already installed"
    pdfa = subprocess.run("cksum < requirements-pdfa.txt", shell=True, cwd=root / "backend", capture_output=True, text=True).stdout.strip()
    (venv / ".requirements-pdfa-tried").write_text(f"{want} {pdfa}")  # and the PDF/A package already tried (0.34)
    if build_ui:
        _built_ui(root)


class Lab:
    """A copy of Benchtop with its own data, run through the real launcher."""

    def __init__(self, root: Path, data: Path, releases: Path | None = None):
        self.root, self.data = root, data
        # a stand-in npm that fails loudly: none of these updates should need to rebuild the interface
        fake = data.parent / "fake-bin"
        fake.mkdir(exist_ok=True)
        (fake / "npm").write_text("#!/bin/sh\necho 'npm was called: the launcher thought the interface needed rebuilding' >&2\nexit 97\n")
        (fake / "npm").chmod(0o755)
        self.env = {
            "PATH": f"{fake}{os.pathsep}{os.environ['PATH']}", "HOME": str(data.parent), "LANG": LANG,
            "BENCHTOP_DATA_DIR": str(data), "BENCHTOP_PORT": str(_free_port()), "BENCHTOP_DEMO_PORT": str(_free_port()),
            "BENCHTOP_NMR_AUTO_UPDATE": "off", "BENCHTOP_PUBCHEM": "off", "BENCHTOP_TIMESTAMPS": "off",
            "BENCHTOP_UPDATE_URL": releases.as_uri() if releases else "file:///nonexistent",
        }

    def run(self, *args: str, ok: bool = True) -> subprocess.CompletedProcess:
        r = subprocess.run(["bash", str(self.root / "benchtop"), *args], cwd=self.root, env=self.env,
                           capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
        out = r.stdout + r.stderr
        if ok and r.returncode:
            raise AssertionError(f"./benchtop {' '.join(args)} failed ({r.returncode}):\n{out}")
        r.out = out  # type: ignore[attr-defined]
        return r

    def make_data(self) -> None:
        subprocess.run([str(self.root / "backend/.venv/bin/python"), "-c",
                        "from app.db import init_db, engine\nfrom sqlalchemy import text\ninit_db()\n"
                        "with engine.begin() as c: c.execute(text(\"CREATE TABLE my_work (x TEXT)\")); "
                        "c.execute(text(\"INSERT INTO my_work VALUES ('yield 87%')\"))"],
                       cwd=self.root / "backend", env=self.env, check=True, capture_output=True)

    def my_work(self) -> list[str]:
        with sqlite3.connect(self.data / "benchtop.db") as c:
            return [r[0] for r in c.execute("SELECT x FROM my_work")]

    def backups(self) -> list[Path]:
        return sorted((self.data / "backups").glob("benchtop-backup-*.zip"))


def run_in(lab: Lab, *args: str, cwd: Path | None = None, ok: bool = True, env: dict | None = None,
           new_session: bool = False, launcher: Path | None = None) -> subprocess.CompletedProcess:
    """./benchtop ARGS, from any folder (Lab.run always runs it from the Benchtop folder)."""
    r = subprocess.run(["bash", str(launcher or lab.root / "benchtop"), *args], cwd=cwd or lab.root, env=env or lab.env,
                       capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL, start_new_session=new_session)
    r.out = r.stdout + r.stderr  # type: ignore[attr-defined]
    if ok and r.returncode:
        raise AssertionError(f"./benchtop {' '.join(args)} failed ({r.returncode}):\n{r.out}")
    return r


def stand_in(folder: Path, name: str, script: str) -> Path:
    """A stand-in command called NAME in FOLDER (put FOLDER first on the PATH). Returns FOLDER."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(script)
    (folder / name).chmod(0o755)
    return folder


# the package-lock.json of a Git copy: Benchtop keeps its version at 0.10.0 (a build must leave it so, 0.36.3)
LOCK = '{\n  "name": "benchtop-frontend",\n  "version": "0.10.0",\n  "lockfileVersion": 3,\n  "packages": {\n    "": {\n      "name": "benchtop-frontend",\n      "version": "0.10.0"\n    }\n  }\n}\n'


# ---------------------------------------------------------------- releases


def _zip_of(src: Path, out: Path) -> Path:
    _built_ui(src)
    return release.build_zip(src, version_of(src), out)


def _releases_file(path: Path, zips: dict[str, Path], digest: str | None = None) -> Path:
    rel = []
    for v, z in zips.items():
        sha = digest if digest is not None else hashlib.sha256(z.read_bytes()).hexdigest()
        rel.append({"tag_name": f"v{v}", "name": f"Benchtop {v}", "html_url": f"https://example.invalid/releases/tag/v{v}",
                    "body": f"Notes for {v}", "published_at": "2026-10-21T00:00:00Z", "draft": False, "prerelease": False,
                    "assets": [{"name": z.name, "browser_download_url": z.as_uri(), "digest": f"sha256:{sha}"}]})
    path.write_text(json.dumps(rel))
    return path


# ---------------------------------------------------------------- data from past versions (tests/upgrades/)


def _key(name: str) -> tuple[int, ...]:
    return tuple(int(x) for x in name.removeprefix("v").removesuffix(".zip").split("."))


def fixtures() -> list[str]:
    return sorted((p.stem for p in UPGRADES.glob("v*.zip")), key=_key)


# Each version takes 15-20 s, so a normal run tries the ones that stand for the rest: the oldest, the first demo lab,
# the first with numbered upgrade steps, the first that kept files beside the zip, and the newest. GitHub's
# "Upgrades from every past version" job runs them all (BENCHTOP_UPGRADE_TESTS=all), four at a time.
KEY_VERSIONS = ("v0.7.1", "v0.9.3", "v0.13.0", "v0.15.0")


def chosen() -> list[str]:
    have = fixtures()
    if os.environ.get("BENCHTOP_UPGRADE_TESTS", "").lower() == "all":
        return have
    return [n for n in have if n in KEY_VERSIONS] + have[-1:]


def index() -> dict:
    return json.loads((UPGRADES / "fixtures.json").read_text())


def env_for(data: Path, **extra: str) -> dict[str, str]:
    e = {**os.environ, "BENCHTOP_DATA_DIR": str(data), "BENCHTOP_PUBCHEM": "off", "BENCHTOP_DOI": "off", "BENCHTOP_TIMESTAMPS": "off",
         "BENCHTOP_NMR_AUTO_UPDATE": "off", "BENCHTOP_UPDATE_CHECK": "off", "BENCHTOP_INSTRUMENT_SCAN_SECONDS": "0",
         "BENCHTOP_BACKUP_INTERVAL_HOURS": "0", "PYTHONDONTWRITEBYTECODE": "1"}
    for k in ("BENCHTOP_BACKUP_DIR", "BENCHTOP_DATABASE_URL", "BENCHTOP_DEMO", "BENCHTOP_SECRET_KEY", "BENCHTOP_ADMIN_PASSWORD"):
        e.pop(k, None)
    return {**e, **extra}


def run(args: list[str], data: Path, **extra: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *args], cwd=BACKEND, env=env_for(data, **extra), capture_output=True, text=True, timeout=600)


def place_backup(name: str, folder: Path) -> Path:
    """The version's backup as it made it: its zip (files back inside it, before 0.15), and the files folder beside."""
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"benchtop-backup-{name}.zip"
    shutil.copyfile(UPGRADES / f"{name}.zip", target)
    held = index()[name].get("files_in_zip", [])
    if held:
        with zipfile.ZipFile(target, "a") as z:
            for sha in held:
                z.write(UPGRADES / "files" / sha[:2] / sha, f"attachments/{sha[:2]}/{sha}", compress_type=zipfile.ZIP_STORED)
    with zipfile.ZipFile(target) as z:
        manifest = json.loads(z.read("manifest.json"))
    for sha in manifest.get("files", {}):
        dst = folder / "benchtop-files" / sha[:2] / sha
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(UPGRADES / "files" / sha[:2] / sha, dst)
    return target


def restore_and_upgrade(name: str, root: Path) -> dict:
    """Restore the old backup with today's `./benchtop restore`, then start today's Benchtop on it."""
    zp = place_backup(name, root / "from-old-version")
    data = root / "data"
    with zipfile.ZipFile(zp) as z:
        old_db = z.read("benchtop.db")
    (root / "old.db").write_bytes(old_db)
    r = run(["-m", "app.backup", "restore", str(zp)], data)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (data / "benchtop.db").read_bytes() == old_db
    r = run(["-c", "from app.db import init_db; init_db()"], data, BENCHTOP_BACKUP_INTERVAL_HOURS="24")
    assert r.returncode == 0, r.stdout + r.stderr
    return {"data": data, "old_db": root / "old.db", "log": r.stderr}


def tables(db: Path) -> dict[str, tuple[list[str], list[tuple]]]:
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as c:
        names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        out = {}
        for t in names:
            cols = [r[1] for r in c.execute(f'PRAGMA table_info("{t}")')]
            out[t] = (cols, c.execute(f'SELECT {", ".join(chr(34) + x + chr(34) for x in cols)} FROM "{t}" ORDER BY rowid').fetchall())
    return out


@contextlib.contextmanager
def server(data: Path, **extra: str):
    """Benchtop's own web server on the data, as `./benchtop start` runs it. Yields its address and its log."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    log = data.parent / f"server-{port}.log"
    with open(log, "w") as f:  # a file, not a pipe: an unread pipe fills up and stalls the server
        p = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)], cwd=BACKEND,
                             env=env_for(data, **extra), stdout=f, stderr=subprocess.STDOUT)
        base = f"http://127.0.0.1:{port}"
        try:
            for _ in range(240):
                try:
                    if httpx.get(base + "/api/health", timeout=1).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                if p.poll() is not None:
                    raise AssertionError("The server stopped:\n" + log.read_text()[-4000:])
                time.sleep(0.25)
            else:
                raise AssertionError("The server didn't start:\n" + log.read_text()[-4000:])
            yield base, log
        finally:
            p.terminate()
            try:
                p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill()
