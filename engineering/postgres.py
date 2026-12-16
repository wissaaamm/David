"""Session-scoped PostgreSQL over an isolated, read-only client socket mount."""

import subprocess
from contextlib import ExitStack, contextmanager

from engineering.sandbox import IDENTITY, SESSION_SECONDS, _policy


SOCKET = "/var/run/postgresql"
IMAGE = "opensource-postgres:17"
# Bootstrap the administrator on a private socket, then admit only the test role
# on the shared socket. Neither startup phase listens on TCP.
START = """
initdb --username=postgres --auth-local=trust --auth-host=reject --encoding=UTF8
pg_ctl -w -o "-h '' -k /tmp" start
psql -X -v ON_ERROR_STOP=1 -h /tmp -U postgres -d postgres \
    -c 'CREATE ROLE david LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE' \
    -c 'CREATE DATABASE david OWNER david'
pg_ctl -w -m fast stop
echo 'local david david trust' > "$PGDATA/pg_hba.conf"
exec postgres -h '' -k /var/run/postgresql
"""
READY = """
for i in $(seq 1 100); do
    if psql -X -h /var/run/postgresql -U david -d david -Atc 'SELECT 1' 2>/dev/null | grep -qx 1; then
        exit 0
    fi
    sleep 0.2
done
echo "PostgreSQL did not become ready on the test socket" >&2
exit 1
"""


@contextmanager
def database(docker, name, *, seconds=SESSION_SECONDS, image=IMAGE):
    """Yield Docker client options after the test role can query its database."""
    server = name + "-pg"
    volume = name + "-socket"
    mount = f"type=volume,src={volume},dst={SOCKET},volume-nocopy"

    def run(*args):
        subprocess.run([*docker, *args], check=True, timeout=30,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)

    with ExitStack() as cleanup:
        run("volume", "create", "--driver", "local", "--opt", "type=tmpfs",
            "--opt", "device=tmpfs", "--opt", "o=size=1m,uid=10001,gid=10001,mode=0700",
            volume)
        cleanup.callback(run, "volume", "rm", volume)
        # Docker may have started the server even if the CLI timed out.
        cleanup.callback(run, "rm", "--force", server)
        run(*_policy(server), "--mount", mount,
            "--tmpfs", "/tmp:rw,nosuid,nodev,uid=10001,gid=10001,mode=0700,size=64m",
            "--tmpfs", "/var/lib/postgresql/data:rw,nosuid,nodev,uid=10001,gid=10001,mode=0700,size=512m",
            image, "timeout", "-k", "5", str(seconds + 60), "sh", "-ec", START)
        run("exec", "--user", IDENTITY, server, "sh", "-ec", READY)
        options = ["--mount", mount + ",readonly"]
        for pair in ("DB_CONNECTION=pgsql", "DB_HOST=" + SOCKET, "DB_PORT=5432",
                     "DB_DATABASE=david", "DB_USERNAME=david", "DB_PASSWORD=",
                     "PGHOST=" + SOCKET, "PGPORT=5432", "PGDATABASE=david", "PGUSER=david"):
            options.extend(["--env", pair])
        yield options
