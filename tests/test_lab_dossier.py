"""Independent expectations for the examples shipped with the offline checker."""

import builtins
import io
import json
import os
import re
import socket
import subprocess
import sys
from copy import deepcopy
from datetime import datetime, timedelta
from itertools import combinations
from pathlib import Path

import pytest

from scripts import lab_dossier as lab

IDS = (
    "admin operator keeper versions isolation forge writers receiver accounting".split()
)
TYPES = (
    "issuer issuer journal_owner image_provider platform_admin forge_provider "
    "coordinator_provider receiver_provider accounting_provider"
).split()
EXAMPLES = re.findall(
    r"```json\n(.*?)\n```", Path("docs/lab-dossier.md").read_text(encoding="utf8"), re.S
)
MARK = "privateCanary4712"
COMMAND = [sys.executable, "-I", "-B", "scripts/lab_dossier.py"]


def example():
    return json.loads(EXAMPLES[0])


def encode(doc):
    return json.dumps(doc, ensure_ascii=False).encode()


def cli(raw, code, command=COMMAND):
    p = subprocess.run(
        command, input=raw, capture_output=True, env={"LAB_TEST": MARK}, timeout=10
    )
    assert p.stderr == b""
    assert p.returncode == code
    assert MARK.encode() not in p.stdout
    assert p.stdout.count(b"\n") == 1
    check_output(json.loads(p.stdout), code)
    return p.stdout


def check_output(data, code):
    assert set(data) == {"result", "reasons", "rows", "external_admitted"}
    assert data["external_admitted"] is False
    assert data["result"] == ["structure_complete", "gaps", "invalid_input"][code]
    assert data["reasons"] in (
        [["invalid_input"]] if code == 2 else [[], ["unknown_id"]]
    )
    rows = data["rows"]
    assert [r["id"] for r in rows] == IDS
    assert [r["source"] for r in rows] == TYPES
    assert [r["position"] for r in rows] == list(range(1, 10))
    for row in rows:
        assert set(row) == {
            "id",
            "position",
            "source",
            "until",
            "missing_fields",
            "reasons",
        }
        if code == 2:
            assert row["reasons"] == ["not_checked"]
            assert row["until"] is None
            assert row["missing_fields"] == []
    return rows


def read(doc, code=1):
    actual, data = lab.report(io.BytesIO(encode(doc)))
    assert actual == code, data
    return check_output(data, code)


def reasons(rows):
    return {r["id"]: r["reasons"] for r in rows if r["reasons"]}


def test_complete():
    cli(b"{}", 2)
    full, absent, partial = EXAMPLES
    out = cli(full.encode(), 0)
    assert out == cli(full.encode(), 0)
    doc = example()
    doc["records"].reverse()
    for row in doc["records"]:
        for value in row.values():
            if isinstance(value, list):
                value.reverse()
    assert out == cli(json.dumps(doc, sort_keys=True).encode(), 0)
    result = json.loads(out)
    assert result["reasons"] == []
    for row in result["rows"]:
        assert row["until"] == "2030-04-02T10:01:00Z"
        assert row["reasons"] == row["missing_fields"] == []
    empty_rows = json.loads(cli(absent.encode(), 1))["rows"]
    assert reasons(empty_rows) == {key: ["missing"] for key in IDS}
    assert reasons(json.loads(cli(partial.encode(), 1))["rows"]) == {
        "operator": ["unverified"],
        "keeper": ["revocation_unknown"],
        **{key: ["missing"] for key in IDS[3:]},
    }
    manual = Path("docs/lab-dossier.md").read_text(encoding="utf8")
    for key, source in zip(IDS, TYPES, strict=True):
        assert f"| {key} | {source}," in manual


