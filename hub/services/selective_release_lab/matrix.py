"""Documentary evidence is scoped to LAB/1; never a production approval."""

from .protocol import Doc, Denied, fresh, same, verify

CONTRACTS = {
    "versions": "P-edb0f86b",
    "isolation": "offline-private-v1",
    "forge": "pinned-protected-pr-v1",
    "writers": "all-guarded-once-v1",
    "receiver": "separate-install-v1",
    "accounting": "exact-current-row-v1",
}


def requirements(boot: Doc) -> Doc:
    from .protocol import WRITERS, PROFILE
    from .schema import SHA256

    pin = boot["pin"]
    return {
        "versions": {
            "bundle_sha256": boot["bundle"],
            "ddl_sha256": SHA256,
            "commit": "edb0f86bb8d9dd191a5653b9ffdc2ce0f9361483",  # pragma: allowlist secret
        },
        "isolation": {
            "site": boot["site"],
            "transport": "private-pipe",
            "outbound": 0,
            "key_count": 7,
            "marker_leaks": 0,
        },
        "forge": {
            "heads": [pin["M"], pin["D"], pin["H"]],
            "tree": pin["tree"],
            "ci": [pin["run"], pin["attempt"]],
            "review": pin["review"],
            "force": False,
        },
        "writers": {
            "paths": WRITERS,
            "registry": "single-use",
            "clock": "lab-utc",
            "limits": PROFILE,
            "duplicate_acceptances": 0,
        },
        "receiver": {
            "standalone_grant": True,
            "automatic_installs": 0,
            "observer": "separate-key",
            "accepted_target": "lab-receiver",
        },
        "accounting": {
            "changes": [[1, 3664, 1588, pin["G"]]],
            "excluded": pin["excluded"],
            "early_production": 0,
            "extra_rows": 0,
        },
    }


def check(boot: Doc, supplied: Doc) -> Doc:
    specs = requirements(boot)
    rows = []
    for name, expected in CONTRACTS.items():
        observed = "absent"
        try:
            if name in supplied:
                observed = "unverified"
                fact = verify(boot, "auditor", supplied[name])
                fresh(boot, fact["at"])
                observed = "incompatible"
                same(
                    fact,
                    {
                        "at": fact["at"],
                        "contract": name,
                        "version": expected,
                        "pin": boot["pin"],
                        "measurements": specs[name],
                    },
                )
                observed = fact["version"]
        except (Denied, KeyError, TypeError, ValueError):
            pass
        except Exception:
            observed = "unverified"
        rows.append(
            {
                "name": name,
                "source": "lab-auditor" if observed == expected else "unconfirmed",
                "version": "LAB/1",
                "limitation": "synthetic_only",
                "decision": "local_only" if observed == expected else "deny",
                "expected": expected,
                "observed": observed,
                "required_fields": sorted(specs[name]),
                "verified_fields": sorted(specs[name]) if observed == expected else [],
                "ok": observed == expected,
            }
        )
    ok = set(supplied) == set(CONTRACTS) and all(x["ok"] for x in rows)
    return {
        "status": "local_only" if ok else "incomplete",
        "rows": rows,
        "external_admitted": False,
    }
