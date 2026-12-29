"""Tests for measuring synthetic control-plane commands."""

import asyncio
import socket

import pytest

from scripts.measure_control_plane_commands import _loopback_listener


@pytest.mark.asyncio
async def test_loopback_listener_enables_tcp_nodelay_on_accepted_connections():
    accepted_writer = asyncio.get_running_loop().create_future()

    with _loopback_listener() as listener:
        async with await asyncio.start_server(
            lambda _reader, writer: accepted_writer.set_result(writer), sock=listener
        ):
            _, client_writer = await asyncio.open_connection(*listener.getsockname())
            server_writer = await accepted_writer
            try:
                accepted = server_writer.get_extra_info("socket")
                assert accepted.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) == 1
            finally:
                client_writer.close()
                server_writer.close()
                await client_writer.wait_closed()
                await server_writer.wait_closed()