def test_coverage():
    raw = encode(example())
    extra = b'{"id":"other","value":' + b"9" * 4301 + b"},"
    data = json.loads(cli(raw.replace(b'"records": [', b'"records": [' + extra), 1))
    assert data["reasons"] == ["unknown_id"] and not reasons(data["rows"])

    for i, key in enumerate(IDS):
        doc = example()
        record = doc["records"].pop(i)
        rows = read(doc)
        assert reasons(rows) == {key: ["missing"]}
        assert rows[i]["until"] is None and not rows[i]["missing_fields"]
        doc["records"].extend([record, record])
        rows = read(doc)
        assert reasons(rows) == {key: ["duplicate"]}
        assert rows[i]["until"] is None
    doc = example()
    records = doc["records"]
    records[1] = deepcopy(records[0])
    records[2]["subject"] = records[0]["subject"]
    doc["reference"]["expected"]["keeper"]["subject"] = records[0]["subject"]
    del records[0]["revoke_ref"]
    del records[1]["owner"]
    records.extend([deepcopy(records[0]), {"id": MARK, "ignored": False}])
    records[3].update(
        revocation="revoked",
        verified=False,
        version="v0",
        config="other",
        issued="2030-04-02T10:01:00Z",
        unchanged=False,
    )
    out = cli(encode(doc), 1)
    records.reverse()
    assert cli(encode(doc), 1) == out
    data = json.loads(out)
    assert data["reasons"] == ["unknown_id"]
    assert reasons(data["rows"]) == {
        "admin": ["duplicate", "incomplete", "role_conflict"],
        "operator": ["missing"],
        "keeper": ["role_conflict"],
        "versions": [
            "version_mismatch",
            "config_mismatch",
            "future",
            "revoked",
            "unverified",
            "contract_mismatch",
        ],
    }
    assert data["rows"][0]["missing_fields"] == ["owner", "revoke_ref"]
    assert data["rows"][0]["until"] is None
    doc = example()
    doc["records"].append({"id": MARK})
    data = json.loads(cli(encode(doc), 1))
    assert data["reasons"] == ["unknown_id"] and not reasons(data["rows"])


def test_contract():
    meta = set(
        "id config source source_ref method checker owner signer check_ref verified issued expires version revocation".split()
    )
    for i, key in enumerate(IDS):
        original = example()["records"][i]
        for field, value in original.items():
            if field == "id":
                continue
            doc = example()
            row = doc["records"][i]
            del row[field]
            rows = read(doc)
            assert reasons(rows) == {key: ["incomplete"]}, (key, field)
            assert rows[i]["missing_fields"] == [field]
            if field in ("issued", "expires", "revocation"):
                continue
            wrong = {
                "source": "journal_owner" if i != 2 else "issuer",
                "check_ref": " ",
                "revoke_ref": "",
            }
            replacement = (
                False
                if isinstance(value, bool)
                else ["other"]
                if isinstance(value, list)
                else "other"
            )
            row[field] = wrong.get(field, replacement)
            code = {
                "version": "version_mismatch",
                "config": "config_mismatch",
                "verified": "unverified",
                "check_ref": "incomplete",
                "revoke_ref": "incomplete",
            }.get(field, "contract_mismatch")
            assert reasons(read(doc)) == {key: [code]}, (key, field)
        doc = example()
        doc["records"][i] = {k: v for k, v in original.items() if k in meta}
        rows = read(doc)
        assert reasons(rows) == {key: ["incomplete"]}
        assert rows[i]["missing_fields"] == sorted(original.keys() - meta)
    doc = example()
    doc["reference"]["expected"]["writers"]["paths"].append("extra")
    assert reasons(read(doc)) == {"writers": ["contract_mismatch"]}
    doc["records"][6]["paths"].append("extra")
    read(doc, 0)
    doc["records"][6]["paths"].append("extra")
    assert reasons(read(doc)) == {"writers": ["contract_mismatch"]}


def stamp(offset):
    dt = datetime(2030, 4, 2, 10) + timedelta(seconds=offset)
    return dt.isoformat() + "Z"


