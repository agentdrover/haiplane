from dataclasses import replace

import pytest

from hub.services.selective_release import manifest as m
from tests.selective_release_support import entry, example, oid, raw


def test_exact_tree():
    ref, snaps, expected = example()
    main, head = oid("M"), oid("H")
    assert m.candidate(ref, snaps, main, head, oid("D")) == expected
    # A newly approved M carrying an unrelated change preserves it byte for byte.
    other = {b"not-utf8-\xff\t\n": entry("other")}
    snaps[main] += raw(other)
    snaps[head] += raw(other)
    assert m.candidate(ref, snaps, main, head, oid("D")) == m.tree_digest(
        m.parse(snaps[head])
    )
    assert m.checksum({}, other, set(other)) != m.checksum(other, {}, set(other))


@pytest.mark.parametrize(
    "side,path",
    [
        ("H", b"a1"),
        ("H", b"n2"),
        ("H", b"stable"),
        ("H", b"z0"),
        ("M", b"a0"),
        ("M", b"z1"),
        ("G", b"a4"),
        ("B", b"a3"),
        ("M0", b"z6"),
    ],
)
@pytest.mark.parametrize("change", ["mode", "type", "oid", "rename", "missing"])
def test_substitution(side, path, change):
    ref, snaps, _ = example()
    tree = m.parse(snaps[oid(side)])
    before = tree.pop(path)
    if change == "rename":
        tree[b"renamed"] = before
    elif change == "mode":
        tree[path] = before.replace(b"100644", b"100755")
    elif change == "oid":
        tree[path] = entry("tampered")
    elif change == "type":
        tree[path] = before.replace(b"blob", b"tree")
    snaps[oid(side)] = raw(tree)
    with pytest.raises(m.Refused):
        m.candidate(ref, snaps, oid("M"), oid("H"), oid("D"))


def test_unavailable_and_wrong_source():
    ref, snaps, _ = example()
    for key in snaps:
        with pytest.raises(m.Refused):
            m.candidate(
                ref,
                {k: v for k, v in snaps.items() if k != key},
                oid("M"),
                oid("H"),
                oid("D"),
            )
    for bad in (
        replace(ref, allowed="1" * 64),
        replace(ref, excluded="2" * 64),
        replace(ref, base=ref.gate),
    ):
        with pytest.raises(m.Refused):
            m.candidate(bad, snaps, oid("M"), oid("H"), oid("D"))


def test_invalid_git_metadata():
    one = raw({b"x": entry("x")})
    for bad in (
        one[:-1],
        one + one,
        one + raw({b"x/y": entry("y")}),
        raw({b"../y": entry("z")}),
        raw({b"": entry("invalid")}),
        raw({b"x": b"100644 blob " + b"0" * 40}),
    ):
        with pytest.raises(m.Refused):
            m.parse(bad)


@pytest.mark.parametrize(
    "side,path", [("H", b"z9"), ("H", b"selective_release/engine.py"), ("M", b"n1")]
)
def test_injection(side, path):
    ref, snaps, _ = example()
    assert path not in m.parse(snaps[oid(side)])
    snaps[oid(side)] += raw({path: entry("injected")})
    with pytest.raises(m.Refused):
        m.candidate(ref, snaps, oid("M"), oid("H"), oid("D"))


def test_develop_advances_beyond_gate():
    ref, snaps, expected = example()
    extras = {
        b"selective_release/engine.py": entry("tool"),
        b"tests/fixture.py": entry("fixture"),
        b"stable": entry("unrelated"),
    }
    snaps[oid("D")] = raw(m.parse(snaps[ref.gate]) | extras)
    main, head = oid("M"), oid("H")
    assert m.candidate(ref, snaps, main, head, oid("D")) == expected
    candidate = m.parse(snaps[head])
    for path, value in extras.items():
        snaps[head] = raw(candidate | {path: value})
        with pytest.raises(m.Refused):
            m.candidate(ref, snaps, main, head, oid("D"))
