"""The event gateway's process: an HTTP endpoint for webhook sources that writes their events into the event stream,
the spool for while NATS is away, and the emergency path (flaskspark.core.gateway.fallback).

HTTP (aiohttp, on the asyncio loop that also holds the NATS connection and the emergency path):

    POST /events/<source>            token in "Authorization: Bearer <token>" (or ?token=<token>)
    POST /events/<source>/<token>    for sources that can't set a header
    GET  /health                     200 while NATS is connected, else 503 (JSON with the state either way)

- The token belongs to a source (EVENT_GATEWAY_TOKEN_<SOURCE>); it is compared in constant time. A missing or wrong
  token and an unknown source get the same 401.
- The body (at most EVENT_GATEWAY_MAX_BYTES, else 413) goes through the source's adapter; every event gets the
  source of the token, whatever it says itself. 400 for a body that is not JSON or no valid event.
- 202 {accepted, ids, spooled}: in the stream, or kept in the spool while NATS can't take it (flushed every few
  seconds once it can). 503 only when the spool can't be written either.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import signal
import time
from pathlib import Path

from .. import bus, eventclient, systemd
from . import adapters
from .config import GatewayConfig
from .fallback import Fallback

log = logging.getLogger(__name__)

NATS_USER = "gateway"  # NATS_GATEWAY_USER / NATS_GATEWAY_PASSWORD
NAME = "flaskspark-event-gateway"
FLUSH_EVERY = 5.0  # seconds between two flushes of the spool
_DUMMY = "x" * 32  # compared against when the source is unknown, so the answer takes as long


class Gateway:
    """The gateway: config, NATS connection (set by run() or a test), spool, emergency path."""

    def __init__(self, cfg: GatewayConfig, fallback: Fallback | None = None):
        self.cfg = cfg
        self.nc = None
        self.spool = eventclient.Spool(cfg.spool_dir)
        self.fallback = fallback if fallback is not None else (Fallback(cfg) if cfg.fallback else None)
        self.stats = {"accepted": 0, "spooled": 0, "refused": 0, "invalid": 0}
        self.stream_ready = False

    # --- HTTP --------------------------------------------------------------------------------------------------------
    def app(self):
        from aiohttp import web

        app = web.Application(client_max_size=self.cfg.max_body)
        app.router.add_post("/events/{source}", self.receive)
        app.router.add_post("/events/{source}/{token}", self.receive)
        app.router.add_get("/health", self.health)
        return app

    def authorized(self, source: str, token: str) -> bool:
        known = self.cfg.sources.get(source)
        expected = known.token if known is not None else _DUMMY
        ok = hmac.compare_digest(expected.encode(), (token or "").encode())
        return ok and known is not None

    @staticmethod
    def token_of(request) -> str:
        if request.match_info.get("token"):
            return request.match_info["token"]
        header = request.headers.get("Authorization", "")
        if header[:7].lower() == "bearer ":
            return header[7:].strip()
        return request.query.get("token", "")

    async def receive(self, request):
        from aiohttp import web

        source = request.match_info["source"]
        if not self.authorized(source, self.token_of(request)):
            self.stats["refused"] += 1
            log.warning("refused: %s from %s (no or a wrong token)", source[:64], request.remote)
            return web.json_response({"error": "unauthorized"}, status=401)
        if request.content_length is not None and request.content_length > self.cfg.max_body:
            return web.json_response({"error": "too large"}, status=413)
        try:
            body = await request.read()
        except web.HTTPRequestEntityTooLarge:
            return web.json_response({"error": "too large"}, status=413)
        try:
            messages = self.messages(source, body)
        except eventclient.InvalidEvent as exc:
            self.stats["invalid"] += 1
            log.warning("invalid event from %s: %s", source, exc)
            return web.json_response({"error": str(exc)}, status=400)
        ids, spooled = [], 0
        for msg in messages:
            try:
                how = await self.put(msg)
            except OSError as exc:
                log.error("event of %s lost, the spool is not writable: %s", source, exc)
                return web.json_response({"error": "not accepted", "ids": ids}, status=503)
            ids.append(msg["id"])
            spooled += how == "spooled"
        self.stats["accepted"] += len(ids)
        return web.json_response({"accepted": len(ids), "ids": ids, "spooled": spooled}, status=202)

    def messages(self, source: str, body: bytes) -> list[dict]:
        """The valid messages of a body (raises InvalidEvent)."""
        try:
            data = json.loads(body or b"null")
        except ValueError as exc:
            raise eventclient.InvalidEvent("not JSON") from exc
        adapter = adapters.get(self.cfg.sources[source].adapter)
        return [eventclient.validate({**m, "source": source}) for m in adapter(data, source)]

    async def put(self, msg: dict) -> str:
        """Into the stream ("nats"), else into the spool ("spooled"; raises OSError when that fails too)."""
        nc = self.nc
        if nc is not None and nc.is_connected and not self.spool.files():
            try:
                await self.ensure_stream()
                await eventclient.publish(nc, msg)
                return "nats"
            except Exception as exc:  # noqa: BLE001 - spooled, flushed later
                log.warning("NATS did not take %s (%s): spooled", msg["id"], exc)
        self.spool.add(msg)
        self.stats["spooled"] += 1
        return "spooled"

    async def ensure_stream(self) -> None:
        if not self.stream_ready:
            await eventclient.ensure_stream(self.nc.jetstream(), self.cfg.stream, self.cfg.stream_max_age,
                                            self.cfg.stream_max_bytes, bus.replicas())
            self.stream_ready = True

    def state(self) -> dict:
        connected = bool(self.nc is not None and self.nc.is_connected)
        return {"ok": connected, "nats": connected, "spool": len(self.spool), "sources": len(self.cfg.sources),
                **self.stats, "fallback": self.fallback.state if self.fallback is not None else None}

    async def health(self, request):
        from aiohttp import web

        found = self.state()
        return web.json_response(found, status=200 if found["ok"] else 503)

    # --- background ----------------------------------------------------------------------------------------------------
    async def flush(self) -> int:
        """Publish what waits in the spool (when NATS is there); how many went."""
        if self.nc is None or not self.nc.is_connected or not self.spool.files():
            return 0
        try:
            await self.ensure_stream()
            sent = await self.spool.flush(self.nc)
        except Exception as exc:  # noqa: BLE001 - again later
            log.warning("spool not flushed: %s", exc)
            return 0
        if sent:
            log.info("spool: %s events sent", sent)
        return sent

    async def flusher(self, stopped: asyncio.Event) -> None:
        while not stopped.is_set():
            await self.flush()
            try:
                await asyncio.wait_for(stopped.wait(), FLUSH_EVERY)
            except asyncio.TimeoutError:
                pass

    async def connect(self, stopped: asyncio.Event) -> None:
        """Connect to NATS (again and again until it works; then nats-py reconnects by itself)."""
        while not stopped.is_set() and self.nc is None:
            try:
                self.nc = await bus.connect(NATS_USER, name=NAME)
                log.info("NATS connected")
                try:
                    await self.ensure_stream()
                except Exception as exc:  # noqa: BLE001 - tried again with the next event
                    log.warning("stream %s not ready: %s", self.cfg.stream, exc)
            except Exception as exc:  # noqa: BLE001 - events are spooled meanwhile
                log.warning("NATS not reachable (%s), again in 5 s", exc)
                try:
                    await asyncio.wait_for(stopped.wait(), 5.0)
                except asyncio.TimeoutError:
                    pass


async def serve(cfg: GatewayConfig) -> None:
    from aiohttp import web

    gateway = Gateway(cfg)
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopped.set)
    runner = web.AppRunner(gateway.app(), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, cfg.host, cfg.port).start()
    log.info("listening on %s:%s, %d sources, emergency path %s", cfg.host, cfg.port, len(cfg.sources),
             "ntfy+mail" if cfg.ntfy and cfg.mail else "ntfy" if cfg.ntfy else "mail" if cfg.mail else "off")
    if not cfg.fallback:
        log.warning("no emergency path configured (EVENT_GATEWAY_NTFY_* or EVENT_GATEWAY_SMTP_* / _MAIL_TO)")
    tasks = [asyncio.create_task(gateway.connect(stopped)), asyncio.create_task(gateway.flusher(stopped))]
    if gateway.fallback is not None:
        tasks.append(asyncio.create_task(gateway.fallback.run(lambda: gateway.nc, stopped)))
    systemd.ready()
    beats = asyncio.create_task(_watchdog(gateway, stopped))
    await stopped.wait()
    systemd.stopping()
    for t in (*tasks, beats):
        t.cancel()
    await asyncio.gather(*tasks, beats, return_exceptions=True)
    await runner.cleanup()
    if gateway.nc is not None:
        try:
            await gateway.nc.drain()
        except Exception:  # noqa: BLE001
            await gateway.nc.close()


async def _watchdog(gateway: Gateway, stopped: asyncio.Event) -> None:
    """systemd WATCHDOG=1 while the loop runs (the HTTP side works without NATS: events are spooled)."""
    every = min(10.0, systemd.watchdog_interval() or 10.0)
    while not stopped.is_set():
        systemd.alive()
        await asyncio.sleep(every)


def main(argv: list[str] | None = None) -> int:
    """flaskspark-event-gateway: run the gateway (configuration from the environment, see
    flaskspark.core.gateway.config)."""
    import argparse

    from .. import i18n
    from ..service import configure_logging
    from .config import ConfigError

    p = argparse.ArgumentParser(prog="flaskspark-event-gateway",
                                description="HTTP endpoint for webhook sources -> NATS JetStream, with an emergency "
                                            "path for critical events (configured from the environment).")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--check", action="store_true", help="check the configuration and exit")
    args = p.parse_args(argv)
    configure_logging(args.verbose)
    # outside an application: its NATS settings from the environment (or NATS_ENV_FILE), the core's catalogues
    bus.ENV_FILE = Path(os.environ.get("NATS_ENV_FILE") or "/nonexistent").expanduser()
    i18n.set_directories([i18n.core_locales()])
    try:
        cfg = GatewayConfig.from_env()
    except (ConfigError, ValueError, OSError) as exc:
        log.error("configuration: %s", exc)
        return 2
    if args.check:
        print(json.dumps({"sources": {s.name: s.adapter for s in cfg.sources.values()}, "port": cfg.port,
                          "stream": cfg.stream, "consumer": cfg.consumer, "ntfy": cfg.ntfy, "mail": cfg.mail,
                          "spool": str(cfg.spool_dir)}, indent=2))
        return 0
    if not cfg.sources:
        log.warning("no sources configured (EVENT_GATEWAY_TOKEN_<SOURCE>): every request is refused")
    started = time.time()
    asyncio.run(serve(cfg))
    log.info("stopped after %.0f s", time.time() - started)
    return 0
