"""One-shot services. An inherited channel belongs to the launcher, not the RPC client."""

import os
import sys
import secrets
from cryptography.exceptions import InvalidSignature
from . import matrix
from .protocol import (
    Doc,
    digest,
    WRITERS,
    PROFILE,
    Denied,
    canonical,
    decode,
    need,
    same,
    fresh,
    window,
    integer,
    verify,
    validate_boot,
    authorized,
    receipt,
)
from .storage import Ledger, append_lab_event, fenced


def publish(book: Ledger, packet: Doc) -> None:
    boot = book.boot
    body = verify(boot, "control", packet)
    same(sorted(body), ["at", "enabled", "epoch", "origin_valid", "pin", "writers"])
    fresh(boot, body["at"])
    last = book.current.get("live")
    epoch = 0 if last is None else last["epoch"]
    if last is not None:
        need(last["at"] <= body["at"], "clock")
    need(integer(body["epoch"]) == epoch + 1, "generation")
    # A routine refresh does not revoke a receipt. A later reactivation must
    # not erase the last explicit revocation from the witnessed history.
    last_revocation = last["last_revocation"] if last else 0
    if body["enabled"] is not True or body["origin_valid"] is not True:
        last_revocation = epoch + 1
    # Persist only closed values. A signed drift disables the previous approval.
    book.write(
        "live",
        dict(
            epoch=epoch + 1,
            last_revocation=last_revocation,
            published_at=boot["now"],
            challenge=secrets.token_hex(16),
            at=body["at"],
            enabled=body["enabled"] is True,
            origin_valid=body["origin_valid"] is True,
            bound=canonical(body["pin"]) == canonical(boot["pin"]),
            covered=canonical(body["writers"]) == canonical(WRITERS),
        ),
    )


def current(book: Ledger) -> Doc:
    need("live" in book.current, "unconfigured")
    live = book.current["live"]
    need(live["enabled"] is True and live["origin_valid"] is True, "revoked")
    need(live["bound"], "binding")
    need(live["covered"], "coverage")
    fresh(book.boot, live["at"])
    return live


def transmit(book: Ledger, op: str, request: Doc, live: Doc) -> str:
    same(sorted(request), ["artifact", "op", "origin", "permit"])
    authorized(book.boot, request, live)
    if op == "check":
        return "verified"
    if op == "reserve":
        book.write("reserved", request["permit"])
        return "reserved"
    need("reserved" in book.current, "unreserved")
    same(request["permit"], book.current["reserved"])
    book.write(
        "sent", {"permit": request["permit"], "at": book.boot["now"], "writer": op}
    )
    return "dispatch"


def receive_once(book: Ledger, request: Doc) -> str:
    live = current(book)
    authorized(book.boot, request, live)
    sent = book.current["sent"]
    same(request["permit"], sent["permit"])
    same(request["op"], sent["writer"])
    need(sent["at"] <= book.boot["now"], "clock")
    book.write(
        "accepted",
        {
            "request": digest(canonical(sent)),
            "id": secrets.token_hex(16),
            "at": book.boot["now"],
        },
    )
    return "sent"


def result(book: Ledger, request: Doc) -> Doc:
    need("sent" in book.current, "unsent")
    accepted = book.current.get("accepted")
    if accepted is None:
        raise Denied("unconfirmed")
    same(accepted["request"], digest(canonical(book.current["sent"])), "unconfirmed")
    proof = receipt(book.boot, request["receipt"])
    same(proof["inbox_id"], accepted["id"], "receipt")
    need(proof["at"] >= accepted["at"], "receipt")
    same(proof["epoch"], book.current["sent"]["permit"]["body"]["epoch"], "receipt")
    if request["op"] == "renew":
        if "merged" in book.current:
            same(book.current["merged"], request["receipt"], "unconfirmed")
        return proof
    renewal = book.current.get("renewed", {})
    if renewal.get("epoch") == book.current["live"]["epoch"] and request[
        "receipt"
    ] == book.current.get("merged"):
        fresh(book.boot, renewal["at"], PROFILE["recovery"])
    else:
        fresh(book.boot, proof["at"], PROFILE["recovery"])
        need(proof["epoch"] > book.current["live"]["last_revocation"], "revoked")
    return proof


def renew(book: Ledger, req: Doc) -> str:
    proof = result(book, req)
    body = verify(book.boot, "gate", req["confirmation"])
    fresh(book.boot, body["at"])
    same(
        body,
        {
            "event": "reconfirm",
            "challenge": book.current["live"]["challenge"],
            "epoch": book.current["live"]["epoch"],
            "original": digest(canonical(req["receipt"])),
            "at": body["at"],
        },
    )
    need(body["at"] >= book.current["live"]["published_at"], "stale")
    need(body["at"] > book.current.get("renewed", proof)["at"], "stale")
    if "merged" not in book.current:
        book.write("merged", req["receipt"])
    book.write("renewed", body)
    return "renewed"


def acknowledge(book: Ledger, request: Doc) -> str:
    proof = result(book, request)
    same(proof["epoch"], book.current["live"]["epoch"], "receipt")
    book.write("merged", request["receipt"])
    return "merged"