def test_time():
    huge = b"9" * 4301
    raw = encode(example())
    extended = raw.replace(b'"fresh_seconds": 60', b'"fresh_seconds": ' + huge)
    rows = json.loads(cli(extended, 1))["rows"]
    assert all(
        row["reasons"] == ["invalid_interval"] and row["until"] is None for row in rows
    )

    doc = example()
    doc["at"] = "2032-03-01T00:00:00Z"
    for row in doc["records"]:
        row.update(issued="2032-02-29T23:59:30Z", expires="2032-03-01T00:01:00Z")
    assert all(row["until"] == "2032-03-01T00:00:30Z" for row in read(doc, 0))
    for end in (45, 60, 90):
        for moment in (-1, 0, 1, end - 1, end, end + 1, 59, 60, 61):
            doc = example()
            doc["at"] = stamp(moment)
            for row in doc["records"]:
                row["expires"] = stamp(end)
            expected = [
                reason
                for condition, reason in (
                    (moment < 0, "future"),
                    (moment >= end, "expired"),
                    (moment >= 60, "stale"),
                )
                if condition
            ]
            for row in read(doc, int(bool(expected))):
                assert row["reasons"] == expected
                assert row["until"] == stamp(min(60, end))
    for state, reason in [("unknown", "revocation_unknown"), ("revoked", "revoked")]:
        doc = example()
        doc["records"][4]["revocation"] = state
        assert reasons(read(doc)) == {"isolation": [reason]}
    for updates, extra in [
        ({"expires": stamp(0)}, ["expired"]),
        ({"expires": stamp(-1)}, ["expired"]),
        ({"issued": "2030-02-29T00:00:00Z"}, []),
        ({"expires": stamp(90).lower()}, []),
        ({"issued": "9999-12-31T23:59:59Z"}, ["future"]),
    ]:
        doc = example()
        doc["records"][1].update(updates)
        rows = read(doc)
        assert reasons(rows) == {"operator": ["invalid_interval", *extra]}
        assert rows[1]["until"] is None
    doc = example()
    doc["reference"]["fresh_seconds"] = 10**40
    assert all(
        r["reasons"] == ["invalid_interval"] and r["until"] is None for r in read(doc)
    )


