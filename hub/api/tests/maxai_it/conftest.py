"""Shared zero-external-network guard and fixtures for MaxAI integration tests."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import socket
from collections.abc import Iterator
from typing import Any, NoReturn

import pytest

_LOOPBACK_HOSTS = frozenset({"", "127.0.0.1", "localhost", "::1"})


def _is_loopback_host(host: Any) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", errors="ignore")
    if not isinstance(host, str):
        return False
    normalized = host.strip().lower().rstrip(".")
    if normalized in _LOOPBACK_HOSTS:
        return True
    if "%" in normalized:
        normalized = normalized.split("%", 1)[0]
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _extract_host(address: Any) -> Any:
    if isinstance(address, tuple) and address:
        return address[0]
    return address


class NetworkGuard:
    """Tracks and blocks external Python socket and asyncio network calls."""

    def __init__(self) -> None:
        self.violations: list[str] = []
        self._expecting_block = 0

    @contextlib.contextmanager
    def expect_block(self) -> Iterator[None]:
        self._expecting_block += 1
        try:
            yield
        finally:
            self._expecting_block -= 1

    def block(self, entry_point: str, target: Any) -> NoReturn:
        message = (
            f"MaxAI integration tests must not access external network via {entry_point}: "
            f"{target!r}"
        )
        if self._expecting_block == 0:
            self.violations.append(message)
        raise AssertionError(message)

    def check_host(self, entry_point: str, host: Any) -> None:
        if not _is_loopback_host(host):
            self.block(entry_point, host)

    def check_socket_address(self, entry_point: str, sock: socket.socket, address: Any) -> None:
        if sock.family not in (socket.AF_INET, socket.AF_INET6):
            return
        if address is None:
            return
        host = _extract_host(address)
        if not _is_loopback_host(host):
            self.block(entry_point, address)


@pytest.fixture(autouse=True)
def network_guard(monkeypatch: pytest.MonkeyPatch) -> Iterator[NetworkGuard]:
    guard = NetworkGuard()

    real_getaddrinfo = socket.getaddrinfo
    real_gethostbyname = socket.gethostbyname
    real_gethostbyname_ex = socket.gethostbyname_ex
    real_gethostbyaddr = socket.gethostbyaddr
    real_create_connection = socket.create_connection
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_sendto = socket.socket.sendto
    real_sendmsg = getattr(socket.socket, "sendmsg", None)
    real_loop_getaddrinfo = asyncio.BaseEventLoop.getaddrinfo
    real_loop_create_connection = asyncio.BaseEventLoop.create_connection
    real_loop_create_datagram_endpoint = asyncio.BaseEventLoop.create_datagram_endpoint

    def guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        guard.check_host("socket.getaddrinfo", host)
        return real_getaddrinfo(host, *args, **kwargs)

    def guarded_gethostbyname(hostname: str) -> str:
        guard.check_host("socket.gethostbyname", hostname)
        return real_gethostbyname(hostname)

    def guarded_gethostbyname_ex(hostname: str) -> tuple[str, list[str], list[str]]:
        guard.check_host("socket.gethostbyname_ex", hostname)
        return real_gethostbyname_ex(hostname)

    def guarded_gethostbyaddr(ip_address: str) -> tuple[str, list[str], list[str]]:
        guard.check_host("socket.gethostbyaddr", ip_address)
        return real_gethostbyaddr(ip_address)

    def guarded_create_connection(address: tuple[Any, ...], *args: Any, **kwargs: Any) -> Any:
        guard.check_host("socket.create_connection", _extract_host(address))
        return real_create_connection(address, *args, **kwargs)

    def guarded_connect(self: socket.socket, address: Any) -> None:
        guard.check_socket_address("socket.socket.connect", self, address)
        real_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:
        guard.check_socket_address("socket.socket.connect_ex", self, address)
        return real_connect_ex(self, address)

    def guarded_sendto(self: socket.socket, data: Any, *args: Any) -> int:
        if args:
            guard.check_socket_address("socket.socket.sendto", self, args[-1])
        return real_sendto(self, data, *args)

    def guarded_sendmsg(
        self: socket.socket,
        buffers: Any,
        ancdata: Any = (),
        flags: int = 0,
        address: Any = None,
    ) -> int:
        if address is not None:
            guard.check_socket_address("socket.socket.sendmsg", self, address)
        assert real_sendmsg is not None
        return real_sendmsg(self, buffers, ancdata, flags, address)

    async def guarded_loop_getaddrinfo(
        self: asyncio.BaseEventLoop, host: Any, port: Any, *args: Any, **kwargs: Any
    ) -> Any:
        guard.check_host("asyncio.BaseEventLoop.getaddrinfo", host)
        return await real_loop_getaddrinfo(self, host, port, *args, **kwargs)

    async def guarded_loop_create_connection(
        self: asyncio.BaseEventLoop,
        protocol_factory: Any,
        host: Any = None,
        port: Any = None,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if host is not None:
            guard.check_host("asyncio.BaseEventLoop.create_connection", host)
        return await real_loop_create_connection(
            self, protocol_factory, host, port, *args, **kwargs
        )

    async def guarded_loop_create_datagram_endpoint(
        self: asyncio.BaseEventLoop,
        protocol_factory: Any,
        local_addr: Any = None,
        remote_addr: Any = None,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if remote_addr is not None:
            guard.check_host(
                "asyncio.BaseEventLoop.create_datagram_endpoint", _extract_host(remote_addr)
            )
        return await real_loop_create_datagram_endpoint(
            self,
            protocol_factory,
            local_addr,
            remote_addr,
            *args,
            **kwargs,
        )

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket, "gethostbyname", guarded_gethostbyname)
    monkeypatch.setattr(socket, "gethostbyname_ex", guarded_gethostbyname_ex)
    monkeypatch.setattr(socket, "gethostbyaddr", guarded_gethostbyaddr)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket.socket, "sendto", guarded_sendto)
    if real_sendmsg is not None:
        monkeypatch.setattr(socket.socket, "sendmsg", guarded_sendmsg)
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", guarded_loop_getaddrinfo)
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_connection", guarded_loop_create_connection)
    monkeypatch.setattr(
        asyncio.BaseEventLoop,
        "create_datagram_endpoint",
        guarded_loop_create_datagram_endpoint,
    )

    yield guard

    if guard.violations:
        summary = "; ".join(guard.violations)
        raise AssertionError(
            f"Unexpected external network attempt(s) blocked during test: {summary}"
        )
