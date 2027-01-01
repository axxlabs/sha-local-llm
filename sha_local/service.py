# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The agent process (runs in the sha-agent container): tools, agent, tunnel and the admin socket."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time

from . import __version__, actions, lan, logs, messages, skills, topics, update
from .accounts import NAME_TAKEN, Accounts, prune_exports
from .agent import Agent
from .certs import public_b64
from .config import Config
from .downloads import DownloadError, Downloads, lock
from .e2e import crypto
from .e2e.channel import Channel, PairingRefused
from .live import priced_calls
from .llm import LLM
from .models import ModelChoice
from .remote import Backends
from .speech import Speech
from .tools import (
    background,
    browser,
    browser_pool,
    calendar,
    computer,
    conversation,
    drive,
    google,
    guard,
    knowledge,
    mail,
    trust,
    web,
    work,
)
from .tools.registry import Registry
from .tunnel import Tunnel
from .vault import RestError, Vault, load_or_create_instance_key

log = logging.getLogger("sha")
ANNOUNCE_SECONDS = 4  # telling everyone sha is restarting, before it stops
PRUNE_EVERY = 3600
SWEEP_POLL = 60
TOOLS_WAIT = 60


def machine_facts() -> tuple[int, int] | None:
    """The card's memory (MiB) and the RAM (GiB), stamped in the unit by `sha install`."""
    try:
        return int(os.environ["SHA_VRAM"]), int(os.environ["SHA_RAM"])
    except (KeyError, ValueError):
        return None


# Every tool but the browser's (those come from its image: `browser.register`)
TOOL_MODULES = (web, work, mail, calendar, drive, background, conversation, knowledge, computer, skills)


