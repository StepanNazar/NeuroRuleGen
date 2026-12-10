import asyncio
from types import SimpleNamespace

import pytest

from neurorulegen.ai_agent_runtime.sandbox import modal_session
from neurorulegen.ai_agent_runtime.sandbox.modal_session import ModalSandboxSession


def test_modal_session_waits_until_ready_and_reuses_image(monkeypatch):
    calls = []

    class Image:
        @classmethod
        def debian_slim(cls, *, python_version):
            calls.append(("image", python_version))
            return cls()

        def pip_install(self, *packages):
            calls.append(("packages", packages))
            return self

    class Sandbox:
        object_id = "sb-test"

        def __init__(self):
            self.wait_until_ready = SimpleNamespace(
                aio=lambda: _record(calls, "ready")
            )
            self.terminate = SimpleNamespace(aio=lambda: _record(calls, "terminate"))

    async def create(**kwargs):
        calls.append(("create", kwargs))
        sandbox = Sandbox()
        return sandbox

    class Client:
        class close:
            @staticmethod
            async def aio():
                calls.append(("client-close",))

    async def from_credentials(token_id, token_secret):
        calls.append(("credentials", token_id, token_secret))
        return Client()

    async def lookup_with_client(name, *, create_if_missing, client):
        calls.append(("lookup", name, create_if_missing, client))
        return "app"

    monkeypatch.setattr(
        modal_session.modal,
        "App",
        SimpleNamespace(lookup=SimpleNamespace(aio=lookup_with_client)),
    )
    monkeypatch.setattr(
        modal_session.modal,
        "Client",
        SimpleNamespace(from_credentials=SimpleNamespace(aio=from_credentials)),
    )
    monkeypatch.setattr(modal_session.modal, "Image", Image)
    monkeypatch.setattr(
        modal_session.modal,
        "Sandbox",
        SimpleNamespace(create=SimpleNamespace(aio=create)),
    )
    monkeypatch.setattr(modal_session, "ModalSandboxSession", lambda *, sandbox: sandbox)
    ModalSandboxSession._build_image.cache_clear()

    async def run():
        first = ModalSandboxSession(
            token_id="token-id", token_secret="token-secret"
        )
        second = ModalSandboxSession(
            token_id="token-id", token_secret="token-secret"
        )
        await first.start()
        await second.start()
        await first.stop()
        await second.stop()

    asyncio.run(run())
    assert sum(call[0] == "image" for call in calls) == 1
    assert sum(call[0] == "packages" for call in calls) == 1
    assert calls.count(("ready",)) == 2
    assert sum(call[0] == "credentials" for call in calls) == 2
    lookup_calls = [call for call in calls if call[0] == "lookup"]
    assert len(lookup_calls) == 2
    assert all(call[3] is not None for call in lookup_calls)
    assert all(
        item[1]["block_network"] is True
        for item in calls
        if item[0] == "create"
    )
    assert all(item[1]["client"] is not None for item in calls if item[0] == "create")
    assert calls.count(("client-close",)) == 2
    ModalSandboxSession._build_image.cache_clear()


def test_modal_execute_reads_both_streams_before_wait_and_passes_env():
    events = []
    received = {}

    async def read_stdout():
        events.append("stdout")
        return "out"

    async def read_stderr():
        events.append("stderr")
        return "err"

    async def wait():
        events.append("wait")
        return 3

    async def execute(*args, **kwargs):
        received.update(args=args, kwargs=kwargs)
        return SimpleNamespace(
            stdout=SimpleNamespace(read=SimpleNamespace(aio=read_stdout)),
            stderr=SimpleNamespace(read=SimpleNamespace(aio=read_stderr)),
            wait=SimpleNamespace(aio=wait),
        )

    session = ModalSandboxSession()
    session._sandbox = SimpleNamespace(exec=SimpleNamespace(aio=execute))

    result = asyncio.run(
        session.execute(
            "python3 -B task.py",
            "/workspace",
            20,
            env={"CUSTOM_SETTING": "value"},
        )
    )

    assert events[:2] == ["stdout", "stderr"]
    assert events[2] == "wait"
    assert received["kwargs"]["env"] == {"CUSTOM_SETTING": "value"}
    assert result.exit_code == 3
    assert result.stdout == "out"
    assert result.stderr == "err"


def test_modal_stop_logs_termination_failure_without_raising(caplog):
    async def fail_termination():
        raise RuntimeError("network disconnected")

    session = ModalSandboxSession()
    session._sandbox = SimpleNamespace(
        object_id="sb-test",
        terminate=SimpleNamespace(aio=fail_termination),
    )

    asyncio.run(session.stop())

    assert session._sandbox is None
    assert "Could not terminate Modal sandbox sb-test" in caplog.text


async def _record(calls, value):
    calls.append((value,))


def test_modal_session_requires_both_credentials():
    session = ModalSandboxSession(token_id="token-id")
    with pytest.raises(ValueError, match="configured together"):
        asyncio.run(session.start())
