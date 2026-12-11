"""Floo sandbox backend: the `Sandbox` protocol on a remote Floo sandbox.

`DockerSandbox` mounts the run root into a local container; `FlooSandbox` runs
the same episode in an isolated Floo micro-VM instead, so no local Docker
daemon is needed. The run root (or each caller-supplied mount) is uploaded as
a tarball, unpacked at the same container path the Docker backend would
mount it at, and downloaded back after the command exits, so artefacts land
in the host run root exactly as they do with a bind mount. Read-only mounts
are uploaded but not retrieved.

Uses the `floo-sandbox` Python SDK (``pip install floo-sandbox``), imported
lazily so importing `proteus.sandbox` never requires it. Authentication is
the SDK's: set ``FLOO_API_KEY`` (``FLOO_KEY`` is accepted as an alias), plus
``FLOO_ORG_ID`` for a person's key. See https://getfloo.com/docs/guides/mcp
for Floo itself; the SDK is documented at https://docs.getfloo.com.

`SandboxConfig` fields map as follows: `network="none"` blocks egress, any
other value allows it; `image` is a registry reference (the Docker default
local tag falls back to the SDK's Debian slim image); `cpus` / `mem_limit`
become the sandbox's cpu / memory request; `env_passthrough` and `env` are
forwarded exactly as in `DockerSandbox`. Docker-only fields (`extra_args`,
`user`) have no remote equivalent and are ignored; `entrypoint` is prepended
to the command, as in `DockerSandbox`.
"""

from __future__ import annotations

import io
import os
import shlex
import subprocess
import tarfile
import threading
import time
from pathlib import Path
from typing import Mapping

from proteus.sandbox.docker import SandboxConfig

_DEFAULT_IMAGE = "proteus-episode:latest"  # SandboxConfig's local Docker tag


def _memory_mib(mem_limit: str) -> int | None:
    """`SandboxConfig.mem_limit` (Docker syntax, e.g. "4g", "512m") as MiB."""
    value = mem_limit.strip().lower()
    if not value:
        return None
    units = {"b": 1 / 2**20, "k": 1 / 2**10, "m": 1, "g": 2**10}
    suffix = value[-1] if value[-1] in units else ""
    number = float(value[:-1] if suffix else value)
    return max(1, round(number * units.get(suffix, 1 / 2**20)))


def _forwarded_env(config: SandboxConfig, env: Mapping[str, str]) -> dict[str, str]:
    """Mirror DockerSandbox: only named passthrough vars plus literal config env."""
    forwarded = {key: env[key] for key in config.env_passthrough if key in env}
    forwarded.update(config.env)
    return forwarded


def _tar_directory(host: Path) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        tar.add(host, arcname=".")
    return buffer.getvalue()


def _untar_into(data: bytes, host: Path) -> None:
    host.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        tar.extractall(host, filter="data")


class FlooSandbox:
    """OS-level isolation on Floo. Uploads only the run root; no host filesystem."""

    def __init__(self, config: SandboxConfig | None = None,
                 app_name: str = "proteus") -> None:
        self.config = config or SandboxConfig()
        self.app_name = app_name

    def _sdk(self):
        if not os.environ.get("FLOO_API_KEY") and os.environ.get("FLOO_KEY"):
            os.environ["FLOO_API_KEY"] = os.environ["FLOO_KEY"]
        try:
            import floo_sandbox
        except ImportError as exc:
            raise RuntimeError(
                "FlooSandbox needs the floo-sandbox SDK: pip install floo-sandbox, "
                "then set FLOO_API_KEY (or FLOO_KEY)"
            ) from exc
        return floo_sandbox

    def run(self, run_root: Path, command: list[str], env: Mapping[str, str],
            timeout_s: int, mounts: tuple[tuple[str, ...], ...] = (),
            stop_check=None, poll_s: float = 2.0,
            ) -> subprocess.CompletedProcess:
        sdk = self._sdk()
        c = self.config
        # (host, container, read_only); extra_mounts are read-write, as in Docker.
        planned = []
        for mount in (mounts or ((str(run_root), "/run"),)):
            if len(mount) not in (2, 3):
                raise ValueError(f"mount must be (host, container[, options]), got {mount!r}")
            host, cont, *options = mount
            planned.append((Path(host), cont, bool(options and "ro" in options[0].split(","))))
        planned += [(Path(host), cont, False) for host, cont in c.extra_mounts]

        app = sdk.App.lookup(self.app_name, create_if_missing=True)
        image = (sdk.Image.debian_slim() if c.image == _DEFAULT_IMAGE
                 else sdk.Image.from_registry(c.image))
        sandbox = sdk.Sandbox.create(
            app=app, image=image, timeout=timeout_s + 600,  # headroom for up/download
            block_network=c.network == "none",
            cpu=float(c.cpus) if c.cpus else None,
            memory=_memory_mib(c.mem_limit),
            workdir=c.workdir or planned[0][1],
        )
        try:
            for index, (host, cont, _ro) in enumerate(planned):
                archive = f"/tmp/proteus-mount-{index}.tar.gz"
                sandbox.filesystem.write_bytes(_tar_directory(host), archive)
                self._exec(sandbox, ["sh", "-c",
                                     f"mkdir -p {shlex.quote(cont)} && "
                                     f"tar -xzf {archive} -C {shlex.quote(cont)}"],
                           timeout_s)
            argv = [*(c.entrypoint or ()), *command]
            process = sandbox.exec(*argv, timeout=timeout_s,
                                   workdir=c.workdir or planned[0][1],
                                   env=_forwarded_env(c, env))
            out, err, stopped = self._collect(process, timeout_s, stop_check, poll_s)
            if stopped:
                # The SDK has no per-process kill; terminating the sandbox is the
                # stop, and its files are not retrieved. The caller owns stop
                # semantics (a budget cap, not an error), as with DockerSandbox.
                code = sandbox.terminate(wait=True)
                return subprocess.CompletedProcess(argv, code if code is not None else -1,
                                                   out, err)
            code = process.wait()
            for index, (host, cont, read_only) in enumerate(planned):
                if read_only:
                    continue
                archive = f"/tmp/proteus-result-{index}.tar.gz"
                self._exec(sandbox, ["sh", "-c",
                                     f"tar -czf {archive} -C {shlex.quote(cont)} ."],
                           timeout_s)
                _untar_into(sandbox.filesystem.read_bytes(archive), host)
            return subprocess.CompletedProcess(argv, code, out, err)
        finally:
            sandbox.terminate()

    @staticmethod
    def _exec(sandbox, argv: list[str], timeout_s: int) -> None:
        process = sandbox.exec(*argv, timeout=timeout_s)
        out, err = process.stdout.read(), process.stderr.read()
        if process.wait() != 0:
            raise RuntimeError(f"sandbox setup command {argv!r} failed: {err or out}")

    @staticmethod
    def _collect(process, timeout_s: int, stop_check, poll_s: float):
        """Drain both streams while polling `stop_check`, like DockerSandbox."""
        chunks: dict[str, str] = {}

        def drain(name, stream):
            chunks[name] = stream.read()

        threads = [threading.Thread(target=drain, args=("out", process.stdout), daemon=True),
                   threading.Thread(target=drain, args=("err", process.stderr), daemon=True)]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + timeout_s
        stopped = False
        while any(thread.is_alive() for thread in threads):
            if stop_check is not None and stop_check():
                stopped = True
                break
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired("floo sandbox exec", timeout_s)
            for thread in threads:
                thread.join(timeout=poll_s)
        return chunks.get("out", ""), chunks.get("err", ""), stopped
