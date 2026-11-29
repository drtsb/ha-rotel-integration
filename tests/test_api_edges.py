"""Edge-case tests for the asyncio TCP client.

These exercise the defensive branches of :mod:`api`: connection timeouts,
idle-connection teardown, write failures, command retries and the internal
exchange bookkeeping that the happy path never reaches.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from conftest import PACKAGE_NAME  # noqa: F401  (registers the package)
from fake_rotel import FakeRotel


def make_api(
    api_module: Any,
    protocol_module: Any,
    device: FakeRotel,
    **kwargs: Any,
) -> Any:
    """Build an api instance pointed at the fake device."""
    kwargs.setdefault("connect_timeout", 1.0)
    kwargs.setdefault("socket_timeout", 0.5)
    return api_module.RotelApi(
        "127.0.0.1",
        device.port,
        protocol_module.get_model("ra1572"),
        **kwargs,
    )


# --- trivial accessors ---------------------------------------------------


async def test_model_property_exposes_the_profile(api_module, protocol_module, device) -> None:
    """The model profile the client encodes with is readable."""
    api = make_api(api_module, protocol_module, device)
    assert api.model.key == "ra1572"
    assert api.host == "127.0.0.1"
    assert api.port == device.port
    assert "ra1572" in repr(api)


# --- exchange bookkeeping ------------------------------------------------


async def test_exchange_close_cancels_a_pending_future(api_module) -> None:
    """Closing an exchange nobody completed cancels its future."""
    exchange = api_module._Exchange(set(), 1.0)
    assert not exchange.future.done()

    exchange.close()

    assert exchange.future.cancelled()


async def test_exchange_timeout_ignores_an_already_completed_future(api_module) -> None:
    """A timer that fires after completion must not touch the future again."""
    exchange = api_module._Exchange(set(), 1.0)
    exchange._complete()
    assert exchange.future.done()

    # Must be a no-op, not a second result or an exception.
    exchange._on_timeout()

    assert exchange.future.done()
    assert exchange.future.result() == {}


async def test_is_echo_rejects_a_mismatch_and_an_expired_echo(api_module, protocol_module) -> None:
    """Only a fresh echo that matches the reported value is swallowed."""
    api = api_module.RotelApi("127.0.0.1", 9590, protocol_module.get_model("ra1572"))
    api._expect_echo({"volume": "40"})
    now = asyncio.get_running_loop().time()

    # A different value than the one we sent is a real change.
    assert api._is_echo("volume", "99", now) is False
    # The matching value is our own echo.
    assert api._is_echo("volume", "40", now) is True
    # An echo that expired is not swallowed either.
    api._expect_echo({"mute": "on"})
    assert api._is_echo("mute", "on", now + 10_000) is False


# --- connection handling -------------------------------------------------


async def test_connect_timeout_is_a_connection_error(
    api_module, protocol_module, device, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connect that times out surfaces as a connection error."""

    async def _timeout(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError

    monkeypatch.setattr(api_module.asyncio, "open_connection", _timeout)
    api = make_api(api_module, protocol_module, device)

    with pytest.raises(api_module.RotelApiConnectionError, match="Timeout connecting"):
        await api.async_connect()


async def test_write_without_a_socket_raises(api_module, protocol_module, device) -> None:
    """Writing while no socket is open is a connection error, not a crash."""
    api = make_api(api_module, protocol_module, device)

    with pytest.raises(api_module.RotelApiConnectionError, match="Socket is closed"):
        await api._async_write_locked("power?")


async def test_write_send_failure_is_a_connection_error(
    api_module, protocol_module, device
) -> None:
    """A socket that fails mid-write is closed and reported as a connection error."""

    class _BrokenWriter:
        def is_closing(self) -> bool:
            return False

        def write(self, data: bytes) -> None:
            raise OSError("broken pipe")

        def close(self) -> None:
            pass

        async def wait_closed(self) -> None:
            pass

    api = make_api(api_module, protocol_module, device)
    api._writer = _BrokenWriter()  # type: ignore[assignment]

    with pytest.raises(api_module.RotelApiConnectionError, match="Send failed"):
        await api._async_write_locked("power?")


async def test_idle_connection_is_closed(api_module, protocol_module, device, monkeypatch) -> None:
    """An idle socket is dropped so the amplifier can go to standby."""
    monkeypatch.setattr(api_module, "IDLE_TIMEOUT", 0.05)
    api = make_api(api_module, protocol_module, device)
    await api.async_connect()
    assert api.connected

    # The read task times out and queues the "connection gone" sentinel.
    assert await asyncio.wait_for(api.async_next_push(), 1.0) is None
    assert not api.connected


# --- command / query paths ----------------------------------------------


async def test_command_retries_once_after_a_connection_error(
    api_module, protocol_module, device
) -> None:
    """A command on a dead socket is retried once, then reported."""
    api = make_api(api_module, protocol_module, device)
    await device.stop()

    with pytest.raises(api_module.RotelApiConnectionError):
        await api.async_set_mute(True)


async def test_query_returns_none_for_an_unsupported_field(
    api_module, protocol_module, device
) -> None:
    """A field the firmware ignores makes a single query return ``None``."""
    device.ignore = frozenset({"model"})
    api = make_api(api_module, protocol_module, device, socket_timeout=0.2)

    assert await api.async_query(protocol_module.RotelQuery.MODEL) is None


async def test_record_source_is_rejected_without_record_inputs(
    api_module, protocol_module, device
) -> None:
    """A model without record inputs refuses to select one."""
    api = make_api(api_module, protocol_module, device)

    with pytest.raises(api_module.RotelApiProtocolError, match="no record source"):
        await api.async_set_record_source("CD")


async def test_set_tone_rejects_a_non_tone_command(api_module, protocol_module, device) -> None:
    """Only bass and treble are tone controls."""
    api = make_api(api_module, protocol_module, device)

    with pytest.raises(ValueError, match="not a tone control"):
        await api.async_set_tone(protocol_module.RotelCommand.VOLUME, 0.0)


async def test_speaker_group_that_does_not_exist_is_rejected(
    api_module, protocol_module, device
) -> None:
    """A group the model does not have is a protocol error."""
    api = make_api(api_module, protocol_module, device)

    with pytest.raises(api_module.RotelApiProtocolError, match="no speaker group"):
        await api.async_set_speaker("z", True)


# --- field helper --------------------------------------------------------


async def test_async_field_asks_an_unseen_field(api_module, protocol_module, device) -> None:
    """A field never asked for is queried on demand."""
    api = make_api(api_module, protocol_module, device)

    assert await api._async_field(protocol_module.RotelQuery.MODEL) == "RA1572"
    await api.async_disconnect()


async def test_async_field_returns_none_for_an_asked_but_unanswered_field(
    api_module, protocol_module, device
) -> None:
    """A field the firmware ignored is not asked a second time."""
    device.ignore = frozenset({"model"})
    api = make_api(api_module, protocol_module, device, socket_timeout=0.2)
    await api.async_connect()

    assert await api._async_field(protocol_module.RotelQuery.MODEL) is None
    await api.async_disconnect()


async def test_async_context_manager_opens_and_closes(api_module, protocol_module, device) -> None:
    """The client can be used as an async context manager."""
    api = make_api(api_module, protocol_module, device)

    async with api as entered:
        assert entered is api

    assert not api.connected


# --- unreadable replies --------------------------------------------------


async def test_unparseable_speaker_reply_is_unconfirmed(
    api_module, protocol_module, device
) -> None:
    """A speaker answer that cannot be parsed leaves the command unconfirmed."""
    api = make_api(api_module, protocol_module, device)
    api._parse = lambda *args, **kwargs: None  # type: ignore[method-assign]

    applied = await api.async_set_speaker("a", True)

    assert applied.confirmed is False
    assert applied.value == (True, None)


async def test_unparseable_command_reply_is_unconfirmed(
    api_module, protocol_module, device
) -> None:
    """A command answer that cannot be parsed keeps the sent value, unconfirmed."""
    api = make_api(api_module, protocol_module, device)
    api._parse = lambda *args, **kwargs: None  # type: ignore[method-assign]

    applied = await api.async_set_dimmer(3)

    assert applied.confirmed is False
    assert applied.value == 3