class Service:
    def __init__(self, config: Config) -> None:
        self.config = config
        data = config.data_dir
        self.vault = Vault.open(data, config.data_key_file)
        self.key = load_or_create_instance_key(self.vault, data / "keys" / "instance.key")
        self.accounts = Accounts(self.vault)
        self.registry = Registry()
        for module in TOOL_MODULES:
            module.register(self.registry)
        self.browser = browser_pool.BrowserPool(config.browser_sockets)
        self.browser.account_of = self.accounts.get
        self.llm = LLM(config.llm_url, config.llm_model)
        self.backends = Backends(self.llm, self.vault, data, config.timezone)
        self.models = ModelChoice(
            self.vault,
            data,
            self.llm,
            config.llm_model,
            config.models_dir,
            machine_facts(),
            config.models_device,
            config.models_reader,
        )
        self.channel = Channel(
            self.accounts,
            data / "keys",
            self._send_frame,
            config.app_url,
            config.gateway_device_url,
            config.household_name,
            config.history_sync_days,
            config.push_preview,
            self.models,
            self.browser,
        )
        self.channel.speech = Speech(self.llm.client, config.language.split("-")[0])
        self.models.extra_warm["audio"] = self.channel.speech.warm
        self.models.backends = self.backends
        self.models.short_days = self.channel.ram_pressure.short_days
        self.browser.tabs = lambda: self.models.running(self.models.options)
        self.browser.whatsapp_tab = self.models.max_slots
        self.models.needed = lambda: self.backends.uses_local
        self.models.downloads = Downloads(self.vault, data, config.models_dir, self.channel.download_progress)
        self.follower = update.Follower(data, config.update_auto)  # matches the gateway's release
        self.tunnel = Tunnel(
            config.gateway_url,
            config.gateway_pin,
            self.key,
            self.accounts,
            self.channel,
            on_gateway_release=self._gateway_said,
        )
        self.channel.wrong_version = self.follower.wrong_version
        self.agent = Agent(config, self.accounts, self.backends, self.registry, self.channel, self.browser)
        self.channel.agent = self.agent
        self.models.busy = self.agent.working
        self.background = background.Runner(self.accounts, self.agent, config.timezone)
        self.background.paused = lambda: self.follower.mismatch() is not None  # wrong-version mode
        self.background.capped = self.backends.capped
        topics.WATCHERS.append(self.channel.topic_changed)
        trust.WATCHERS.append(self.channel.security_changed)
        trust.WATCHERS.append(lambda _: lan.publish())
        trust.WATCHERS.append(self.agent.approvals.recheck)
        guard.WATCHERS.append(self.agent.approvals.recheck)
        lan.publish()
        knowledge.WATCHERS.append(self.channel.knowledge_changed)
        computer.READ = self.channel.computer
        self.channel.background = self.background  # Run now starts a check at once
        self.started = time.time()

    def _gateway_said(self, version: str):
        """The gateway's version, "" when it doesn't say: the updater first, then what the mode it may
        have entered or left asks of the channel, beside the tunnel's read loop."""
        self.follower.said(version)
        return self.channel.version_changed()

    async def _prune_history(self) -> None:
        """At start and every hour: work person's history is kept only as long as they chose."""
        while True:
            for account in self.accounts.all():
                try:
                    if account.prune_history():
                        await self.channel.history_changed(account)
                except Exception:
                    logs.failed(log, "pruning history failed")
            try:
                prune_exports(self.config.data_dir / "exports")
            except OSError:
                logs.failed(log, "deleting old exports failed")
            await asyncio.sleep(PRUNE_EVERY)

    async def _send_frame(self, frame) -> None:
        await self.tunnel.send(frame)

    async def _close_orphan_cards(self) -> None:
        """At start no task runs: a card still open from before (sha stopped or was killed) is closed as stopped,
        its state published in its topic; a run left on a topic is cleared, and said."""
        for account in self.accounts.all():
            try:
                if n := await self.agent.approvals.reconcile(account):
                    log.info("closed %d card(s) left open", n)
            except Exception:
                logs.failed(log, "closing cards left open failed")
            try:  # and a topic's run left by a process that ended: it didn't complete
                if n := await self.agent.recover(account):
                    log.info("cleared %d run(s) left on topics", n)
            except Exception:
                logs.failed(log, "clearing runs left on topics failed")

    async def _tools_ready(self, browsing: asyncio.Task) -> None:
        """Runs start once the browser's tools are in the list, or after TOOLS_WAIT without them, so the tool list
        stays the same while sha runs."""
        await asyncio.wait({browsing}, timeout=TOOLS_WAIT)
        self.agent.tools_ready.set()

    async def _warm(self) -> None:
        """The reader's model loads, then warms; once it answered, the model files nothing uses are deleted."""
        await self.backends.refresh()
        if self.models.downloads.checking is not None:
            await self.models.downloads.checking
        try:
            await self.models.follow()
        except Exception:
            logs.failed(log, "loading the model failed")
        if await self.agent.warm():
            await self._sweep_models()

    async def _warm_extras(self) -> None:
        await self.models.warm_extras()
        await self.channel.voice_changed()

    async def _sweep_models(self) -> None:
        """Not while an update is in progress (the release before may come back and load its own file), and not
        during a download."""
        while update.read_state(self.config.data_dir / update.STATE_FILE).get("step"):
            await asyncio.sleep(SWEEP_POLL)
        try:
            held = lock(self.config.models_dir)
        except (DownloadError, OSError) as e:
            log.info("unused model files stay until the next start (%s)", e)
            return
        try:
            await asyncio.to_thread(self.models.sweep)
        finally:
            held.close()

    async def run(self) -> None:
        await asyncio.to_thread(self.backends.spend.rebuild, priced_calls(self.accounts))
        await self._close_orphan_cards()
        self.models.downloads.resume()  # a download a restart cut off goes on
        self.agent.tools_ready.clear()
        browsing = asyncio.create_task(browser.register(self.registry, self.browser))
        ready = asyncio.create_task(self._tools_ready(browsing))
        self.background.start()
        pruning = asyncio.create_task(self._prune_history())
        warming = asyncio.create_task(self._warm())
        speaking = asyncio.create_task(self._warm_extras())
        live = asyncio.create_task(self.channel.diagnostics())  # the app's header
        log.info("sha %s: %d tools, the browser's when it answers", __version__, len(self.registry.names()))
        sock = self.config.data_dir / "agent.sock"
        sock.unlink(missing_ok=True)
        admin = await asyncio.start_unix_server(self._admin, path=str(sock))
        os.chmod(sock, 0o600)
        try:
            async with admin:
                await self.tunnel.run()
        finally:
            sock.unlink(missing_ok=True)  # a socket left behind reads as "running" to anything that only looks
            browsing.cancel()
            ready.cancel()
            pruning.cancel()
            warming.cancel()
            speaking.cancel()
            live.cancel()
            await self.background.stop()
            await self.browser.stop()

    async def announce_restart(self) -> None:
        """Tell the topics whose run is cut short (running, or waiting on a card) that the agent is stopping, so it
        isn't a mystery. Nobody else: an idle restart says nothing (seen: everyone told, with nothing
        running)."""
        for account in self.accounts.all():
            for topic, run in list(self.agent.session(account).runs.items()):
                said = self.agent.check_stopped(account, topic, True) if run.wake else messages.RESTARTING
                try:
                    await self.agent.say_in(account, topic, said)
                except Exception:
                    log.warning("couldn't tell a topic that sha is restarting")

    # ---- admin socket: one JSON request per connection, one JSON reply

    async def _admin(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = json.loads(await asyncio.wait_for(reader.readline(), 10))
            reply = await self._handle(request)
        except Exception as e:
            reply = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        writer.write((json.dumps(reply, ensure_ascii=False) + "\n").encode())
        await writer.drain()
        writer.close()

    async def _handle(self, req: dict) -> dict:
        cmd = req.get("cmd")
        if cmd == "status":
            return {
                "ok": True,
                "version": __version__,
                "instance": public_b64(self.key),
                "fingerprint": crypto.short_fingerprint(self.channel.identity.fingerprint()),
                "gateway": self.config.gateway_url,
                "gateway_version": self.follower.gateway,  # "" until the gateway says (an older one never does)
                "mode": self.follower.wrong_version(),  # wrong-version mode, else None
                "tunnel": self.tunnel.status,
                "accounts": len(self.accounts.all()),
                "devices": sum(len(a.devices) for a in self.accounts.all()),
                "online": len(self.channel.online),
                "tools": len(self.registry.names()),
                "running": len(self.agent.running(False)),
                "checks": len(self.agent.running(True)),
                # For `sha install --when-idle`: cards waiting for someone, and how long nothing has happened.
                "cards": sum(len(self.agent.approvals.pending(a.address)) for a in self.accounts.all()),
                "idle": int(time.monotonic() - self.agent.last_activity),
                "model_change": self.models.changing(),
                "uptime": int(time.time() - self.started),
                "cache": self.agent.cache.summary(),
            }
        if cmd == "pair":
            name = str(req.get("name", "")).strip()
            if not name:
                return {"ok": False, "error": "give the person's name: sha pair <name>"}
            acct = self.accounts.find(name)
            if acct is None and self.accounts.named(name):
                return {"ok": False, "error": f"several accounts are named {name}: rename one (see `sha accounts`)"}
            acct = acct or self.accounts.create(name)
            code = await self.tunnel.pair_code()
            state = self.channel.new_pairing(code, acct)
            return {
                "ok": True,
                "code": code,
                "account": acct.id,
                "link": self.channel.pairing_link(code, state, acct, self.config.gateway_pin),
            }
        if cmd == "wait_paired":
            code = str(req.get("code", ""))
            state = self.channel.pairings.get(code)
            if state is None:
                return {"ok": False, "error": "no such pairing (it may have finished or expired)"}
            try:
                name = await asyncio.wait_for(asyncio.shield(state.done), float(req.get("timeout", 600)))
            except PairingRefused as e:
                return {"ok": False, "error": str(e)}
            except TimeoutError:
                return {"ok": False, "error": "no device paired; the link expired"}
            return {"ok": True, "name": name}
        if cmd == "accounts":
            return {
                "ok": True,
                "accounts": [{"id": a.id, "name": a.name, "devices": len(a.devices)} for a in self.accounts.all()],
            }
        if cmd == "mail_setup":
            client_id, secret = str(req.get("client_id", "")), str(req.get("client_secret", ""))
            if not client_id.endswith(".apps.googleusercontent.com") or not secret:
                return {"ok": False, "error": "that isn't a Google OAuth client (Desktop app) file"}
            self.vault.write_json(google.client_file(self.vault), {"client_id": client_id, "client_secret": secret})
            return {"ok": True}
        if cmd == "mail_client":
            client = self.vault.read_json(google.client_file(self.vault))
            if not client:
                return {"ok": False, "error": "no Google OAuth client yet: run `sha mail setup --client <file>`"}
            return {"ok": True, **client}
        if cmd == "mail_status":
            out = []
            for a in self.accounts.all():
                conns = [{"email": c["email"], "services": google.services(c)} for c in google.connections(a)]
                out.append(
                    {"name": a.label, "email": google.address(a), "emails": google.addresses(a), "connections": conns}
                )
            return {"ok": True, "accounts": out}
        acct = self.accounts.find(str(req.get("account", "")))
        needs_account = ("devices", "revoke", "export", "rename", "delete")
        if (cmd in needs_account or cmd in ("mail_connect", "mail_disconnect")) and acct is None:
            return {"ok": False, "error": "no such account (see `sha accounts`)"}
        if cmd == "devices":
            return {
                "ok": True,
                "devices": [
                    {
                        "id": d.dev,
                        "name": d.name,
                        "created": d.created,
                        "last_seen": d.last_seen,
                        "online": d.dev in self.channel.online,
                        "push": bool(d.push),
                    }
                    for d in acct.devices.values()
                ],
            }
        if cmd == "revoke":
            dev = str(req.get("device", ""))
            matches = [
                d for d in acct.devices if dev and (d == dev or d.startswith(dev) or acct.devices[d].name == dev)
            ]
            if len(matches) != 1:
                return {"ok": False, "error": "no single device matches (see `sha devices <account>`)"}
            await self.channel.revoke(acct, matches[0])
            return {"ok": True}
        if cmd == "rename":
            if not self.accounts.rename(acct, str(req.get("name", ""))):
                return {"ok": False, "error": NAME_TAKEN}
            return {"ok": True}
        if cmd == "export":
            target = self.config.data_dir / "exports" / f"{acct.id}.zip"
            target.parent.mkdir(exist_ok=True)
            self.accounts.export(acct.id, target)
            return {"ok": True, "file": target.name}
        if cmd == "mail_connect":
            email, token = str(req.get("email", "")), str(req.get("refresh_token", ""))
            scopes = [str(s) for s in req.get("scopes") or []]
            if not actions.connect_email(acct, email, token, scopes, via="cli"):
                return {"ok": False, "error": "missing the address, the token or the permissions given"}
            return {"ok": True, "emails": google.addresses(acct)}
        if cmd == "mail_disconnect":
            email = str(req.get("email", "") or "")
            if email and email.lower() not in (e.lower() for e in google.addresses(acct)):
                return {"ok": False, "error": f"{email} isn't connected for {acct.label} (see `sha mail status`)"}
            return {"ok": True, "revoked": await google.disconnect(acct, email)}
        if cmd == "delete":
            await self.agent.clear(acct)
            self.agent.sessions.pop(acct.address, None)  # nothing of the person stays in memory
            for dev in list(acct.devices):
                await self.channel.revoke(acct, dev)
            await google.disconnect(acct)
            await self.browser.forget(acct.id)  # their browser profile goes with them
            deleted = self.accounts.delete(acct.id) is not None
            lan.publish()
            return {"ok": deleted}
        return {"ok": False, "error": f"unknown command {cmd!r}"}


async def _run_until_stopped(service: Service) -> None:
    """Run until SIGTERM or SIGINT. In the container the agent is PID 1, which ignores SIGTERM unless it
    handles it, so without this `sha stop` waits 10 s and kills it."""
    import signal

    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    stopping: list[asyncio.Task] = []

    async def stop() -> None:
        # While the tunnel is still up: everyone hears why a task stopped. A few seconds at most, well inside
        # the 10 s before podman kills the container.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(service.announce_restart(), ANNOUNCE_SECONDS)
        task.cancel()

    def on_signal() -> None:
        if not stopping:
            stopping.append(asyncio.ensure_future(stop()))

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, on_signal)
    try:
        await service.run()
    except asyncio.CancelledError:
        log.info("stopping")


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("SHA_LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )
    for noisy in ("httpx", "mcp", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    for naming_pages in ("trafilatura", "htmldate", "courlan", "justext"):
        logging.getLogger(naming_pages).setLevel(logging.CRITICAL + 1)
    try:
        service = Service(Config.load())
    except RestError as e:
        log.error("can't open the data folder: %s", e)
        raise SystemExit(1) from None
    try:
        asyncio.run(_run_until_stopped(service))
    finally:
        topics.write_all()
