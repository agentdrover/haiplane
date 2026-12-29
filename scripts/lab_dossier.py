"""Check a synthetic inventory from stdin. This tool never authorizes a lab."""

import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta

LIMIT = 65536
SOURCES = {
    "admin": "issuer",
    "operator": "issuer",
    "keeper": "journal_owner",
    "versions": "image_provider",
    "isolation": "platform_admin",
    "forge": "forge_provider",
    "writers": "coordinator_provider",
    "receiver": "receiver_provider",
    "accounting": "accounting_provider",
}
OPERATIONS = {
    "admin": {"create", "stop"},
    "operator": {"probe"},
    "keeper": {"append", "export"},
}
FLAGS = {
    "admin": {"lab_only", "bounded", "no_other_roles"},
    "operator": {"approved_only", "no_policy", "no_log_control", "no_release"},
    "keeper": {"append_only", "rollback_proof", "acceptor_read_only", "no_lab_control"},
    "versions": {"unchanged"},
    "isolation": {
        "deny_egress",
        "inject_sample",
        "revoke_sample",
        "independent_audit",
        "revoke_session",
        "no_new_channel",
    },
    "forge": {"protected", "atomic_binding"},
    "writers": {"at_write", "single_use", "reconcile_without_retry"},
    "receiver": {
        "installation_grant",
        "independent_observation",
        "reject_single_signal",
    },
    "accounting": {"addressed", "installation_receipt", "restore_preserves_log"},
}
BINDINGS = {
    "versions": {"p", "components"},
    "forge": {"main", "integration", "candidate"},
    "writers": {"paths"},
    "accounting": {"p"},
}
ORDER = (
    "missing",
    "duplicate",
    "incomplete",
    "version_mismatch",
    "config_mismatch",
    "invalid_interval",
    "future",
    "expired",
    "stale",
    "revoked",
    "revocation_unknown",
    "role_conflict",
    "unverified",
    "contract_mismatch",
)
PARTIES = {"author", "coordinator", "platform_admin", "controller"}
EXPECTED = {"version", "source", "source_ref", "method", "checker", "owner", "signer"}
COMMON = EXPECTED | {
    "config",
    "issued",
    "expires",
    "revocation",
    "verified",
    "check_ref",
}
LISTS = {"components", "paths", "operations"}
ENUMS = {
    "source": set(SOURCES.values()),
    "revocation": {"active", "revoked", "unknown"},
}


def require(condition):
    if not condition:
        raise ValueError


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def check_depth(text):
    """Count containers before decoding, including ignored unknown records."""
    quoted = escaped = False
    depth = 0
    for char in text:
        if escaped:
            escaped = False
        elif quoted and char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif not quoted and char in "[{":
            depth += 1
            require(depth <= 16)
        elif not quoted and char in "]}":
            depth -= 1


def reject_number(_):
    raise ValueError


def bounded_integer(token):
    """Only format and fresh_seconds consume integers.

    Beyond twelve digits even a duration starting in year 1 overflows datetime.
    Preserve the sign and overflow class without relying on CPython's digit cap,
    including when decoding ignored fields of unknown records.
    """
    if len(token.lstrip("-")) > 12:
        return -(10**12) if token.startswith("-") else 10**12
    return int(token)


def parse(raw):
    require(len(raw) <= LIMIT)
    text = raw.decode("utf-8")
    check_depth(text)
    return json.loads(
        text,
        object_pairs_hook=unique_object,
        parse_constant=reject_number,
        parse_int=bounded_integer,
    )


def identifier(value):
    require(isinstance(value, str) and value.strip())
    value.encode("utf-8")
    return value


def instant(value):
    require(
        re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value)
    )
    return datetime.fromisoformat(value)


def fields(key):
    names = EXPECTED | BINDINGS.get(key, set())
    if key in OPERATIONS:
        names |= {"subject", "issuer", "controller", "operations"}
    if key == "keeper":
        names.add("journal_owner")
    return names


