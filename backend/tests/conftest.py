import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import pytest

_tmp = tempfile.mkdtemp(prefix="benchtop-test-")
os.environ["BENCHTOP_DATA_DIR"] = _tmp
os.environ["BENCHTOP_ADMIN_PASSWORD"] = "adminpass"
os.environ["BENCHTOP_BACKUP_INTERVAL_HOURS"] = "0"  # tests trigger backups explicitly
os.environ["BENCHTOP_CHECK_INTERVAL_HOURS"] = "0"  # tests run the daily data check explicitly
os.environ["BENCHTOP_PUBCHEM"] = "off"  # tests inject a mock PubChem
os.environ["BENCHTOP_DOI"] = "off"  # no calls to doi.org; tests inject a mock
os.environ["BENCHTOP_TIMESTAMPS"] = "off"  # no calls to real timestamp services; tests switch on a fake one
os.environ["BENCHTOP_NMR_AUTO_UPDATE"] = "off"  # no NMRShiftDB2 download at start-up (tests build their own table)
os.environ["BENCHTOP_INSTRUMENT_SCAN_SECONDS"] = "0"  # tests look at instrument folders explicitly (instruments.scan_all)
os.environ["BENCHTOP_UPDATE_CHECK"] = "off"  # no calls to GitHub; tests feed releases in themselves
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from tests.update_kit import (  # noqa: E402
    LOCK, Lab, _attach_env, _releases_file, _zip_of, git, make_program, set_version,
)


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c


def _login(client, u, p):
    r = client.post("/api/auth/login", json={"username": u, "password": p})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


@pytest.fixture(scope="session")
def admin(client):
    return _login(client, "admin", "adminpass")


@pytest.fixture(scope="session")
def users(client, admin):
    for u, role in (("alice", "scientist"), ("bob", "scientist"), ("vic", "viewer")):
        client.post("/api/users", headers=admin, json={"username": u, "password": "lab-bench-pw-2026", "must_change": False,
                                                       "full_name": u.title(), "role": role})
    return {u: _login(client, u, "lab-bench-pw-2026") for u in ("alice", "bob", "vic")}


@pytest.fixture()
def notebook(client, users):
    return client.post("/api/notebooks", headers=users["alice"], json={"name": "NB"}).json()


@pytest.fixture(scope="module")
def safety_settled(client):
    """For a test file that registers many materials (0.31): when it's done, their safety data counts as looked up,
    so the hourly refresh in later tests (40 records a run, those never looked up first) still reaches theirs."""
    from sqlalchemy import func
    from sqlmodel import Session, select

    from app import safety
    from app.db import engine
    from app.models import ChemSafety, Material, utcnow
    with Session(engine) as s:
        start = s.exec(select(func.max(Material.id))).one() or 0
    yield
    with Session(engine) as s:
        now = utcnow()
        for m in s.exec(select(Material).where(Material.id > start)).all():
            key = safety.material_key(m)
            cs = s.exec(select(ChemSafety).where(ChemSafety.key == key)).first() if key else None
            if key and (cs is None or cs.fetched_at is None):
                cs = cs or ChemSafety(key=key, title=m.name)
                cs.status, cs.fetched_at, cs.checked_at = "not_found", now, now
                s.add(cs)
        s.commit()


# ---------------------------------------------------------------- fixtures that more than one test file uses


@pytest.fixture()
def tsa(monkeypatch):
    """A fake trusted timestamp service (tests/fake_tsa.py), switched on, answering at once."""
    from app import sitesettings, timestamps
    from tests.fake_tsa import FakeTSA
    fake = FakeTSA()
    monkeypatch.delenv("BENCHTOP_TIMESTAMPS", raising=False)
    monkeypatch.setattr(timestamps, "synchronous", True)
    monkeypatch.setattr(timestamps, "transport", fake)
    monkeypatch.setattr(timestamps, "_skip_until", 0.0)
    sitesettings.update("timestamps", {"enabled": True, "tsa_url": "http://tsa.example.org"})
    yield fake
    sitesettings.update("timestamps", {"enabled": False})


