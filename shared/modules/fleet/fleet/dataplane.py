"""The node's data plane: one InfluxDB replication from the measurement
bucket to this node's bucket on the fleet store, through the forwarder.

What it sets up, on the node's own InfluxDB (fleet/nodeinflux.py), both named
``smoking-pi-fleet``:

* a **remote** whose URL is the forwarder in the agent's container
  (FORWARDER_URL), with the store's org id and this node's write token;
* a **replication** from INFLUX_BUCKET to the store's bucket id, with a
  queue of ``max_queue_bytes`` (the store descriptor's, else
  256 MiB) and ``dropNonRetryableData`` on: InfluxDB then drops a batch
  answered 400, which the forwarder sends only for points the lead's
  InfluxDB rejected as invalid (fleet/forwarder.py). Every other failure,
  401 and 404 included (spike 3g), stays queued and is retried.

Rules the spike (3b, 3e, 3g, 3k; docs/fleet-reference.md) forces:

* **Repoint in place.** A new store updates the remote and the replication
  (PATCH); the queue belongs to the replication and moves with it. Delete
  and create would discard it. The one exception: the local bucket itself
  changed (a re-created INFLUX_BUCKET), which an update cannot express.
* **Idempotent.** The objects are found by name; matching ones are left
  alone, so a restart costs two GETs. The write token cannot be read back
  (InfluxDB 2.9 shows it only at creation), so it is re-sent whenever the
  store is applied, never compared.
* **Stop means delete.** A revoked node retries 401/404 forever, several
  times a second, until its replication is gone: teardown deletes the
  replication, then the remote (InfluxDB refuses the reverse order).
  Deleting discards the queue, which is why ``fleet leave`` waits for it
  to drain first. The node's measurements are never touched.
* **A store on this same InfluxDB** (a lead that measures, holding its own
  data already) is "local": nothing is set up.
* **A full queue drops the newest points**, and InfluxDB says so only in
  its log. Without reading that log (a new privilege), the agent infers it:
  ``remaining`` within 2 % (at least 1 MiB) of the queue's limit counts as
  full (``queue_full_seen``). It can miss a queue that filled and drained
  between two looks, and it is exactly what the log line means otherwise.
"""

from __future__ import annotations

import logging
import unicodedata
from dataclasses import dataclass
from typing import Callable

from . import protocol, settings
from .nodeinflux import Influx, InfluxError, Replication
from .protocol import Secret

log = logging.getLogger("fleet")

FORWARDER_URL = f"http://fleet-agent:{settings.FORWARDER_PORT}"
#: ``remaining`` this close to the limit counts as a full queue.
FULL_MARGIN_MIN = 1 << 20
FULL_MARGIN_FRACTION = 50  # 2 %
MAX_ERROR_CHARS = 512
#: Queued data that has not moved for this long is a stall: shown in
#: `fleet status`, sent to the lead (ReplicationState.stalled_since), and
#: checked by the doctor. Ten minutes: two exporter cycles, longer than any
#: drain of a healthy queue, shorter than anyone would want to not know.
STALL_SECONDS = 600
#: A stall is reported only from a recent look: when InfluxDB has not
#: answered the agent for this long, nothing is said about its queue.
LOOK_FRESH_SECONDS = 180


@dataclass(frozen=True)
class Applied:
    """How applying a store ended: ``created``, ``updated``, ``unchanged``
    (everything already as asked) or ``local`` (the store is this InfluxDB)."""

    kind: str
    replication_id: str | None = None


def clean_error(text: str | None) -> str | None:
    """InfluxDB's latestErrorMessage as the protocol's ``text``: one line,
    no control or format character, at most 512 characters."""
    if not text:
        return None
    out = "".join(" " if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c
                  for c in text).strip()
    if len(out) > MAX_ERROR_CHARS:
        out = out[:MAX_ERROR_CHARS - 1] + "…"
    return out or None