def validate_values(data, flags):
    for name, value in data.items():
        if name in flags or name == "verified":
            require(type(value) is bool)
        elif name in LISTS:
            require(isinstance(value, list))
            for item in value:
                identifier(item)
        else:
            require(isinstance(value, str))
            value.encode("utf-8")
            if name in ENUMS:
                require(value in ENUMS[name])


def validate_reference(ref):
    require(
        isinstance(ref, dict)
        and ref.keys() == PARTIES | {"config", "p", "fresh_seconds", "expected"}
    )
    for name in PARTIES | {"config", "p"}:
        require(identifier(ref[name]).strip() == ref[name])
    require(type(ref["fresh_seconds"]) is int and ref["fresh_seconds"] > 0)
    expected = ref["expected"]
    require(isinstance(expected, dict) and expected.keys() == SOURCES.keys())
    for key, spec in expected.items():
        require(isinstance(spec, dict) and spec.keys() == fields(key))
        validate_values(spec, set())
        for name, value in spec.items():
            if name in LISTS:
                require(value and len(set(value)) == len(value))
            else:
                require(identifier(value).strip() == value)
        require(spec["source"] == SOURCES[key])
        if key in OPERATIONS:
            require(spec["controller"] == ref["controller"])
            require(set(spec["operations"]) == OPERATIONS[key])
        if "p" in spec:
            require(spec["p"] == ref["p"])
    require(
        {"release", "return", "delivery", "manual"} <= set(expected["writers"]["paths"])
    )


def validate_document(doc):
    require(
        isinstance(doc, dict) and doc.keys() == {"format", "at", "reference", "records"}
    )
    require(type(doc["format"]) is int and doc["format"] == 1)
    at = instant(identifier(doc["at"]))
    validate_reference(doc["reference"])
    require(isinstance(doc["records"], list))
    groups = defaultdict(list)
    for row in doc["records"]:
        require(isinstance(row, dict))
        key = identifier(row.get("id"))
        if key in SOURCES:
            allowed = COMMON | fields(key) | FLAGS[key] | {"id", "label"}
            if key in OPERATIONS:
                allowed.add("revoke_ref")
            require(row.keys() <= allowed)
            validate_values(row, FLAGS[key])
        groups[key].append(row)
    return at, groups


def missing_fields(key, row):
    required = COMMON | fields(key) | FLAGS[key]
    if key in OPERATIONS:
        required.add("revoke_ref")
    return {
        name
        for name in required
        if name not in row
        or (isinstance(row[name], str) and not row[name].strip())
        or row[name] == []
    }


def check_time(row, at, freshness, reasons):
    dates = {}
    limit = None
    for name in ("issued", "expires"):
        if name not in row:
            continue
        try:
            dates[name] = instant(row[name])
        except ValueError:
            reasons.add("invalid_interval")
    if "issued" in dates:
        if at < dates["issued"]:
            reasons.add("future")
        try:
            limit = dates["issued"] + timedelta(seconds=freshness)
            if at >= limit:
                reasons.add("stale")
        except OverflowError:
            reasons.add("invalid_interval")
    if "expires" in dates and at >= dates["expires"]:
        reasons.add("expired")
    if len(dates) < 2 or limit is None:
        return None
    if dates["issued"] >= dates["expires"]:
        reasons.add("invalid_interval")
        return None
    return min(limit, dates["expires"]).isoformat().replace("+00:00", "Z")


def check_record(key, row, ref, at, reasons, gaps):
    missing = missing_fields(key, row)
    if missing:
        gaps.update(missing)
        reasons.add("incomplete")
    present = {k: v for k, v in row.items() if k not in missing}
    if present.get("verified") is False:
        reasons.add("unverified")
    if present.get("revocation") == "revoked":
        reasons.add("revoked")
    if present.get("revocation") == "unknown":
        reasons.add("revocation_unknown")
    for flag in FLAGS[key]:
        if present.get(flag) is False:
            reasons.add("contract_mismatch")
    spec = ref["expected"][key]
    for name, expected in {**spec, "config": ref["config"]}.items():
        if name not in present:
            continue
        value = present[name]
        if name in LISTS:
            value, expected = sorted(value), sorted(expected)
        if value != expected:
            reasons.add(
                {"version": "version_mismatch", "config": "config_mismatch"}.get(
                    name, "contract_mismatch"
                )
            )
    return check_time(present, at, ref["fresh_seconds"], reasons)