def test_separation():
    # A swap violates the binding but neither set of appointments overlaps.
    doc = example()
    admin, operator = doc["records"][:2]
    admin["subject"], operator["subject"] = operator["subject"], admin["subject"]
    assert reasons(read(doc)) == {
        "admin": ["contract_mismatch"],
        "operator": ["contract_mismatch"],
    }
    doc = example()
    admin, operator = doc["records"][:2]
    admin["subject"], operator["issuer"] = operator["issuer"], admin["subject"]
    assert reasons(read(doc)) == {
        "admin": ["contract_mismatch"],
        "operator": ["contract_mismatch"],
    }

    # Unlike author and platform admin, the controller has its own evidence.
    for field in ("subject", "issuer", "checker"):
        doc = example()
        admin = doc["records"][0]
        actor = admin[field]
        admin[field] = admin["controller"]
        for assignment in doc["records"][:3]:
            assignment["controller"] = actor
        if field == "checker":
            for row in doc["records"][1:]:
                row["checker"] = "other-checker"
        affected = IDS if field == "checker" else IDS[:3]
        assert reasons(read(doc)) == {key: ["contract_mismatch"] for key in affected}

    # Whitespace disqualifies a binding, but must not implicate another role.
    for field, actor in (
        ("subject", "service-1"),
        ("issuer", "service-1"),
        ("controller", "service-1"),
        ("checker", "party-0"),
        ("owner", "auditor"),
        ("signer", "auditor"),
    ):
        doc = example()
        doc["records"][0][field] = f" {actor} "
        assert reasons(read(doc)) == {"admin": ["contract_mismatch"]}, field
    doc = example()
    doc["records"][2]["journal_owner"] = " service-1 "
    assert reasons(read(doc)) == {"keeper": ["contract_mismatch"]}
    doc = example()
    doc["records"][0].update(subject=" ", checker=" ")
    assert reasons(read(doc)) == {"admin": ["incomplete"]}

    doc = example()
    doc["reference"]["author"] = doc["records"][0]["subject"]
    assert reasons(read(doc)) == {"admin": ["role_conflict"]}
    doc = example()
    duplicate = deepcopy(doc["records"][1])
    duplicate["subject"] = doc["records"][2]["subject"]
    doc["records"].append(duplicate)
    assert reasons(read(doc)) == {
        "operator": ["duplicate", "role_conflict", "contract_mismatch"],
        "keeper": ["role_conflict"],
    }
    for a, b in combinations(range(3), 2):
        doc = example()
        doc["records"][a]["subject"] = doc["records"][b]["subject"]
        doc["records"][a]["label"] = "different"
        assert reasons(read(doc)) == {
            IDS[a]: ["role_conflict", "contract_mismatch"],
            IDS[b]: ["role_conflict"],
        }
    for i in range(3):
        for role in (
            "issuer",
            "controller",
            "author",
            "checker",
            "coordinator",
            "platform_admin",
            "journal_owner",
        ):
            doc = example()
            ref = doc["reference"]
            row = doc["records"][i]
            actor = ref.get(role) or doc["records"][2][role]
            row.update(subject=actor, label=MARK)
            ref["expected"][IDS[i]]["subject"] = actor
            assert read(doc)[i]["reasons"] == ["role_conflict"], role
        doc = example()
        del doc["records"][i]["revoke_ref"]
        assert read(doc)[i]["missing_fields"] == ["revoke_ref"]
    for role in ("issuer", "author", "checker"):
        doc = example()
        ref = doc["reference"]
        actor = ref.get(role) or doc["records"][1][role]
        ref["controller"] = actor
        for i in range(3):
            ref["expected"][IDS[i]]["controller"] = actor
            doc["records"][i]["controller"] = actor
        assert all(row["reasons"] == ["role_conflict"] for row in read(doc)[:3])
    for i, key in enumerate(IDS):
        for field in (
            "owner",
            "signer",
            "issuer",
            "author",
            "platform_admin",
            "journal_owner",
        ):
            doc = example()
            row = doc["records"][i]
            ref = doc["reference"]
            actor = ref.get(field) or row.get(field) or doc["records"][2][field]
            row["checker"] = ref["expected"][key]["checker"] = actor
            assert read(doc)[i]["reasons"] == ["role_conflict"]
    doc = example()
    doc["records"][0]["label"] = doc["records"][1]["label"] = "same"
    read(doc, 0)


