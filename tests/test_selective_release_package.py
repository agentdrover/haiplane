from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import subprocess
import sys

import pytest

from hub.services.selective_release import bootstrap, bundle, policy
from tests.selective_release_support import oid

P = "git:edb0f86bb8d9dd191a5653b9ffdc2ce0f9361483".removeprefix("git:")
# Independently pinned offline fixture. T labels the canonical source inventory.
T = "git:84bb46db73d6f10fd4f6ea65af3976e500a860d0".removeprefix("git:")
EXPECTED = "sha256:1dd7268f846b522a3a2673b7714db6e523c07c06b7f94322cb6a3f153ad1016a".removeprefix(
    "sha256:"
)
APPROVED_BINDING = "sha256:31086d298252e66c10a37fe2560d5b4d3b24b35e534b0632c43b7ac14bad4722".removeprefix(
    "sha256:"
)
LAB_DIGEST = "sha256:b242be3f3d553b9927f6349444782835553ffecdd1faa21a353dff3988f994a5".removeprefix(
    "sha256:"
)
P_FILES = """100644 blob accc583c104d39c9dd01e25b9a9d96bb5ecbdcbb\thub/integrations/forge/github.py
100644 blob 36bb292bb7bd26283e4807cb72e8db5e78b577e9\thub/repository.py
100644 blob a51f1ce4d06f88493b956719168cc44b41424907\thub/services/delivery_state.py
100644 blob 8bfb261cb9581c2d6d1c8307291fb26d68fa3ec7\thub/services/release.py
"""


def baseline(root):
    """Mount a read-only inventory, requiring the real local P modules."""
    root.mkdir()
    git = ["git", "-c", "protocol.allow=never"]
    subprocess.run([*git, "cat-file", "-e", P], check=True, capture_output=True)
    names = [line.split("\t")[1] for line in P_FILES.splitlines()]
    assert (
        subprocess.check_output([*git, "ls-tree", "-r", P, *names]).decode() == P_FILES
    )
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(subprocess.check_output([*git, "show", P + ":" + name]))
        path.chmod(0o400)
    (root / "revision").write_text(P + "\\n" + P_FILES)
    (root / "revision").chmod(0o400)
    return inventory(root)


def inventory(root):
    return {
        p.relative_to(root): sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file()
    }


# Operator-owned stand. Python isolated mode excludes the project, user site and PYTHONPATH.
RUNNER = """
import sys,os,pathlib,runpy,socket
from hashlib import sha256
root=pathlib.Path.cwd()
archive=root/'stand.zip'
def guard(event,args):
    if event.startswith(('socket.','subprocess.','os.system','os.exec','os.spawn','ctypes.')):
        raise PermissionError('isolated')
    if event in ('open','sqlite3.connect') and isinstance(args[0],str):
        p=pathlib.Path(args[0].split('?',1)[0].removeprefix('file://')).resolve()
        if not p.is_relative_to(root) and not p.is_relative_to(pathlib.Path(os.__file__).resolve().parent):
            raise PermissionError('outside')
sys.addaudithook(guard)
for probe in (lambda:socket.socket(),lambda:open('../P/revision')):
    try:
        probe()
    except PermissionError:
        continue
    raise AssertionError('isolation missing')
assert not ({'HOME','PYTHONPATH','PATH'} & os.environ.keys())
if sha256(archive.read_bytes()).hexdigest()!=sys.argv[1]:
    raise SystemExit(45)
if sha256((root/'lab.py').read_bytes()).hexdigest()!=sys.argv[4]:
    raise SystemExit(46)
sys.path.insert(0,str(archive))
runpy.run_path(str(root/'lab.py'))['isolated'](root,*sys.argv[1:4])
assert 'hub' not in sys.modules
"""


