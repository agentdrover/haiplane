# Guarded database worker

The guarded production launcher has two processes. The database worker owns
the SQLite file, its WAL and SHM, and the admitted SQLite connections. The
web process runs as a different uid and reaches the database over a Unix
socket. Its CSRF fallback file is under
`HAIPLANE_HUB_HOME/.local/state/haiplane-hub`. Preserve the existing
CSRF key at that location when the deployment uses a file-based key.
The rework ownership lock is the shared file beside the guarded relay
socket and survives web process restarts. Its mount namespace lacks the database directory and the worker's
file descriptors. The ordinary Hub entrypoint continues to use local
aiosqlite.

The worker claims the measured release and prepared database before loading
the application package. It authorizes each applicable write and commit
against the controller. Runtime connections deny schema changes, extension
loading and additional database attachments. The updater prepares the schema
under its own trusted process while the production writer is fenced. At web
startup the Hub checks that the worker's database includes the required
migration records.

The socket has a versioned, size-limited protocol. Supported commands open
an independent session, execute a single statement or batch, fetch a bounded
number of rows, close a cursor, commit or roll back. The connection's active
transaction state and SQLite row metadata are returned with replies. A read
session opens the worker's canonical database in read-only mode. The server
checks Linux peer credentials before reading requests. The client checks the
configured worker or trusted local proxy uid. A socket disconnect closes the
SQLite connection and rolls back an unfinished transaction. When the client
loses a commit reply, it reports an unknown outcome and leaves reconciliation
to the existing operation. Validate the existing result before retrying.
Fetch responses bound both row count and encoded size. The worker checks
that the admitted database is in WAL mode before it signals readiness.
Each SQL request has a 15-second execution budget checked by SQLite's progress
handler. An interrupted request rolls back the outstanding transaction and
closes its worker session.
The production web entrypoints require a worker socket, including after a
worker outage. Startup also refuses a visible database file or sidecar. The
worker installs its strict native connection policy before importing the
database server. This policy allows only the intended read or write open on
the authorized thread and disables database attachments through SQLite's
connection limit as well as the runtime SQL policy.

Deployment must restrict the database directory, worker procfs entries,
snapshots, and the private worker socket. A systemd socket with mode 0660
and a fixed site-specific service group may front the worker through the
distribution's socket proxy. On systems with minimal `PrivateUsers` mappings,
the proxy authenticates as root to the private worker socket. The public
socket grants access only to the web service group. The private socket is
owned by the worker and uses mode 0600. The expected web-visible peer uid is
then zero. The deployment keeps the proxy restricted to Unix sockets.

The trusted side includes the worker, the operating system, and the external
admission controller. Web requests still use the Hub's normal business
authorization. The database boundary protects the prepared file and the
write permit regardless of the connection APIs available in the web process.
