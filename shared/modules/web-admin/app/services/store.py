"""Whether this host keeps a measurement database, and where its history is.

A light probe that keeps no store (``smoking-pi role probe --no-store``:
``SMOKING_PI_ROLE=probe`` and ``MEASUREMENT_SINK=spool``, docs/fleet.md "A
probe with no store") runs no InfluxDB. Everything it measures goes into a
spool that its fleet agent ships to the lead, so its history is readable
only on the lead's Grafana. The web admin stays on such a host -- it
configures what is measured -- so its pages and its assistant's tools that
would read InfluxDB say that instead, and ask nothing: an InfluxDB client
pointed at a container that is not there waits out its timeout before
failing, and the page would hang on it.

The role **and** the sink, as the command decides it (cli/lib/core.sh
``probe_sink``, mirrored by the doctor's ``measurement_sink``): only a light
probe's compose overlay leaves InfluxDB out, so anywhere else the container
runs whatever the setting says, and every host that never set this is
unchanged.

One place decides it. The pages read :func:`notice` through the context
processor in ``app/__init__.py``, the assistant's tools read
:func:`tool_answer` in ``app/services/ai_tools.py``.
"""

from __future__ import annotations

import os

from common import links

#: Where this host's measurements go (common/spool.py).
SINK_ENV = "MEASUREMENT_SINK"

#: What the pages and the assistant say. One sentence, because it is the
#: whole answer to "why is there no graph here?".
NOTICE = "This probe keeps no database: its measurements are on its fleet's lead."

#: How the person tells this host where the lead's Grafana is. It cannot be
#: derived (common/links.py says why), so without it there is no link.
LEAD_GRAFANA_COMMAND = "smoking-pi links --lead-grafana URL"

#: What an assistant tool that reads InfluxDB answers instead of numbers.
#: No URL in it: the chat's tool results deliberately carry no links
#: (``routes/ai.py`` CHAT_HEADER), and the page beside the chat shows the one
#: link there is.
TOOL_MESSAGE = (
    NOTICE + " Nothing is stored on this host to read, so this answer cannot "
    "come from here: say so, and point at the lead's Grafana (Fleet - Node "
    "overview, this node). Do not call this tool again in this conversation."
)


def no_store() -> bool:
    """True when this host keeps no measurement database of its own."""
    return links.light_probe() and (
        os.environ.get(SINK_ENV) or ""
    ).strip() == "spool"


def lead_view_url() -> str | None:
    """This node's page on the lead's Grafana (Fleet - Node overview), or
    None while the lead's Grafana address is not set here (or this host has
    no valid node id: common/links.py builds no link it cannot aim)."""
    url = links.grafana_url("smoking-pi-overview-v1")
    # Only a web address becomes a link: the CLI checks the setting is
    # http(s), but a hand-edited env file could hold another scheme.
    if url and not url.lower().startswith(("http://", "https://")):
        return None
    return url


def notice() -> dict | None:
    """What a page says in place of a graph, or None where there is a store
    here and the pages are unchanged."""
    if not no_store():
        return None
    return {
        "text": NOTICE,
        "lead_url": lead_view_url(),
        "command": LEAD_GRAFANA_COMMAND,
    }


def tool_answer() -> dict:
    """What an assistant tool that reads InfluxDB returns here: a static
    answer, no query."""
    return {"available": False, "reason": "no_store", "message": TOOL_MESSAGE}
