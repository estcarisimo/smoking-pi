"""Answer for ``<MDNS_NAME>.local`` on the LAN, so the Pi is reachable by a
name that does not depend on its hostname, its DHCP lease or the host's
Avahi keeping its own name.

    MDNS_NAME         the name to claim, without .local (default smoking-pi);
                      off disables the responder
    MDNS_INTERFACES   comma-separated interfaces (default: every LAN
                      interface with IPv4; Docker, VPN and loopback never)
    SMOKING_PI_LISTEN_ADDRESS
                      the one address the stack's ports are published on
                      (docker-compose.listen.yml): answer only on the
                      interface that holds it. MDNS_INTERFACES wins
    MDNS_STATE_DIR    where status.json goes (default /run/mdns)

Runs on the host network. See docs/mdns.md.
"""

from __future__ import annotations

import json
import logging
import os
import re
import select
import signal
import sys
import threading
import time

import net
import responder
import selftest
import wire

log = logging.getLogger("mdns")

DEFAULT_NAME = "smoking-pi"
REFRESH_SECONDS = 30.0
STATUS_SECONDS = 15.0
# A DNS label: letters, digits and inner hyphens, at most 63 bytes, with
# room left for the "-NN" a conflict appends.
NAME_RULE = "MDNS_NAME must be letters, digits and inner hyphens, at most 58"
# Packets read per pass of the loop, so a flood cannot starve the timers,
# the status file or a stop.
BATCH = 64
NOT_ON_LAN = "the published ports listen on an address no LAN interface holds"
NO_SUCH_INTERFACE = "no interface MDNS_INTERFACES names is up with an IPv4 address"
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,56}[a-z0-9])?$")


def configured_name(env: dict) -> str | None:
    """The base name to claim, None when off. Raises ValueError when the
    setting is not a usable name."""
    raw = (env.get("MDNS_NAME") or "").strip().lower()
    if raw in ("off", "0", "no", "false", "disabled"):
        return None
    if raw.endswith(".local"):
        raw = raw[: -len(".local")]
    name = raw or DEFAULT_NAME
    if not NAME_RE.match(name):
        raise ValueError(NAME_RULE)
    return name


def configured_interfaces(env: dict) -> list[str] | None:
    names = [n.strip() for n in (env.get("MDNS_INTERFACES") or "").split(",") if n.strip()]
    return names or None


def status_path(env: dict) -> str:
    return os.path.join(env.get("MDNS_STATE_DIR") or "/run/mdns", "status.json")


