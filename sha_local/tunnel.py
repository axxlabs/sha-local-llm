# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The computer's side of the tunnel: outbound only, mutual key authentication, reconnects.

Everything after the handshake is routing: end-to-end boxes and pairing messages go to the channel, which is
the only part that decides what to trust.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random

import websockets
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from . import __version__, lan, logs
from .accounts import Accounts
from .certs import handshake_message, public_b64, sign, verify
from .protocol import (
    COMPUTER_FEATURES,
    E2E,
    MAX_FRAME_BYTES,
    TO_COMPUTER,
    Auth,
    CertIssued,
    DeviceStatus,
    GatewayRelease,
    Hello,
    Notice,
    Pair,
    PairCode,
    PairStart,
    Ping,
    Pong,
    Ready,
    ReportResult,
    Source,
    b64,
)

log = logging.getLogger("sha.tunnel")
PAIRING_BUSY = "the gateway has too many pairings open: try again in a few minutes"


class PinMismatch(Exception):
    pass


async def open_socket(url: str):
    """ws://, wss:// or unix:/path/to/socket (development: a gateway on the same machine)."""
    if url.startswith("unix:"):
        return await websockets.unix_connect(
            url[5:], uri="ws://localhost/v1/tunnel", max_size=MAX_FRAME_BYTES, ping_interval=30
        )
    # Happy eyeballs (RFC 8305): try IPv4 too if IPv6 doesn't answer quickly. Without it, a network with a broken
    # IPv6 route hangs on the gateway's AAAA address until the timeout, every time.
    return await websockets.connect(
        url, max_size=MAX_FRAME_BYTES, ping_interval=30, open_timeout=15, happy_eyeballs_delay=0.25
    )


class Tunnel:
    def __init__(
        self,
        url: str,
        pin: str,
        key: Ed25519PrivateKey,
        accounts: Accounts,
        channel,
        on_gateway_release=None,
    ) -> None:
        self.url, self.pin, self.key = url, pin, key
        # Told the version the gateway runs, "" for a gateway that doesn't say. It may return a
        # coroutine: what follows from it (wrong-version mode) runs beside the read loop.
        self.on_gateway_release = on_gateway_release
        self.instance = public_b64(key)
        self.accounts = accounts
        self.channel = channel
        self.ws = None
        self.connected = asyncio.Event()
        self._code_waiters: list[asyncio.Future] = []
        self._send_lock = asyncio.Lock()
        self._background: set[asyncio.Task] = set()
        self.status = "starting"

    async def run(self) -> None:
        delay = 1.0
        while True:
            try:
                await self._session()
                delay = 1.0
            except PinMismatch:
                self.status = (
                    "the gateway's key doesn't match the pinned key (run `sha init` again if you changed gateways)"
                )
                log.error("gateway key does not match the pin; not connecting")
                delay = 300
            except (OSError, websockets.WebSocketException, ValidationError, TimeoutError) as e:
                self.status = f"offline ({type(e).__name__})"
                log.warning("tunnel down (%s); retrying in %.0f s", type(e).__name__, delay)
            finally:
                self.connected.clear()
                self.ws = None
                self.channel.on_disconnect()
            await asyncio.sleep(delay * (0.8 + random.random() * 0.4))
            delay = min(delay * 2, 60.0)

    async def _session(self) -> None:
        ws = await open_socket(self.url)
        try:
            hello = TO_COMPUTER.validate_json(await asyncio.wait_for(ws.recv(), 15))
            if not isinstance(hello, Hello) or hello.gateway != self.pin:
                raise PinMismatch
            my_nonce = b64(os.urandom(32))
            await ws.send(
                Auth(
                    instance=self.instance,
                    nonce=my_nonce,
                    certs=self.accounts.certs(),
                    version=__version__,
                    sig=sign(self.key, handshake_message(hello.nonce, self.instance)),
                    features=list(COMPUTER_FEATURES),
                ).model_dump_json()
            )
            ready = TO_COMPUTER.validate_json(await asyncio.wait_for(ws.recv(), 15))
            if not isinstance(ready, Ready) or not verify(self.pin, handshake_message(my_nonce), ready.sig):
                raise PinMismatch
            if ready.rejected:
                log.warning("gateway rejected %d device certificate(s)", len(ready.rejected))
            self.ws = ws
            self.channel.gateway_pin = self.pin
            self.channel.gateway_features = frozenset(hello.features)
            if "gateway_release" not in hello.features:  # it won't say: what another gateway said doesn't hold
                self._gateway_said("")
            self.connected.set()
            self.status = "connected"  # device counts are reported live by `sha status`
            log.info("tunnel up")
            async for raw in ws:
                frame = TO_COMPUTER.validate_json(raw)
                try:
                    await self._frame(frame)
                except Exception:
                    logs.failed(log, "handling a gateway frame failed")
        finally:
            await ws.close()

    async def _frame(self, frame) -> None:
        match frame:
            case E2E():
                await self.channel.on_e2e(frame)
            case Pair():
                # In the background: a pairing waits for the gateway's certificate, which arrives through this
                # same read loop. Ratchet messages (E2E) stay in order, inline.
                self._spawn(self.channel.on_pair(frame))
            case CertIssued():
                self.channel.on_cert(frame)
            case DeviceStatus():
                await self.channel.on_device_status(frame)
            case PairCode():
                if (fut := self._oldest_code_waiter()) is not None:
                    fut.set_result(frame.code)
            case ReportResult():
                self.channel.on_report_result(frame)
            case Notice():
                log.info("gateway notice: %s", frame.code)
                if frame.code == "pairing_busy" and (fut := self._oldest_code_waiter()) is not None:
                    fut.set_exception(ConnectionError(PAIRING_BUSY))
                if frame.code == "cert_refused":
                    self.channel.on_cert_refused(frame.detail)
            case GatewayRelease():
                self._gateway_said(frame.version)
            case Source():
                lan.household_address(frame.address)
                lan.publish(self.accounts.all())
            case Ping():
                await self.send(Pong())
            case Pong() | None:  # None: a frame type this version doesn't know
                pass

    def _oldest_code_waiter(self) -> asyncio.Future | None:
        while self._code_waiters:
            if not (fut := self._code_waiters.pop(0)).done():
                return fut
        return None

    def _gateway_said(self, version: str) -> None:
        if self.on_gateway_release is None:
            return
        after = self.on_gateway_release(version)
        if asyncio.iscoroutine(after):
            self._spawn(after)

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._background.add(task)

        def done(t: asyncio.Task) -> None:
            self._background.discard(t)
            if not t.cancelled() and t.exception() is not None:
                log.warning("background task failed: %s", type(t.exception()).__name__)

        task.add_done_callback(done)

    async def send(self, frame) -> None:
        if self.ws is None:
            raise ConnectionError("not connected to the gateway")
        async with self._send_lock:
            try:
                await self.ws.send(frame.model_dump_json(exclude_none=True))
            except websockets.WebSocketException as e:
                raise ConnectionError("gateway connection lost") from e

    async def pair_code(self) -> str:
        await asyncio.wait_for(self.connected.wait(), 10)
        fut = asyncio.get_running_loop().create_future()
        self._code_waiters.append(fut)
        await self.send(PairStart())
        return await asyncio.wait_for(fut, 15)
