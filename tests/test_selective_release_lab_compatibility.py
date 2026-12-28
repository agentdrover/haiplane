from tests.selective_release_lab_support import Rig, BASE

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

    def facts(k, v, at=BASE):
        return c.sign("auditor", dict(at=at, contract=k, version=v, pin=c.pin))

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
        for err in errors:
            remaining = {k: v for k, v in all_rows.items() if k != key}
            answer = report(remaining | err)
            assert answer["status"] == "incomplete"
            assert [x["name"] for x in answer["rows"] if not x["ok"]] == [key]
