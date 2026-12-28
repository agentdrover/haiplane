"""One-shot services. An inherited channel belongs to the launcher, not the RPC client."""

import os
import sys
import time
from cryptography.exceptions import InvalidSignature
from . import matrix
from .protocol import (
    Doc,
    digest,
    WRITERS,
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
    # Persist only closed values. A signed drift disables the previous approval.
    book.write(
        "live",
        dict(
            epoch=epoch + 1,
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
    book.write("sent", {"permit": request["permit"], "at": book.boot["now"]})
    # Crash between these commits consumes the operation. No retry can enter the inbox.
    book.write("accepted", {"request": digest(canonical(request["permit"]))})
    return "sent"


def result(book: Ledger, request: Doc) -> Doc:
    need("sent" in book.current, "unsent")
    same(
        book.current.get("accepted"),
        {"request": digest(canonical(book.current["sent"]["permit"]))},
        "unconfirmed",
    )
    proof = receipt(book.boot, request["receipt"])
    need(proof["at"] >= book.current["sent"]["at"], "receipt")
    same(proof["epoch"], book.current["sent"]["permit"]["body"]["epoch"], "receipt")
    return proof


def release(book: Ledger, request: Doc) -> str:
    proof = result(book, request)
    if request["op"] == "ack":
        same(proof["epoch"], book.current["live"]["epoch"], "receipt")
        book.write("merged", request["receipt"])
        return "merged"
    same(book.current.get("merged"), request["receipt"], "unconfirmed")
    from .accounting import record

    return record(book, proof, False)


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
            start=proof["at"],
            **{"from": grant["from"], "until": grant["until"]},
        ),
    )
    book.write("installed", dict(target, at=boot["now"]))
    return "installed"


def observe(book: Ledger, request: Doc) -> str:
    proof = result(book, request)
    same(book.current.get("merged"), request["receipt"], "unconfirmed")
    installed = book.current.get("installed")
    if installed is None:
        raise Denied("not_installed")
    same(installed["epoch"], book.current["live"]["epoch"], "revoked")
    observed = verify(book.boot, "observer", request["observation"])
    fresh(book.boot, observed["at"])
    need(observed["at"] >= installed["at"], "observation")
    same(
        observed,
        {"installation": installed, "at": observed["at"], "deployed": proof["S"]},
    )
    from .accounting import record

    return record(book, proof, True)


def service(book: Ledger, req: Doc) -> str:
    op = req["op"]
    if op == "publish":
        publish(book, req["state"])
        return "published"
    live = current(book)
    if op in ("check", "reserve", "send"):
        return transmit(book, op, req, live)
    if op in ("ack", "account"):
        return release(book, req)
    if op == "install":
        return install(book, req, live)
    if op == "observe":
        return observe(book, req)
    raise Denied("unsupported")


def handle(boot: Doc, req: Doc) -> Doc:
    validate_boot(boot)
    if req.get("op") == "matrix":
        return matrix.check(boot, req["facts"])
    with fenced(boot) as book:
        # Real time is sampled again inside the writer exclusion boundary.
        if boot["system_clock"]:
            boot["now"] = int(time.time())
        op = req.get("op")
        known = (
            *WRITERS,
            "publish",
            "check",
            "reserve",
            "send",
            "ack",
            "account",
            "install",
            "observe",
        )
        append_lab_event(
            "attempts", {"event": op if op in known else "invalid", "at": boot["now"]}
        )
        return {"status": service(book, req)}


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
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        answer = {"status": "malformed"}
    except Exception:
        answer = {"status": "unknown"}
    sys.stdout.buffer.write(canonical(answer))
