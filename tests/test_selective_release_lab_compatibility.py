from tests.selective_release_lab_support import Rig, BASE, P

EXPECTED = {
    "versions": "P-edb0f86b",
    "isolation": "offline-private-v1",
    "forge": "pinned-protected-pr-v1",
    "writers": "all-guarded-once-v1",
    "receiver": "separate-install-v1",
    "accounting": "exact-current-row-v1",
}


def test_provider_matrix(tmp_path):
    r = Rig(tmp_path)
    c = r.client

    import hashlib

    measurements = {
        "versions": dict(
            bundle_sha256=hashlib.sha256(r.server.executable.read_bytes()).hexdigest(),
            ddl_sha256="3328b3d888ed0ff32601c181b420ede731d5d52c3aba8155575bf15d5db58c22",  # pragma: allowlist secret
            commit=P,
        ),
        "isolation": dict(
            site=c.site,
            transport="private-pipe",
            outbound=0,
            key_count=len(c.keys),
            marker_leaks=0,
        ),
        "forge": dict(
            heads=[c.pin[x] for x in ("M", "D", "H")],
            tree=c.pin["tree"],
            ci=[33, 2],
            review="approved",
            force=False,
        ),
        "writers": dict(
            paths=["release", "return", "delivery", "manual"],
            registry="single-use",
            clock="lab-utc",
            limits=dict(
                duration=300, error=2, reserve=10, fresh=30, recovery=120, timeout=15
            ),
            duplicate_acceptances=0,
        ),
        "receiver": dict(
            standalone_grant=True,
            automatic_installs=0,
            observer="separate-key",
            accepted_target="lab-receiver",
        ),
        "accounting": dict(
            changes=[[1, 3664, 1588, c.pin["G"]]],
            excluded=c.pin["excluded"],
            early_production=0,
            extra_rows=0,
        ),
    }

    def facts(k, v, at=BASE, values=None):
        return c.sign(
            "auditor",
            dict(
                at=at,
                contract=k,
                version=v,
                pin=c.pin,
                measurements=measurements[k] if values is None else values,
            ),
        )

    def report(records):
        answer = r.server.call(dict(op="matrix", facts=records))
        assert answer["external_admitted"] is False
        assert len(answer["rows"]) == 6
        return answer

    all_rows = {k: facts(k, v) for k, v in EXPECTED.items()}
    assert report(all_rows)["status"] == "local_only"
    for key, version in EXPECTED.items():
        errors = [
            {},
            {key: facts(key, "wrong")},
            {key: facts(key, version, BASE - 31)},
            {key: c.sign("operator", all_rows[key]["body"])},
        ]
        errors.append(
            {
                key: c.sign(
                    "auditor", dict(at=BASE, contract=key, version=version, pin=c.pin)
                )
            }
        )
        for field in measurements[key]:
            subset = measurements[key].copy()
            del subset[field]
            errors.append({key: facts(key, version, values=subset)})
            errors.append(
                {key: facts(key, version, values=dict(subset, **{field: "wrong"}))}
            )
        for err in errors:
            remaining = {k: v for k, v in all_rows.items() if k != key}
            answer = report(remaining | err)
            assert answer["status"] == "incomplete"
            assert [x["name"] for x in answer["rows"] if not x["ok"]] == [key]