@pytest.fixture()
def outbox(monkeypatch):
    """Email set up, and sent here instead (the list of messages), at once."""
    from app import mailer, sitesettings
    sent = []
    monkeypatch.setattr(mailer, "synchronous", True)
    monkeypatch.setattr(mailer, "transport", lambda msg, cfg: sent.append(msg))
    sitesettings.update("email", {"host": "smtp.example.org", "from_address": "eln@example.org", "password": "s3cret-app-pw"})
    yield sent
    sitesettings.update("email", {"host": "", "from_address": ""})


@pytest.fixture()
def nb2(client, users):
    """A notebook of bob's, to import into."""
    return client.post("/api/notebooks", headers=users["bob"], json={"name": "Bob's imports"}).json()


@pytest.fixture(scope="module")
def no_bundled():
    """No NMR shift table: neither the bundled one nor one of the lab's own."""
    from app import nmrpredict
    real = nmrpredict.BUNDLED
    nmrpredict.BUNDLED = Path("/nonexistent/nmr_shifts.sqlite")
    nmrpredict.user_table().unlink(missing_ok=True)
    nmrpredict.reset_cache()
    yield
    nmrpredict.BUNDLED = real
    nmrpredict.user_table().unlink(missing_ok=True)
    nmrpredict.reset_cache()


@pytest.fixture(scope="module")
def table(no_bundled, tmp_path_factory):
    """The lab's own NMR shift table, built from a tiny stand-in for NMRShiftDB2 (tests/test_v8_nmr.py)."""
    from app import nmrpredict
    from tests.test_v8_nmr import write_fixture
    sd = tmp_path_factory.mktemp("nmr") / "nmrshiftdb2withsignals.sd"
    write_fixture(sd)
    return nmrpredict.build([sd], nmrpredict.user_table(), "NMRShiftDB2 fixture")


@pytest.fixture(scope="module")
def people(client, admin, users):
    """alice and bob (scientists), vic (read-only), and carl, who is in no group."""
    pw = "lab-bench-pw-2026"
    client.post("/api/users", headers=admin, json={"username": "carl", "password": pw, "must_change": False,
                                                   "full_name": "Carl", "role": "scientist"})
    r = client.post("/api/auth/login", json={"username": "carl", "password": pw})
    ids = {u["username"]: u["id"] for u in client.get("/api/users", headers=admin).json()}
    return {**users, "carl": {"Authorization": f"Bearer {r.json()['token']}"}, "ids": ids}


@pytest.fixture()
def folder(tmp_path):
    """An empty instrument folder."""
    d = tmp_path / "instrument"
    d.mkdir()
    return d


@pytest.fixture()
def add(client, admin):
    """add(folder, kind="files", ...) adds an instrument; it stops being watched after the test."""
    made = []

    def _add(folder: Path, kind="files", **kw):
        r = client.post("/api/instruments", headers=admin, json={"name": kw.pop("name", "Test instrument"), "kind": kind,
                                                                  "folder": str(folder), **kw})
        assert r.status_code == 201, r.text
        made.append(r.json()["id"])
        return r.json()
    yield _add
    for i in made:  # stop watching, so later tests' scans don't look at these folders
        client.delete(f"/api/instruments/{i}", headers=admin)


# ---------------------------------------------------------------- updating, installing and upgrading
# (made with tests/update_kit.py; used by test_v19_updates, test_v21_references, test_v24_2_crash_fixes and
# test_v36_3_updates)


@pytest.fixture(scope="session")
def venv(tmp_path_factory) -> Path:
    """One Python environment for every copy (using this test run's packages, so nothing is downloaded)."""
    d = tmp_path_factory.mktemp("venv") / ".venv"
    subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", "--without-pip", str(d)], check=True)
    return d


@pytest.fixture
def git_hub(tmp_path, venv):
    """GitHub (a bare repository) with 50.0.0 (with a package-lock.json kept at 0.10.0, as Benchtop's is), a clone of
    it with its own data, and publish(version, files, tag, message) to release newer versions there."""
    src = make_program(tmp_path / "src", "50.0.0")
    (src / "frontend/package-lock.json").write_text(LOCK)
    git(src, "add", "-A")
    git(src, "commit", "-qm", "the lock")
    git(src, "tag", "-f", "v50.0.0")
    hub = tmp_path / "github.git"
    git(tmp_path, "clone", "-q", "--bare", str(src), str(hub))
    clone = tmp_path / "benchtop"
    git(tmp_path, "clone", "-q", str(hub), str(clone))
    _attach_env(clone, venv)
    lab = Lab(clone, tmp_path / "data")
    lab.make_data()

    def publish(v: str, extra: dict[str, str] | None = None, tag: bool = True, message: str | None = None) -> str:
        set_version(src, v)
        for rel, text in (extra or {}).items():
            (src / rel).parent.mkdir(parents=True, exist_ok=True)
            (src / rel).write_text(text)
        git(src, "add", "-A")
        git(src, "commit", "-qm", message or f"v{v}: newer")
        if tag:
            git(src, "tag", "-f", f"v{v}")
        git(src, "push", "-q", "--force", str(hub), "main", "--tags")
        return git(src, "rev-parse", "HEAD").strip()

    return lab, src, hub, publish


