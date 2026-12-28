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


def check(boot: Doc, supplied: Doc) -> Doc:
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
                    },
                )
                observed = expected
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
                "ok": observed == expected,
            }
        )
    ok = set(supplied) == set(CONTRACTS) and all(x["ok"] for x in rows)
    return {
        "status": "local_only" if ok else "incomplete",
        "rows": rows,
        "external_admitted": False,
    }
