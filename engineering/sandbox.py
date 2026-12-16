"""Disposable Docker sessions. Only the controller chooses the snapshot and runtime."""

import os
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass


IMAGES = {
    "cpp": "opensource-cpp:ubuntu24.04",
    "go": "opensource-go:1",
    "java": "opensource-java:25",
    "node": "opensource-node:24",
    "php": "opensource-php:8.4",
    "python": "opensource-python:3.13",
    "rust": "opensource-rust:1",
}
IDENTITY = "10001:10001"
SESSION_SECONDS = 300
MAX_OUTPUT = 1024 * 1024
WORKDIR = "/workspace"


def _policy(name):
    return [
        "run", "--detach", "--rm", "--init", "--name", name, "--pull=never",
        "--user", IDENTITY, "--network=none", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--pids-limit=128", "--memory=2g",
        "--memory-swap=2g", "--cpus=2", "--log-driver=none", "--no-healthcheck",
        "--env", "HOME=/home/agent",
    ]


def _launch(name, image, *, options=()):
    args = [*_policy(name), "--workdir", WORKDIR]
    for path, size in [(WORKDIR, "1g"), ("/tmp", "256m"), ("/home/agent", "128m"),
                       ("/build", "512m")]:
        args.extend(["--tmpfs", f"{path}:rw,nosuid,nodev,uid=10001,gid=10001,mode=0700,size={size}"])
    return [*args, *options, image, "/bin/sleep", str(SESSION_SECONDS)]


@dataclass(frozen=True)
class Result:
    returncode: int
    output: bytes
    truncated: bool


class Session:
    def __init__(self, docker, name, deadline):
        self._docker = docker
        self._name = name
        self._deadline = deadline
        self._closed = False

    def _close(self):
        if not self._closed:
            subprocess.run([*self._docker, "rm", "--force", self._name], check=True,
                           timeout=20, stdout=subprocess.DEVNULL)
            self._closed = True

    def run_command(self, argv, *, timeout=SESSION_SECONDS):
        """Execute an argument vector inside this session. stderr is merged into stdout."""
        return self._execute(argv, timeout, subprocess.DEVNULL)

    def _execute(self, argv, timeout, stdin, *, limit=MAX_OUTPUT):
        if self._closed:
            raise RuntimeError("Sandbox is closed")
        if not isinstance(argv, (list, tuple)) or not argv or not all(
            isinstance(arg, str) and "\0" not in arg for arg in argv
        ) or not argv[0]:
            raise ValueError("Expected a nonempty command argument vector")
        if not 0 < timeout <= SESSION_SECONDS:
            raise ValueError("Invalid command timeout")
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            self._close()
            raise TimeoutError("Sandbox expired")
        args = [*self._docker, "exec", "--interactive", "--user", IDENTITY,
                "--workdir", WORKDIR, self._name, *argv]
        output = bytearray()

        # Drain even after truncation so verbose tests cannot fill the host's memory.
        def drain(stream):
            while chunk := stream.read(65536):
                if len(output) <= limit:
                    output.extend(chunk[:limit + 1 - len(output)])

        with subprocess.Popen(args, stdin=stdin, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT) as process:
            reader = threading.Thread(target=drain, args=(process.stdout,), daemon=True)
            reader.start()
            try:
                code = process.wait(timeout=min(timeout, remaining))
            except BaseException:
                # Killing docker exec alone leaves the workload running.
                process.kill()
                self._close()
                raise
            finally:
                reader.join()
        if time.monotonic() >= self._deadline:
            self._close()
            raise TimeoutError("Sandbox expired")
        return Result(code, bytes(output[:limit]), len(output) > limit)

    def _input(self, argv, data, *, timeout=60):
        with tempfile.TemporaryFile() as stream:
            stream.write(data)
            stream.seek(0)
            return self._execute(argv, timeout, stream)


@contextmanager
def _container(runtime, *, resolver=False, postgres=False):
    if runtime not in IMAGES:
        raise ValueError("Unknown engineering runtime")
    if postgres and resolver:
        raise ValueError("The dependency resolver cannot use PostgreSQL")
    name = "david-" + uuid.uuid4().hex
    # Ignore user Docker contexts and automatic proxy/credential injection.
    host = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
    with tempfile.TemporaryDirectory(prefix="david-docker-") as config, ExitStack() as stack:
        docker = ["docker", "--config", config, "--host", host]
        options = ()
        if postgres:
            from engineering.postgres import database
            options = stack.enter_context(database(docker, name))
        launch = _launch(name, IMAGES[runtime], options=options)
        session = Session(docker, name, time.monotonic() + SESSION_SECONDS)
        try:
            if resolver:
                # Private to dependency preparation. Never load a checkout in this container.
                launch[launch.index("--network=none")] = "--network=bridge"
            subprocess.run([*docker, *launch], check=True,
                           timeout=30, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            yield session
        finally:
            session._close()


@contextmanager
def sandbox(runtime, archive, *, postgres=False):
    """Load a trusted controller's Git tar stream into a fresh, unmounted workspace."""
    with _container(runtime, postgres=postgres) as session:
        result = session._execute(
            ["/bin/tar", "--extract", "--no-same-owner", "--no-same-permissions", "-f", "-"],
            120, archive,
        )
        if result.returncode:
            raise RuntimeError(f"Snapshot import failed: {result.output[:500]!r}")
        yield session