@pytest.fixture
def git_lab(git_hub):
    """git_hub with a newer 50.1.0 already released (a new file, and a commit message with notes and a trailer)."""
    lab, src, hub, publish = git_hub
    publish("50.1.0", {"backend/app/new_in_50_1.py": "# new\n"},
            message="v50.1.0: a newer version\n\n- Something better\n\nCo-Authored-By: X <x@example.invalid>")
    return lab, src, hub


@pytest.fixture(scope="session")
def zip_releases(tmp_path_factory) -> dict[str, Path]:
    """What every zip_lab starts from, made once a run (by each worker, with -n): the release zips of 50.0.0 (with
    docs/OLD-NOTES.md) and 50.1.0 (without it, with backend/app/new_in_50_1.py), and their source, a Git repository
    left at 50.1.0. Tests are given copies of these, never these."""
    base = tmp_path_factory.mktemp("zip-releases")
    src = make_program(base / "src", "50.0.0")
    (src / "docs/OLD-NOTES.md").write_text("gone in 50.1.0\n")
    git(src, "add", "-A")
    git(src, "commit", "-qm", "an extra doc")
    old_zip = _zip_of(src, base / "zips")
    set_version(src, "50.1.0")
    (src / "backend/app/new_in_50_1.py").write_text("# new\n")
    git(src, "rm", "-q", "docs/OLD-NOTES.md")
    git(src, "add", "-A")
    git(src, "commit", "-qm", "v50.1.0: newer")
    new_zip = _zip_of(src, base / "zips")
    return {"src": src, "old": old_zip, "new": new_zip}


@pytest.fixture
def zip_lab(zip_releases, tmp_path, venv):
    """A copy of 50.0.0 unzipped from its release zip, with its own data and some files of the person's own, and a
    release list (tmp_path/releases.json) offering 50.1.0 and 50.0.0. Gives the lab and this test's own copies of
    the two zips."""
    zips = tmp_path / "zips"
    zips.mkdir()
    old_zip = Path(shutil.copy2(zip_releases["old"], zips))
    new_zip = Path(shutil.copy2(zip_releases["new"], zips))
    with zipfile.ZipFile(old_zip) as z:
        z.extractall(tmp_path / "unpacked")
    root = tmp_path / "benchtop"
    (tmp_path / "unpacked/benchtop").rename(root)
    for f in ("benchtop", "Benchtop.command"):
        (root / f).chmod(0o755)
    # unzipped days after the release was built, as people do: the folders are dated then (0.18 rebuilt the
    # interface on every fresh zip install because of this, which needs Node)
    later = time.time() + 3 * 86400
    for d in [root, *[p for p in root.rglob("*") if p.is_dir()]]:
        os.utime(d, (later, later))
    _attach_env(root, venv, build_ui=False)  # the zip's own interface, with the zip's dates
    (root / "my-notes.txt").write_text("mine\n")  # things people keep in the Benchtop folder
    (root / "my-backups").mkdir()
    (root / "my-backups/precious.zip").write_text("x")
    rel = _releases_file(tmp_path / "releases.json", {"50.1.0": new_zip, "50.0.0": old_zip})
    lab = Lab(root, tmp_path / "data", rel)
    lab.make_data()
    return lab, new_zip, old_zip


@pytest.fixture
def zip_src(zip_releases, tmp_path) -> Path:
    """This test's own copy (tmp_path/src) of the source zip_lab's releases were made from: a Git repository at
    50.1.0, to make newer releases from."""
    return Path(shutil.copytree(zip_releases["src"], tmp_path / "src", symlinks=True))
