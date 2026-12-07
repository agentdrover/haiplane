"""Socket-backed writer admission fixtures."""

from contextlib import contextmanager
import socket

from hub import task_id_admission as admission


@contextmanager
def broker_reply(response):
    writer, broker = socket.socketpair()
    with writer, broker:
        sent_ns = None
        if response.get("operation") == "commit":
            sent_ns = admission.commit_clock_ns()
            response[admission.COMMIT_DEADLINE_FIELD] = (
                sent_ns + admission.MAX_COMMIT_PROOF_NS - 1
            )
        yield response, writer, sent_ns