def test_independent_package(tmp_path):
    t = T
    trust = bootstrap.Trust("SIM-operator", t, EXPECTED, True, policy.SITE)
    sentinel = tmp_path / "P"
    before = baseline(sentinel)
    first = tmp_path / "first.zip"
    checksum = bundle.build(first, t)
    second = tmp_path / "second.zip"
    second_sum = bundle.build(second, t)
    assert second_sum == checksum
    assert first.read_bytes() == second.read_bytes()
    assert checksum == trust.checksum
    payload = bootstrap.verified(second.read_bytes(), trust)
    stand = tmp_path / "isolated"
    stand.mkdir(mode=0o700)
    (stand / "lab.py").write_bytes(
        Path(__file__).with_name("selective_release_support.py").read_bytes()
    )
    (stand / "stand.zip").write_bytes(payload)
    (stand / "stand.zip").chmod(0o400)
    cmd = [
        sys.executable,
        "-I",
        "-S",
        "-B",
        "-c",
        RUNNER,
        trust.checksum,
        t,
        APPROVED_BINDING,
        LAB_DIGEST,
    ]
    if sys.platform == "darwin":
        cmd = [
            "/usr/bin/sandbox-exec",
            "-p",
            "(version 1)(allow default)(deny network*)",
            *cmd,
        ]
    path = stand / "stand.zip"
    path.chmod(0o600)
    lab = stand / "lab.py"
    original = lab.read_bytes()
    lab.write_bytes(original + b"# tampered")
    wrong_lab = subprocess.run(cmd, env={}, cwd=stand, capture_output=True, timeout=30)
    assert wrong_lab.returncode == 46 and not (stand / "stand.db").exists()
    lab.write_bytes(original)
    path.write_bytes(payload + b"tamper")
    failed = subprocess.run(cmd, env={}, cwd=stand, capture_output=True, timeout=30)
    assert failed.returncode == 45 and not (stand / "stand.db").exists()
    path.write_bytes(payload)
    path.chmod(0o400)
    proc = subprocess.run(
        cmd, env={}, cwd=stand, capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "SIM-ONLY confirmed"
    assert inventory(sentinel) == before


def test_untrusted_before_loading(tmp_path):
    path = tmp_path / "candidate"
    t = oid("T")
    trust = bootstrap.Trust("SIM-operator", t, bundle.build(path, t), True, policy.SITE)
    payload = path.read_bytes()
    for bad in (
        None,
        replace(trust, active=False),
        replace(trust, revision=oid("other")),
        replace(trust, source="branch"),
        replace(trust, recipient="foreign"),
    ):
        with pytest.raises(ValueError):
            bootstrap.verified(payload, bad)
    with pytest.raises(ValueError):
        bootstrap.verified(payload + b"!", trust)
    from io import BytesIO
    from zipfile import ZipFile

    for key in ("manifest.json", "selective_release/engine.py", "extra"):
        out = BytesIO()
        with ZipFile(BytesIO(payload)) as z, ZipFile(out, "w") as fake:
            for name in z.namelist():
                fake.writestr(name, b"{}" if name == key else z.read(name))
            if key == "extra":
                fake.writestr(key, b"")
        wrong = out.getvalue()
        with pytest.raises(ValueError):
            bootstrap.verified(
                wrong, replace(trust, checksum=sha256(wrong).hexdigest())
            )
    assert not (tmp_path / "calls").exists()


def test_matching_builds_from_modified_sources(tmp_path, monkeypatch):
    source = tmp_path / "sources"
    source.mkdir()
    for name in bundle.MODULES:
        (source / name).write_bytes(Path(bundle.__file__).with_name(name).read_bytes())
    with (source / "engine.py").open("ab") as f:
        f.write(b"\n# altered before both builds\n")
    monkeypatch.setattr(bundle, "__file__", str(source / "bundle.py"))
    a, b = tmp_path / "a", tmp_path / "b"
    first_sum = bundle.build(a, T)
    second_sum = bundle.build(b, T)
    assert first_sum == second_sum
    trust = bootstrap.Trust("SIM-operator", T, EXPECTED, True, policy.SITE)
    with pytest.raises(ValueError):
        bootstrap.verified(a.read_bytes(), trust)