def install(book: Ledger, request: Doc, live: Doc) -> str:
    boot = book.boot
    proof = result(book, request)
    same(book.current.get("merged"), request["receipt"], "unconfirmed")
    pin = boot["pin"]
    target = {
        "old": pin["prior"],
        "new": proof["S"],
        "push": proof["push"],
        "epoch": live["epoch"],
        "site": "lab-receiver",
    }
    same(request["signal"], target, "signal")
    grant = verify(boot, "installer", request["grant"])
    window(boot, grant)
    same(
        grant,
        dict(
            target,
            challenge=live["challenge"],
            start=proof["at"],
            receipt_digest=digest(canonical(request["receipt"])),
            **{"from": grant["from"], "until": grant["until"]},
        ),
    )
    book.write("installed", dict(target, at=boot["now"], nonce=secrets.token_hex(16)))
    return "installed"


def confirm_observation(book: Ledger, request: Doc, proof: Doc) -> Doc:
    installed = book.current.get("installed")
    if installed is None:
        raise Denied("not_installed")
    epoch = book.current["live"]["epoch"]
    if installed["epoch"] != epoch:
        same(book.current.get("renewed", {}).get("epoch"), epoch, "revoked")
    observed = verify(book.boot, "observer", request["observation"])
    fresh(book.boot, observed["at"])
    need(observed["at"] >= installed["at"], "observation")
    same(
        observed,
        {
            "installation": installed,
            "challenge": book.current["live"]["challenge"],
            "at": observed["at"],
            "deployed": proof["S"],
            "epoch": epoch,
        },
    )
    need(observed["at"] >= book.current["live"]["published_at"], "stale")
    return request["observation"]


def commit_evidence(book: Ledger, request: Doc) -> str:
    from .accounting import record, transaction

    with transaction(book) as db:
        # Both locks are held before sampling any authority or observation deadlines.
        sample(book)
        append_lab_event("attempts", {"event": request["op"], "at": book.boot["now"]})
        current(book)
        proof = result(book, request)
        same(book.current.get("merged"), request["receipt"], "unconfirmed")
        observation = (
            confirm_observation(book, request, proof)
            if request["op"] == "observe"
            else None
        )
        return record(db, book, proof, observation)


def service(book: Ledger, req: Doc) -> str:
    op = req["op"]
    if op == "publish":
        publish(book, req["state"])
        return "published"
    live = current(book)
    if op in ("check", "reserve", "send", *WRITERS):
        return transmit(book, op, req, live)
    if op == "renew":
        return renew(book, req)
    if op == "ack":
        return acknowledge(book, req)
    if op == "install":
        return install(book, req, live)
    raise Denied("unsupported")


FIELDS = {
    **{
        op: ("artifact", "origin", "permit")
        for op in ("check", "reserve", "send", *WRITERS)
    },
    "inspect": (),
    "matrix": ("facts",),
    "publish": ("state",),
    "ack": ("receipt",),
    "renew": ("receipt", "confirmation"),
    "account": ("receipt",),
    "install": ("receipt", "signal", "grant"),
    "observe": ("receipt", "observation"),
}


def sample(book: Ledger) -> None:
    boot = book.boot
    ask, receive = boot["clock"]
    os.write(ask, b"?")
    now = integer(decode(os.read(receive, 128))["now"])
    # Even a rejected stale operation must not become fresh again on rollback.
    previous = book.current.get("tick", {}).get("at", -1)
    need(now >= previous, "clock")
    if now > previous:
        book.write("tick", {"at": now})
    boot["now"] = now


def handle(boot: Doc, req: Doc) -> Doc:
    validate_boot(boot)
    op = req["op"]
    need(op in FIELDS, "unsupported")
    expected = {"op", *FIELDS[op]}
    need(set(req) <= expected, "binding")
    need(set(req) == expected, "malformed")
    with fenced(boot) as book:
        if op in ("account", "observe"):
            return {"status": commit_evidence(book, req)}
        sample(book)
        if op == "matrix":
            return matrix.check(boot, req["facts"])
        event = "inbox" if boot["inbox"] else op
        append_lab_event("attempts", {"event": event, "at": boot["now"]})
        if boot["inbox"]:
            return {"status": receive_once(book, req)}
        if op == "inspect":
            current(book)
            return {
                "status": "snapshot",
                "challenge": book.current["live"]["challenge"],
                "inbox_id": book.current.get("accepted", {}).get("id"),
                "installation": book.current.get("installed"),
            }
        status = service(book, req)
        if status == "published":
            return {"status": status, "challenge": book.current["live"]["challenge"]}
        return {"status": status}


def restrict(event: str, args: tuple) -> None:
    if event.startswith(("socket.", "subprocess.", "os.exec", "os.system", "os.spawn")):
        raise Denied("offline")


def main() -> None:
    if len(sys.argv) != 2:
        print('{"status":"unconfigured"}')
        return
    sys.addaudithook(restrict)
    try:
        with os.fdopen(int(sys.argv[1]), "rb") as f:
            boot = decode(f.read(16384))
        data = sys.stdin.buffer.read(65537)
        need(len(data) <= 65536, "oversize")
        answer = handle(boot, decode(data))
    except Denied as exc:
        answer = {"status": str(exc)}
    except InvalidSignature:
        answer = {"status": "signature"}
    except (
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
        OverflowError,
        RecursionError,
    ):
        answer = {"status": "malformed"}
    except Exception:
        answer = {"status": "unknown"}
    sys.stdout.buffer.write(canonical(answer))
