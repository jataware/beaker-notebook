"""Context setup failures should leave the notebook connected to a usable kernel."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from beaker_notebook.kernel import AVAILABLE_CONTEXTS, BeakerKernel
from beaker_notebook.lib.context import BeakerContext
from beaker_notebook.lib.jupyter_kernel_proxy import AbstractProxyKernel
from beaker_notebook.lib.secrets.policies import Redact
from beaker_notebook.lib.utils import ExecutionError


@pytest.fixture
def kernel(monkeypatch):
    kernel = BeakerKernel.__new__(BeakerKernel)
    kernel.context = None
    kernel.secrets = []
    kernel.internal_executions = set()
    kernel.send_response = Mock()
    kernel.send_preview = AsyncMock()
    kernel.send_kernel_state_info = AsyncMock()
    kernel.update_connection_file = AsyncMock()
    kernel.send_set_chat_history = AsyncMock()
    kernel.debug = Mock()
    kernel.server = SimpleNamespace(filters=[])

    class TestContext(BeakerContext):
        FULL_NAME = "Test"
        setup = AsyncMock()

        def __init__(self, beaker_kernel, config):
            self.beaker_kernel = beaker_kernel
            self.config = config
            self.subkernel = SimpleNamespace(
                SLUG="python", KERNEL_NAME="python3", setup=AsyncMock(),
            )
            self.get_info = AsyncMock(return_value={})

    monkeypatch.setitem(AVAILABLE_CONTEXTS, "test", TestContext)
    return kernel


SUBKERNEL = SimpleNamespace(SLUG="python", JUPYTER_LANGUAGE="python")
ERROR = {"ename": "NameError", "evalue": "missing variable", "traceback": ["line 3"]}


@pytest.mark.parametrize("failure", [None, ExecutionError("NameError", "missing variable", [])])
async def test_context_initializes_after_procedure_error(kernel, failure, monkeypatch):
    monkeypatch.setattr(AVAILABLE_CONTEXTS["test"], "setup", AsyncMock(side_effect=failure))
    await kernel.set_context("test", {}, subkernel=SUBKERNEL)
    kernel.context.subkernel.setup.assert_awaited_once()
    kernel.update_connection_file.assert_awaited_once()
    kernel.send_preview.assert_awaited_once()
    kernel.send_kernel_state_info.assert_awaited_once()
    if failure:
        warning = kernel.send_response.call_args.kwargs["content"]
        assert warning["detail"] == "NameError: missing variable"
    else:
        kernel.send_response.assert_not_called()


async def test_unrelated_setup_exception_propagates(kernel, monkeypatch):
    monkeypatch.setattr(AVAILABLE_CONTEXTS["test"], "setup", AsyncMock(side_effect=ValueError("bad config")))
    with pytest.raises(ValueError, match="bad config"):
        await kernel.set_context("test", {}, subkernel=SUBKERNEL)


@pytest.mark.parametrize("iopub_first", [True, False])
async def test_setup_execute_reply_reaches_late_client(kernel, monkeypatch, iopub_first, caplog):
    kernel.secrets = [SimpleNamespace(value="missing", ui_message_policy=Redact())]
    client = AbstractProxyKernel.__new__(AbstractProxyKernel)
    client.config = {"key": b"test"}
    client.session_id = "session"
    client.streams = SimpleNamespace(shell=Mock())

    async def setup(context_info, parent_header):
        context = kernel.context
        context.subkernel.connected_kernel = client
        task = context.execute("missing", cc_messages=False)
        await asyncio.sleep(0)
        header = task.execute_request_msg.header
        if iopub_first:
            on_error = next(f.callback for f in kernel.server.filters if f.msg_type == "error")
            error = client.make_multipart_message("error", ERROR, parent_header=header)
            await on_error(kernel.server, None, error)
        reply = client.make_multipart_message("execute_reply", {"status": "error", **ERROR}, parent_header=header)
        handler = next(f.callback for f in kernel.server.filters if f.msg_type == "execute_reply")
        await handler(kernel.server, None, reply)
        await task

    monkeypatch.setattr(AVAILABLE_CONTEXTS["test"], "setup", AsyncMock(side_effect=setup))
    await kernel.set_context("test", {}, subkernel=SUBKERNEL)
    assert not kernel.internal_executions
    assert not kernel.server.filters
    kernel.context.subkernel.setup.assert_awaited_once()
    warning = kernel.send_response.call_args.kwargs["content"]
    assert warning["detail"] == "NameError: ####### variable"
    assert warning["detail"] in caplog.text
    assert "missing variable" not in caplog.text
    await BeakerKernel.context_info_request.__wrapped__(kernel, SimpleNamespace(header={}))
    content = kernel.send_response.call_args.kwargs["content"]
    assert content["setup_warning"] == warning