def conflicts(ref, groups):
    """Index identities across all copies so a duplicate cannot hide a collision."""
    roles = defaultdict(lambda: defaultdict(set))
    bad = set()
    # Global participants have no row of their own. Attribute a collision
    # to the positions carrying the conflicting role, not all appointments.
    # Each set supplies its own controller through the appointment rows.
    for name in PARTIES - {"controller"}:
        roles[ref[name]].setdefault(name, set())
    for key in SOURCES:
        for row in groups.get(key, ()):
            for name in ("subject", "issuer", "controller", "checker", "journal_owner"):
                actor = row.get(name, "")
                if actor.strip():
                    roles[actor][key if name == "subject" else name].add(key)
            checker = row.get("checker", "")
            if checker.strip() and any(
                checker == row.get(n) for n in ("owner", "signer", "subject")
            ):
                bad.add(key)
    for by_role in roles.values():
        for role in OPERATIONS:
            mark_overlap(
                by_role,
                role,
                (OPERATIONS.keys() - {role})
                | PARTIES
                | {"issuer", "checker", "journal_owner"},
                bad,
            )
        mark_overlap(by_role, "controller", {"issuer", "author", "checker"}, bad)
        mark_overlap(
            by_role,
            "checker",
            {"issuer", "author", "platform_admin", "journal_owner"},
            bad,
        )
    return bad


def mark_overlap(roles, name, forbidden, bad):
    if name in roles:
        for other in roles.keys() & forbidden:
            bad.update(roles[name] | roles[other])


def position(key, number, reasons, gaps=(), until=None):
    return {
        "id": key,
        "source": SOURCES[key],
        "position": number,
        "until": until,
        "missing_fields": sorted(gaps),
        "reasons": reasons,
    }


def summarize(doc):
    at, groups = validate_document(doc)
    ref = doc["reference"]
    general = ["unknown_id"] if groups.keys() - SOURCES.keys() else []
    # Expected roles and supplied roles describe separate sets of appointments.
    # Comparing across the two would count a swap as a simultaneous assignment.
    expected = {key: [spec] for key, spec in ref["expected"].items()}
    bad = conflicts(ref, expected) | conflicts(ref, groups)
    rows = []
    for number, key in enumerate(SOURCES, 1):
        records = groups[key]
        if not records:
            rows.append(position(key, number, ["missing"]))
            continue
        reasons, gaps = set(), set()
        if len(records) > 1:
            reasons.add("duplicate")
        if key in bad:
            reasons.add("role_conflict")
        for row in records:
            until = check_record(key, row, ref, at, reasons, gaps)
        rows.append(
            position(
                key,
                number,
                [r for r in ORDER if r in reasons],
                gaps,
                until if len(records) == 1 else None,
            )
        )
    return int(bool(general or any(row["reasons"] for row in rows))), general, rows


def report(stream):
    try:
        code, general, rows = summarize(parse(stream.read(LIMIT + 1)))
    except (ValueError, OverflowError, OSError):
        code, general = 2, ["invalid_input"]
        rows = [position(key, i, ["not_checked"]) for i, key in enumerate(SOURCES, 1)]
    return code, {
        "result": ("structure_complete", "gaps", "invalid_input")[code],
        "external_admitted": False,
        "reasons": general,
        "rows": rows,
    }


def main():
    code, output = report(sys.stdin.buffer)
    print(json.dumps(output, separators=(",", ":")))
    return code


if __name__ == "__main__":
    sys.exit(main())
