"""FlooSandbox against a fake floo-sandbox SDK: no network, no key."""

import io
import sys
import tarfile
import types

from proteus.sandbox import FlooSandbox, SandboxConfig
from proteus.sandbox.floo import _forwarded_env, _memory_mib


def test_memory_mib_parses_docker_syntax():
    assert _memory_mib("") is None
    assert _memory_mib("512m") == 512
    assert _memory_mib("4g") == 4096


def test_forwarded_env_mirrors_docker_passthrough():
    config = SandboxConfig(env_passthrough=("API_KEY",), env={"LANG": "C.UTF-8"})
    env = {"API_KEY": "secret", "HOST_ONLY": "nope"}
    assert _forwarded_env(config, env) == {"API_KEY": "secret", "LANG": "C.UTF-8"}


class _Stream:
    def __init__(self, text):
        self._text = text

    def read(self):
        return self._text


class _Process:
    def __init__(self, out="", err="", code=0):
        self.stdout, self.stderr, self._code = _Stream(out), _Stream(err), code

    def wait(self):
        return self._code


def _fake_sdk(calls):
    sdk = types.ModuleType("floo_sandbox")

    class App:
        @staticmethod
        def lookup(name, create_if_missing=False):
            calls["app"] = (name, create_if_missing)
            return object()

    class Image:
        @staticmethod
        def debian_slim():
            return "debian-slim"

        @staticmethod
        def from_registry(tag):
            return tag

    class Filesystem:
        def write_bytes(self, data, remote_path):
            calls.setdefault("uploads", []).append((remote_path, data))

        def read_bytes(self, remote_path):
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
                payload = b"from the sandbox\n"
                info = tarfile.TarInfo("./result.txt")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            return buffer.getvalue()

    class Sandbox:
        filesystem = Filesystem()

        @staticmethod
        def create(**kwargs):
            calls["create"] = kwargs
            return Sandbox()

        def exec(self, *argv, **kwargs):
            calls.setdefault("exec", []).append((argv, kwargs))
            return _Process(out="hello\n") if argv[0] == "python3" else _Process()

        def terminate(self, wait=False):
            calls["terminated"] = True
            return 0

    sdk.App, sdk.Image, sdk.Sandbox = App, Image, Sandbox
    return sdk


def test_run_uploads_executes_and_retrieves(tmp_path, monkeypatch):
    calls = {}
    monkeypatch.setitem(sys.modules, "floo_sandbox", _fake_sdk(calls))
    (tmp_path / "task.txt").write_text("seed\n")
    config = SandboxConfig(network="none", cpus="2", mem_limit="4g",
                           env_passthrough=("API_KEY",))
    result = FlooSandbox(config).run(
        tmp_path, ["python3", "main.py"], {"API_KEY": "k", "HOST_ONLY": "x"},
        timeout_s=60)
    assert result.returncode == 0 and result.stdout == "hello\n"
    assert (tmp_path / "result.txt").read_text() == "from the sandbox\n"
    assert calls["create"]["block_network"] is True
    assert calls["create"]["cpu"] == 2.0 and calls["create"]["memory"] == 4096
    assert calls["create"]["image"] == "debian-slim"
    main_exec = [c for c in calls["exec"] if c[0][0] == "python3"][0]
    assert main_exec[1]["env"] == {"API_KEY": "k"}  # host env does not leak
    assert calls["terminated"] is True
