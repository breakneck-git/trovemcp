"""The sync tells a monitor that it is alive.

After a tick the sync sends one GET to the URL the process was given in
`TROVE_HEARTBEAT_URL` (how often: `Runner._beat`, `[sync] heartbeat_interval_s`): `?status=up`, or `?status=down&msg=<why>`. That is the
push format of Uptime Kuma (`https://kuma.example/api/push/your_token_here`); any
monitor that takes a GET with these two query parameters works. The URL is a
secret (it carries the monitor's token): it is read from the environment alone,
and appears in no log line and no exception.

A heartbeat that cannot be delivered (no route, a timeout, a 4xx / 5xx) is a
warning, and is sent again on the next tick: the tick, the export and `sync_runs`
do not know it.
"""

from __future__ import annotations

import logging
import threading
import urllib.error
import urllib.request
from collections.abc import Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

log = logging.getLogger(__name__)

ENV = "TROVE_HEARTBEAT_URL"
TIMEOUT_S = 5.0
MSG_MAX = 200
OURS = frozenset({"status", "msg", "ping"})  # the parameters of a push the sync sets

# The GET still running, if any: a monitor that never ends its answer would otherwise
# cost a thread and a descriptor every tick.
_pending: threading.Thread | None = None


def url_from(env: Mapping[str, str]) -> str | None:
    """The URL the environment names; None for an unset or blank one."""
    return (env.get(ENV) or "").strip() or None


def verdict(failures: list[tuple[str, str]], export_error: str) -> tuple[bool, str]:
    """`(up, why)`: up only when no collection failed and the last export is clean."""
    why = [f"{name}: {error}" for name, error in failures]
    if export_error:
        why.append(f"export: {export_error}")
    return (not why, "; ".join(why))


def _get(url: str, params: dict[str, str], delivered: list[bool]) -> None:
    """One GET; True into `delivered` when the monitor took it (urlopen raises on
    4xx and 5xx). Says why it failed in a warning, never with the URL (an
    exception's text may carry it: only the type is named). Any exception ends here."""
    try:
        parts = urlsplit(url)
        # The monitor's UI hands out a URL with status, msg and ping in it: ours replace
        # those, and a parameter of the monitor's own (a token) stays.
        kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in OURS]
        full = urlunsplit(parts._replace(query=urlencode(kept + list(params.items())), fragment=""))
        with urllib.request.urlopen(full, timeout=TIMEOUT_S):  # noqa: S310 - the configured URL
            pass
        delivered.append(True)
    except urllib.error.HTTPError as exc:
        log.warning("heartbeat not delivered: the monitor answered %d", exc.code)
    except Exception as exc:  # noqa: BLE001 - a heartbeat never takes the sync down
        log.warning("heartbeat not delivered: %s", type(exc).__name__)


def send(url: str | None, up: bool, why: str = "") -> bool:
    """GET the monitor; never raises, never names the URL, waits `TIMEOUT_S` in all.
    True only when the monitor took it in time; False for no URL, a GET of before
    still running, an error or no answer in `TIMEOUT_S` — the caller sends again on
    its next tick (a push again is harmless).

    The socket timeout bounds each wait, not the whole exchange (a monitor that
    drips its answer would go on), so the GET runs in a thread that is given
    `TIMEOUT_S` and then left behind (a daemon: it ends with its socket).
    """
    global _pending
    if not url:
        return False
    if _pending is not None and _pending.is_alive():
        log.warning("heartbeat not delivered: previous heartbeat still pending")
        return False
    params = {"status": "up"} if up else {"status": "down", "msg": " ".join(why.split())[:MSG_MAX]}
    delivered: list[bool] = []
    worker = threading.Thread(target=_get, args=(url, params, delivered), daemon=True)
    _pending = worker
    worker.start()
    worker.join(TIMEOUT_S)
    if worker.is_alive():
        log.warning("heartbeat not delivered: no answer in %g s", TIMEOUT_S)
        return False
    return bool(delivered)