def test_malformed():
    raw = encode(example())
    for bad in (
        raw.replace(b'"format": 1', b'"format": 2'),
        raw.replace(b'"format": 1', b'"format": ' + b"1" * 4301),
        raw.replace(b'"fresh_seconds": 60', b'"fresh_seconds": -' + b"9" * 4301),
        b"\xef\xbb\xbf" + raw,
        raw.replace(b'"format": 1', rb'"format": 1,"f\u006frmat": 1'),
        raw.replace(b'"format": 1', b'"format": Infinity'),
        raw.replace(b'"format": 1', b'"format": 1.0'),
        b"",
        b"\xff",
        b"{",
        b"[]",
        raw + b"{}",
        raw.replace(b'"format": 1', b'"format": 1,"format": 1'),
        raw.replace(b'"method":', b'"method":"x","method":', 1),
        raw.replace(b'"format": 1', b'"format": NaN'),
        b"[" * 5000 + b"]" * 5000,
    ):
        cli(bad, 2)
    for key in ("at", "format", "reference", "records"):
        doc = example()
        del doc[key]
        read(doc, 2)
    for path, items in [
        (
            [],
            {
                "extra": True,
                "format": False,
                "records": {},
                "at": "2030-04-02T10:00:00+00:00",
            },
        ),
        (["reference"], {"fresh_seconds": 0, "extra": 1, "p": "other", "expected": {}}),
        (
            ["reference", "expected", "admin"],
            {"source": "journal_owner", "operations": ["probe"]},
        ),
        (["reference", "expected", "writers"], {"paths": ["manual"]}),
        (
            ["records", 0],
            {
                "id": 1,
                "source": "invalid",
                "verified": 1,
                "issued": None,
                "revocation": "none",
                "extra": True,
                "operations": [1],
            },
        ),
    ]:
        for key, value in items.items():
            doc = example()
            obj = doc
            for sub in path:
                obj = obj[sub]
            obj[key] = value
            read(doc, 2)
    for value in (True, -1, 0, 1.2, "60"):
        doc = example()
        doc["reference"]["fresh_seconds"] = value
        read(doc, 2)
    for key in example()["reference"]:
        doc = example()
        del doc["reference"][key]
        read(doc, 2)
    for key in IDS:
        for field in example()["reference"]["expected"][key]:
            doc = example()
            del doc["reference"]["expected"][key][field]
            read(doc, 2)
    for value in (None, False, "", "  ", [], {}):
        doc = example()
        doc["records"][0]["id"] = value
        read(doc, 2)
    doc = example()
    del doc["records"][0]["id"]
    read(doc, 2)
    doc = example()
    doc["records"][0].update(issued="invalid", verified=False)
    doc["records"][-1]["verified"] = 1
    read(doc, 2)
    doc = example()
    doc["records"][0]["label"] = "é" * 1000
    wide = encode(doc).ljust(65536)
    cli(wide, 0)
    cli(wide + b" ", 2)
    cli(wide.replace("é".encode(), b"\\u0022", 1).rstrip(), 0)
    for size in (65535, 65536, 65537):
        stream = io.BytesIO(raw.ljust(size) + (b"more" if size > 65536 else b""))
        code, data = lab.report(stream)
        assert stream.tell() == size
        assert code == (2 if size > 65536 else 0)
        check_output(data, code)
    for depth in (15, 16, 17):
        tree = 0
        for _ in range(depth):
            tree = [tree]
        if depth <= 16:
            assert lab.parse(encode(tree)) == tree
        else:
            with pytest.raises(ValueError):
                lab.parse(encode(tree))
        doc = example()
        doc["records"].append({"id": "new", "data": tree[0][0][0]})
        read(doc, 2 if depth > 16 else 1)
    doc = example()
    doc["records"][0]["label"] = '[{"\\' * 500
    read(doc, 0)

    class Broken:
        def read(self, n):
            raise OSError(MARK)

    code, data = lab.report(Broken())
    assert code == 2 and MARK not in str(data)
    check_output(data, 2)


# Start an isolated interpreter and refuse network operations before loading the script.
OFFLINE = """
import sys,runpy
def guard(event,args):
    if event.startswith(('socket.', 'subprocess.', 'os.system')):
        raise SystemExit(99)
sys.addaudithook(guard)
runpy.run_path('scripts/lab_dossier.py', run_name='__main__')
"""


def test_offline(monkeypatch, caplog, capsys):
    doc = example()
    doc["records"][0].update(check_ref=MARK, label=MARK, revoke_ref=MARK)
    doc["reference"]["expected"]["operator"]["source_ref"] = MARK
    doc["records"][1]["source_ref"] = MARK
    cases = [(encode(doc), 0)]
    doc["records"][0]["method"] = MARK
    del doc["records"][0]["subject"]
    cases.extend([(encode(doc), 1), (encode({MARK: doc}), 2), (encode(doc)[:-1], 2)])
    attempts = []

    def deny(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("unexpected external operation")

    for raw, code in cases:
        with monkeypatch.context() as patch:
            for obj, names in (
                (builtins, ["open"]),
                (io, ["open"]),
                (os, ["open", "system", "write", "getenv"]),
                (socket, ["socket", "create_connection", "getaddrinfo"]),
                (subprocess, ["run", "Popen"]),
                (Path, ["open", "write_bytes", "write_text"]),
            ):
                for name in names:
                    patch.setattr(obj, name, deny)
            patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
            assert lab.main() == code
        captured = capsys.readouterr()
        assert not attempts and not captured.err and not caplog.records
        assert MARK not in captured.out
        check_output(json.loads(captured.out), code)
        assert (
            cli(raw, code, [sys.executable, "-I", "-B", "-S", "-c", OFFLINE])
            == captured.out.encode()
        )
