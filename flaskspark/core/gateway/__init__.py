"""The event gateway: a small process of its own (flaskspark-event-gateway) that takes events from webhook sources
over HTTP (Alertmanager, Komodo, Proxmox VE / Backup Server, Home Assistant and anything that posts JSON) and writes
them into the application's event stream (NATS JetStream, flaskspark.core.eventclient), plus an emergency path for
critical events the application does not take in time.

- No database and no config.yaml: configured from the environment (config.py); several instances may run (e.g. one
  on every NATS node) behind one address or each with its own.
- adapters.py: the formats of the sources; server.py: HTTP, NATS, spool; fallback.py: the emergency path.
- The application takes the stream with its notifications service (flaskspark.core.eventlog.intake).
"""

from .server import Gateway, main

__all__ = ["Gateway", "main"]