def queue_full(remaining: int, limit: int) -> bool:
    if limit <= 0:
        return False
    return remaining >= limit - max(FULL_MARGIN_MIN, limit // FULL_MARGIN_FRACTION)


class DataPlane:
    def __init__(self, data: settings.DataSettings, influx: Influx,
                 clock: Callable[[], float]):
        self.data = data
        self.influx = influx
        self.clock = clock
        self.full_seen = False
        self.full_last_at: float | None = None
        #: When the queue last moved: it was empty, or smaller than at the
        #: look before. Queued data that has not moved for STALL_SECONDS is
        #: a stall (stalled_since), whatever InfluxDB's last answer says.
        self.progress_at: float | None = None
        self._last_remaining: int | None = None
        self._stall_said = False
        self.looked_at: float | None = None
        # A full queue stays reported until a heartbeat carrying it is
        # answered: heartbeats fail exactly when the queue fills.
        self._full_gen = 0
        self._sent_gen = -1
        self.last: Replication | None = None

    def queue_bytes(self, store: dict) -> int:
        size = store.get("max_queue_bytes")
        if isinstance(size, int) and not isinstance(size, bool) and size >= 1 << 20:
            return size
        return self.data.queue_bytes

    def is_local(self, store: dict) -> bool:
        return str(store.get("org_id")) == self.influx.org_id()

    def apply(self, store: dict, token: Secret) -> Applied:
        """Make the remote and the replication say ``store``. Raises
        InfluxError (nothing half-done is left that a retry cannot finish)."""
        if self.is_local(store):
            self.teardown()
            return Applied("local")
        org_id, bucket_id = str(store["org_id"]), str(store["bucket_id"])
        size = self.queue_bytes(store)
        kind = "unchanged"
        remote = self.influx.find_remote()
        if remote is None:
            remote = self.influx.create_remote(FORWARDER_URL, org_id, token)
            kind = "created"
        else:
            # Always: the token cannot be read back to compare.
            self.influx.update_remote(remote.id, FORWARDER_URL, org_id, token)
            if remote.remote_url != FORWARDER_URL or remote.remote_org_id != org_id:
                kind = "updated"
        rep = self.influx.find_replication()
        local_bucket = self.influx.bucket_id()
        if rep is not None and rep.local_bucket_id != local_bucket:
            log.warning("the fleet replication reads a bucket that is no longer INFLUX_BUCKET; "
                        "it is re-created (its queue, for the old bucket, is dropped)")
            self.influx.delete_replication(rep.id)
            rep = None
        if rep is None:
            rep = self.influx.create_replication(remote.id, bucket_id, size)
            kind = "created"
        elif (rep.remote_id, rep.remote_bucket_id, rep.max_queue_bytes,
              rep.drop_non_retryable) != (remote.id, bucket_id, size, True):
            self.influx.update_replication(rep.id, remote.id, bucket_id, size)
            kind = "updated" if kind == "unchanged" else kind
        return Applied(kind, rep.id)

    def present(self) -> bool:
        """Whether a replication of ours exists. Raises InfluxError."""
        return self.influx.find_replication() is not None

    def teardown(self) -> bool:
        """Delete the replication, then the remote. True when nothing of
        ours is left; raises InfluxError when InfluxDB cannot be asked."""
        rep = self.influx.find_replication()
        if rep is not None:
            self.influx.delete_replication(rep.id)
            log.info("fleet replication deleted (its queue with it)")
        remote = self.influx.find_remote()
        if remote is not None:
            self.influx.delete_remote(remote.id)
            log.info("fleet remote deleted")
        self.last = None
        return True

    def look(self) -> Replication | None:
        """Read the replication now; note a full queue and whether the queue
        moves. Raises InfluxError."""
        rep = self.influx.find_replication()
        self.last = rep
        now = self.clock()
        self.looked_at = now
        if rep is None or not rep.remaining_known:
            self.progress_at, self._last_remaining = None, None
        else:
            # Moved: empty, smaller than at the look before, or data that
            # just arrived in an empty queue (its wait starts now).
            moved = (rep.remaining_bytes == 0 or not self._last_remaining
                     or rep.remaining_bytes < self._last_remaining)
            if moved or self.progress_at is None:
                self.progress_at = now
            self._last_remaining = rep.remaining_bytes
            stalled = self.stalled_since() is not None
            said, self._stall_said = self._stall_said, stalled
            if stalled and not said:
                log.warning("the fleet replication has not delivered anything for %d min "
                            "while %d bytes wait (InfluxDB's last answer %s): the lead's copy "
                            "is behind; see 'smoking-pi fleet status'",
                            int((now - (self.progress_at or now)) // 60),
                            rep.remaining_bytes, rep.latest_response_code)
        if rep is not None and queue_full(rep.remaining_bytes, rep.max_queue_bytes):
            if not self.full_seen:
                log.warning("the fleet replication queue is full (%d of %d bytes): InfluxDB "
                            "drops the newest points until the store is reachable again",
                            rep.remaining_bytes, rep.max_queue_bytes)
            self.full_seen = True
            self.full_last_at = self.clock()
            self._full_gen += 1
        return rep

    def stalled_since(self) -> float | None:
        """When the queue stopped moving, if data has waited without moving
        for STALL_SECONDS; else None."""
        now = self.clock()
        if (self.progress_at is None or not self._last_remaining
                or now - self.progress_at < STALL_SECONDS):
            return None
        if self.looked_at is None or now - self.looked_at > LOOK_FRESH_SECONDS:
            return None  # not observed lately (InfluxDB away): nothing to say
        return self.progress_at

    def acknowledged(self) -> None:
        """A heartbeat built by :meth:`state` was answered: what it said
        about a full queue reached the lead, unless the queue was seen full
        again since."""
        if self._sent_gen == self._full_gen:
            self.full_seen = False

    def state(self, store_id: str, rep: Replication) -> protocol.ReplicationState:
        """The heartbeat's ReplicationState. ``queue_full_seen`` stays set
        until :meth:`acknowledged`."""
        seen, at = self.full_seen, self.full_last_at
        self._sent_gen = self._full_gen
        return protocol.ReplicationState(
            store_id=store_id, remaining_bytes=min(rep.remaining_bytes, 2**53),
            latest_response_code=rep.latest_response_code if rep.latest_response_code <= 599
            else 0,
            latest_error=clean_error(rep.latest_error), queue_full_seen=seen,
            queue_full_last_at=_iso(at) if (seen and at is not None) else None,
            max_queue_bytes=min(rep.max_queue_bytes, 2**53),
            stalled_since=_iso(self.stalled_since()) if self.stalled_since() else None)


def _iso(ts: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


__all__ = ["DataPlane", "Applied", "FORWARDER_URL", "InfluxError", "clean_error",
           "queue_full"]
