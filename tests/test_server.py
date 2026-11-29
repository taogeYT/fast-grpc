import asyncio
import signal
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, patch

import grpc
import pytest

from fast_grpc.health import HealthManager
from fast_grpc.server import ServerConfig, ServerRunner
from fast_grpc.service import BoundService


async def test_server_config_validation():
    with pytest.raises(ValueError, match="ssl_private_key"):
        ServerConfig(ssl_certificate_chain="cert.pem")
    with pytest.raises(ValueError, match="ca_certificate"):
        ServerConfig(ca_certificate="ca.pem")
    with pytest.raises(ValueError, match="graceful_timeout"):
        ServerConfig(graceful_timeout=-1.0)
    with pytest.raises(ValueError, match="graceful_drain_delay"):
        ServerConfig(graceful_drain_delay=-0.1)
    with pytest.raises(ValueError, match="port"):
        ServerConfig(port=70000)
    with pytest.raises(ValueError, match="maximum_concurrent_rpcs"):
        ServerConfig(maximum_concurrent_rpcs=0)
    cfg = ServerConfig(health_manager=HealthManager())
    assert cfg.health_check is True


async def test_external_server_validation_and_skip_port_binding():
    app = Mock(lifespan=None)
    app.add_to_server.return_value = []
    ext = AsyncMock(spec=grpc.aio.Server)
    ext.add_insecure_port = Mock(return_value=12345)

    with pytest.raises(ValueError, match="options"):
        ServerRunner(
            app, ServerConfig(host=None, port=None, options=[("a", 1)]), server=ext
        )
    with pytest.raises(ValueError, match="host.*port"):
        ServerRunner(app, ServerConfig(host="127.0.0.1", port=None), server=ext)

    runner = ServerRunner(
        app, ServerConfig(host=None, port=None, reflection_enable=False), server=ext
    )
    async with runner:
        assert runner.bound_port is None
    ext.add_insecure_port.assert_not_called()


async def test_server_runner_startup_and_shutdown_order():
    events: list[str] = []

    @asynccontextmanager
    async def lifespan(app):
        events.append("lifespan_enter")
        yield
        events.append("lifespan_exit")

    app = Mock(lifespan=lifespan)
    from google.protobuf import descriptor_pool

    fake_pool = descriptor_pool.DescriptorPool()
    bound = BoundService(
        service=Mock(),
        pb_full_name="pkg.Greeter",
        servicer_class=object,
        servicer_instance=object(),
        descriptor_pool=fake_pool,
    )
    app.add_to_server.side_effect = lambda s: (events.append("add_to_server"), [bound])[
        1
    ]
    app.enable_server_reflection.side_effect = lambda s, **kw: events.append(
        f"reflection:{kw['extra_service_names']}:{kw['pool'] is fake_pool}"
    )

    health_mgr = HealthManager()
    orig_not_serving = health_mgr.mark_all_not_serving
    orig_serving = health_mgr.mark_all_serving
    orig_shutdown = health_mgr.enter_graceful_shutdown

    async def _not_serving():
        events.append("health_not_serving")
        await orig_not_serving()

    async def _serving():
        events.append("health_serving")
        await orig_serving()

    async def _shutdown():
        events.append("health_shutdown")
        await orig_shutdown()

    health_mgr.mark_all_not_serving = AsyncMock(side_effect=_not_serving)
    health_mgr.mark_all_serving = AsyncMock(side_effect=_serving)
    health_mgr.enter_graceful_shutdown = AsyncMock(side_effect=_shutdown)

    mock_server = AsyncMock(spec=grpc.aio.Server)
    mock_server.add_insecure_port = Mock(
        side_effect=lambda addr: (events.append("bind"), 50051)[1]
    )
    mock_server.start = AsyncMock(side_effect=lambda: events.append("server_start"))
    mock_server.stop = AsyncMock(
        side_effect=lambda grace: events.append(f"server_stop:{grace}")
    )

    cfg = ServerConfig(
        host="127.0.0.1",
        port=50051,
        reflection_enable=True,
        health_manager=health_mgr,
        graceful_timeout=5.0,
        graceful_drain_delay=0.01,
    )
    runner = ServerRunner(app, cfg, server=mock_server)
    async with runner:
        assert runner.bound_port == 50051

    assert events == [
        "lifespan_enter",
        "add_to_server",
        "health_not_serving",
        "reflection:('grpc.health.v1.Health',):True",
        "bind",
        "server_start",
        "health_serving",
        "health_shutdown",
        "server_stop:5.0",
        "lifespan_exit",
    ]