def write_status(path: str, body: dict) -> None:
    body = dict(body, updated=time.time())
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w") as f:
            json.dump(body, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except OSError as e:
        # The healthcheck will say so; the name keeps being answered.
        log.warning("status not written to %s: errno %s", path, e.errno)


def idle(path: str, body: dict) -> int:
    """Disabled or misconfigured: say so in the status and stay up, so
    Compose does not restart it in a loop and the CLI can report why.
    An Event, not sleep(): a stop must not wait out the interval."""
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    while not stop.is_set():
        write_status(path, body)
        stop.wait(STATUS_SECONDS)
    return 0


def answering_interfaces(env: dict) -> dict[str, dict]:
    """The interfaces to answer on. With the stack's ports on one address
    only, the name is worth answering where that address is, and nowhere
    else: a host whose other uplink is the Internet opens nothing there."""
    only = configured_interfaces(env)
    found = net.lan_interfaces(only)
    listen = (env.get("SMOKING_PI_LISTEN_ADDRESS") or "").strip()
    if only or not listen:
        return found
    return {name: info for name, info in found.items() if info["ipv4"] == listen}


def wait_for_interface(env: dict, path: str) -> bool:
    """With a listen address set, no socket until there is an interface to
    answer on: False when told to stop first. A LAN address can come up
    after Docker does. A listen address off the LAN is a choice, so the name
    is ``off``; MDNS_INTERFACES naming nothing usable is a fault, and
    ``no_interface`` is not healthy."""
    if not env.get("SMOKING_PI_LISTEN_ADDRESS") or answering_interfaces(env):
        return True
    if configured_interfaces(env):
        body = {"state": "no_interface", "reason": NO_SUCH_INTERFACE}
    else:
        body = {"state": "off", "reason": NOT_ON_LAN}
    log.info("%s: not answering for any name until one does", body["reason"])
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    while not stop.is_set():
        write_status(path, body)
        stop.wait(STATUS_SECONDS)
        if answering_interfaces(env):
            return True
    return False


def accept(source: tuple[str, int], index: int | None, ttl: int | None,
           lan: dict[int, str]) -> bool:
    """Whether a packet is the LAN's: it came in on an interface we answer
    on, and an mDNS packet (from port 5353) has the IP TTL 255 that no
    router forwards (§11). A legacy one-shot query, from another port,
    may have any TTL."""
    if index is not None and index not in lan:
        return False
    if source[1] == responder.MDNS_PORT and ttl is not None and ttl != 255:
        return False
    return True


def run(env: dict) -> int:
    path = status_path(env)
    try:
        base = configured_name(env)
    except ValueError:
        log.error("%s; not answering for any name", NAME_RULE)
        return idle(path, {"state": "invalid", "reason": NAME_RULE,
                           "setting": env.get("MDNS_NAME", "")})
    if base is None:
        log.info("MDNS_NAME=off: not answering for any name")
        return idle(path, {"state": "off"})
    if not wait_for_interface(env, path):
        return 0

    sock = net.MulticastSocket()
    interfaces = answering_interfaces(env)
    sock.sync(interfaces)
    r = responder.Responder(base, net.addresses(interfaces))
    own = net.own_addresses()
    now = time.monotonic()
    r.start(now)
    log.info("probing for %s", r.name)

    stop = {"now": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))
    signal.signal(signal.SIGINT, lambda *_: stop.update(now=True))
    by_index = {info["index"]: info["ipv4"] for info in interfaces.values()}
    next_refresh = now + REFRESH_SECONDS
    next_status = now
    last_state, last_name = r.state, r.name
    probe = selftest.SelfTest()
    exit_code = 0

    def send(out: list[responder.Outgoing], arrived: int | None = None) -> None:
        for o in out:
            if o.message.is_response and not o.message.answers:
                continue  # nothing to say: no address yet
            data = wire.build(o.message)
            if o.to is not None:
                sock.send_unicast(data, o.to)
            elif arrived in by_index:
                sock.send_multicast(data, by_index[arrived])
            else:
                for addr in by_index.values():
                    sock.send_multicast(data, addr)

    while not stop["now"]:
        now = time.monotonic()
        send(r.tick(now))
        if (r.state, r.name) != (last_state, last_name):
            if r.name != last_name and r.suffix > 1:
                log.warning("%s is taken by another host; trying %s", last_name, r.name)
            elif r.name != last_name:
                log.info("probing for %s again", r.name)
            elif r.state == "announced":
                log.info("answering for %s at %s", r.name, ", ".join(r.addresses) or "no address")
            elif r.state == "gave_up":
                log.error("every name up to %s is taken; trying %s.local again in %d s",
                          r.name, r.base, int(responder.GIVE_UP_RETRY))
            last_state, last_name = r.state, r.name
            next_status = now  # `smoking-pi url` reads the name held, now
        if now >= next_refresh:
            interfaces = answering_interfaces(env)
            sock.sync(interfaces)
            by_index = {info["index"]: info["ipv4"] for info in interfaces.values()}
            own = net.own_addresses()
            send(r.set_addresses(net.addresses(interfaces), now))
            next_refresh = now + REFRESH_SECONDS
        if r.state != "announced":
            probe.reset()
        elif by_index and probe.due(now):
            data = probe.query(now)
            for addr in by_index.values():
                sock.send_multicast(data, addr)
        probe.settle(now)
        if probe.should_rebuild():
            log.warning("own multicast query not heard %d times; joining the group again",
                        probe.misses)
            sock.close()
            sock = net.MulticastSocket()
            sock.sync(interfaces)
        if probe.give_up:
            log.error("own multicast query not heard %d times; exiting so Docker "
                      "restarts the responder", probe.misses)
            exit_code = 1
            break
        if now >= next_status:
            body = dict(r.status(), interfaces=sorted(interfaces), **probe.status())
            if probe.deaf:
                body.update(state="deaf", reason="the responder no longer hears multicast")
            write_status(path, body)
            next_status = now + STATUS_SECONDS
        due = r.next_due()
        timeout = 1.0 if due is None else max(0.0, min(1.0, due - now))
        ready, _, _ = select.select([sock], [], [], timeout)
        if not ready:
            continue
        for _ in range(BATCH):
            packet = sock.receive()
            if packet is None:
                break
            data, source, index, ttl = packet
            if not accept(source, index, ttl, by_index):
                continue
            try:
                msg = wire.parse(data)
            except wire.WireError:
                continue
            if source[0] in own and probe.observe(msg):
                continue
            send(r.handle(msg, source, own, time.monotonic()), arrived=index)

    send(r.goodbye())
    log.info("withdrew %s", r.name)
    return exit_code


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    return run(dict(os.environ))


if __name__ == "__main__":
    sys.exit(main())
