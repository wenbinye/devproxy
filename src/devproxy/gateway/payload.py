"""The transport for "run one up in a background process".

Both background entry points receive their UpRequest as JSON in the environment
variable PAYLOAD_ENV: the sync worker (cli/_worker.py) and the daemon
supervisor (daemon/supervisor.py). One codec and one schema -- the two used to
disagree on the key names ("command" vs "cmd"), which is exactly the kind of
drift that only shows up in production.

**Why the environment and not argv**: argv puts the app's command line -- which
can carry tokens and passwords -- into the world-readable /proc/<pid>/cmdline,
where every user on the machine can read it. A process environment is readable
only by its owner.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from devproxy.gateway.runner import UpRequest

PAYLOAD_ENV = "DEVPROXY_UP_PAYLOAD"


def up_request_to_payload(req: UpRequest) -> dict:
    """UpRequest -> JSON-serializable dict. `on_ready` stays behind: it
    belongs to the CLI that started the process, not to the background one.

    A None value means "not declared", and the key is left out entirely --
    an absent key and an explicit null would mean the same thing to the
    reader, and the smaller payload says it once.
    """
    payload = {
        "name": req.name,
        "cmd": list(req.cmd),
        "port": req.port,
        "ready_timeout": req.ready_timeout,
        "cwd": str(req.cwd) if req.cwd is not None else None,
        "source": req.source,
        "log_path": str(req.log_path) if req.log_path is not None else None,
        "extra_env": dict(req.extra_env),
        "health_check": req.health_check,
    }
    return {key: value for key, value in payload.items() if value is not None}


def up_request_from_payload(payload: object) -> UpRequest:
    """JSON dict -> UpRequest. A malformed payload is a usage error (the
    caller exits 2), not a traceback in a log nobody reads."""
    if not isinstance(payload, dict):
        raise ValueError("the payload must be a JSON object")
    name = payload.get("name")
    cmd = payload.get("cmd")
    if not isinstance(name, str) or not name:
        raise ValueError("the payload has no route name")
    if not isinstance(cmd, list) or not cmd or not all(isinstance(part, str) for part in cmd):
        raise ValueError("the payload has no start command")
    cwd = payload.get("cwd")
    log_path = payload.get("log_path")
    return UpRequest(
        name=name,
        cmd=list(cmd),
        port=payload.get("port"),
        ready_timeout=payload.get("ready_timeout"),
        cwd=Path(cwd) if cwd else None,
        source=payload.get("source"),
        log_path=Path(log_path) if log_path else None,
        extra_env={str(k): str(v) for k, v in (payload.get("extra_env") or {}).items()},
        health_check=payload.get("health_check"),
    )


def dump_payload(req: UpRequest) -> str:
    """The JSON text to put into the environment."""
    return json.dumps(up_request_to_payload(req))


def load_payload() -> UpRequest:
    """Read the UpRequest from the environment. Raises ValueError when the
    variable is missing or malformed."""
    raw = os.environ.get(PAYLOAD_ENV)
    if not raw:
        raise ValueError(f"missing environment variable {PAYLOAD_ENV}")
    return up_request_from_payload(json.loads(raw))