async def test_server_runner_cleans_up_lifespan_on_port_bind_failure():
    events: list[str] = []

    @asynccontextmanager
    async def lifespan(app):
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    app = Mock(lifespan=lifespan)
    app.add_to_server.return_value = []
    mock_server = AsyncMock(spec=grpc.aio.Server)
    mock_server.add_insecure_port = Mock(return_value=0)

    runner = ServerRunner(
        app, ServerConfig(reflection_enable=False), server=mock_server
    )
    with pytest.raises(RuntimeError, match="Failed to bind"):
        await runner.start()
    assert events == ["enter", "exit"]


async def test_server_runner_stop_idempotent_and_exits_lifespan_on_server_stop_error():
    exit_count = 0

    @asynccontextmanager
    async def lifespan(app):
        nonlocal exit_count
        yield
        exit_count += 1

    app = Mock(lifespan=lifespan)
    app.add_to_server.return_value = []
    mock_server = AsyncMock(spec=grpc.aio.Server)
    mock_server.add_insecure_port = Mock(return_value=50051)
    mock_server.stop = AsyncMock(side_effect=RuntimeError("stop boom"))

    runner = ServerRunner(
        app, ServerConfig(reflection_enable=False), server=mock_server
    )
    await runner.start()
    with pytest.raises(RuntimeError, match="stop boom"):
        await runner.stop()
    await runner.stop()  # idempotent second call must not raise or re-exit lifespan
    assert exit_count == 1


async def test_server_runner_serve_removes_signal_handlers_on_cancel():
    app = Mock(lifespan=None)
    app.add_to_server.return_value = []
    mock_server = AsyncMock(spec=grpc.aio.Server)
    mock_server.add_insecure_port = Mock(return_value=50051)
    never = asyncio.Event()
    mock_server.wait_for_termination = AsyncMock(side_effect=never.wait)

    runner = ServerRunner(
        app,
        ServerConfig(reflection_enable=False, graceful_timeout=1.0),
        server=mock_server,
    )
    loop = asyncio.get_running_loop()
    with (
        patch.object(loop, "add_signal_handler") as mock_add,
        patch.object(loop, "remove_signal_handler") as mock_remove,
    ):
        task = asyncio.create_task(runner.serve())
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert mock_add.call_count == 2
    removed_sigs = {c.args[0] for c in mock_remove.call_args_list}
    assert removed_sigs == {signal.SIGTERM, signal.SIGINT}
    mock_server.stop.assert_awaited_once_with(1.0)


async def test_server_runner_merges_app_and_config_interceptors():
    class DummyInterceptor(grpc.aio.ServerInterceptor):
        async def intercept_service(self, continuation, handler_call_details):
            return await continuation(handler_call_details)

    app_ic = DummyInterceptor()
    cfg_ic = DummyInterceptor()
    app = Mock(lifespan=None, interceptors=(app_ic,))
    app.add_to_server.return_value = []

    ext = AsyncMock(spec=grpc.aio.Server)
    with pytest.raises(ValueError, match="interceptors"):
        ServerRunner(
            app, ServerConfig(host=None, port=None, reflection_enable=False), server=ext
        )

    fake_created_server = AsyncMock(spec=grpc.aio.Server)
    fake_created_server.add_insecure_port = Mock(return_value=50051)
    with patch(
        "fast_grpc.server.grpc.aio.server", return_value=fake_created_server
    ) as mock_grpc_server:
        runner = ServerRunner(
            app,
            ServerConfig(
                host="127.0.0.1",
                port=50051,
                reflection_enable=False,
                interceptors=(cfg_ic,),
            ),
        )
        async with runner:
            pass

    mock_grpc_server.assert_called_once()
    assert mock_grpc_server.call_args.kwargs["interceptors"] == (app_ic, cfg_ic)
