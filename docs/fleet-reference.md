# Fleet reference

How Fleet works inside: the identities, enrollment and certificates, the
reports and directives, the data path from a node's InfluxDB to the lead's,
the store endpoint and its refusals, the lead's node directory and how its
dashboards are generated, and the protocol itself. For what to run and what
you will see, read the [Fleet guide](fleet.md) first; this page assumes it.

Terms, as in the guide: a **node** (a probe) is one Pro installation in a
fleet; the **lead** is the installation the nodes report to; the **store**
is where the lead keeps the nodes' data (its own InfluxDB); a **join
string** is the one-time code `smoking-pi fleet token` prints.

## The services

| Service | Profile | Turn on | What it is |
| --- | --- | --- | --- |
| `fleet-agent` | `fleet` | `smoking-pi fleet join` (or `smoking-pi enable fleet`) | The node agent: this host reports to a lead, and its forwarder passes the data on. |
| `fleet-lead` | `fleet-lead` | `smoking-pi fleet init` (or `smoking-pi enable fleet-lead`) | The lead: its CA, node registry, HTTPS endpoints (port `FLEET_LEAD_PORT`, published on every interface) and the store the nodes' data lands in. |

Both run the same image (`fleet`, built from `shared/modules/fleet/`), with
no capability, a read-only root filesystem and one volume each
(`fleet-agent-state`, `fleet-lead-state`). `python -m fleet.agent` and
`python -m fleet.lead` are their entry points; the commands run
`python -m fleet.admin`, `fleet.join` and `fleet.leave` in the same image
(`compose exec`, or `compose run` when the service is not running), because
that is where the volumes and `cryptography` are. The host needs no Python
package.

Besides the `FLEET_*` settings ([the guide's table](fleet.md#settings)),
both services read the stack's own InfluxDB settings (`TSDB_TYPE`,
`INFLUX_TOKEN`, `INFLUX_ORG`, `INFLUX_BUCKET`), passed to them by the
compose file; there is nothing to set for them.

## Three topologies

Which one is a matter of configuration, not of a different install:

1. **A dedicated lead** that does not measure: a Pro installation with the
   role `lead` (`smoking-pi role lead`, [the guide](fleet.md#a-dedicated-lead)),
   which runs `influxdb`, `grafana`, `fleet-lead` and `mdns` only, with
   `FLEET_LEAD_MODE=dedicated`. Every other installation runs
   `fleet-agent`. See [The lead role](#the-lead-role) below.
2. **A measuring node that holds the lead role**: one installation runs both
   services (`FLEET_LEAD_MODE=node`, the default) and is a node of its own
   fleet. The role can move to another node by command (later).
3. **A lead elected among candidate nodes** (later, with etcd): needs at
   least three candidates that reach each other directly.

This release lets you choose 1 or 2 (`smoking-pi role lead` for 1;
`FLEET_LEAD_MODE=node`, the default, for 2). The protocol already serves 3: the lead mode travels as an open
value, agents never assume a single lead (they hold a list of lead endpoints,
follow the current one, and take a newer list from any lead), and the lead
tells each node where to replicate, so the store can move with the role.

### The lead role

A host's role is `SMOKING_PI_ROLE` in its env file: `all` (the default, and
every install before roles existed), `lead` or `probe` ([The light probe
role](#the-light-probe-role)). Only `smoking-pi role`
writes it (`cli/lib/role.sh`). The role is not a set of Compose profiles:
it is one more compose file. With the role `lead`, the command adds
`editions/pro/docker-compose.role-lead.yml` after the base file (and the
ClickHouse overlay, which a lead never has) and before the Fleet views'
overlay and packaged mode's override. With `all` that file is never read,
so the stack renders from `docker-compose.yml` exactly as before.

The overlay gives every measuring service a profile nothing enables,
`profiles: !override [role-lead-excluded]`: `smokeping`, `netmeter`,
`pathmeter`, `inference`, `dns-observer`, `config-manager`, `postgres`,
`web-admin`, `mcp-server`, `alerter` and `fleet-agent`. `!override`
matters: Compose merges profile lists across files, and a `pathmeter`
still in `COMPOSE_PROFILES` would otherwise start the path meter. What is
left is `influxdb`, `grafana`, `fleet-lead` and `mdns`, whatever
`COMPOSE_PROFILES` says (CI renders it with every profile on and checks
exactly that). Volumes are untouched: a converted host keeps its data, and
`role all` brings the services back over it. `role lead` gives the lead
service its own InfluxDB credential as `enable fleet-lead` does; on a
dedicated lead that credential reaches no measurements of this host's own
(only those a converted host kept from before), which is the residual risk
[Who holds which credential](#who-holds-which-credential) states for a lead
that measures. Why not new `measure`/`view`
profiles in the base file: an existing `COMPOSE_PROFILES` would lack them,
and the first `up` after an upgrade would stop measuring.

The overlay also sets `SMOKING_PI_ROLE=lead` and Grafana's home dashboard
(`dashboards-fleet/Fleet/fleet_nodes.json`) on the `grafana` service. The
entrypoint, building its provisioning tree for the Fleet views as on any
lead ([The lead's views, inside](#the-leads-views-inside)), then leaves out
the local dashboards' provider and keeps only the InfluxDB datasource: it
copies `influxdb.yaml` without its `type: postgres` item, since there is no
PostgreSQL on the host, and adds a `deleteDatasources` entry for it by
name. A host that was provisioned before it became a lead needs that:
Grafana keeps a datasource that is only dropped from the file. On a fresh
Grafana the deletion is a no-op.

Grafana drops the dashboards of a provider that is gone, and keeps their
folders. On every start of a lead (when the admin password is set), the
entrypoint starts a background job that waits for Grafana's API and
deletes each local dashboards' folder (one per directory of
`provisioning/dashboards`) once it is empty: no dashboard, no subfolder,
and Grafana itself refuses a folder with alert rules or library panels.
It looks again every 10 seconds, 30 times, and logs a folder it keeps
(`smoking-pi logs grafana`). It matches folders by title, so an empty folder of
your own that has the same title as a local one (`Network`, `Targets`…) is
removed too; a folder with anything in it never is. Without the admin
password or `curl` the job does not start, and the log says so. It lives in Grafana rather than in `role
lead`, so a converted host heals whatever the order of the command and
the image, and at every restart. `role all` provisions the datasource,
the dashboards and their folders again.

`role lead` refuses a host on ClickHouse (no fleet store), a host whose
DNS observer is on (the house's DNS may go through it), and a host that
has measured unless `--stop-measuring` is given. "Has measured" is the
existence of the SmokePing data volume (`<project>_smokeping-data`),
which Compose creates the first time SmokePing starts; when Docker cannot
answer, the command refuses too. `smoking-pi doctor` passes the role to
the doctor (`SMOKING_PI_ROLE` in its environment; by hand it reads the env
file), which skips the live checks of absent services with the reason and
checks the Fleet tree only against Grafana.

### The light probe role

`SMOKING_PI_ROLE=probe` ([the guide](fleet.md#a-light-probe)) adds
`editions/pro/docker-compose.role-probe.yml` after the base file and
before the Fleet views' overlay and packaged mode's override, as the lead
role does. It gives `grafana`, `mcp-server` and `inference` the profile
`role-probe-excluded`, with `!override` for the same reason as on a lead,
and sets three variables on `alerter` and `web-admin`: `SMOKING_PI_ROLE`,
`FLEET_NODE_ID` and `FLEET_LEAD_GRAFANA_URL`. Nothing else differs; CI
renders the stack with every profile on and checks that exactly those
three services are gone and every other one is identical but for those
three variables. With `all` or `lead` the file is never read.

`role probe` refuses, changing nothing, unless all of these hold:
`COMPOSE_PROFILES` has `influxdb` and `fleet` and neither `clickhouse` nor
`fleet-lead` (a standby has `fleet-lead` too); `SMOKING_PI_ROLE` is `all`
(a dedicated lead goes back to `all` first, and a light probe becomes a
lead only through `all`); neither `OPENCLAW_PUSH` nor `OPENCLAW_WEEKLY` is
`agent`; and the agent's own status (`python -m fleet.status` in the
`fleet-agent` container) says `enrolled`, with a data plane that is
capable and has a route. It then takes `mcp` and `inference` out of
`COMPOSE_PROFILES`, so `role all` does not bring them back unasked.

**Links.** `common/links.py` reads the three variables. On a light probe,
`grafana_url` maps the local dashboards that have a per-node twin in the
Fleet folder (`smoking-pi-overview-v1`, `connectivity-quality-v1`,
`target-detail-v1`) to `fleet-node-overview-v1`,
`fleet-node-connectivity-quality-v1` and `fleet-node-target-detail-v1` on
`FLEET_LEAD_GRAFANA_URL`, with `var-node=node-<FLEET_NODE_ID>` (the node's
bucket name, which is what the views' **Node** variable holds) and the
target's base name; any other dashboard gets no link. Without
`FLEET_LEAD_GRAFANA_URL`, or without a valid node id, every Grafana link is
left out, as a link to a host that has no Grafana would be broken. The
setting is written only by `smoking-pi links --lead-grafana URL|off` (or
`role probe --lead-grafana URL`), which takes an `http(s)` URL with a host
and no credentials, query or fragment, and refuses loopback (the readers
run in containers). The quick tunnels publish SmokePing and the web admin
only.

**Doctor.** On a light probe the static checks are unchanged (the compose
files are the same files). `doctor --live` reports `dashboard-queries-run`
as absent by design, and runs `light-probe`: OK with where the dashboards
are; a warning when a Grafana container is running, when the agent is not
running or its status cannot be read, or when its last heartbeat to the
lead is more than six hours old.

**Volumes.** `backup` and `purge` include the volumes of the services a
role leaves out when Docker has them, and `restore` puts back every volume
a backup holds, so Grafana's kept volume (on a light probe) and the
measuring volumes a converted lead kept travel with the host.

## Identity

| Id | Created by | Where it lives |
| --- | --- | --- |
| `node_id` | `smoking-pi`, once per installation (a random UUID) | `FLEET_NODE_ID` in the env file |
| node name | you: `smoking-pi config set FLEET_NODE_NAME "Kitchen Pi"` | the env file |
| site name | you: `smoking-pi config set FLEET_SITE_NAME Home` | the env file |
| `site_id` | the lead, when the node enrolls | the agent's volume |
| `fleet_id` | the lead, when the fleet is created | the lead's volume; the join string |
| `instance_id` | the agent, at every start (never stored) | memory only |

The node id is in the env file because that is the one file every path
keeps: upgrades never rewrite it, `smoking-pi backup` copies it, `restore`
puts it back, and the command can read it with every service off.
`smoking-pi config set FLEET_NODE_ID` is refused: the id is created once and
never set. Names may change at any time; the lead shows the current ones.

Measurements are **not** tagged with any of these ids. A node's data lands in
its own bucket on the lead's store (`node-<node_id>`), which is the
attribution; nothing local changes, and no dashboard or exporter does.

### Two installations, one node id

Restoring a backup onto a second machine while the first keeps running gives
two installations the same node id, and the same key and certificate if the
agent's volume came along. Nothing cryptographic tells them apart, so the
protocol does it with the **instance id**:

- Each agent process makes a random `instance_id` when it starts and sends it
  with every request. It is never written to disk, so a backup cannot carry
  it.
- The lead remembers, per node, the instance it is talking to and the ones it
  saw replaced. A restart (or a restore onto a new card while the old one is
  gone) is a new instance that replaces the old one: accepted.
- A replaced instance that speaks again means two copies are alive. The lead
  answers `duplicate_node` (409) to **every** instance of that node from then
  on and marks the node as in conflict; the agents stop sending and stop
  replicating, and say so in `fleet status`. It is not guessed which copy is
  the original: a person resolves it by revoking the node and joining the
  installation to keep (the other needs a new node id first).
- Enrolling a node id the lead already has (a clone joining with a fresh
  token) is refused with `node_exists`.

The opposite mismatch is caught on the node itself. The agent's enrollment
file records the node id it was enrolled under; if `FLEET_NODE_ID` says
something else (an older env file restored beside a newer agent volume, or
the reverse), the agent reports `identity_mismatch` and sends nothing, and
`fleet status` shows it. An enrollment file that cannot be read or is not
what it should be is `state_corrupt`: never treated as "not enrolled", so
the agent will not enroll over it. Both wait for a person.

What it does not catch: two copies of which only one ever talks to the lead.
That one is simply the node.

## Enrollment and certificates

### The trust model

- **Private CA, offline root plus one intermediate per lead.** Nodes trust
  only the root, which never changes when the lead does; each lead signs with
  its own intermediate, so every message that carries a certificate carries a
  chain (leaf, then intermediate), and the node stores and presents that
  chain.
- **Joining** takes a join string, `spfleet1_…`: the fleet id, the lead URLs,
  a single-use token that expires in minutes, and the SHA-256 of the root
  certificate. The node fetches the root, refuses it unless the fingerprint
  matches, and from then on trusts nothing else. It generates its P-256 key
  locally (the key never leaves the node), sends a certificate request with
  the token, and receives a 90-day client certificate for its node id.
- **Every certificate the sender or the node presents travels as a chain**
  (leaf, then intermediate). The exceptions are trust anchors, which are
  single certificates: the fleet root a node pins (`root_pem`) and the
  anchor of the store's TLS (`ca_pem`).
- **Every later request is mutual TLS.** Renewal uses the current
  certificate; revocation is a flag in the lead's registry, checked on every
  request (no CRL), and a revoked node is told to stop.
- **The agent always opens the connection** (outbound HTTPS), so a node
  behind NAT needs nothing opened. The lead never changes a node's
  configuration or triggers an upgrade: version 1 is read-only toward nodes.
- **Data plane**: InfluxDB replication, forwarded by the node's agent to the
  lead's one HTTPS port over the same mutual TLS as the control plane. The
  lead accepts a write only from an active node's certificate and only for
  that node's bucket, then InfluxDB checks the node's write-only token,
  scoped to that bucket. Revoking a node closes its writes at once (the
  certificate) and deletes its token.

### What `fleet join` does

1. The command checks this installation has a node id and is not in a fleet
   already (joining twice, or over a corrupt or revoked enrollment, is
   refused: `fleet leave` first).
2. It runs the enrollment **in the fleet image** (`docker compose run` of the
   `fleet-agent` service, the join string on its stdin): that is where the
   key is made and kept, in the agent's volume as the agent's user, and the
   host needs no Python package. The token is held in memory, sent once, and
   never written, logged or printed.
3. The enrollment fetches `/fleet/root` from the leads in order, and refuses,
   **before sending anything**, a root whose SHA-256 is not the join
   string's. From then on that root is the only certificate it trusts (never
   the system's store).
4. It generates the P-256 key, sends a certificate request with the token,
   and checks the answer: the same fleet and node id, a chain that leads to
   the pinned root, a certificate for this key and this node id.
5. It writes the root, key (0600), chain and enrollment, the enrollment
   last. Then the command records the lead list in `FLEET_LEAD_URLS` and turns
   the agent on (`enable fleet`). On a Pi that runs a lead service (the
   `fleet-lead` profile: an active lead's `fleet join --self`, a standby
   that is also a probe), or has one turned off with its state volume kept,
   it leaves `FLEET_LEAD_URLS` as it is: there the
   setting is that lead's own addresses, read at each lead start, and the
   agent needs none of it (it follows the list in its enrollment, the
   setting only last). `fleet leave` keeps it there for the same reason.

### How the lead checks each request

- **TLS.** The lead serves HTTPS with its own certificate, issued by its
  intermediate for the hosts of `FLEET_LEAD_URLS` and sent with the
  intermediate; it re-issues it, with a new key, 30 days before it expires
  or when the URLs change. Client certificates are verified in the
  handshake against the **root**, so a certificate from any of the fleet's
  intermediates is accepted; enrollment is the one route that needs none.
- **Every request is looked up.** On heartbeat, renew and leave the lead
  finds the client certificate by its SHA-256 in the registry: one it did
  not issue, one for another node id than the request's, an expired one or
  a revoked one is refused (`unauthenticated`, or for a revoked node a
  `revoked` directive / error). Revoking a node revokes every certificate it
  ever held, so a node that joins again does not bring its old ones back.
- **Join tokens** are 256 random bits, stored as SHA-256 only, single-use,
  and consumed in the same transaction that issues the certificate. A
  request with a valid token and a bad certificate request is refused
  without spending the token. The token is always looked up first, so **a
  valid token always enrolls**, whatever else came from anywhere. Only
  invalid ones are throttled: from the fifth invalid token one address sent
  within 15 minutes, its invalid tokens are answered `rate_limited` (with
  `retry_after`) instead of `token_invalid`, and the lead logs one line
  saying so. Nothing locks enrollment out: behind Docker's port publishing
  every client may appear as one address, and a lockout would let anyone
  who can reach the port keep real nodes out. The tokens' size is what
  makes guessing hopeless.
- **Certificate requests** must be P-256, with a signature that verifies
  (proof the node holds the key), and must not name another node (a CN
  `node-…` or a node URN for a different id). The lead writes the subject
  itself. A renewal must be for a new key.
- **Errors** are the protocol's `ErrorResponse`: a fixed sentence per code
  and an `error_id`; what went wrong is in the lead's log under that id,
  never in the answer.

### Renewal

The node's certificate lives 90 days. From two thirds of its life on
(60 days) the agent renews it: a **new key**, made on the node, a request
over mTLS with the current certificate, and the answer checked like the
first one. The new key and certificate replace the old pair only once both
are written, each write and rename synced to the SD card with its directory
(a power cut mid-swap is finished at the next start, whichever rename the
card kept); until then the old pair stays in use, and a renewal that fails
is retried every 15 minutes, which leaves a month of margin.

### The root key and a second lead

The guide's [The root key](fleet.md#the-root-key) says how to take the root key offline. In detail:

The command refuses a RAM-backed place (`/tmp`, `/dev/shm`, `/run`, any
tmpfs), writes the key to the file (mode 0600), flushes the file and its
directory to the disk, has the lead check that the copy is its root key, and
only then deletes it from the lead. The serving lead never loads the root
key, so once the file is gone no process on the lead holds it, not even in
memory. Keep the file offline (a USB stick in a drawer, a password
manager): it is the only copy. The lead keeps working without it: its
intermediate signs every node certificate. `smoking-pi fleet ca
restore-root FILE` puts it back, after checking it is the same key; a file
that is not the root key changes nothing either way.

**To a password manager** the same is split in two, so the key needs no
file on the lead ([The root key](fleet.md#the-root-key) has the 1Password
lines). `fleet ca export-root` writes the key to stdout (`fleet.admin ca
export-root-key`, stdin `/dev/null`) and deletes nothing. It refuses when
its own stdout is a terminal (on the lead's screen or under `ssh -t`, where
a pty would turn `\n` into `\r\n` and a sudo prompt could join the stream);
over `ssh lead '…'` without `-t` its stdout is a pipe whatever the person's
is, so a forgotten `| <store>` is not caught there (the guide says so). It
also refuses when the lead service is not running: `fleet_admin` would fall
back to `compose run --rm`, and that container's stdout is its log, which
the json-file driver writes to the disk until the container is removed;
`compose exec` output is not logged. `fleet ca remove-root -` reads the
stored copy on stdin into a shell variable local to the command (never a
file, an argument or the environment: an inherited exported `FLEET_KEY` is
un-exported first, since a bash `local` keeps the export flag), refuses a
terminal, an empty stdin and 16 KiB or more (as `fleet.admin` refuses more
than 16 KiB rather than cutting it), and pipes it to `fleet.admin ca
remove-root-key`. That deletes the lead's key only when the copy (a) is the
root's private key (`pki.root_key_matches`) and (b) is the lead's key file
byte for byte once line ends and blank space around it are set aside
(`admin._same_copy`). (b) is the new part: a copy with a login banner before
the key still loads as the key, but it is not what left the lead, so it is
refused as the only copy. `fleet ca restore-root -` and `fleet lead approve
NAME --root-key - --confirm LEAD_ID:KEY_SHA256` read the key the same way;
`restore-root-key` writes the key alone (`pki.key_pem` of what loaded),
whatever text came around it. `--root-key -` is read before the first
`fleet.admin` call, which gets `/dev/null` as stdin: `docker compose exec
-T` forwards stdin, and the call that only shows the request would
otherwise swallow the key. It takes `--confirm`, not `--yes`: the typed
confirmation would read the stdin the key took, and `--yes` would sign
whatever this run finds under NAME. `--confirm` is what the person
compared in an earlier look (which prints it); the command signs only if
this run's lookup shows the same id and key SHA-256, and `fleet.admin`
checks it once more as it signs.

**A second lead** is built as a standby ([A standby lead](#a-standby-lead)):
the new lead creates its own intermediate key and a request for it, a
person approves it on the active lead where the root signs it
(`pki.sign_intermediate`), and the standby joins the roster (a new epoch,
which pins its intermediate on every node) and copies the registry.
**Moving the role** is not built: the standby would become the active lead
with one more epoch; nodes keep trusting the same root, their certificates
from the old lead stay valid until they renew, and the new lead asks them
to renew from its own intermediate (`renew_now` for a certificate another
intermediate issued).

## The lead roster and the epoch

The lead list a node holds (`LeadEndpoints`) is versioned by its `epoch`,
and a node replaces its copy only with a higher one. Until v2.58.0 each
lead counted its epoch in its own registry. A fleet with more than one lead
needs **one order for the whole fleet**, so the epoch now lives in the
fleet's identity, `lead/fleet.json` (`fleet/roster.py`), beside the
**roster** of the fleet's leads. A fleet that never adds a second lead has a
roster of one, itself, and behaves exactly as before.

What `fleet.json` holds now, besides the fleet's id, name and this lead's
id (none of it secret; mode 0644 as before):

| Key | What |
| --- | --- |
| `leads` | The roster: each lead's `lead_id`, `role` (`active`, `standby` or `retired`), `urls` and `intermediate_sha256` (the SHA-256 of its intermediate certificate). Exactly one is `active`. |
| `lead_list` | The lead list as last published, epoch included. |
| `superseded` | Present only on a lead that was replaced (below): when, which lead, at which epoch, reported by which node. |

**What the list carries.** The active lead's URLs first, then each
standby's; `lead_id`, the active lead's id; and `lead_intermediates`, the
intermediates of the active lead and of every standby (never a retired
lead's). Both fields are optional in the protocol, so an agent of
v2.56.0–v2.58.0 ignores them.

**When the epoch moves.** Only the active lead publishes, and only when the
list's content changes: its URLs (`FLEET_LEAD_URLS`), the lead mode, or the
roster. It starts from the higher of `fleet.json`'s epoch and the registry's
(so it never goes below a number a node may hold), and adds one. The
registry keeps a copy of the epoch in its old form, so a lead taken back to
v2.58.0 or older carries on from the same number. A restart with nothing
changed publishes the same epoch and writes nothing.

**The first start after the upgrade** moves the epoch from the registry to
`fleet.json` in one atomic write (a crash before it leaves the old file and
the next start does it again; a crash after it finds the job done). It keeps
the number the nodes hold, N, and publishes the list once more at **N + 1**,
because the list now carries `lead_id` and `lead_intermediates`. Every node
receives it once, at its next heartbeat, as an ordinary `lead_endpoints`
directive, and from then on pins the lead's intermediate. A node that was
offline gets it whenever it comes back: the lead's URLs are unchanged, and
it holds no pins yet, so nothing can keep it out. The lead logs the move
("lead list epoch moved from the registry to fleet.json").

**Pinning.** A node whose list has `lead_intermediates` talks only to a lead
whose verified TLS chain carries one of them as an intermediate: the
control routes and the store writes alike (`transport.check_pins`, after
the handshake and before anything is sent). Only intermediates match: the
leaf and the root at the chain's end never do, so a root listed by mistake
pins nothing. `fleet status` on the probe names a lead refused this way. Any other lead whose chain reaches the fleet root (a
retired lead, one the fleet does not list) fails as `not_pinned`, and the
node tries the next lead. A list without the field (from an older lead)
pins nothing: the node trusts any lead of its fleet's root, as before. The
consequence for the future: a lead's intermediate must be in the list
before the lead uses it; replacing a lead's intermediate (not built) will
have to announce the new one first.

**A lead that does not serve** (a standby, a retired lead, a lead missing
from its own roster, or a superseded one) still answers `GET /fleet/root`.
Every other route is refused:

| Route | Answer | What a node of any version does |
| --- | --- | --- |
| enroll, heartbeat, renew, leave | `not_current_lead` (421), with the lead list when the client presented a certificate the handshake verified (without one, the refusal only: the leads' addresses are not for anyone who reaches the port) | tries the next lead in its order, and takes the list if its epoch is higher (`not_current_lead` → `next_lead` since v2.56.0) |
| the store route | `unavailable` (503, `Retry-After: 60`, `X-Fleet-Refused`) | holds the write queued: the forwarder answers its InfluxDB 429 with the same `Retry-After`, the path measured on the staging Pi ([What happens to a write the lead does not take](#what-happens-to-a-write-the-lead-does-not-take)) |

The store route answers 503, not 421, on purpose. A forwarder since v2.56.0
holds every lead refusal it does not pass on as a 429, so a 421 would be
held too; but only the 503 path has been measured end to end, and what
InfluxDB's replication would do with a raw 421 has not been tried on a
live InfluxDB.

**A node ahead of its lead.** Each heartbeat says which epoch the node holds
and, from this release on, whose list it is (`HeartbeatRequest.lead_id`).
When the epoch is above the lead's own:

| The node's list is | The lead |
| --- | --- |
| this lead's own (`lead_id` is its id): an older copy of this lead, say a backup restored here | publishes its list again at the node's epoch + 1, and sends it: the node takes this lead's current list. Only up to 64 epochs ahead (`CATCH_UP_MAX`: a restored backup is behind by the few list changes made since), never into the last 2²⁰ of the range, and at most once in 10 minutes (`CATCH_UP_EVERY`: one catch-up is all a restored lead needs, and a probe repeating a claim would otherwise move the epoch and hand every probe a new list at each heartbeat). A larger claim is ignored, logged once per node and claimed epoch, counted, and recorded with its time, node and epoch (`catch_up_refused`, `catch_up_refused_last`; the doctor warns for a day after the last one), because the epoch is never lowered and a hostile or broken probe could otherwise spend its whole range. A lead restored from a backup older than that is brought up by a person: `smoking-pi fleet lead catch-up` (with the lead's service stopped, it publishes one above the highest `lead_epoch` an active probe reported, counting a probe that reported another lead's list at this lead's own epoch, so it also lifts the probes of a lead this one replaced or removed; [the guide](fleet.md#a-lead-restored-from-an-older-backup)). Never on a lead while another lead still serves: run on two serving leads in turn, it raises the epoch by hand without end ([Two leads serve](fleet.md#two-leads-serve)). `fleet.json` is written first: a disk error leaves the lead publishing what it kept |
| another lead's of this fleet's roster | **was replaced**: it records `superseded` in `fleet.json`, answers that heartbeat and every later request as a lead that does not serve, and stays so across restarts, publishing nothing. The doctor fails on it. It fails closed: when the record cannot be written it stops serving all the same and says so (`saved: false`, a critical log line, the doctor's failure); after a restart it would serve again only until the next heartbeat of a probe holding the newer list, and a `fleet.json` it cannot read keeps it from serving at all |
| unknown: an agent of v2.58.0 or older (no `lead_id`), or a lead the roster does not list | changes nothing, as before; logs it once per node and epoch, and counts the node (`nodes_ahead` in its status; the doctor warns) |

**A node beside its lead.** A node can also hold a list at the lead's very
epoch that is not the lead's: its `lead_id` (the lead `current` belongs to,
which every lead list names) is another lead's. It happens after `fleet lead
promote --old-lead-gone`: the new lead mints its copy's epoch + 1, and the
old lead may have published its own list at that same epoch after the copy
(a rename, a standby made or removed). A node takes only a higher epoch, so
on its own it would keep the old lead's list, with the old lead as its first
address, until the new lead's next list change. The serving lead compares
the `lead_id` the node reports at its own epoch:

| The node's list at this lead's epoch is | The lead |
| --- | --- |
| this lead's own, or one without `lead_id` (an agent of v2.58.0 or older) | nothing: the same list |
| the lead this one took the role from **without it** (`fleet.json` `unplanned.from_lead_id`, written by `--old-lead-gone`, kept across restarts; that lead is retired in this roster) | publishes its own list at the next epoch (`roster.catch_up`, the same limits: at most once in 10 minutes, never into the last 2²⁰ of the range) and sends it in that heartbeat's answer: the node takes it. The other nodes holding the old list take the new epoch at their next heartbeat, as below it now; one divergence moves the epoch once |
| any other lead's: a standby here, another retired lead, a removed or an unknown one | changes nothing, logs it once per node, epoch and lead, and counts the node (`nodes_other_list` in its status, the `lead list:` line of `fleet status`; the doctor warns) |

What this bounds: two leads that both serve, each publishing one above the
other's list in turn for as long as probes reach both. Both can serve at
once when the role was taken without the old lead while it was not really
gone: a lead that still believes it leads lists the new one as a standby,
so it never moves; and after takeovers that leave each listing the other
retired (a planned move X → Y, then X back by `--old-lead-gone`; or
`--old-lead-gone` both ways), each may hold an `unplanned` record, even
one naming the other. The record narrows who may move (only the lead
named in it, never any retired lead: `handover_from` names the other on
both sides after a planned move); the bound is its **budget**: at most 3
moves above that lead's lists per takeover (`MOVES_ABOVE_MAX`), counted in
`unplanned.moves_above` and written to `fleet.json` with the epoch each
move publishes, so a restart does not renew it. A lead that is really gone
published a fixed few lists after the copy: one move gets above the one
most probes hold, a second above a later one another probe holds, the
third leaves room. For the same reason a move is made only for a list at
most 8 above this lead's (`RETIRED_AHEAD_MAX`): a claim further above is
refused like a restored backup's far claim (counted, recorded with whose
list it was, the doctor warns), spends nothing, and is not taken for two
leads; `fleet lead catch-up` goes above it when a person knows better.
Past the budget the lead only counts and records `replaced_publishing`,
with the probes that reported it: `fleet status` says `TWO LEADS:`, and
the doctor fails for a day after the last such report (in memory: a
restart of the lead clears it until the next report; when each lead keeps
its own probes, nothing reports it, and the lasting sign is the old lead's
unconfirmed step-down; when both leads run this release and know their
terms, the lead whose term began earlier steps down by itself: "Two
leads that each list the other retired" below). That is two leads
serving, or one probe repeating a claim (a probe can spend the budget in
30 minutes on a healthy fleet): [Two leads serve](fleet.md#two-leads-serve)
says how to tell and what to do. Only the lead that receives such reports
says so. A new budget comes only with a new record: a lead that holds one
answers a second `--old-lead-gone` with `already`; it gets a new record
when it lost the role (stepped down, handed over) and takes it again
without the old lead. The same rule and budget apply to a node *ahead* of
the lead ("Catching up instead of stepping down" below); before this
release a retired lead of any kind counted there, without a budget, and
two such leads raised the epoch in turn whenever probes reached both.

The record goes from lead to lead only with that lead: a planned move
B → C after B took the role from A without it gives C no record for A. A
probe that still holds one of A's lists above C's (it was off through both
moves) is then only counted on C: `fleet status` says "N probe(s) hold a
newer one", the doctor warns, and `sudo smoking-pi fleet lead catch-up` on
C publishes above it ([A lead restored from an older
backup](fleet.md#a-lead-restored-from-an-older-backup) shows the command).
Until then that probe sends to A's addresses first and to C when A does not
answer. The record also stays on a lead through planned moves away and
back: it still tells that lead which old lead's step-down and revocation
reports to wait for, and the budget bounds what it allows.

Only a lead that serves gets here: a lead that does not (retired, a standby,
removed, superseded) answers the heartbeat 421 before reading it, so a
returning old lead never moves the epoch this way. A node cannot make a lead
move by replaying a heartbeat: heartbeats come over mutual TLS with the
node's own certificate, and once the lead is at the next epoch, the same
report is below it. A broken or hostile node repeating the claim moves it at
most once in 10 minutes (six an hour, of a range of 2⁵³), and only while it
holds the list of the lead this one took the role from; that limit is its
own, apart from the catch-up of a lead restored from a backup, so one never
holds back the other. Both limits are kept in memory: a restart allows one
more move each, no more. The lead cannot
check that such a list existed, since a node reports only its epoch and
`lead_id`; the rate limit is the bound.

Only a node can tell a lead it was replaced, and only by naming a lead of
the roster: a lead never trusts an epoch alone (a buggy or hostile node could
send any number), and it never sends the other leads' ids to nodes. Today
no fleet has a second lead in its roster, so no lead can be superseded yet;
the commands that add or move a lead will also be the way back from it.

**Compatibility, both ways:**

| | Lead of v2.56.0–v2.58.0 | Lead of this release |
| --- | --- | --- |
| **Agent of v2.56.0–v2.58.0** | as before | takes the pinned list once (N + 1) and ignores `lead_id` and the pins; sends no `lead_id`, so it can never make a lead catch up or step down (it is only counted when ahead) |
| **Agent of this release** | the list has no `lead_id` or pins: nothing is pinned and no `lead_id` is sent; the lead ignores the field anyway | pins the lead's intermediate, reports `lead_id` |

**Dropping the store, staying in the fleet.** `python -m fleet.dropstore`
(nothing a person runs yet: the command that moves the lead role will) is
`fleet leave` without the leaving: with the agent stopped and the queue
drained (or `--force`), it deletes the replication and the remote from the
node's InfluxDB and removes the store and any history-copy request from the
enrollment, keeping the key, the certificate, the root and the lead list.
For a node that becomes its fleet's lead: its data is then the lead's own
bucket, and a lead never gives its own installation a store.

## A standby lead

A second lead of the fleet, in the roster with role `standby`
([The lead roster and the epoch](#the-lead-roster-and-the-epoch)). The
guide's [A second lead](fleet.md#a-second-lead) has the commands.

**Joining** (`fleet/standby.py`, run by `smoking-pi fleet lead join` in the
fleet image, in the `fleet-lead` volume, the lead join string on stdin):

1. Refused when the host already has lead state (a lead, a standby, or one
   left over: `fleet lead leave` first), runs ClickHouse, is a probe of
   another fleet (the command compares the string's `fleet_id` with its
   agent's enrollment), or gives the active lead's own URLs. Basic and
   Standard have no Fleet at all.
2. The root is fetched from the active lead and refused, before anything is
   sent, unless its SHA-256 is the string's (the node join's check).
3. The new lead makes its intermediate key (it never leaves the host) and a
   request whose subject names the fleet, and sends `POST
   /fleet/lead/enroll` with the token, its new `lead_id`, its name and its
   URLs. The active lead checks the token **first**, read-only and before
   anything else in the request is parsed (an invalid one is counted and
   throttled like a node's, and nothing about the roster is said without a
   valid one), then the request (P-256, and a subject that is exactly
   `intermediate_name(fleet_id, lead_id)`: never another lead's, nothing
   added), then that neither the id nor a URL is already in the roster
   (`lead_exists`), and records the request: `pending`. The same request is sent again every `retry_after`
   (10 s) until approved or the join gives up (`--wait`, 30 minutes by
   default); the token is spent only when the approved intermediate is
   fetched.
4. A person runs `smoking-pi fleet lead approve` on the active lead
   (`fleet.admin lead-approve`): it shows the request (name, lead id, URLs,
   the SHA-256 of its public key, which the join prints on the new lead for
   comparison) and, once the name is typed, signs exactly what it showed
   (`--confirm LEAD_ID:KEY_SHA256`: a request with another id or key is not
   signed). `pki.sign_intermediate` builds the subject itself from the
   fleet and the lead id and refuses a request asking for any other. It
   signs with the root key, from the lead's volume or streamed on stdin from `--root-key
   FILE` or `--root-key -` (held in memory for that call, never written, never logged). Only
   the signed certificate is recorded. The serving lead never holds the
   root key.
5. At the next ask, the active lead answers `approved`: it adds the
   standby to the roster (its `lead_id`, URLs, intermediate SHA-256 and
   certificate, name), publishes the list at the next epoch (its URLs, then
   the standby's; both intermediates pinned), spends the token, and sends
   the intermediate, the roster and the list. The standby checks them (the
   intermediate signed by the pinned root, for its key, a CA; itself in the
   roster as a standby with that intermediate; its URLs in the list) and
   writes its state in a scratch directory renamed into place. The very
   same request (token, lead id, key, URLs, name) is answered the same for
   `LEAD_REPLAY_SECONDS` (an hour) after the fetch, so an answer lost on
   the way is fetched again; anything else with that token is refused, and
   a replay never brings back a lead removed since. If the join stops after
   the fetch (a crash before it wrote), the standby keeps nothing: `fleet
   lead remove` on the active lead, and join again with a new string.

**The routes between leads** are served by the active lead only (a lead
that does not serve answers `not_current_lead`, as every probe route):

| Route | Checks | Answer |
| --- | --- | --- |
| `POST /fleet/lead/enroll` | as above | `LeadEnrollResponse`; `token_invalid`/`rate_limited`, `bad_request`, `lead_exists` |
| `GET /fleet/lead/snapshot` | a client certificate the handshake verified against the root, naming a lead (`urn:smoking-pi:lead:<id>`, never a node's), whose roster entry is a `standby`, issued by that entry's intermediate, unexpired | the registry copy; `unauthenticated` otherwise (a node's certificate, a removed standby) |

The standby's **lead client certificate** is issued by its own
intermediate (30 days, clientAuth only, renewed by the standby itself
10 days before it ends) and kept with its key in one 0600 file
(`lead/tls/lead-client.pem`). It opens nothing else: the node routes look a
certificate up in the registry by fingerprint, and it is in none.

**The registry copy** is JSON, at most 16 MiB: a larger one is refused by
the active lead (`too_large`, logged) and would not be taken by the
standby; its `fleet status` and the doctor show why:

| Key | What |
| --- | --- |
| `snapshot` | `1`, the format |
| `fleet_id`, `fleet_name`, `taken_at` | the fleet, and when |
| `lead_list` | the list as published (`LeadEndpoints`) |
| `leads` | the roster |
| `registry.sites` | `site_id`, `name`, `created_at` |
| `registry.nodes` | `node_id`, `node_name`, `name_by_operator`, `site_id`, `site_by_operator`, `state`, `state_reason`, `state_at`, `enrolled_at`, `last_seen`, `instance_id`, `version`, `edition`, `lead_epoch`, `keeps_history` (false: a [probe with no store](fleet.md#probes-with-no-store); null: no heartbeat from it yet; absent from an older release) |
| `registry.certs` | `fingerprint`, `node_id`, `serial`, `issuer` (the issuing intermediate's SHA-256), `issued_at`, `not_after`, `revoked` |
| `registry.instances` | `node_id`, `instance_id`, `replaced_at` |

Not in it: any key, the join tokens and lead requests (not even their
hashes), the failed-token counts, the store's facts (`node_stores`, the
store id, token ids to delete: a lead that takes over has its own
InfluxDB), and the probes' last reports. The standby takes one every
`SNAPSHOT_SECONDS` (600) from the leads in its list (the active one
first; never itself), over mTLS pinned to the list's intermediates, keeps
it in `lead/snapshot.json` (0600, atomic) and, when the copy's list has a
higher epoch than its own, takes the roster and list from it (so it points
probes at the current lead, and learns when it was removed: its role is
then `unlisted`). The active lead records when each standby last took one
(`snapshot_at`, shown by `fleet lead list` and in `fleet status`). A
standby runs neither the node directory nor the store's chores.

**Removing** (`smoking-pi fleet lead remove`, `fleet.admin lead-remove`):
with the active lead's service stopped, the entry goes from `fleet.json`
and the list without it is written at the next epoch, or above the highest
epoch at which an active probe reported the removed lead's own list here
(within `CATCH_UP_MAX`: a lead that also served, [Two leads
serve](fleet.md#two-leads-serve)), so probes holding its lists take the
new one; the lead publishes it at its start. When that cannot be written
(no list held, or the epoch limit), the entry still goes and the next
start publishes the list as before, without lifting those probes: `fleet
status` then shows them ahead, and `fleet lead catch-up` is the way. The
active lead is never removed.
`smoking-pi fleet lead leave` on the standby turns its service off and
deletes its volume, only after `fleet.admin lead-self` positively reads,
from `fleet.json` alone (no registry, no CA, no running service needed),
`state: lead`, `joined_as: standby`, and either `role: standby` with
`has_led: false` or `role: removed` (or `state: none`, a volume holding no
lead state). Anything else, including a read that fails, a pre-roster
`fleet.json` (an active lead), a retired or unlisted lead, or a standby
that led, is refused and nothing is touched. `has_led` (`admin.has_led`)
is true when `fleet.json` holds `led_at` (written at the first promotion,
planned or not, and never removed) or any record a tenure leaves
(`promoted_at`, `retired_at`, `stepped_down`, `unplanned`,
`handover_from`, `superseded`). A standby that led keeps the
intermediate key it issued probe certificates under and its registry of
that tenure, as a retired lead does; once the active lead removed it,
`leave` deletes it, and its text says so (the signing key and the records
from when it led). A `fleet lead join` that fails
deletes the volume its one-off container created only when `lead-self`
reads `state: none`.

**What the registry stores** for this (`lead_requests`, one row per lead
join token): the token's SHA-256, its id and expiry, the state (`open`,
`pending`, `approved`, `done`), the request (lead id, name, URLs, CSR),
the signed certificate, and when it was asked, approved, fetched and last
copied. The table is added to the registry without changing its schema
number, so a lead taken back to an older release opens the file as before.
Requests that lapsed are deleted 30 days later (`LEAD_REQUEST_KEEP_SECONDS`);
fetched ones stay, one per standby ever added.

**Taking the active lead back to an older release** with a standby in its
roster: PR 1's release reads the roster as it is (a `standby` entry and
extra keys are valid) and publishes the same list at the same epoch; it
has no standby routes, so the standby's copies fail (its doctor warns) and
no new standby can join. v2.58.0 ignores the roster and publishes its own
URLs alone at the epoch the registry's mirror holds, the one probes already
have: they keep the two-lead list they hold, which still names it (same
intermediate), so nothing changes for them; the standby's copies fail.
Going forward again changes nothing either.

**One serving process.** The lead runs one gunicorn worker with threads
(`fleet/server.py`), so the roster's lock (`LeadState._lock`) covers every
in-process change (adding a standby, catching up, being superseded). The
commands that change `fleet.json` from outside (`lead remove`,
`catch-up`) stop the lead's service first; `lead approve` writes only the
registry (SQLite, transactional). Every `fleet.json` write is
`statefile.write_bytes`: a temporary file, fsync, rename, fsync of the
directory: a reader or a power cut sees the old file or the new one.

**Compatibility.** Probes of any version handle the two-lead list: the
active lead's URLs come first, so they use it as before; one that reaches
the standby (the active lead away) gets `not_current_lead` with the list,
tries the others, and backs off; its data stays queued (the standby's
store route answers `unavailable`). Probes of PR 1's release and later pin
both intermediates. A lead of v2.58.0 or older has no standby routes: a
`fleet lead join` against it fails at the enrollment and keeps nothing.

## Moving the lead role

The guide's [Moving the lead](fleet.md#moving-the-lead) has the command.
The move is planned: the active lead is up and answers. Taking the role
from a lead that is gone: [Taking the role without the old
lead](#taking-the-role-without-the-old-lead).

**The handover** (`POST /fleet/lead/handover`, `LeadHandoverRequest`), on
the active lead:
- **Who may ask:** a lead of its roster in role `standby` (or `retired`,
  moving back), over mTLS with its lead client certificate, issued by its
  own intermediate.
- **What it does, in one write of `fleet.json`** (`roster.handover`, under
  the roster's lock): the active lead becomes `retired` (its own
  intermediate certificate is added to its roster entry, so the new lead
  can check it later), the caller becomes `active`, and the lead list goes
  to the next epoch with the caller's URLs first (`current`), any standbys
  after, and the retired lead last (still pinned: it answers where the
  lead is, and can take the role back if its successor is lost).
- **Its stores close:** each probe's write token is queued for deletion, a
  retired lead still deletes them, and its buckets and data stay.
- **The answer** is the final registry copy (the snapshot's JSON, [A
  standby lead](#a-standby-lead)) with the new list and `handover: {epoch,
  from_lead_id, retired_at}`. It is read **in the same SQLite write
  transaction that marks the registry retired** (`Registry.retire_and_snapshot`):
  an enrollment, renewal, revocation or leave that committed before is in
  the copy; one already past the dispatch that would commit after is
  refused by the registry (`RegistryRetired`, answered `not_current_lead`),
  never committed where nobody reads it. The stores close **after** that
  transaction, so a store an enrollment opened just before is closed too.
  Closing is idempotent and runs on every handover answer and at a retired
  lead's start, so a lead stopped between retiring and closing still
  closes.
- **A busy registry** (another task held it past SQLite's 15 s wait) is
  answered `unavailable` (503, `Retry-After`). The lead may already have
  retired; `fleet lead promote` says the old lead was busy, writes nothing
  on the new lead, and asks to run it again, which finishes the move.
- **Asked again by the same lead** after it handed over (an answer lost on
  the way), it answers the same way, with no new epoch. That is what makes
  `fleet lead promote` safe to run again. Anything else on a retired lead
  is `not_current_lead`, like every probe route.

**The new lead** (`fleet/promote.py`, with its own service stopped):
1. Checks the answer: this fleet, itself `active` in the roster, the list's
   `lead_id` itself, a higher epoch.
2. Imports the copy into its registry (`Registry.import_snapshot`, one
   transaction, upserts: nodes, sites, certificates with their revocations,
   instances).
   - The store's id is dropped, so every probe is repointed here.
   - What each probe last reported is cleared.
   - A **seed hint** is left per active probe without a store row here:
     `enrolled_at − FLEET_STORE_SEED_DAYS`, the range the old lead asked
     for. It is used once, when the probe's bucket is made
     (`Store.ensure_bucket`), and not for the lead's own installation.
3. Writes `fleet.json` last, in one atomic write (the roster, the list,
   `promoted_at`, `handover_from`). **That write is the commit point:**
   before it the Pi is still a standby, and running the command again
   finishes the job; after it the Pi is the active lead.

**The probes** need nothing:
- At its next report a probe gets `not_current_lead` and the new list from
  the retired lead (or the new list from the new lead), takes it (higher
  epoch), and reports to the new lead.
- The new lead finds its certificate in the imported registry and asks it
  to renew from its own intermediate (`renew_now`), gives it a store
  (`repoint_store`, in place: the queue built during the handover drains
  here), and asks for its history (`start_seed`, from the hint).
- On a lead that led before (a move back, or a third move), the probe's
  store row is there but closed since that lead retired. Its first
  heartbeat reopens it at once (the 15-minute limit on new tokens does not
  apply to a node holding none that writes here), repoints the probe and
  asks for the gap (`closed_at` − 1 h). Until then `fleet nodes` reads
  `NO STORE here yet`, never `closed (kept)`.
- A probe offline during the move does the same when it is back: the
  retired lead's 421 carries the list.
- Tested through the service loop alone (heartbeats, directives, store
  writes; `tests/test_move_loop.py`): a move, the move back, the move back
  with the probe offline, and a third move.

**The two leads' own agents:**
- On the new lead, `fleet lead promote` stops its agent and drops its
  replication to the old lead (`fleet.dropstore --force`: its data is the
  lead's own bucket now; what was queued for the old lead stays in its own
  data).
- It sets `FLEET_LEAD_URLS` to the new lead's own roster URLs, the agent's
  last-resort lead address, and starts both.
- On the old lead, its agent, if enrolled, follows the list like any
  probe, and its `FLEET_LEAD_URLS` (its own retired URLs) only ever comes
  after the held list (tested).
- The lead's own agent is enrolled in the fleet it leads: `fleet init` and
  `fleet lead promote` run `fleet join --self` (lead mode `node` only; a
  dedicated lead's own data stays out of the fleet by choice). The join
  string is made by `fleet.admin token` and piped to `fleet.join`, never
  shown; a lead that does not answer yet is tried 5 more times, 6 s apart,
  with the same string, on `unreachable` or `lead_unavailable` only. Those
  codes usually mean the string was not used, but not always: `fleet.join`
  also reports a read timeout of the enrollment itself as `unreachable`,
  after which the lead may have enrolled the node and spent the string. A
  retry then gets `token_invalid` (or `node_exists`), and only after such a
  retry the command releases this Pi's own node id on the lead (`fleet
  revoke`: a revoked node may enroll again) and joins once more with a new
  string; refused at the first attempt, it is said and nothing is released
  (another installation may hold that id). A final failure leaves the
  string made for it unused on the lead until it expires (15 minutes).
  An enrolled agent whose `fleet` profile is off is turned on; whether it
  is enrolled not being known, nothing is tried. Every outcome is said,
  with the step left, and never fails `init` or `promote`. On the
  lead, that node is `Store.is_lead_self`, in **either lead mode**
  (`Store.own_node_id`, its `FLEET_NODE_ID`): no store row, no bucket, no
  token, and the store route refuses its writes (503). `lead_node_id`
  (lead mode `node` only) says only whether `fleet nodes` shows it as the
  lead's row reading the local bucket; on a `dedicated` lead it is a row
  with no data, never "no store" (tested). On the next lead
  it is an ordinary probe: `Registry.import_snapshot` leaves a seed hint
  (its `enrolled_at` minus `FLEET_STORE_SEED_DAYS`), its first heartbeat
  there gets a `repoint_store` to its `node-<id>` bucket, and the next a
  `start_seed` up to that moment, which covers the move; the new lead's
  own node gets no hint (`skip`). Tested through the service loop, both
  directions, planned and `--old-lead-gone` with the old lead coming back
  (`tests/test_lead_own_data.py`).
- A lead that does not serve (standby, retired) names its **own roster
  URLs** in its TLS certificate, never `FLEET_LEAD_URLS`.
- **A lead never takes another lead's address as its own**
  (`roster.own_lead_urls`, applied by `lead.own_settings`). When
  `FLEET_LEAD_URLS` names an address the roster gives to another lead
  (compared like every lead address: host lowercased, default port
  dropped):
  - on the active, not replaced lead, whose roster is the fleet's, the
    setting is ignored, and the lead runs with its roster's own addresses
    less any another lead also has. That one value is what its roster
    entry, certificate, `LeadService.lead_urls`, store URL, step-down check
    and copy loop (`start_workers` takes it from the service, never from
    the raw setting), join strings and `catch-up` use;
  - on a lead missing from its roster, the setting less those addresses
    when anything is left (it serves no probe; its certificate names the
    rest), else the setting as it is;
  - on a standby, a retired or replaced lead, the setting as it is: its
    copy of the roster may be older than an address the active lead moved
    to it (`fleet lead addresses`), so it is not the judge. Its certificate
    names its roster addresses anyway. When its setting is its own roster
    entry, nothing is said (the other lead's entry is the one at fault, as
    a v2.66.0 active lead's is until it starts with this release); when the
    disputed addresses are also in its own entry, the problem names that
    other entry as the likely culprit.

  Whatever the role, the copy loop (`standby.copy_once`) and the step-down
  check (`stepdown.check_once`, compared by `url_key`) never count an
  address the roster gives to another lead as this lead's own, whatever
  `own_urls` they are handed: a lead a probe already replaced keeps the
  role `active` and its step-down check with its setting as it is, and
  still asks the lead that replaced it. Asking an address that is its own
  after all costs one refused request.

  Where there is something to say, the lead logs a warning at every start
  and adds a `problems:` line to `fleet status` that says what it does and
  what to run. Its certificate is re-issued whenever its hosts differ from
  the wanted ones in any way, fewer included (`pki.ensure_server_cert`), so
  the repair below drops the other lead's hosts from it. v2.66.0's
  `fleet join --self` wrote the whole lead list there on an active lead
  whose fleet had a standby, and the next start put the standby's addresses
  into the active lead's roster entry and certificate. The published list
  names each URL once, the active lead's first, so with the join answer's
  order it did not change and probes saw nothing; a start of this release
  puts the entry back with no new epoch. In another order that start had
  published a new epoch, and the repair publishes one more, back to the
  same URLs. An own-address change made through the setting still
  publishes a new epoch, as before. Tested (`tests/test_lead_own_data.py`).
- An enrollment without a lead list is `state_corrupt`: the agent sends
  nothing, and never falls back to `FLEET_LEAD_URLS` (tested).

**The views across a move:**
- The new lead's node directory counts a probe's silence from the later of
  its newest point there, when it joined, and when this lead took the role
  (`Store.active_since`, from `promoted_at`). So no probe reads `no new data`
  in the 30 minutes after a move, and one still silent after that does.
- A probe's own `stalled_since` is truthful throughout: its queue does not
  move while no lead serves, and moves once it reaches the new one.
- The retired lead's directory stops writing; its Fleet views stay as they
  were. Its `fleet nodes` opens with "This lead was retired at …", and its
  stores read `closed (kept)`.

**Admin commands on a lead that does not serve.** `fleet token`, `fleet
revoke`, `fleet label`, `fleet lead token|approve|remove` and `fleet lead
catch-up` act only on the active lead, read positively from its own roster
(a `fleet.json` from before the roster counts as active); elsewhere they
refuse, naming the lead the list points at. `fleet nodes`, `fleet lead
list`, `fleet ca …` (and the module's `lead-self`) work anywhere. `fleet delete-data`
on a retired lead deletes the copy it kept at the move (its store there is
closed; the typed confirmation stays); on a standby it refuses.

**A retired lead can become the lead again** (`fleet lead promote` there):
its client certificate is accepted by the handover route as long as its
roster entry exists. `fleet lead remove` on the active lead takes that away.

**Moving back** is the same handover in the other direction: the retired
lead (its intermediate kept, now in the roster) asks the active one, and
needs no root key. Its own store rows were closed at the retirement, so
each probe's bucket is reopened and the gap since then is copied
(`closed_at` − 1 h, at most `FLEET_STORE_SEED_DAYS`).

The registry gains a `seed_hints` table, added like `lead_requests`
without changing the schema number.

### The history that does not follow the role

The history copy asks each probe for what it still has. A probe with no
store (capability `replication` without `seed`) has nothing: each point
left its spool when the old lead acknowledged it. The leads do not copy
from each other; that is the way this will be solved, and it is not built.

- **Before the move:** `fleet.admin promote-plan` asks the active lead
  (`POST /fleet/lead/state`, which changes nothing) for its
  `no_store_probes`, and prints `risks` and `notes`. The command shows
  both, and goes ahead with a risk only when it is accepted
  (`--accept-risk`, or typed). A risk: the active lead names such probes.
  A note: it has no heartbeat from a probe, does not answer, is an older
  release, or has already retired.
- **The gap:** at the import (or `unretire`), a probe's store row gets
  `gap_since`: when the old lead's seed hint starts, or, on a lead that
  held the role before, when this lead last heard from the probe. The
  probe's first heartbeat that reports this store settles it. With `seed`,
  the mark goes and the history copy is asked for as always. Without, no
  `start_seed` is sent, the period goes into `gaps`, and the scope of
  [`reconcile`](#verifying-the-leads-copy) starts at that heartbeat. `gaps`
  and `gap_since` are two columns added without changing the schema number:
  v2.68.0 opens the registry and ignores them.
- **A row that v2.68.0 left** (it asked such a probe, which answered
  `ignored`, and said `replicating` from then on) is mended at the probe's
  next heartbeat after the upgrade.
- **A probe of this release on a v2.68.0 lead** still gets the
  `start_seed`, still answers `ignored`, and keeps `until` from it: its own
  `fleet status` counts the verified copy from there. The lead gets its
  scope back as it sent it.
- **A v2.68.0 probe** needs nothing new: the lead reads the two
  capabilities it already sends.

## Taking the role without the old lead

The guide's [When the lead is lost](fleet.md#when-the-lead-is-lost) has
the decision table and the command. This is how it works.

**`python -m fleet.promote --old-lead-gone [--confirm FLEET-NAME]`**
(`promote_unplanned`), run by `fleet lead promote --old-lead-gone` with
this lead's service stopped. In order, each refusal changing nothing:
1. **This Pi:** a `standby`, or a `retired` lead. Refused on the active
   lead ("no lead to replace"), on a Pi with no lead state (a probe, or a
   Pi on its own), and on a superseded or unlisted lead. An active lead
   that already took the role this way answers `already` (the command
   finishes its own steps).
2. **What it leads from:** a standby, from its last registry copy
   (`lead/snapshot.json`: refused without one); a retired lead, from its
   own registry, frozen when it handed over (`retired_at`).
3. **The old lead is gone:** `GET /fleet/root` at every URL of the
   roster's active lead, 5 s each.
   - **The lead answers** (refused, "use the planned move", naming the URL
     and how): any HTTP status (the check is TLS against the fleet root
     only, so the peer's chain reached it).
   - **When that check fails for any other reason**, the kind alone decides
     nothing (except `dns`, and the gone kinds below):
     - `HttpsTransport.peer` connects again with
       `transport.unverified_context()` (no verification, TLS 1.2 and up)
       and reads the presented chain (`get_unverified_chain`), never sending
       data over it. Failing TLS, it sends one plain `HEAD / HTTP/1.0`.
     - `promote.peer_category` then decides. A presented certificate that
       is a roster lead's intermediate (by SHA-256), or that one issued
       (checked with the intermediate the roster or copy holds, itself
       issued by the root), is **the lead**, "though the TLS check failed
       (kind)". That covers an expired server certificate, a chain without
       its intermediate, and a version or cipher mismatch.
     - A chain under no lead whose certificate this Pi holds, or a plain
       HTTP answer, is **not this fleet's lead**.
     - No chain (EOF, reset, alert, a timeout), a chain of which no
       certificate parses, or no signing certificate here to check the old
       lead's, is **cannot tell**.
     - A handshake that fails after the certificates arrived (a lead that
       wants a client certificate, over TLS 1.2) keeps them: `peer` hands
       the socket `do_handshake_on_connect=False` and reads the chain after
       the failure too.
     - Tested with real in-memory handshakes (a valid chain, an expired
       leaf, a leaf only, a foreign CA, an EOF, plain HTTP), and `peer`
       itself over a socketpair (a chain; the TLS 1.2 client-certificate
       failure; the plain-HTTP fallback; close, reset and silence; a
       connection attempt that times out).
   - **Gone:** every other URL fails with a kind of `NO_ANSWER_KINDS`:
     `refused`, `connect_timeout`, `no_route` (`EHOSTUNREACH`,
     `ENETUNREACH`, `EHOSTDOWN`, `ENETDOWN`): no TCP connection was made.
     `HttpsTransport.request` reports a timeout while the TCP connection
     was being made as `connect_timeout`, and any later one (in the TLS
     handshake, or waiting for the answer) as `timeout`, which goes
     through `peer` like any other failure: something accepted the
     connection (a lead that hangs on a lock, or a paused container behind
     docker-proxy), so it is never "gone". Fail safe: a kind is the
     connection attempt's only when that attempt was seen raising the
     error; any other error (after the connection was made, or when that
     is unknown) is never one of `NO_ANSWER_KINDS` (`refused` becomes
     `reset`, `no_route` becomes `network`). A `connect_timeout` is put in
     the preview's `notes` (the CLI's `NOTE:` line), not in `risks`: it is
     what a Pi that is off looks like, the case the command is for, and a
     risk there would ask for `--accept-risk` every time. The note says a
     firewall dropping this Pi's packets looks the same.
   - **Cannot tell** (a risk): `dns` (the name does not resolve from this
     Pi, whose own resolver may be what is broken).
   - Both risks end with `promote.TWO_LEADS`: if the lead is in fact alive,
     the fleet will have two leads, and its probes will be split between
     them until one steps down.
   - The lead that answered is then asked `POST /fleet/lead/state`, and the
     refusal names the lead list's current lead as it says. A retired lead
     whose successor handed over again is told the real lead this way. There is no flag for a lead that
   answers but is broken: such a lead can be stopped or fixed, and then
   either this or the planned move works. A flag that skipped the check
   would make two leads serving at once one typo away.
4. **Nobody else took the role:** `POST /fleet/lead/state` to every other
   lead of the roster. One that answers it serves as the active lead
   refuses (another standby was promoted first).
5. **Without `--confirm`:** a preview (`preview: true`). It holds:
   - the fleet's name and the role;
   - the records' time (`as_of`), age and `age_text`;
   - `known_epoch`, the number of probes and the old lead;
   - on a standby, `copy`: the copy loop's state, last success, failures in
     a row and last error, from the running service's status file;
   - `risks`: one sentence each, for records more than
     `OLD_RECORDS_SECONDS` (3600) old or of unknown age, and for each URL
     where something not this fleet's lead answers or nothing can be told;
     `needs_ack` when there is any;
   - `notes`: one sentence for each URL whose connection attempt timed
     out (above), and one naming the probes that keep no measurements,
     whose history was only on the old lead
     ([The history that does not follow the role](#the-history-that-does-not-follow-the-role)).

   With `--confirm`, the name must be the fleet's, and with `needs_ack`,
   `--accept-risk` must be given too (code `risk_not_accepted` otherwise;
   the CLI asks to type `accept the risk`).
6. **The change:**
   - The registry: the copy imported (`Registry.import_snapshot`, as
     after a planned move: a new store id, seed hints), or on a retired
     lead `Registry.unretire` (the retired mark and the store id dropped).
   - Then `fleet.json` in one atomic write, the commit point:
     - the old lead `retired`, keeping its intermediate when the copy
       carried it;
     - this lead `active`;
     - the list at one above every epoch this lead knows (its own, the
       copy's, the registry's mirror);
     - `promoted_at`, `handover_from`;
     - `unplanned: {at, from_lead_id, as_of, unconfirmed: [old lead]}`.

Deletes nothing anywhere. No root key.

**What the copy carries for it** (since this release): the active lead's
own roster entry carries its `intermediate_pem` in every registry copy and
every `LeadStateResponse`. A copy taken by an older release lacks it. Then
nothing renewed after that copy can be adopted, and the old lead cannot
prove who it is to the state route. A probe still makes it stop (below).

**The lead list** names retired leads last, after the standbys, and pins
their intermediates too (`roster.list_for`). A probe whose list comes from
the new lead can then still reach a retired lead when every other lead is
gone. That is what lets a retired lead take the role back when the lead it
handed over to is lost. `fleet lead remove` takes a retired lead off the
list (and the power that goes with it).

**Adoption** (`LeadService._adopt`, in `_client`): a client certificate
with no registry record is taken in only when all of these hold:
- this lead is active;
- the certificate names the node asked for;
- it has not expired;
- the node is in the registry and `active` (as of the copy: a revocation
  made after it is lost);
- it was issued by the `intermediate_pem` of a `retired` roster lead, itself
  issued by the fleet's root;
- **bounded, since whoever holds that key chooses a certificate's dates**
  (the issuing-time rule does not stop such a holder, who can backdate:
  the window, once per node, known-and-active nodes and `fleet lead remove`
  are the bounds that matter; it also refuses a certificate the old lead
  made with its clock more than 5 minutes ahead, whose probe then joins
  again):
  - its issuing time (`not_before` + `pki.BACKDATE`) is not after this
    lead took the role (`promoted_at`);
  - its span is at most `CERT_SPAN_MAX` (the 90-day lifetime and a day);
  - it is within `ADOPT_WINDOW` (90 days, a certificate's whole life) of
    `promoted_at`. By then every certificate the old lead issued before
    the takeover has expired, and every probe that reported renewed here;
  - the node was not adopted already, and holds no certificate this lead
    issued since `promoted_at` (`Registry.has_cert_from(node, issuer,
    since=promoted_at)`, compared with the time the registry recorded when
    this lead issued it, not with the certificate's `not_before`: no
    margin, since both times are this lead's own clock; `since` is taken
    to the second).

`service.adoption_facts` gives `adoption: {state, until, why}` in `fleet
status` and the `fleet nodes` header. It is `closed` when the window ended
or every active probe renewed here, and `open` otherwise. `fleet lead
remove` of the old lead ends adoption at once (its entry and intermediate
go).

It is then recorded (`Registry.adopt_cert`), the node is listed in the
`adopted` table (added like `seed_hints`), and the heartbeat asks it to
renew here (`renew_now`: the issuer is not this lead's intermediate). Any
other unknown certificate is `unauthenticated`; for a node the copy does
not know, the agent stops and the probe joins again.

**Catching up instead of stepping down:** a probe that holds a newer list
from the lead this one took the role from without it (`unplanned.from_lead_id`;
published by the old lead after the copy), or such a list at this lead's
very epoch, makes this lead publish its own list above it
(`roster.catch_up`), never supersede it ("A node beside its lead" above). A
list from any other retired lead changes nothing and is counted
(`nodes_ahead`), and the moves above the named lead's lists share that
record's budget of 3 (above).

**The old lead comes back** (`fleet/stepdown.py`):
- An active lead, serving or superseded, asks every other lead of its
  roster `POST /fleet/lead/state` (`LeadStateRequest`), at start and every
  60 s, 5 s each, pinned to the roster's intermediates.
- When one answers `serving`, `role: active`, with a list naming itself at
  a higher epoch, this lead steps down (`roster.step_down`):
  - It takes that roster and list (it is `retired` in them) and records
    `stepped_down: {at, epoch, lead_id}`; any `superseded` and `unplanned`
    go.
  - It marks its registry retired and closes its stores (as a handover
    does).
  - It asks once more with `stepped_down: true` and `revoked` (`RevokedNode`:
    every node an operator revoked on it, newest 4096). The new lead keeps
    those revoked after its records' `as_of` that are still active there in
    `unplanned.revocations_pending`, **without applying them**: whoever holds
    the old lead's key could claim every probe revoked, and a revocation is
    undone only by a new join. It drops the old lead from
    `unplanned.unconfirmed` (`roster.confirm_stepped_down`). The `fleet
    nodes` header, `fleet status` (`revocations_pending`, those still active)
    and the doctor (a warning) list the exact `smoking-pi fleet revoke NODE`
    lines; the operator runs them. The first `PENDING_MAX` (256) are kept
    in the old lead's order and the rest counted (`revocations_not_listed`,
    "N more reported, not shown", and logged). An entry goes once its node
    is revoked here; `fleet lead remove` of the old lead dismisses the list
    (it is shown only while that lead is in the roster).
  - It steps down when the answer's list is newer, or when the answer's
    roster names it `retired`, whatever the epochs (it was restored from an
    older backup, or a probe made it catch up above the new lead). A lead
    never steps down to a lead that is `retired` in its own roster, except
    by the rule below.
  - With the notice it also sends `published_epoch` (the last list it
    published) and `registry` (its registry digest, below). The new lead,
    when it confirms the step-down, publishes its own list once at
    `published_epoch` + 1 when that is not below its own and at most 8
    above it (`roster.above_stepped_down`; once per confirmed step-down,
    so it spends nothing of the budget), so probes still holding the old
    lead's list take its own at their next report.
- The other way, when the leads cannot reach each other: a probe holding
  the new list supersedes it (fleet/service.py `_ahead`). That includes a
  probe whose certificate the new lead renewed: an unknown certificate
  issued by the intermediate of the lead whose newer list the probe claims
  is enough to supersede (`_renewed_by_newer_lead`), and nothing else.
- Data it accepted between its start and the step-down stays in its
  buckets. The probe moves on, and the new lead's history copy for that
  probe (`seed_hints`: from when it joined, minus `FLEET_STORE_SEED_DAYS`)
  covers it from the probe's own disk (tested).

**Two leads that each list the other retired** (`stepdown.verdict`,
`roster.resolve_order`):
- Every lead becomes active in one atomic write of `fleet.json`, which
  now also records `active_since: {epoch, promoted_at}`: the lead list
  epoch its term begins at (the first list at its first setup, the
  handover's list for a planned move, the new epoch of `--old-lead-gone`),
  bound to that write's `promoted_at` (null at first setup). A record whose
  `promoted_at` is not `fleet.json`'s (a later promote by a release that
  does not write it) counts as none; a step-down removes it. The value
  never changes during the term.
- An active lead answers `POST /fleet/lead/state` with
  `active_since_epoch` when it has such a record (`LeadStateResponse`).
- The rule acts only in the deadlock above: the asking lead lists the
  answering one `retired` (it replaced it), the answer's roster lists the
  asking one `retired`, the answer is `serving`, `role: active`, its list
  names itself, and both leads know their term. Then the lead with the
  lower `(active_since_epoch, lead_id)` steps down to the other
  (`roster.step_down` with `rule`, which checks the order again), and the
  other keeps serving and logs it once. A lead that took the role from
  another held a list naming that other active, so its term begins above
  that one's: the later term keeps the role. Both leads compare the same
  two values, written once per term, so exactly one of them is lower: the
  two never both step down, whatever the order of their asks and answers
  (`tests/test_two_leads.py` takes both answers before either acts, in
  both orders), and a restart reloads the same values.
- The other lead's term is its own word: nothing in the answer is signed
  or pinned beyond its lead client certificate. So a lead steps down to a
  lead it lists retired only within bounds (`roster.rule_admits`, checked
  by `verdict` and again by `step_down`): that lead's term began at or
  below its own list's epoch; that list is at most `RETIRED_AHEAD_MAX` (8)
  above this lead's (a lead that took the role from this one's lineage
  started from a list it knew); and it is not the lead this one took the
  role from without it and still awaits (`unplanned.unconfirmed`: the lead
  most likely lost, and its key with it).
- **What a holder of a retired lead's key can still do, compared with
  v2.60.0:** with the key of a lead that is `retired` in this lead's
  roster and that this lead does not await (one that handed over to it, or
  that already said it stepped down), and a way to answer at that lead's
  address, **one forged answer makes this active lead step down**: it
  claims `active_since_epoch` and a list epoch both up to 8 above this
  lead's (the two bounds come from the same answer), and lists this lead
  retired. This lead records the step-down (`epoch` up to 8 above its
  `from_epoch`), takes that answer's roster and list, stops serving, and
  its probes follow that lead's list. It can be done again each time a
  person makes this lead active again (each time up to 8 further). What
  this lead keeps of the forged roster is limited: it keeps its own entry
  as it held it (a URL rewritten for it is not taken; only its new role),
  and it refuses a roster that gives any lead it knows another signing
  certificate (a lead's intermediate never changes). The other entries,
  and the other leads' URLs, are that answer's word.

  On v2.60.0 (origin/main before this change, read in its code), the same
  key could not make an active lead step down: `roster.step_down` refused
  any lead listed `retired`. It could take `--old-lead-gone` itself (the
  check that the active lead answers runs on its own machine) and publish
  a higher list, which a probe takes only from an answer of that lead,
  that is when the active lead did not answer it and it tried the next
  address of its list (retired leads are listed last). Such a probe then
  holds that lead as its first address, and the active lead only counts it
  (`_ahead`: a retired lead's list it did not take the role from changes
  nothing). So on v2.60.0 that key could take the probes that failed over
  to it; now it can also stop the active lead, within the bounds. It is
  loud: the lead that stepped down records and logs to whom and why, and
  the doctor warns on it. To take that power away from a retired lead you
  do not keep as a standby, remove it on the active lead (`sudo smoking-pi
  fleet lead remove NAME`): a removed lead is refused (`lead_removed`) and
  never in the roster.
- **When the rule cannot decide**, it says so on each lead that sees it
  (`stepdown.unresolved`, `LeadState.two_leads`, replaced at each check):
  the deadlock seen, but this lead's term unknown (`no_term_here`), the
  other's unknown (`no_term_there`), a term above the other's own list
  (`term_above_list`), its list more than 8 above (`list_far_above`),
  the other is the lead this one awaits (`awaited`), or `step_down`
  refused its answer (`refused`: a roster giving a lead it knows another
  signing certificate, or none). Every reason `step_down` refuses is
  logged once per lead and reason (`roster.STEP_DOWN_REFUSED`, static
  sentences). The bounds apply only
  to the lead whose term began lower (the one that would step down): the
  other keeps the role whatever it is told (`keep`). Logged once,
  `fleet status` says `TWO LEADS:` with the reason, and the doctor fails;
  for `keep`, the line says the other steps down when it next asks, and the
  doctor fails only after 10 minutes of it (`FLEET_TWO_LEADS_KEEP`: it may
  not reach this lead).
- Equal term epochs are decided by lead id, which says nothing of anyone's
  intent: `--old-lead-gone` run on both leads, each from records ending at
  the same list, begins both terms at the same epoch, and the lead with
  the higher id keeps the role. Check which one did (`fleet status` on
  both) and, if it is not the one you meant, move the role with the
  planned move.
- On any answer but a step-down (another lead keeps the role, does not
  lead, fails a bound, or a step-down it refused) the check goes on to the
  next lead of the roster: one lead never keeps this one from reaching the
  lead it must step down to. On v2.60.0 an answer from a lead listed
  `retired` ended the check, even without this rule: a change for every
  lead, tested (`test_a_retired_lead_answering_first_no_longer_ends_the_scan`).
- **The notice is retried until answered.** The step-down's record says
  `notice: pending` from the step-down on (written with it), and only an
  answer changes it: `confirmed` (the new lead holds it confirmed; the
  answer says so, `stepped_down_confirmed`, and whether it kept the digest,
  `registry_kept`), `not_awaited` (it was not waiting for this lead and
  took none of it), or `older_release` (it says neither: it confirms a lead
  it awaits, and compares nothing). Until then the retired lead sends it
  again (`stepdown.retry_notice` in its check loop, which now also runs on
  a retired lead with a pending notice): every minute, doubling, at most
  an hour apart, across restarts. `fleet status` on it says `NOT DELIVERED
  YET`, and the doctor says so. The new lead keeps warning meanwhile. When
  that lead is no longer in this lead's roster (removed meanwhile), the
  tries stop and the record says `lead_gone`.
- **The planned move back sends a pending notice first.** `fleet lead
  promote` (planned) drops the `stepped_down` record (the doctor read it as
  "this lead stepped down" for as long as it stayed), and with it the
  tries. So before the handover, `promote._deliver_notice` sends a notice
  still `pending` once (`stepdown.retry_notice`, the same request the
  service sends). Not answered by the lead it stepped down to while that
  lead is the active one (the one the move asks next): refused,
  `notice_pending`, nothing changed (the handover would not have reached
  it either); run it again. Not answered by a lead that is no longer the
  active one: said, and the move goes on. Before this, a notice still
  pending at the move was never sent, and the lead it was for kept
  `unplanned.unconfirmed` (and its warning) for good (tested,
  `test_the_planned_move_back_delivers_a_step_down_notice_still_pending`).
  `promote --old-lead-gone` drops `stepped_down` without sending it: the
  lead the notice was for is the one that is gone (that is why the role is
  taken without it).
- A step-down notice sent again (lost answers, a replay) changes nothing
  more: the lead it goes to confirms a lead only while it awaits it, so it
  publishes above that lead's list once, written to `fleet.json`, and keeps
  one record of differences per lead. A takeover's record awaits one lead
  (the one it took the role from), so one confirmation per takeover. When
  the awaiting lead's `unplanned` record is replaced between the ask and
  the notice (it stepped down or handed over meanwhile, then took the role
  again), the notice is not confirmed, and it keeps warning as before.
- Outside the deadlock nothing changes: the epoch rule above applies, and
  a lead that replaced the other, without both terms known, steps down to
  it never, as before. A lead of v2.60.0 or older sends no
  `active_since_epoch` and does not apply the rule; a lead whose term began
  on such a release has no record. Either way neither steps down, and
  [Two leads serve](fleet.md#two-leads-serve)'s steps apply.
- The lead that steps down must reach the other: it is its own ask that
  steps it down. The record says why: `stepped_down` gains `rule: {own,
  theirs}`, `from_epoch` (its epoch before), `term` (the nodes it enrolled,
  and those an operator revoked, since its `promoted_at`, at most 64 each,
  the rest counted), `notice` (below) and `digest` (`kept`, `not_kept`,
  `not_taken`, or `too_many`/`too_large` when its registry did not fit).
  `fleet status` and the doctor show it.
- On the lead that kept the role, the confirmation drops the step-down
  from `unplanned.unconfirmed` and the `replaced_publishing` record for that
  lead: `TWO LEADS:` and the doctor's failure go.

**What the lead that stepped down had** (`fleet/differences.py`):
- `LeadStateRequest.registry`: with `stepped_down`, every node of its
  registry (`RegistryEntry`: id, state, name, site), at most 1024; with
  more, none (said in its record). The answering lead reads it only when
  it confirms that step-down: the same mTLS lead client certificate, from
  a lead it awaits (`roster.awaits`), as the revocations beside it.
- Each entry is validated on its own (`protocol.registry_entry`: a
  lowercase UUID, a state of `active`, `revoked`, `left` or `conflict`,
  names that `protocol.valid_name` takes); one that is not is dropped and
  counted, never stored, logged or shown. A list of more than 1024 entries
  is not looked at, and said so.
- Compared with this lead's registry, the differences go to
  `lead/differences.json` (no secret; read, changed and written under a
  file lock, `differences.json.lock`, so the service and `fleet lead
  dismiss-differences` never lose each other's record), one record per lead (at most 16),
  each kind at most 128 entries with the rest counted: `unknown_here`
  (active there, unknown here: it enrolled there and is refused here, so it
  joins again), `state_there` (revoked or left there, active here; one
  already in `unplanned.revocations_pending` is not listed twice),
  `named_there` (another name or site there). Nothing of it is applied:
  the registry, roster and epoch never change from it. It is that lead's
  word: whoever holds its key chooses which real probes appear there, and
  `fleet status` and the doctor say so beside the commands. A name that
  starts with `-` gets no command (`fleet label` takes none such).
- `fleet status` (`DIFFERS:`, with the command for each), `lead_facts`
  `differences`, and the doctor (a warning) show what is left. An entry
  goes by itself once this registry agrees (the node is known here, no
  longer active here, or named and filed as there); `smoking-pi fleet lead
  dismiss-differences [LEAD]` (`admin.dismiss_differences`) drops the rest,
  and touches no registry entry and no store. The file is read with every
  value validated again.
- A lead that has no record of a probe's certificate, which was issued by
  the intermediate of another lead of its roster, under this fleet's root,
  during this lead's own term (strictly after its `promoted_at`; one issued
  in that very second is on `_adopt`'s side, which considers a certificate
  issued at or before the takeover), unexpired, for a node it does not hold
  revoked, left or in conflict (such a node is refused as before), answers
  `not_current_lead` with its list (`LeadService._another_leads`), never
  `unauthenticated`: another lead was issuing while this one led, so that
  certificate is the other lead's to judge. Its list is older than the
  probe's, so the probe keeps its own and tries its next lead. Nothing is
  served for it. A certificate an old lead issued before this lead's term
  (past adoption, `_adopt`) is still `unauthenticated`: that probe joins
  again. Found on staging: before this, the lead back from away answered
  `unauthenticated`, and the probe stopped for 6 hours.
- Measurements: the lead that stepped down keeps its buckets (only its
  write tokens go, as for any step-down). A probe it repointed to its store
  while both served writes there no more: its replication holds what it
  cannot send (the lead refuses it), and the lead that kept the role
  repoints it when that probe's previous heartbeat there reported its
  store (it had applied it, and moved away since) at most
  `MOVED_REISSUE_SECONDS` (5 min) after its last token, so a probe going
  back and forth between two serving leads is not repointed at every turn;
  otherwise at most `REISSUE_SECONDS` (15 min) after it. That
  is a probe whose certificate both leads accept (one neither renewed while
  both served) that failed over to the other lead and was repointed there;
  one the lead that kept the role renewed is not served by the other (421,
  above), so it is never repointed away. The
  repoint updates the replication in place, so what was queued meanwhile
  goes to the lead that kept the role (fleet/dataplane.py; tested up to the
  repoint and the next write). A probe known to both leads is
  asked by the lead that kept the role for its history over the time it
  reported to the other (`start_seed`, tested); a probe enrolled only on
  the other must join again, and nothing copies its data from that time.

**A lead's name** (`fleet lead name [LEAD] NEW_NAME`, `admin.lead_name`,
`roster.rename_lead`):
- Only on the active lead (`_serving_roster`); `LEAD` is matched as for
  `standby` and `remove` (name, lead id, or 8-character prefix; ambiguous
  refused), and without it the lead it runs on is named. `NEW_NAME` passes
  `protocol.valid_name`, the check of `fleet lead join --name`, and is
  refused when another lead's name equals it case-insensitively, another
  lead's id starts with it, or it reads like the label of a lead without a
  name (`lead` and 8 hex digits).
- The preview (`lead-name` without `--apply`) runs every check before the
  command stops the service; the write is one atomic, fsynced replacement
  of `fleet.json` (`statefile.write_bytes`), with the service stopped, as
  for `standby` and `remove`.
- The lead list goes to the next epoch, its content otherwise the same.
  Needed: a standby takes a roster from its registry copy only with a newer
  list, or with a role changed at the same epoch (`roster.adopt`, the same
  in v2.60.0), so a name alone would never reach it. `NO_NEW_EPOCH` refuses
  it with nothing written.
- Who sees the name, and when: the active lead's commands (`fleet lead
  list`, `fleet status`, the move messages) at once, from `fleet.json`, and
  its registry copy (`RosterEntry.name`) from its restart; standbys after
  their next copy (within `SNAPSHOT_SECONDS`), into their own `fleet.json`,
  so their `fleet lead list` and a later promote say it. Probes never hold
  a lead's name (`LeadEndpoints` has none): they only take the new epoch, a
  no-op. The Fleet views and the doctor show no lead name. A rename that a
  standby had not copied yet is lost if that standby then takes the role
  without the old lead (`promote --old-lead-gone`, from its older copy):
  the returning old lead steps down to the new lead's roster, without the
  name (tested); run `fleet lead name` again on the new lead. A probe that
  took the old lead's list after the rename holds it at the new lead's own
  epoch: at its next heartbeat the new lead publishes its list at the next
  epoch and the probe takes it ("A node beside its lead" above).

**A lead's addresses** (`fleet lead addresses [LEAD] URL[,URL...]`,
`admin.lead_addresses`, `roster.set_lead_urls`):
- Only on the active lead (`_serving_roster`; elsewhere refused with where
  the active lead is), `LEAD` matched as for `name`. The URLs replace the
  entry's: each passes `protocol.valid_https_url` (the check `fleet lead
  join --url` makes, in the command through `fleet_urls_checked`), is not
  loopback (`localhost`, `*.localhost`, a loopback address: refused here,
  only warned about at join), at most 8 (`RosterEntry.urls`), and none
  may be another lead's (`roster._urls_taken`, the check the active lead
  makes on a join request). The new roster's published list must hold
  every lead's address: `list_for` keeps 16 URLs, so a change that would
  push one out (a retired lead's, listed last) is refused, not cut. The
  preview runs every check before the command stops the service; the
  write is as for `name`.
- URLs are compared by `roster.url_key` (scheme and host lowercased, port
  443 dropped, no trailing `/`): in `_urls_taken` (join requests too), in
  `lead_addresses` (duplicates, unchanged, dropped) and in the copy's skip
  of its own URLs. What is stored and published is what was typed.
- An address moves between leads in two steps, one copy interval
  (`SNAPSHOT_SECONDS`) apart: a standby skips the URLs its roster gives it,
  so one that still held a moved address would not copy from its new
  owner there. The `_urls_taken` refusal says so.
- **The trust rule: the active lead's, as for `name`, `standby` and
  `remove`; no root key.** The root key signs certificates (`fleet lead
  approve`: it lets a new key sign probe certificates). An address is not
  part of any certificate a lead is trusted by: probes pin the leads'
  intermediates (`LeadEndpoints.lead_intermediates`) and check the lead's
  TLS chain against them, whatever URL it answers at; the TLS server
  certificate that names the URLs is issued by the lead's own intermediate.
  So an address change grants nothing a pin does not already grant.
- The lead list goes to the next epoch with the new addresses (`list_for`,
  pins unchanged); `NO_NEW_EPOCH` refuses it with nothing written. Probes
  take it at their next heartbeat, a standby at its next copy
  (`roster.adopt`: a newer list). A lead that does not serve names its own
  roster URLs in its TLS certificate (`lead.build`), and now re-issues it
  at the next housekeeping tick when its roster gives it other URLs
  (`lead.roster_hosts`; gunicorn serves a re-issued certificate without a
  restart; a re-issue that fails is tried again at the next tick, the
  hosts it holds moving only once it went through); its registry copy
  skips its own roster URLs as well as `FLEET_LEAD_URLS`
  (`standby.copy_once`). A dropped address strands any probe or standby
  that holds only it (off, or not copied yet): the command says to keep it
  reachable until they all hold the new list.
- On the active lead itself, `roster.ensure` takes its own URLs from
  `FLEET_LEAD_URLS` at every start, so the command sets that too; without
  it, the start would put the old addresses back (at another epoch).

**A standby again** (`fleet lead standby NAME`, `roster.make_standby`):
- On the active lead, with its service stopped, a `retired` entry whose
  intermediate it holds becomes `standby`.
- `fleet.json`'s lead list goes to the next epoch with it, even when its
  URLs and pins are the same (a retired lead is already listed and pinned
  last, after the standbys; as a standby it moves up with them). The
  active lead publishes that list at its start, and probes take it at their
  next report.
- The registry copy's loop runs in **every** lead's process
  (`lead.start_workers`) and acts only while the role is `standby` or
  `retired`. So a lead that stepped down while it ran, or a retired lead,
  asks every `SNAPSHOT_SECONDS` without a restart. It is refused until then;
  once it is a standby it gets a copy and takes the roster (`roster.adopt`:
  a newer epoch, or the same epoch with a role changed), and reads `role:
  standby` on disk.
- Its `joined_as` stays absent: it was the fleet's first lead, not made by
  `fleet lead join`. `fleet lead leave` deletes a lead's state only when
  `joined_as` is `standby` and the role is `standby` (one that never led)
  or `removed` (above). On a
  former first lead it refuses: its state holds the fleet's root
  certificate, its records of every probe and perhaps the root key.
  `disable fleet-lead` turns it off and keeps everything.

**A removed lead is told so:** `roster.remove_lead` keeps the removed id in
`fleet.json` `removed_leads` (the last 64). A lead route asked by a
certificate naming such a lead answers `lead_removed` (403). The standby's
copy loop, or `fleet lead promote`, then records `removed: {at, by_lead}`
in its own `fleet.json` (`roster.mark_removed`, over TLS pinned to the
active lead), stops copying, and both promotions refuse (`removed`).
`lead-self` reads `"role": "removed"`. A removed lead that never reaches
the active lead again is not stopped (docs/fleet.md, "Security in plain
words").

**What the doctor reads** (`fleet status`, the lead's `lead` facts):
`unplanned`, `stepped_down`, `adopted` (node ids and names), and on a
standby the copy's `failures`. The thresholds: an hour without a copy AND
six failed copies in a row (`FLEET_LEAD_GONE_AFTER`,
`FLEET_LEAD_GONE_FAILURES`).

## Heartbeats and directives

### What a node reports

The agent sends a heartbeat every `next_heartbeat` seconds (the lead
chooses), over mutual TLS. Today it reports what it knows without any new
privilege, and leaves the rest absent rather than guessing:

| Field | Reported | From |
| --- | --- | --- |
| node and site names | yes | `FLEET_NODE_NAME`, `FLEET_SITE_NAME` |
| software version | yes | the release the command runs (`SMOKING_PI_VERSION`; `dev` from a source checkout) |
| edition | yes | `pro` (the only edition with Fleet) |
| profiles, capabilities | yes | `COMPOSE_PROFILES`; `influxdb` or `clickhouse` as capability, plus `replication` and `seed` on a node that can send its data (InfluxDB) |
| last doctor's counts | not yet | needs the doctor's results where the agent can read them |
| measuring (freshness) | not yet | needs config-manager's answer or the RRD files |
| uplink interface | not yet | needs the host's routing table |
| replication, seed | yes | the node's InfluxDB (queued bytes, its last answer) and the history copy's progress: [Data: what a node sends](#data-what-a-node-sends) |
| results of the last directives | yes | the agent |

### Directives

| Directive | What this release does |
| --- | --- |
| `revoked` | stops for good (below). Overrides the rest of the response. |
| `lead_endpoints` | replaces the lead list, kept in the agent's volume, if its epoch is higher; reported `done`, or `ignored` when not higher. |
| `renew_now` | renews the certificate at once: `done` or `failed`. Within 15 minutes of a failed renewal it answers `failed` without asking the lead again, so a lead that keeps asking cannot make the node generate a key on every heartbeat. |
| `repoint_store` | replicates to that store from now on: updates the node's replication **in place** (whatever is queued goes to the new store); `done`, or `failed` with an error id when the node's InfluxDB did not take it (the agent tries again every 5 minutes; until the node's InfluxDB first answers after the agent started, as after `smoking-pi upgrade` or a restore, after 5 s, 10 s, 20 s… up to those 5 minutes). `ignored` on a node without InfluxDB. |
| `start_seed` | starts copying the history in that time range ([The history seed](#the-history-seed)); `done` once accepted, the progress then rides every heartbeat. `ignored` on a node without InfluxDB. |
| a type it does not know | `ignored`; one whose arguments fail validation, `invalid`; one without an id is dropped and logged. |

### When the lead is away

Nothing on the node changes. The agent tries each lead it holds, in order
(the one that answered last first, then the list the lead gave, then any
`FLEET_LEAD_URLS` entry missing from that list: an operator's way in when
every lead moved), and when none answers it waits 30 s, doubling with
±20 % jitter up to 30 minutes, and tries again, for as long as it takes. It
logs a failure once (and once an hour while it lasts), not every attempt.

After 10 minutes (or three heartbeat intervals) without an answer, the
node's **link to the lead** is `failing` (`lead_link` in
`fleet status --json`): `fleet status` shows the failures, and the node
keeps measuring as a standalone one. The container's Docker health says
only whether the agent process is alive: a node whose lead is away, whose
certificate expired or that was revoked is measuring fine, and its
container stays `healthy` in `docker ps`.

**A certificate that expired while the lead was away** cannot be renewed
(renewal is authenticated with it). The agent stops sending and says so; the
way back is a new join: `smoking-pi fleet leave --force`, a new join string
from the lead, `smoking-pi fleet join`. The lead lets a node id whose
certificates all expired join again; it refuses (`node_exists`) only one
that still holds a live certificate, which `smoking-pi fleet revoke NODE` on
the lead releases.

### Agent states

`smoking-pi fleet status` shows the agent's state; none of these makes the container unhealthy or the
agent exit or restart in a loop:

| State | Means | What to do |
| --- | --- | --- |
| `not_enrolled` | not in a fleet (idle) | `fleet join` |
| `enrolled` | heartbeats going (or retrying while the lead is away) | nothing |
| `stopped` | the lead its list names as current answered something the protocol says to stop on (`unauthenticated`, `duplicate_node`, `bad_request`…); the agent tries again after 6 hours or when it restarts. The same answer from any other lead of its list (or of `FLEET_LEAD_URLS`) is that lead's word only: the agent tries the next lead and keeps its usual pace (`Agent.exchange`, `refused_by` in the `failing:` line), so a stale lead cannot silence a probe, and a refusal by the current lead still stops it. A `revoked` directive in an answered heartbeat still applies, from whichever lead answered | look at the lead |
| `revoked` | the lead revoked the node; nothing is sent again, not even after a restart | `fleet leave` |
| `cert_expired` | the certificate expired while the lead was away ([When the lead is away](#when-the-lead-is-away)) | `fleet leave --force`, then a new join |
| `state_corrupt` | the enrollment or its credentials cannot be used | `fleet leave --force`, then a new join |
| `identity_mismatch` | the agent's volume holds another node id's enrollment | [Two installations, one node id](#two-installations-one-node-id) |

## Data: what a node sends

Once a node has joined, it sends the lead **a copy of its measurements**,
so the lead can show every node together. The node keeps everything it had:
its own InfluxDB, its own dashboards, its own full history. Nothing here is
in the measurement path: if the lead, the network or the agent stops, the
node measures and stores exactly as a standalone one, and catches up later.

There is nothing to turn on. `smoking-pi fleet join` gives the node a store
(the lead's address and a token for this node's bucket there) and the
agent does the rest within a minute; `smoking-pi fleet status` shows it.

### What leaves the node, and what never does

| Leaves the node | Never leaves it |
| --- | --- |
| Every point written to the node's measurement bucket (`INFLUX_BUCKET`) from the moment it joined: latencies, losses, DNS and HTTP timings, Wi-Fi link, CPE, traffic counters, alerts' records: whatever the node stores, exactly as stored, with no tag added | The InfluxDB operator token, the node's private key, the env file, any password |
| Once, on the lead's request: the history from before it joined (by default the last 30 days) | Grafana, PostgreSQL (targets, settings, alert rules), logs, the DNS observer's queries |
| Every heartbeat: a few facts about the replication (bytes queued, the lead's last answer, the history copy's progress) | Deletions: deleting data on the node does **not** delete the lead's copy, and the lead's retention is its own |

What the agent holds to do this: the stack's **InfluxDB operator token**
(`INFLUX_TOKEN`, the same one every Pro service that writes InfluxDB gets),
which can read and change everything in the node's InfluxDB. It uses it
only to set up and watch the replication and to read history for the
seed; it never sends it anywhere. It sits in the same container as the
node's private key and the forwarder's listener (which takes only
InfluxDB's write call, on the compose network). A narrower token for the
agent is planned, not built.

The data goes to **one place**: this node's own bucket on the lead
(`node-<node_id>`), with a token that can write that bucket and nothing
else. It travels over the same mutual TLS as the heartbeats, to the lead's
one port; it is never readable by other nodes.

### How it travels

```text
node's InfluxDB ──replication──▶ forwarder ──mutual TLS──▶ lead :8443/fleet/store ──▶ lead's InfluxDB
 (queues while away)             (in the fleet-agent        (checks the node's          (bucket node-<id>,
                                  container, port 8186,       certificate, then          checks the token)
                                  compose network only)       passes the write on)
```

1. The agent sets up **InfluxDB's own replication** on the node's InfluxDB:
   a *remote* and a *replication*, both named `smoking-pi-fleet`, from the
   measurement bucket to the node's bucket on the lead. It does this with
   the stack's operator token, over the compose network; **the `influxdb`
   service itself is not changed or restarted**.
2. The replication sends each new write to the **forwarder**, a small
   listener in the `fleet-agent` container (`http://fleet-agent:8186`,
   reachable only from the stack's own network; nothing publishes it).
3. The forwarder passes the write, untouched, to the lead over mutual TLS
   with the node's certificate, trying the leads in the agent's order, and
   gives InfluxDB an answer it knows how to act on (the table below).
   InfluxDB sends each write **chunked**, without saying its size, and the
   lead takes only writes that say it; so the forwarder reads each write
   whole first, in memory (one write is one local write as InfluxDB took
   it, tens of KiB on a Pi; at most 16 MiB, and 24 MiB for all writes in
   flight together, arriving within 2 minutes; one that does not fit now is
   asked to come back in 5 s). Nothing is written to disk on the way. An
   empty write is answered at once: there is nothing to send.
4. While the lead cannot be reached, InfluxDB **keeps the writes in a
   queue** on the node's disk and sends them, in order, once it can.

### The forwarder's connections

InfluxDB 2.9's replication, measured against a real 2.9.1 replicating to
the forwarder (2026-12-01 UTC, after the incident below):

- it opens a **new connection for every queued write** and leaves it open
  after the answer (its client is made anew for each write);
- it sends the queue's writes one after another, and **when any of them
  fails it starts again from the last position it committed**: the writes
  before the failure are sent again (the lead takes them again; a point
  sent twice is one point).

So the forwarder answers **one request per connection** (`Connection:
close` on every answer, and a 204 without a `Content-Length`), which frees
its thread at once. **Every refusal goes out over a fully read body**: a
socket closed with unread bytes is reset, and the client may never see the
answer. A refusal before any of the body (nowhere to send, busy before
reading, a local refusal) reads it after deciding; a refusal on the way
(the spool budget spent, a chunked body above 16 MiB) keeps reading and
discarding to its end. Either way at most `DRAIN_MAX_BYTES` (64 MiB) are
read; a larger body is closed unanswered and counted as `cut`. A request's
body has `CHUNKED_DEADLINE` (2 minutes) in all, **enforced by the listener**
whatever each read does (the socket's own 30-second timeout restarts at
every byte): past it, a read in progress is cut. At most 64 connections are
served at once (`MAX_CONNECTIONS`); one more is closed unanswered,
**counted** (`saturated`, shown in `fleet status`), logged once an hour, and
recorded as answered `0`. Failed connections are logged at most once a
minute, with their count.

**The incident (v2.56.0–v2.58.0; 2026-11-30 21:15 UTC to 2026-12-01 about
00:55 UTC on the staging probe).** The forwarder kept connections alive,
so each of InfluxDB's idle connections held one of its 16 threads for 30
seconds, and the 17th connection was closed unanswered. With more than 16
writes queued (an upgrade of both Pis had left a backlog), every drain got
16 through and failed on the 17th, and InfluxDB rewound: the same 16 writes
reached the lead again and again (each answered 204, so the forwarder's
last answer read 204), and the queue only grew. Reproduced with a real
InfluxDB 2.9.1: 60 queued writes stayed queued, 16 at a time re-sent at
every wake-up; with the fix, 301 queued writes drained in under 10 seconds.

**A queue that does not move.** The agent looks at the replication once a
minute. Queued data that has not gone down (nor drained to empty) for
`STALL_SECONDS` (600) is a stall: `stalled_since` in `fleet status`
(`STALLED:`), in the heartbeat (`ReplicationState.stalled_since`), and in
the doctor's `fleet-probe-sending`. On the lead, the node directory knows
each node's newest point: an active node that reports in, was given a
store, and has no point newer than `DATA_SILENT_SECONDS` (1800) is listed
(`no_new_data` in the lead's status, `no data:` in `fleet status`, DATA `no
new data`): the lead cannot tell why (a stuck data plane, or a probe that
measures nothing), so it says only that. Only the probe's own report makes
DATA `stalled`. `fleet nodes` reads the serving lead's status file; when it
is older than 5 minutes (the lead not running) a replicating node reads
`replicating (not checked)`.

### When the lead or the network is away

Nothing is lost while the queue has room. The queue is 256 MiB by default
(the lead's `FLEET_STORE_QUEUE_MB` sets it for every node), on the node's
InfluxDB volume:

| A Pi at today's write rate | Lasts |
| --- | --- |
| queue of 256 MiB | an estimated **two weeks** without the lead, from the spike's write rate (longer once the exporters write once per cycle); not run to the limit |
| catching up after a 10-minute cut | seconds |

When the queue is full, InfluxDB **keeps the oldest points and drops the
newest** for the lead (the node's own copy is untouched: the gap is only
in the lead's copy). InfluxDB says so only in its own log; the agent
infers it from a queue within 2 % of its limit, and `fleet status` shows
`QUEUE FULL`. Verifying the lead's copy finds that gap afterwards and sends
it again ([Verifying the lead's copy](#verifying-the-leads-copy)).

### What happens to a write the lead does not take

Everything below either reaches the lead or stays in the node's queue,
with one exception, the last row: points the lead's InfluxDB rejects as
invalid. Answers the **lead itself** makes carry `X-Fleet-Refused`;
anything else is the lead's InfluxDB.

Two facts about InfluxDB 2.9's replication shape the table (its source,
`replications/remotewrite/writer.go`, and the staging Pi). It waits for
`Retry-After` **only on a `429`**; on every other failed answer it backs
off on its own, retrying every 3–4 s at first and slowing to at most 15
minutes. And the agent sets the replication's `dropNonRetryableData` on, so
a **`400` makes InfluxDB drop that write** (only a `400`: every other
answer is retried). So when the forwarder wants a write kept and retried
later, it answers **`429` with `Retry-After`** ("held" below), and it
answers `400` only when dropping is the right thing.

| Answer | Means | What happens on the node |
| --- | --- | --- |
| `204` | stored | nothing more to do |
| no answer, or the connection cut mid-write | network, TLS, the lead restarting | InfluxDB sends the whole write again (its retries, then the next new point); a lead that cannot be reached at all is skipped for the next in the list |
| lead `unavailable` (503, `Retry-After`) | the lead's InfluxDB is away, no store for this node yet, or too many writes at once | held for the lead's `Retry-After` (5–300 s). Measured on staging (2026-11-29T00:12Z UTC): with the lead's InfluxDB down, the node's InfluxDB retried every ~10 s, as asked, and drained within 20 s once it was back |
| lead `bad_request` (400) | a body cut short on the way (transient), or a write that is not this node's (a real rejection) | held 15 s; `fleet status` shows `refused: … ('bad_request')` while it lasts. A cut transfer passes at the next try; a real rejection keeps showing, and costs one try per 15 s, never data |
| lead `too_large` (413) | a write over 32 MiB | held 60 s, shown in `fleet status` |
| lead `revoked` (403) | the node is out of the fleet | held 60 s, and the agent asks the lead at once; the revocation then **deletes the replication** ([Revoked](#revoked)) |
| lead `unauthenticated` (401) | the lead does not accept this node's certificate (expired, not its fleet's) | held 60 s, the agent asks the lead at once; `fleet status` says why |
| lead `internal` (500), or a code this agent does not know | the lead failed | passed on: InfluxDB backs off and retries |
| InfluxDB `429`, or a `503` with `Retry-After` (from the lead's InfluxDB or anything else) | busy | held for its `Retry-After` |
| a `503` without `Retry-After`, or another `5xx` | the lead's InfluxDB, or something in front of it, is failing | passed on as it is: InfluxDB backs off on its own and retries |
| InfluxDB `401` / `403` / `404` | the write token or the bucket is gone on the lead | held 60 s (passed on, InfluxDB would retry it every few seconds, forever: the Fleet spike, 3g); the next heartbeat reports no store, so the lead sends a **new token**, applied in place, and the queue drains. `fleet status` shows `token:` meanwhile |
| InfluxDB `400` / `422` | the lead's InfluxDB rejected the points themselves (malformed; `422` is a partial write whose valid points are stored) | answered `400`, which the replication **drops**: that one write is missing from the lead's copy, never from the node. Held instead, it would block every later write behind it until the queue filled. Counted, and shown in `fleet status` (`rejected:`) and the agent's log |
| the forwarder turns the request away itself (`404`, `405`, `411`, `413`, `415`, `501`) | not InfluxDB's write call as expected (a chunked write over 16 MiB, an unknown encoding or transfer encoding) | InfluxDB backs off and retries; every one is counted, and `fleet status` shows `turned away:` with the last status, so a refusal that repeats is never invisible. Until fixed, that write stays at the head of the queue and blocks what follows (InfluxDB offers no way to skip it but dropping it silently), so the `queue:` line grows |
| the forwarder is busy (four writes, or 24 MiB, in flight) | many writes at once (seed and replication) | held 5 s, counted |
| a write from the node's InfluxDB cut short, too slow (over 2 minutes), or with a broken chunked framing | the node's InfluxDB restarting, a bug | the connection is closed without an answer, so InfluxDB sends it again (never a `400`, which would drop it); counted, `fleet status` shows `cut:` |
| no lead can be reached, or the write is cut on the way to it | network, TLS, the lead restarting | closed without an answer; InfluxDB retries; counted, `fleet status` shows `unreachable:`. Measured on staging (2026-11-29T00:07Z UTC): lead down 60 s, 9 attempts, nothing lost, all delivered within 45 s once back |

Every write goes to the lead with its size (`Content-Length`, never
chunked) and at most 32 MiB. Opening the connection to a lead waits at
most 8 s (20 s for all of them in turn), then the lead's answer up to
45 s. The lead takes **four writes at once from all its nodes together**:
with many nodes, or several seeding, "busy" (`unavailable`, retry in 5 s)
is normal and costs nothing. The history seed sends batches of half a
megabyte before compression and waits when the lead says `unavailable`:
for its `Retry-After`, or from one minute doubling to fifteen.

**Only this node's `fleet status` shows the forwarder's counts** (turned
away, cut, unreachable, busy, rejected); the heartbeat carries the
replication's state (queued bytes, InfluxDB's last answer and error) but
not these, so the lead sees a node whose writes are all turned away only
as a queue that grows. See [What is not built yet](#not-built-yet-in-detail).

Two InfluxDB habits worth knowing:

- After InfluxDB restarts, it resends its queue only **once the next point
  is written**. On a measuring node that is seconds; until then
  `fleet status` may show the error from before the restart.
- While the lead is away InfluxDB retries every few seconds at first
  (3–4 s measured), backing off to at most 15 minutes, and logs each
  attempt (Docker keeps its log at 30 MiB). Meanwhile `remainingBytesToBeSynced`
  (the `queue:` line) counts what is waiting; an empty queue still
  leaves an 8-byte file on disk.

### A probe with no store: the spool

On a probe with no store (`SMOKING_PI_ROLE=probe` and
`MEASUREMENT_SINK=spool`, set by `smoking-pi role probe --no-store`;
[the guide](probe-no-store.md)), the spool replaces the replication.

| | |
|---|---|
| **Where** | `/spool/measurements.db` (`SPOOL_PATH`), SQLite in WAL mode, on the compose volume `spool`. Mounted by SmokePing, the traffic meter and the path meter (the writers) only in this mode (`docker-compose.role-probe-no-store.yml`, applied after packaged mode), and by the fleet agent always. The writers run as root and the agent as `nobody`, so the file is mode 0666 and its folder 0777; the volume holds measurements, never a secret |
| **What it holds** | Each write as one row: its line protocol, its precision, its line count and its first timestamp, in arrival order. A row leaves only once the lead stored it (2xx) |
| **Size** | At most 1 GiB, and never takes the disk below 512 MiB. A write past either is refused at the writer (counted: `refused_writes`, `last_refused`). About 13 MB a day of line protocol on a full probe: about 80 days of an unreachable lead |
| **How it travels** | The fleet agent's shipper sends the oldest rows first, about 1 MiB of line protocol per request (gzip), through the same forwarder and store route the replication uses. The lead needs nothing new. Answers: 2xx acknowledged; 400/422/413 bisected down to the single lines refused, which become dead letters; 429/503 and network failures kept and retried after `Retry-After` or a backoff of 5 to 600 s; no route (not enrolled, no store yet) kept, looked at every minute |
| **Dead letters** | Table `dead`: one row per refused line, with the HTTP status, when it was refused, and `tries` (how many times). Never deleted, never sent again by itself. `smoking-pi fleet dead-letters` (agent: `python -m fleet.deadletters list`) groups them by UTC hour and status. `--requeue --all` or `--hour HOUR` moves them back into the sending order with their count. A line refused again returns to `dead` with `tries + 1` |
| **A leftover in store mode** | After `role probe --store --leave-unsent`, the rows left behind are sent by a second shipper beside the replication, until the spool is empty. It then looks every 300 s and never creates the file. The two share the forwarder's four slots |
| **Status** | `python -m fleet.status`, `data.spool`: batches, lines, bytes, pending bytes, oldest unsent point, refusals, dead letters (rows, lines, oldest, hours), the lead's last answer and why the spool waits, `leftover: true` in store mode. `data.replication` carries the same reading in a replicating node's words, so `fleet status` and the doctor read both alike |
| **Switching** | `fleet.drain` (what `role` waits for) waits for the replication queue in store mode and for the spool in spool mode. A leftover spool does not block a switch |
| **Marks** | A switch writes measurement `upgrade` (`phase=start\|end`, `result=ok\|failed`, `change=no_store\|store`) where the points go at that moment: InfluxDB before going to no store, the spool after it, and the reverse coming back |
| **Loss episodes, for the path meter** | The probe cannot see a shared loss episode, so the lead tells it. The lead's alerter, in its run for that probe, applies pathmeter's rule (`common/loss_events.py`, `detect`) to `node-<id>` and writes `fleet_episode` into the `fleet` bucket; the lead reads that every 30 s (`fleet/episodes.py`) and puts the start in `loss_episode`, in its answer to that probe (below). The agent keeps the answer in the spool's `meta` table (`state:loss_episode`, `common/episode_request.py`) and the path meter reads it every 60 s. An episode last told more than 600 s ago is over. Only the start crosses: destinations (the probe's `Targets`), the 5-minute spacing and the hourly cap are the path meter's own. `fleet.status` carries `episodes_told` (`fleet status`: `episode traces:`): true, false (a lead that omits the field), null (a host with a store, no path meter, or no answer yet) |
| **Whether the lead alerts** | The heartbeat answer's `lead_alerts` (below): true when the lead's role is not `lead`, its `alerts` profile is on and its store is InfluxDB. An older lead omits it, which a probe reads as false. The agent keeps the last answer in `enrollment.json` and reports it (`fleet status`: `lead alerts:`) |

### The history seed

Replication only carries what is written after it exists. For what the
node measured **before** it joined (or while it was out of the fleet), the
lead asks once for a **history copy** (`start_seed`): by default the last
`FLEET_STORE_SEED_DAYS` days (30).

- The agent reads the node's bucket **one hour at a time**, turns it back
  into points, and sends them gzip-compressed through the same forwarder
  and the same mutual TLS. Memory stays small (half a megabyte at a time).
- It is **paced**: at most the lower of what the lead asks (64 KiB/s) and
  `FLEET_SEED_KIBPS` on the node (64 KiB/s, half a megabit). A Pi's month
  is roughly 0.15–0.2 GiB: under an hour. It is not in the measurement
  budget's estimate; the uplink meter's measured traffic includes it, as it
  includes everything on the interface. Lower `FLEET_SEED_KIBPS`
  (`smoking-pi config set FLEET_SEED_KIBPS 16`) on a thin uplink.
- It **resumes**: the hour reached is saved, so a restart, a reboot or a
  lead outage continues from there. A point sent twice is still one point
  on the lead (same series, same time), so overlaps never duplicate.

| Seed state in `fleet status` | Means |
| --- | --- |
| `pending` | accepted, waiting for the store to be set up |
| `running` | copying; `copied up to` moves forward hour by hour |
| `paused` | the lead or the node's InfluxDB is away; it continues by itself |
| `done` | the whole range is on the lead |
| `failed` | the lead or InfluxDB refused something a retry cannot fix; the error id is in the agent's log (`smoking-pi logs fleet-agent`). The lead decides whether to ask again. |

### Verifying the lead's copy

Three ways leave a hole in the lead's copy while the node still holds the
points: a full queue drops the newest writes, a `400` makes the replication
drop that write (`dropNonRetryableData`), and nothing written while the
replication did not exist is ever sent. The node and the lead compare
counts, hour by hour, and the node sends again what the lead lacks
(`fleet/reconcile.py` on the node, `fleet/audit.py` and `store.py` on the
lead).

**Counting.** Both sides run the same Flux on their bucket, **one hour per
query** (`S` and `E` one hour apart, on the hour):

```flux
from(bucket: B) |> range(start: S, stop: E) |> count()
  |> group(columns: ["_measurement"]) |> sum()
  |> group() |> keep(columns: ["_measurement", "_value"])
```

A bare `count()` right after `range` is meant to be pushed down to the
storage engine, which then hands Flux one row per series, never the
points; only those rows are grouped and summed. `count` answers an integer
whatever the field's type, so the series' tables merge without a schema
collision. The count is of field values per measurement. Up to 63
measurements are sent by name, the largest first; the rest are summed as
`_other`.

Why one hour, and not a day at once: on a staging Raspberry Pi 4 under its
usual load, the first design's query (an `aggregateWindow(every: 1h, fn:
count)` over the whole span, then a `group` by measurement and hour) took
1.2 s for one hour of a probe's bucket, 21.9 s for six hours, and more than
did not return for a day: the Pi stopped answering during it and its
hardware watchdog reset it. The cost grew faster than the span, and a Pi
short of memory paid for it with its availability. One hour per query (a
fixed span, not a setting) keeps each query's memory and time to that of
one hour.

**Paced.** Count queries take at most 5% of the wall time
(`DUTY`): after a query that began at t and took d seconds, the next starts
no sooner than t + d / 0.05 (a 1.2-second count: the next 24 seconds after
it began; never sooner than 5 seconds). On the node, the first pass, the
recount and the repairs' counts all draw on that one budget; on the lead,
the `fleet-reconcile` thread paces its own queries the same way and takes
the nodes in turn, one hour each. A slower Pi makes the work take longer,
never weigh more. The ledger keeps the number of queries and the seconds
they took (`queries`, `query_seconds` in `reconcile.json`).

**Never what takes a Pi down.** Three more guards, on the node and on the
lead alike (`Guard` in `fleet/reconcile.py`):

- **Memory.** No count and no repair while the host has less than 256 MiB
  available (`MemAvailable` in `/proc/meminfo`, which a container reads
  from the host). On the node, `fleet status` says `waiting: the host has
  … MiB of memory available`; the lead logs it once. Counting goes on once
  memory is back.
- **A slow hour stops counting.** One hour that took 5 seconds or more
  means the host is struggling: counting stops for 6 hours (logged; on the
  node, `fleet status` says `suspended for 6 h`). A host that is always
  that slow suspends again after each resume, and its copy then stays
  unverified past the watermark: the doctor's warnings say so, the Pi
  stays up.
- **A query that answers nothing in 30 seconds is abandoned** (the
  client's read timeout on the node's and the lead's InfluxDB). Closing
  the connection is expected to cancel the query in InfluxDB too.

**Settled hours only.** The node counts an hour once its end is 30 minutes
(`SETTLE_SECONDS`) before a moment at which it saw its replication queue
drained (64 KiB or less waiting): every write for that hour has then gone
through the queue, delivered or dropped. While the queue does not drain
(the lead away, a stall), nothing is counted, so a delay is never a hole.
And nothing is counted, recounted or repaired unless the queue was seen
drained in the last 10 minutes: a point written late with an old timestamp
(an exporter catching up) sits in the queue like any other, so its hour,
however old, is in flight until the queue drains.
While a history seed is pending, running or paused, verification waits
for it. Every 12 hours the node counts the last 24 hours again, one hour per
query: points written late into an hour already verified reopen it.

**The exchange.** The lead sends a `reconcile` directive to a node whose
capabilities hold `reconcile`, with `since` (where its copy is meant to
start: the history seed's start, else the bucket's creation, rounded up to
the hour) and its store id. The node then reports in every heartbeat
(`HeartbeatRequest.reconcile`): where it stands, and at most 48 newly
counted hours (`digests`), each once (again after 15 minutes without a
verdict, or after a heartbeat that failed). The lead records them
(`reconcile_windows` in the registry) and answers at once; its
`fleet-reconcile` thread counts the same hours in `node-<id>` and writes a
verdict per hour: `complete` when, for every measurement, it holds at
least as many values, else `missing`. The lead compares with its own
counts unfolded, so a measurement the node named is never hidden in the
lead's `_other`. A count per measurement does not tell which series the
values belong to; replication loses whole batches, so that is enough for
the holes it leaves. The next heartbeat's answer carries
the verdicts (a `reconcile` directive) and the rows are deleted. A verdict
on a count the node has since changed is ignored.

**The watermark.** `verified_through`: every hour from `since` to it is
confirmed complete. The node's ledger (`reconcile.json`, no secret) holds
only the hours not yet confirmed (so a permanent hole does not grow it),
and the counts of the last 24 confirmed hours for the recheck, which
recounts those every 12 hours and reopens one that changed (points written
late, also into an hour that was empty). An hour with nothing on the node
is complete without asking. A ledger that does not read is logged and
started over at the lead's next ask.

**Repair.** A `missing` hour is sent again with the seed's own code (one
hour, gzip batches, the store route), paced like the seed (the lower of
the directive's `max_bytes_per_second` and `FLEET_SEED_KIBPS`), on the
seed's thread after the seed, and only while the replication queue was
seen drained in the last 10 minutes. Then it is counted again and judged
again. After three tries (a try counts even when the recount after it fails) it
is `unrepairable` (it stays a hole, the doctor warns) and is tried again
once a day. A repaired hour stays counted as a hole until the lead's
verdict on its new count. A point sent twice is still one
point.

**Authority.** The node decides what is missing, never what the lead may
keep: "complete" is "at least as much". A node that lost its data sees its
hours complete (`lead_more`), and the lead keeps its history. Nothing here
deletes or expires a point anywhere; `verified_through` is only a fact a
later, opt-in feature could use.

**Not covered: points lost on the lead after the hour was verified.** Only
the node's counts reopen an hour. If the lead loses points of an hour it
had confirmed (deleted by hand, a disk restored from an older backup into
the same store), nothing notices: the node's count did not change, and the
lead does not recount on its own. A new store (another `store_id`) or a new
`since` starts the check over from the beginning, so a lead replaced or a
store set up again is covered; a lead that keeps its store id but not its
data is not.

**Versions.** Nothing here needs a protocol version: an older lead ignores
the capability and the field and never sends the directive; an older node
does not hold the capability, so it is never asked (and would answer an
unknown directive `ignored`).

| Cost (measured on a loaded staging Pi 4, InfluxDB 2.9.1: one hour, 397 series, 25 k values) | |
| --- | --- |
| One count query | 0.6 s (0.85 s through the `influx` CLI, whose own cost is 0.27 s); counted in storage (`ReadWindowAggregate`); 113 KB of Flux memory at most, against 4.2 MB for the first design's query on the same hour; available memory did not move |
| Count queries on the node | one per hour of the lead's range, once (720 for the default 30 days: about 7 minutes of counting, spread over about 2.5 hours by the pace); then one per new hour, plus the 24-hour recount every 12 hours: about 72 queries a day, under a minute of counting a day |
| Count queries on the lead | the same, per node, paced on the lead's own budget |
| Wire | about 30 bytes per measurement and hour each way (~11 KB a day with 15 measurements); the first pass over 30 days ~0.3 MB |
| Repair | the bytes of the missing hours, gzip-compressed |

### Reading `fleet status`

```bash
smoking-pi fleet status
```

```text
  store:      https://fleet.example.net:8443/fleet/store (bucket node-6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b), replicating since 2026-11-27T12:00:00Z
  queue:      3.0 MiB waiting, limit 256.0 MiB; InfluxDB's last answer: 204 (as of 2026-11-27T12:01:00Z; looked at once a minute)
  seed:       running, 2026-10-28T12:00:00Z to 2026-11-27T12:00:00Z, copied up to 2026-11-10T00:00:00Z, 41.5 MiB sent at most 64.0 KiB/s
```

| Line | What it tells you |
| --- | --- |
| `store` | where the data goes, and since when. A lead has several addresses, and a probe at another site may reach only some: `replication works through this address of the lead. The address the lead gave, ..., has not answered from this node since the agent started` is that, and nothing to fix when that address is on a network this site does not reach; `answered until <time> and not since` is an address that used to answer from here. `the lead answers through this address, but did not take the last write (HTTP <code>)`: see `refused` or `token`. `the last write did not get through`: one write lost on the way, which InfluxDB sends again. `NOT REACHING THE LEAD: the last <n> writes got through to none of its addresses` (three or more in a row) is a problem: the measurements stay queued on this node and InfluxDB keeps retrying (see `queue`, `unreachable` and `STALLED`). `none named by the lead yet`: the lead has no store (its InfluxDB is away, or it runs ClickHouse); `received, not set up yet`: the node's InfluxDB has not taken the replication (see `data error`); `this host's own InfluxDB`: a lead that measures sends nothing to itself |
| `queue` | bytes waiting for the lead, and the last answer InfluxDB got (from the forwarder: `429` when held), as of the time shown; the agent looks once a minute, so right after a change it may lag by that much: `204` is fine; `none yet` means nothing was sent so far; `none (the store cannot be reached)` is a network or TLS failure; `429` is the write held (the `last error` line says why) |
| `last error` | InfluxDB's own words about the last failed send |
| `QUEUE FULL` | see above |
| `seed` | the history copy, as in the table above |
| `data:  not sent` | this node has no data plane, and why (a ClickHouse install) |

`smoking-pi fleet status --json` has the same under `data`: `store_id`,
`store_url`, `applied`, `applied_at`, `local`, `replication`
(`remaining_bytes`, `max_queue_bytes`, `latest_response_code`,
`latest_error`, `queue_full`), `seed`, `forwarder` (writes passed on, kept
queued, unreachable; the last status; the lead's last refusal,
`last_refused` and `last_refused_at`, and `last_accepted_at`, when the
lead last took a write: a refusal older than that is shown as recovered;
`last_store`, the address of the lead the last write went through, and
`store_answered_at`, when each current address last answered a write
since the agent started, and `unreachable_streak`, writes in a row that
got through to no address) and `error`.

### Leaving, with data

```bash
smoking-pi fleet leave            # waits up to 15 minutes for the queue
smoking-pi fleet leave --wait 3600
smoking-pi fleet leave --force    # no wait
```

Removing the replication **throws away its queue** (InfluxDB has no pause),
so `fleet leave` first waits for the running agent to send everything
queued, showing what is left:

```text
Sending what is still queued for the fleet store first (at most 900 s; --force skips this).
  2.1 MiB still to send (of 2.1 MiB); the store's last answer: 204
The queue is empty: everything this node measured has reached the store.
Left fleet 0b1e2f3a-0000-4000-8000-000000000001: the lead was told, and the key and certificate are removed.
This installation is standalone again. Its measurements and history are untouched.
```

Then it tells the lead, removes the replication and the remote from the
node's InfluxDB, and removes the credentials. If the queue does not empty in
time (the lead is down), **nothing is removed** and the node stays in the
fleet: try again later, or `--force` to leave now; what was still queued is
dropped from the queue (it stays in the node's own data, and a re-join
copies the gap). **Leaving never deletes a measurement on the node.**

**Joining again** sets everything up anew, and the lead asks for a copy of
the gap since the node left.

### Revoked

When the lead revokes a node, its writes are refused at once. The agent
learns it on the next refused write or heartbeat, and **deletes the
replication and the remote** from the node's InfluxDB (otherwise InfluxDB
would retry the dead token every few seconds, forever). What was
queued is dropped; the node's own data stays, and it measures on as a
standalone node. `smoking-pi fleet leave` clears the rest.

## Data: what the lead stores

The lead keeps a copy of every node's measurements, so it can show them
together. Each node still keeps its own full history; the lead's copy is
in addition, never instead.

The node's side of the same path is [Data: what a node sends](#data-what-a-node-sends).

### Where a node's data lands

On the lead's own InfluxDB (the one the Pro stack runs), **one bucket per
node**, named `node-<node_id>`. The bucket is the attribution: the
measurements arrive exactly as the node wrote them, with no extra tag, so
the same queries and dashboards work on any node's bucket.

How it gets there:

1. When a node joins, the lead creates its bucket and a **write-only token
   for that bucket alone**, and gives both to the node in the answer to its
   enrollment. The node cannot read anything, list other buckets, or write
   anywhere else.
2. The node's InfluxDB replicates every new measurement (InfluxDB's own
   replication, queued on the node while the lead is away), through the
   node's fleet agent, to the lead's HTTPS port: the same port and the
   same mutual TLS as the heartbeats. The node's `influxdb` service is not
   reconfigured or restarted for it.
3. The lead checks the client certificate (this node's, not revoked) and
   that the write is for this node's bucket, then passes it unchanged to
   its InfluxDB, which checks the token. Anything else is refused.
4. Once the node replicates, the lead asks it once to **copy its history**
   (replication carries only new writes): the last `FLEET_STORE_SEED_DAYS`
   days (30 by default), rate-limited to 64 KiB/s. A point copied twice
   overwrites itself; nothing is duplicated.

The lead's InfluxDB never needs to be reachable by nodes: only the lead's
port (`FLEET_LEAD_PORT`) does. The Pro stack publishes InfluxDB on port
8086 for tools on your own network; Fleet does not use that port, but a
node's write token would be accepted there too (for its own bucket only).
That is one reason revoking a node deletes its token, not just refuses its
certificate. If nodes reach the lead over a network that is not yours,
keep 8086 closed to it (a firewall on the lead).

### Nothing in front of the lead

**Nothing that answers on its own in front of the lead's port.** The
nodes take a `400` they did not get from the lead itself (no
`X-Fleet-Refused` header) for the lead's InfluxDB rejecting the points,
and their replication **drops** that write
([What happens to a write the lead does not take](#what-happens-to-a-write-the-lead-does-not-take)).
A reverse proxy or a load balancer that answers `400` for a transport
problem (a header too large, a timeout) would make nodes drop data. Nodes
need the lead's port as it is: TCP straight through, TLS ended by the
lead (mutual TLS needs it anyway).

### Where the lead listens

`SMOKING_PI_LISTEN_ADDRESS` (env file, `## Published ports`; typed `ipv4`)
is the one host address every port Pro publishes is bound to: InfluxDB
8086, Grafana 3000, the web admin 8080, the lead's `FLEET_LEAD_PORT` and,
with ClickHouse, 8123 and 9000. The config API (5000) and PostgreSQL
(5432) stay on `127.0.0.1` either way. The host-network services (the MCP
server on loopback, the alerter, mDNS, the DNS observer with its own
`DNS_BIND`, the meters) publish nothing themselves, but several of them,
and the `smoking-pi` command, reach InfluxDB, Grafana and ClickHouse on
`localhost`; so with the setting on, `smoking-pi` adds
`docker-compose.listen.yml`, which publishes each of those ports on
`127.0.0.1` too. Someone running `docker compose` by hand on such a host
adds `-f docker-compose.listen.yml` as well, or those services lose their
database (prefer `smoking-pi up`, which does it). Basic and
Standard do not read it: they lead no fleet. The guide is
[A lead outside your home](fleet.md#a-lead-outside-your-home).

**Rendering.** The compose file interpolates it only where it is set:
`"${SMOKING_PI_LISTEN_ADDRESS:+${SMOKING_PI_LISTEN_ADDRESS}:}8086:8086"`
for the ports that named no address (Docker's every address, IPv6
included), `"${SMOKING_PI_LISTEN_ADDRESS:-0.0.0.0}:8080:8080"` for the two
that named `0.0.0.0`. Unset or empty, `docker compose config` is byte for
byte what it was before the setting existed, for every overlay
(ClickHouse, packaged, the dedicated lead role); CI checks that, and that
with it set, and the loopback overlay added, every published port is on
that address and on `127.0.0.1`, and on nothing else.

**Setting it.** `smoking-pi fleet lead listen tailscale | ADDRESS | all`;
`config set` refuses the key and names the command.

- `tailscale` is `tailscale ip -4`'s first line. Refused: no `tailscale`
  command; no address (logged out, stopped); an address no interface
  holds (`tailscaled --tun=userspace-networking`).
- `ADDRESS` must be a dotted IPv4 address the host holds now (`ip -4 -o
  addr show`). `0.0.0.0` is refused in favor of `all`; IPv6 is not taken.
- `all` writes the key empty.
- With the `fleet-lead` profile on and `FLEET_LEAD_URLS` set, each lead
  URL's host is compared with the address: an IPv4 literal leads there
  only if it is that address; an IPv6 literal never does; a name leads
  there if the host resolves it (`getent ahostsv4`) to that address, does
  not if it resolves it to others only, and is *unknown* if it does not
  resolve it. When no URL leads there and none is unknown, the command
  refuses and names `fleet lead addresses https://<address>:<port>`
  (`--force` goes on: a port forward in front of the host). Others are
  listed. On a probe (no `fleet-lead` profile) the URLs are another host's
  and are not compared.
- Then it writes the key and recreates the enabled services that read it
  (the same path as `config set`), and says when the result is public:
  `all` on an uplink with a public address, or a public address named.
- `--no-apply` writes it after the same checks and recreates nothing: for
  a host whose stack has not started yet, so that its first `up` (or `role
  lead`) already publishes on the address.

`fleet lead addresses` (for this lead, no LEAD given) refuses new
addresses none of which leads to a set listen address, by the same
comparison. `fleet init` warns: with no listen address on a public uplink,
that the ports are open and which command closes them; with one, any
URL that does not lead to it. `smoking-pi url` and the commands that print
this host's address print the listen address when it is set.

**Boot.** A port bound to an address the host does not hold makes its
container fail to start, and the containers Docker restores at its own
start are not retried. The unit (`packaging/systemd/smoking-pi.service`)
is ordered `After=tailscaled.service` (ordering only; no `Wants=` or
`Requires=`, so a host without Tailscale is unaffected). Its `smoking-pi
up` (`listen_ready`, `cli/lib/core.sh`) checks the address off a terminal
every 2 seconds for up to `SMOKING_PI_LISTEN_WAIT` seconds (300); on a
terminal it does not wait. Then `compose_up` recreates, with `up --no-deps
--force-recreate`, the services `listen_unbound` names, and runs `compose
up` for the rest. Those are the containers of a service the stack runs
now, with port bindings, that are either exited with Docker's "cannot
assign requested address" in `State.Error`, or running with no network;
never a service the host's role leaves out, and, on an `up` that names
services, only those (an `up` with any other option, such as `--no-start`,
recreates nothing). Starting a container that failed that way is not
enough: on Docker 29 it then runs with `NetworkSettings.Ports` and
`.Networks` empty while `HostConfig.PortBindings` still lists its
bindings, and `docker restart` does not repair it (seen on a lead,
reproduced on 29.1.3); a new container publishes. When the wait runs out,
nothing is recreated (it could not bind either): `up` says so, starts the
rest, and the next `smoking-pi up` once the address is back finishes.
Unset, nothing is inspected. Rejected alternatives:
`net.ipv4.ip_nonlocal_bind=1` changes how every program on the host binds,
and turns a mistyped address into ports that bind and never answer, with
nothing saying why; a container restart loop cannot help, because the
failure is Docker's port allocation before the container exists.

**Probes need nothing.** A lead URL on a tailnet address is a URL like any
other: `protocol.valid_https_url` refuses only link-local, unspecified and
multicast literals (`100.64.0.0/10` passes), the agent tries the lead list
then `FLEET_LEAD_URLS` in order (`Agent.lead_order`), and the forwarder
sends the replication to the store under the lead's first URL, failing
over to the same path under the others in that order
(`forwarder.store_targets`), over the same mutual TLS. The lead
roster, the epoch and standbys work on the URLs, never on how the host
reaches them. The lead's server certificate names every lead URL's host,
the tailnet address included, as for any address.

**The doctor.** `public-address` is `ok` on a public uplink when the
listen address is not public, and warns, naming `fleet lead listen
tailscale`, when the ports are on a public address (by default on a public
uplink, or by choice). `listen-address` (`--live`, skipped when unset)
fails when the host does not hold the address, when a publishing
container has a binding (`docker port`) on another address than it or
loopback (created before the setting: `smoking-pi up` recreates it), when
nothing answers on the address at the lead's port, and when the lead's
port answers on the uplink's own address too.

### What it costs

From the Fleet spike's measurements (InfluxDB 2.9, a node at the real 300 s
step; amd64, so take them as orders of magnitude for a Pi):

| What | Per node | Notes |
| --- | --- | --- |
| Lead disk | about 5 MiB a day: **1.7 GiB more every year** | growth, not a ceiling: by default the lead keeps everything, so the store grows for as long as nodes send (10 nodes: about 17 GiB a year). An upper bound on the rate: the spike's values were random, real latency series compress better. A small disk: set a limit ([Keeping and deleting data](fleet.md#retention-what-the-lead-keeps)). |
| Node uplink | about 50 MiB a day up, 10 MiB down | almost all of it per-request HTTP overhead; the exporters writing once per cycle instead of once per target cuts it several times. Not in the measurement budget's estimate; included in the uplink meter's measured traffic. |
| History copy | 30 days: about 0.15–0.2 GiB, under an hour | once, when the node first replicates (and the gap after it rejoins). |
| Node queue | up to `FLEET_STORE_QUEUE_MB` (256 MiB) on the node's disk | while the lead is unreachable: an estimated two weeks at the spike's write rate. When it is full the node drops the **newest** points, and only its log says so. |
| Lead CPU | about 1 % of a core per node | the lead's InfluxDB, plus the lead passing each write on. |

### Seeing where each node stands

```bash
smoking-pi fleet nodes
```

```text
NODE      NAME        SITE    STATE               LAST SEEN  VERSION  DATA           CERTIFICATE UNTIL
0b1e2f3a  Lead Pi     Home    active (this lead)  12 s ago   2.56.0   local bucket   2027-02-25
6f1c2a3b  Kitchen Pi  Home    active              40 s ago   2.56.0   replicating    2027-02-25
7a2b3c4d  Office *    Work *  active              2 min ago  2.55.0   token sent     2027-02-20
* set on this lead (smoking-pi fleet label), whatever the node calls itself
```

The **DATA** column:

| Value | Means |
| --- | --- |
| `local bucket` | this lead itself: its data is its own bucket (`INFLUX_BUCKET`), not a copy |
| `local (unconfirmed)` | this lead itself, but its InfluxDB did not answer, or has no bucket by that name |
| `replicating` | the node's last heartbeat says it replicates to this lead |
| `token sent` | the node has its bucket and token, and does not replicate yet (an older node, or one still setting up). A node that says it can replicate but does not report this store gets a fresh token, at most every 15 minutes; at once when it holds none that writes here (its row closed, no token, or its token no longer in this lead's InfluxDB: deleted by `smoking-pi` moving the lead to its own credential or rotating it, or by hand). |
| `pending` | the bucket exists, no token yet (the lead's InfluxDB was away when the node joined; the next heartbeat brings it) |
| `closed (kept)` | revoked or left (or, on a retired lead, every probe): no token, writes refused, data kept |
| `no_store` (`NO STORE here yet`) | on the active lead, an active node that can replicate, with no token that writes here (its row closed by an earlier move, none, or no token), while this lead's store is ready: its next heartbeat gives it one (reopening a closed row and asking for the gap). Still so 30 minutes after it joined or this lead took the role, it is listed under `no_new_data` like any silent probe (`fleet status`, the doctor). |
| `store_unavailable` (`no store: the lead's InfluxDB is not available`) | the same node while this lead's InfluxDB does not answer: no store can be given now; not counted as a silent probe (the store's own state says what is wrong) |
| `no_replication` (`- (sends no data: no replication)`) | an active node whose last heartbeat says it cannot replicate (an older agent, a ClickHouse probe): it sends no data by design; never a fault |
| `stalled` (`STALLED: its queue does not move`) | the node reports that its queued data has not moved for 10 minutes (`stalled_since`) ([A probe sends nothing](fleet.md#a-probe-sends-nothing)) |
| `no_new_data` (`no new data`) | the node reports in, but this lead has had no new point from it for 30 minutes: its data does not arrive, or it measures nothing |
| `unchecked` (`replicating (not checked)`) | `fleet nodes` while the lead's service is not running: its view of the data is not available |
| `-` | no data on this lead (no store, or its data was deleted) |
| `…, history here starts DATE` / `…, lacks DATE to DATE` | after any of the above: part of this node's history is on another lead (`history` below) |

### `fleet nodes --json` {#fleet-nodes-json}

`smoking-pi fleet nodes --json` prints one object per node, for scripts
(the lead's Grafana reads the same through its node directory:
[Seeing the fleet](fleet.md#seeing-the-fleet)): `node_id`, `node_name`, `site_name` (and
`name_set_by`/`site_set_by`: `operator` or `node`), `state` (`active`,
`revoked`, `left`, `conflict`; `null` for a lead whose own agent has not
joined its fleet, which is listed all the same), `last_seen`, `version`,
`lead_epoch` (the epoch of the lead list its last heartbeat said it holds:
[The lead roster and the epoch](#the-lead-roster-and-the-epoch)), `is_lead`
(`true` for this lead's own installation), and

| Field | What |
| --- | --- |
| `data` | `location` (`bucket`, `local` or null), `state` (the DATA column: `local`, `unknown`, `replicating`, `stalled`, `no_new_data`, `unchecked`, `token_sent`, `pending`, `closed`, `no_store`, `store_unavailable`, `no_replication`, `none`), `stalled_since` (as the node reported it), `newest_point` (when this lead sees nothing new from it), `bucket_name`, `bucket_id`, `token_issued_at`, `closed_at` |
| `replication` | the replication state the node last reported (bytes queued, last response code and error, whether its queue overflowed) with `reported_at` |
| `seed` | the history copy's progress as the node last reported it, with `reported_at` |
| `seed_requested` | what the lead asked for: `since`, `until`, `sent_at`, and the node's `result` |
| `keeps_history` | `false`: a probe with no store, whose history is only where it sent it; `null`: no heartbeat from it yet |
| `history` | null, or what this lead's copy lacks because another lead led then: `starts` (nothing from before it is here; null on a lead that led before too) and `missing`, a list of `since`/`until` periods |

### Revoking and deleting, in detail

- Revoking refuses the node's writes at once (by its certificate) and
  deletes its write token. A token the lead created just before a crash,
  and never recorded, is found and deleted within the hour.
- A node leaving does the same: token deleted, data kept. Joining again
  with a new join string reuses the same bucket, with a new token, and the
  lead asks for a copy of the gap since it left.
- `fleet delete-data` checks again, in the same transaction as the delete,
  that the node is not active, so a node that rejoins while you type keeps
  its data; and only a bucket named `node-<node_id>` can ever be deleted
  this way. It never touches the `fleet` directory bucket.
- `FLEET_STORE_RETENTION_DAYS` is applied by the lead when it restarts, to
  every node bucket and to the `fleet` bucket ([Retention](fleet.md#retention-what-the-lead-keeps)).

### A lead that also measures

With `FLEET_LEAD_MODE=node` (the default) the lead is a node of its own
fleet. Its data is its own bucket: it gets no `node-` bucket and no token,
and it never replicates to itself. `fleet nodes` lists it first, its STATE
`this lead` (or `active (this lead)` once its own agent joined: `fleet init`
and `fleet lead promote` join it, `fleet join --self` on a lead set up
before), as the Fleet
views write it (`directory.state_text`), with `local bucket` as its data.
Until its agent joins it is in no registry, so its name and site are its
`FLEET_NODE_NAME`/`FLEET_SITE_NAME`, and `fleet label` refuses it with
that sentence.

### A lead on ClickHouse

Fleet's data plane is InfluxDB replication. A lead installed with
`TSDB_TYPE=clickhouse` has **no store**: nodes still join, heartbeat and
show in `fleet nodes`, but no data is collected, and `fleet status` says so:

```text
  store:      none: this lead runs ClickHouse, and Fleet's data plane is InfluxDB (nodes enroll and heartbeat; no data is collected)
```

### When the lead's InfluxDB is away

Nothing stops: nodes still join and heartbeat, and a node that joins then
gets its store from a later heartbeat. Writes are answered "try again"
(`503` with `Retry-After`; the node's agent passes it to its InfluxDB as a
`429` with the same `Retry-After`, the one answer InfluxDB waits out) and
wait in the node's queue. `fleet status`
shows `store: unreachable` until InfluxDB answers; the lead asks again every
minute.

## The lead's views, inside

The guide's [Seeing the fleet](fleet.md#seeing-the-fleet) shows the six
dashboards. How they are put together:

- **Provisioned on a lead only.** The `smoking-pi` command adds
  `editions/pro/docker-compose.fleet-lead.yml` to the stack when the
  `fleet-lead` profile is on, on an InfluxDB install. That file sets
  `FLEET_VIEWS=on` for Grafana, whose entrypoint then adds the Fleet
  dashboard provider (`provisioning/dashboards-fleet`, baked into the
  `grafana` image). A standalone install or a node renders the stack
  without the file, so its Grafana service is exactly what it was and is
  never recreated for Fleet. Turning the lead on (`fleet init`, or
  `smoking-pi enable fleet-lead`) applies the profiles to the whole stack,
  which recreates Grafana once; turning it off (`smoking-pi disable
  fleet-lead`) recreates it without the provider.
- **No plugin, no new datasource, no new port.** The views read the
  stack's own InfluxDB datasource.

### Headline quality

What "headline quality" is: every 5 minutes the lead reads each node's
latest ICMP measurement per target within the last 30 minutes (a node's
newest point reaches the lead up to about 15 minutes late: its probe step,
its exporter's cycle, replication), the DNS wizard's targets left out, and
writes the **median across targets of their medians** and the **mean of
their loss**. Over a range, the table shows the median and the mean of those
summaries. It is a summary of what the node sees, not a measurement of its
own: a node that measures different targets from another one has a
different headline. The summaries begin when the lead began writing them:
the history a node copies to the lead fills its own views (**Views**), not
these lines, and a new lead's charts start empty.

![Fleet – Nodes over seven days: the node table, then Median latency per node and Loss per node with one line per node on one axis, and Queued on each node for this lead with one spike on the probe Cabin](img/fleet-nodes.png)

*The headline lines on Fleet – Nodes, made from invented data: the median
latency and mean loss summaries of three nodes over a week.*

### How the dashboards are generated

The four per-node views are **generated** from the standalone dashboards
(`shared/scripts/build-fleet-dashboards.py`), never maintained by hand: a
change to the Overview, Connectivity & Quality, Target Detail or Internet
Topology reaches the lead's copies at the next release, and a test fails
until they are regenerated. Every `bucket: "smokeping"` becomes the bucket
the **Node** picker chose, links between them carry the node, and a link to
any other standalone dashboard is dropped (it would show the lead's own
data under the probe's name). Where a panel reads what only a node's own
optional service writes (Connectivity & Quality's inference episodes and
path segment, the topology's traces), the copy's empty state names that
service and says to turn it on on the node itself, in a neutral color. For
maintainers, `shared/scripts/check-fleet-flux.py` runs every query of the
six Fleet dashboards, each per-node view once for every node bucket (a
lead on Wi-Fi, a probe on a wired uplink, a probe with no data), and every
query the lead runs itself against a real InfluxDB 2 (`--fixture` on a
throwaway one, twice: a fleet with probes, then a lead no probe has joined;
read-only on a lead), since no unit test can run Flux.

The pictures of the Fleet views in these guides are never captures of a
real fleet, whose views show private host names, sites, addresses and
networks. After a change to a Fleet dashboard, a maintainer retakes them
from a clone of the repository with `smoking-pi fleet doc-images`: a
throwaway InfluxDB and Grafana on loopback (compose project
`fleet-doc-images`, ports 18086 and 13000) provisioned with the clone's
Fleet dashboards, a week of invented measurements for three invented nodes
at two invented sites (documentation addresses and AS numbers), the fleet
rows written by the lead's own code, headless Chromium at a fixed window
size, and then everything removed. It never touches an installed stack,
and on an installed package it refuses: there are no docs to write into.
`--keep` leaves the scratch stack up to look at and `--down` removes it.

The lead's own row carries the release the lead runs (`SMOKING_PI_VERSION`
on the `fleet-lead` service), current even while its own agent is
stopped or not yet restarted after an upgrade; only on a source checkout
(`dev`) does it show what that agent last reported. No row links to a probe's own Grafana:
the registry holds no address for a probe, and the one its requests come
from is a NAT's or a published port's. A link would need the probe to
report the URL it is reached at (set on the probe, checked by the lead),
which the protocol does not carry today.

### How names and states get there

The names, sites and states live in the lead's registry; the measurements
live in InfluxDB buckets named by node id (`node-<node_id>`). The lead
joins the two by writing a small **node directory** into a bucket of its
own, `fleet`, on its InfluxDB, every minute:

| Measurement | Written | What it holds |
| --- | --- | --- |
| `fleet_node` | every minute, one point per node | name, site, state, last heartbeat, version, data state, queue, history copy progress, the newest point's time, and which bucket holds its data |
| `fleet_quality` | every 5 minutes per node with data here (every minute while it has none in the last 30 minutes) | the headline: median latency across its ICMP targets, mean loss, how many targets |
| `fleet_category` | with it | the same per category of targets |
| `fleet_target` | every hour per node (every 5 minutes while it has none) | which targets each node measures, per layer (`layer` is the measurement: `latency`, `tcp_latency`, `http_latency`, `dns_latency`), with the probe step when known |
| `fleet_episode` | by the lead's alerter, every minute while a [probe with no store](#a-probe-with-no-store-the-spool) is in a shared loss episode, and once when it ends | `start`, and `until`: when the episode ends unless another lossy cycle arrives (both Unix seconds; 0 and 0 once over) |

Every point is tagged with the node id only: a name is a field, so renaming
a node never starts a new series, and the views show the new name within a
minute (`smoking-pi fleet label …`). The pickers read only the last minutes
of the directory, so a renamed node never lingers under its old name, and a
node whose data was deleted (`fleet delete-data`) leaves the pickers; it
stays listed in **Fleet – Nodes** (revoked and left nodes stay in the
registry), with Data `-`.

The `fleet` bucket follows the lead's retention (`FLEET_STORE_RETENTION_DAYS`:
by default it keeps everything), so the directory is also a history: when a
node went silent, when its queue filled. It is small (a few points per node
per minute). `fleet delete-data` never touches it.

**Cost**, by design: the views read the `fleet` bucket, a few points per
node per minute, never every node's bucket at once; the lead's queries into
the node buckets are bounded (the last 30 minutes every 5 minutes, the last
2 hours every hour, one node at a time), on a thread of their own, so a slow
InfluxDB never delays the lead's heartbeat answers or its health; a round
stops at the first InfluxDB that does not answer and is tried again a
minute later. Fleet – Compare reads one target
from at most eight node buckets. The per-node views read one node's bucket,
as the node's own Grafana reads its own.

### Limits of the views

- **InfluxDB only.** A lead on ClickHouse has no store, so no Fleet folder
  ([A lead on ClickHouse](#a-lead-on-clickhouse)); its nodes still appear in
  `smoking-pi fleet nodes`.
- **Compare draws 8 nodes at a time**; Fleet – Nodes has no such limit.
- **Headline quality is ICMP**, and starts when the lead runs this release:
  the history copy brings a node's past measurements, not past summaries,
  so Fleet – Nodes' charts begin when the lead began writing them (the
  per-node views read the measurements themselves and show the whole copy).
  The summaries are not rebuilt from the past: that would read every node's
  whole history once, for charts the per-node views already draw.
- **The directory is the lead's view**: it is as fresh as the lead's last
  write (a minute) and the node's last heartbeat. When the `fleet-lead`
  service stops, the table empties within five minutes and **Directory
  written** turns red; the data in the node buckets is untouched.

## Secrets in detail {#secrets-in-detail}

| Secret | Where | Never in |
| --- | --- | --- |
| Join token | nowhere on the node: read by `fleet join` from the terminal or stdin (never an argument), passed on stdin to the enrollment, sent once; the lead keeps its SHA-256 only | arguments, the environment, the env file, logs, `repr`, status |
| Node private key | `fleet-agent-state`: `node/key.pem`, mode 0600 | any message |
| Store write token | `fleet-agent-state`: `node/store-token`, 0600; and the node's InfluxDB, inside the `smoking-pi-fleet` remote (it never shows it back) | logs, status, heartbeat, `seed.json` |
| InfluxDB operator token (node side) | the env file (`INFLUX_TOKEN`), passed to `fleet-agent` to set up and watch the replication and read the history | logs, status, any message |
| Root key | the lead that ran the fleet's creation, `lead/ca/root-key.pem`, 0600, until `fleet ca offline-root` moves it to a file you keep, or `fleet ca export-root` then `remove-root -` to a password manager | any message, a terminal |
| Intermediate key | `fleet-lead-state`: `lead/ca/intermediate-key.pem`, 0600 | any message |
| Lead TLS key | `fleet-lead-state`: `lead/tls/server-key.pem`, 0600 | any message |
| Join tokens | the lead's registry (`lead/registry.db`, 0600), as SHA-256 only | logs, status |
| Store write token (lead side) | nowhere on the lead: InfluxDB keeps it hashed and shows it only when created; the lead hands it to the node in the same exchange and keeps only InfluxDB's id for it, to delete it | the registry, logs, status, `fleet nodes` |
| The lead's InfluxDB credential | the env file (`FLEET_LEAD_INFLUX_TOKEN`), written by the command, never by hand; passed to `fleet-lead` as its `INFLUX_TOKEN`. A token of the InfluxDB user `smoking-pi-fleet-lead` that may create, change and delete the org's buckets and bucket tokens and nothing else ([Who holds which credential](#who-holds-which-credential)) | logs, status, any message |
| The lead's InfluxDB user | the env file (`FLEET_LEAD_INFLUX_USER`): the id of the user that credential belongs to, written by the command with it. Not a secret; it is how a rotation or `disable fleet-lead` finds that user whatever it is called now, and the credential cannot change it | — |
| InfluxDB operator token (lead side) | the env file (`INFLUX_TOKEN`), passed to the host's other services that write InfluxDB, **not** to `fleet-lead`; the command hands it, on stdin, to the one-off container that mints and retires the lead's credential | logs, status, any message, the serving `fleet-lead` container |

### Who holds which credential {#who-holds-which-credential}

The `fleet-lead` container is the one service the probes reach, so it is
the one whose takeover matters most. Until this release it ran on the
host's InfluxDB **operator** token: whoever took it over administered
InfluxDB (every user, token, bucket, task and setting). It now runs on a
credential of its own, minted by `smoking-pi` as the operator in a one-off
container (`fleet/credential.py`), never inside the serving one.

What the lead does in InfluxDB, and what each call needs (InfluxDB 2.x
OSS, `authorization/middleware_auth.go`, `tenant/middleware_*_auth.go`,
`authz.go`):

| The lead's call | Where | InfluxDB 2 permission it needs |
| --- | --- | --- |
| Find the org by name (`GET /api/v2/orgs?org=`) | `store.py`, `directory.py` | read `orgs/<org id>` |
| Find, create a node's bucket and the `fleet` bucket; set retention; delete a node's bucket (`fleet delete-data`) | `store.py`, `directory.py` | read and write the org's `buckets` (an update needs both; a find drops what it cannot read) |
| Create a node's write-only token | `store.py` | write the org's `authorizations`, write the token owner's user, and hold the permission it grants (write on that bucket) |
| List and delete the store's tokens (revoke, re-issue, reconcile) | `store.py` | read/write the org's `authorizations`, read/write the token owner's user |
| Write the node directory (`POST /api/v2/write`) | `directory.py` | write on the `fleet` bucket |
| Query node buckets and its own bucket (Flux) | `directory.py` | read on those buckets |
| Pass a probe's write through | `service.py` | none of the lead's: the probe's own token rides in the request |
| Say whose token it runs on (`GET /api/v2/me`) | `store.py` | read its own user |

InfluxDB 2 matches a permission on a resource **type in an org**, or on
**one id**, never on a name or a prefix. A probe's `node-<id>` bucket is
created when it enrolls (and again on a standby that takes over), so its id
cannot be named in advance: the narrowest credential that does the job
holds read and write on **all** the org's buckets and authorizations. The
lead's credential is therefore:

- read `orgs/<org>`; read and write `buckets` in the org; read and write
  `authorizations` in the org;
- read and write **its own user**, `users/<id>` of `smoking-pi-fleet-lead`.
  InfluxDB checks write on a token's owner to create or delete it. That is
  why the credential belongs to a user of its own, with no password and no
  org membership: write on the operator's user would include setting the
  operator's password.

**What it cannot do**: mint a token wider than itself (InfluxDB lets a
token grant only permissions it holds), so no all-access or operator token;
read or change any **other** user or its password, the operator token,
orgs, tasks, checks, notification endpoints, secrets, dashboards, Telegraf
configs, remotes or replications; see any token but its own user's (the
probes' and its own).

**What it still allows (residual risk)**: whoever takes over the
`fleet-lead` container can **read, overwrite and delete every bucket in the
org**: every probe's data (the lead's job), the `fleet` directory, and on a
lead that also measures (`FLEET_LEAD_MODE=node`) **the host's own
measurement history** (`INFLUX_BUCKET`), which deletion would lose for good
(`smoking-pi backup` is the remedy); and mint write or read tokens for any
of them, **including tokens as wide as itself**, which would outlive a
takeover. Every `upgrade` deletes any token of the lead user that is
neither its credential nor a probe's (and warns), and `fleet lead
credential --rotate` deletes the lead's InfluxDB user with every token it
holds (below): after a suspected takeover, rotate. On a dedicated lead
(`smoking-pi role lead`) this host measures nothing, so the credential
covers little beyond the fleet's own data (and, on a host converted with
`--stop-measuring`, the history it kept from before). A narrower design was weighed and not built: a small privileged
"minter" service, unexposed, holding the bucket/authorization rights and
creating only `node-<uuid>` buckets and their write tokens on the lead's
request, with `fleet-lead` keeping write on existing node buckets and
`fleet` only. It would take the host's own bucket out of reach, at the cost
of a second long-running service and an internal API between the two; the
reads the directory makes would still need read on every node bucket.

**What a holder of the credential can do**, measured on InfluxDB 2.9.1
(staging, 2026-12-08) unless marked as read from InfluxDB's source:

- everything the lead does: read, write, change and delete every bucket of
  the org, and mint and delete tokens of its own user up to its own
  permissions (probe write tokens, or copies of itself);
- **give its own user a password and sign in** (the credential holds write
  on that user, which InfluxDB needs for token management and which also
  covers the password). That login carries what the user's tokens carry:
  InfluxDB rebuilds a session's permissions on **every request** from the
  user's current tokens (`session/service.go`), so it sees and does what the
  credential does, and no more (creating users, another user's password,
  a wider token, joining the org, reading its secrets: all refused). It
  also **follows the user**: a new token of the same user would hand its
  permissions to that login. Nothing in InfluxDB lists or ends another
  user's sessions, and a password change ends none.

**What ends it**: InfluxDB looks a request's user up on every request, by
session or token, and refuses it (403) when the user is gone or inactive
(read from `http/authentication_middleware.go`; staging recipe A15–A17
measures it). So the command never just replaces
the token; it replaces the **user**:

- `fleet lead credential --rotate` deletes the lead's InfluxDB user, with
  every token it holds, **first**, then creates a new
  `smoking-pi-fleet-lead`, mints the credential for it, writes both to the
  env file and recreates the lead on it. From the deletion on, every session
  and token of the old user is refused on its next request, and the old
  password signs in as nobody (the name belongs to the new user, which has
  none). The session records stay in InfluxDB's memory, unusable, until
  they expire (60 minutes by default, `--session-length`; renewed by
  activity) or InfluxDB restarts. Between the deletion and the recreate
  (seconds) the lead's store is refused: probes keep their writes queued.
  Deleting first leaves the holder no window to take the name back or mint
  anything more.
- Which user is the lead's: the id the command recorded
  (`FLEET_LEAD_INFLUX_USER`), whatever that user is called now (a holder can
  rename it), and the user named `smoking-pi-fleet-lead` (only this command
  creates it; the credential can rename only its own user). Never the
  operator's, never another user's: a token of another user pasted into the
  env file is replaced and that user left alone.
- `disable fleet-lead` (and `fleet lead leave`) deletes that user with all
  its tokens, and so any login made with it. When InfluxDB does not take it
  (stopped, refusing), both settings are kept and the command says so: the
  recorded id is the only way to a user a holder renamed, so it is cleared
  only once the user is gone.
- A rotation that fails after deleting the old user (InfluxDB refuses the
  new one) leaves the lead refused, its probes' writes queued, and says so;
  running `fleet lead credential` again creates the user and mints.
- Every `upgrade` (and `fleet lead credential` without `--rotate`) keeps the
  user. It replaces it (deleted first, as above) only when the recorded user
  is no longer named `smoking-pi-fleet-lead` (a holder renamed it to hide
  it) or there are two, and it deletes stray tokens and the tokens of users
  that no longer exist (lead and probe tokens only). A probe token is one
  with a probe's description and exactly one permission, write on one
  bucket; anything wider under that description is deleted as a stray.
  **It cannot see a password**: InfluxDB has no call
  that says whether a user has one. So after a suspected takeover,
  `--rotate` is the step that evicts, not an upgrade.
- "Kept" proves the env file's token is a token of the lead user, not that
  it is the one the command minted: `/me` names the user, not the
  authorization, and a token's value is not compared (with hashed tokens
  InfluxDB does not keep it). A holder's token swapped into
  the env file would itself be the "credential" after an upgrade; a
  rotation mints a fresh one and deletes the rest.
- Why not a new random password instead: InfluxDB ends no session when a
  password changes, and the user's next token would hand its permissions to
  a session opened before. Only deleting the user ends both.

**What rotation guarantees**: once `--rotate` succeeds, nothing minted,
set or opened with the old credential works: no token of the old user (the
lead credential, copies, the probes' old write tokens, which are re-issued
at each probe's next heartbeat), no session, no password. It does not undo
what was done with it meanwhile: data read, written or deleted, tokens
handed to probes before (a probe token is write-only to its own bucket).

**Lifecycle**:

| When | What happens |
| --- | --- |
| `enable fleet-lead` (also run by `fleet init` and `fleet lead join`), `role lead` | minted, written to `FLEET_LEAD_INFLUX_TOKEN` (its user's id to `FLEET_LEAD_INFLUX_USER`), the lead service started or recreated on it |
| `smoking-pi upgrade` | kept when InfluxDB says it is still the lead user's, unique, with this release's permissions; minted otherwise. A lead upgraded from v2.66.1 or older is moved to it here, with no step of its own (below) |
| `fleet lead credential [--rotate]` | checks it, mints it when missing, refused (deleted, an env file restored onto another InfluxDB) or wrong; `--rotate` replaces the lead's InfluxDB **user** and deletes the old one with every token it holds, the probes' included (each gets a new one at its next heartbeat), ending any login made with it. The new one is in use before anything is deleted |
| `disable fleet-lead` (also run by `fleet lead leave`) | the lead's InfluxDB user deleted with all its tokens (its credential and the probes' tokens, which only the lead writes with; enabling it again creates a new user and re-issues them) and any login; both settings cleared |
| `fleet lead promote`, `--old-lead-gone` | nothing new: a standby got its credential when its lead service was enabled (`fleet lead join`) or upgraded; it mints every probe's new token on it |

**Moving an existing lead.** The probes' tokens a v2.66.1-or-older lead
minted belong to the operator's user, and the lead's own user may not
delete them. After the lead runs on its credential, the command deletes
them as the operator (`settle`): each probe's next write is held (InfluxDB
answers 401, the forwarder holds the batch, nothing is dropped), its
heartbeat reports no store, and the lead, which asks InfluxDB whether that
probe's token still exists, mints it a new token **in that heartbeat's
answer**: within about two minutes of the move, with a released (v2.66.1)
probe on the other side, and its queue drains in order
(`tests/test_credential_loop.py` runs it end to end). A rotation deletes the
lead user's probe tokens and is healed the same way. The 15-minute re-issue
limit applies only to a probe whose token is still live (it may be applying
it). Until the move succeeds, the
compose file falls back to `INFLUX_TOKEN` (an empty
`FLEET_LEAD_INFLUX_TOKEN`), so the store never stops; the lead then logs a
warning and `fleet status` says `credential: this lead holds InfluxDB's
operator token`. A lead whose credential cannot delete a token (another
user's) keeps it queued and keeps serving; it counts as a store failure
only when InfluxDB refuses the credential itself (the lead asks `/me` to
tell the two apart).

**Downgrading** to v2.66.1 works: its compose file ignores
`FLEET_LEAD_INFLUX_TOKEN` and gives the lead the operator token, which can
delete any token, the lead user's included. Upgrading again keeps the
credential when it is still valid, and moves any probe token the downgraded
lead minted.

**The probe side** still gives `fleet-agent` the probe's operator token
([Known limits](fleet.md#known-limits)). The same approach applies there and
is narrower: the agent touches ids it knows in advance (its measurement
bucket, read; one remote and one replication, which InfluxDB scopes per
org), so it needs no org-wide bucket rights, though it would also need its
own user for the remote's and replication's permissions.

`fleet/layout.py` is the one list of these paths. The protocol types the two
secrets that do travel (`Secret`): their `repr` and `str` are redacted, a
log gets `redacted()`, and only the encoder for the wire reveals them. A
`Secret` refuses to be pickled, so `copy.deepcopy` and `dataclasses.asdict`
fail on any message that holds one: use `encode()`, `redacted()` or
`dataclasses.replace()`. The
tests fill every secret file with a marker and check that no status file,
log line or `repr` ever shows it.

`smoking-pi backup` copies the volumes of the services that are on: with
the fleet agent on, a backup holds the node's key (which is how a replaced
SD card keeps its enrollment). Keep backups as private as the env file they
also contain.

## Protocol

HTTPS with JSON bodies. The routes:

| Route | Authentication | Request → response |
| --- | --- | --- |
| `GET /fleet/root` | none; the answer is pinned by the join string's fingerprint | → `RootResponse` |
| `POST /fleet/enroll` | TLS against the pinned root, plus the join token | `EnrollRequest` → `EnrollResponse` |
| `POST /fleet/heartbeat` | mTLS | `HeartbeatRequest` → `HeartbeatResponse` |
| `POST /fleet/renew` | mTLS | `RenewRequest` → `RenewResponse` |
| `POST /fleet/leave` | mTLS | `LeaveRequest` → `LeaveResponse` |
| `POST /fleet/store/api/v2/write` | mTLS, then the node's write token (checked by InfluxDB) | InfluxDB's write call → InfluxDB's answer ([The store route](#the-store-route)) |
| `POST /fleet/lead/enroll` | TLS against the pinned root, plus the lead join token | `LeadEnrollRequest` → `LeadEnrollResponse` ([A standby lead](#a-standby-lead)) |
| `POST /fleet/lead/handover` | mTLS with a standby's (or retired lead's) lead client certificate | `LeadHandoverRequest` → the final registry copy ([Moving the lead role](#moving-the-lead-role)) |
| `GET /fleet/lead/snapshot` | mTLS with a standby's lead client certificate | → the registry copy (JSON, [A standby lead](#a-standby-lead)) |

Any other answer is an `ErrorResponse`.

### The store route

The data plane. A node's agent forwards each write its InfluxDB's
replication makes to `<store url>/api/v2/write?…`, where the store URL is
`StoreDescriptor.url` (the lead's URL plus `/fleet/store`). The lead:

- takes `POST` only, from a client certificate it issued, unexpired, of an
  `active` node;
- takes the query InfluxDB's write call has: `bucket` (this node's bucket
  id or name), `org` or `orgID` (the store's org id or name), optionally
  `precision` (`ns`, `us`, `ms`, `s`), each once, nothing else;
- requires `Authorization: Token …`, `Content-Length`, and a
  `Content-Encoding` of `gzip` or none, and a body of at most 32 MiB as
  sent; a gzip body may inflate to at most 256 MiB, which the lead counts
  as the body streams through (decompressing it, holding none of it), so
  the bound does not depend on InfluxDB;
- reads the body with a 15 s limit for each read and 120 s for the whole
  body, so a node that stalls mid-body cannot hold one of the four write
  slots;
- checks all of that **before reading the body**, then streams the body,
  byte for byte (gzip included), with the node's `Authorization` header, to
  its InfluxDB's `/api/v2/write`, under a query it builds itself from the
  registry's ids, and gives InfluxDB 30 s to take it and answer (the
  lead's own management calls get 10 s);
- passes InfluxDB's answer back as it came: status, body, `Content-Type`,
  `Retry-After` and `X-Platform-Error-Code`. InfluxDB's replication retries
  every failure except 204 forever (the Fleet spike: even 401 and 404), so
  the status matters to the node's agent, not to the replication.

What the lead refuses itself is an `ErrorResponse` carrying the header
`X-Fleet-Refused: <code>`, which an answer from InfluxDB never has:

| Code | Status | When | The node's agent |
| --- | --- | --- | --- |
| `revoked` | 403 | the node is revoked or left (or in conflict) | keeps the write queued (answers its InfluxDB 429, retry in 60 s), heartbeats at once; the revocation it learns there deletes the replication |
| `unauthenticated` | 401 | no certificate, one not issued here, or expired | the same; the heartbeat says why (an expired certificate, a stop) |
| `bad_request` | 400 | anything but this node's write call (another node's bucket, another org, a query key or encoding not listed, no `Content-Length`, a body shorter than it says) | keeps it queued (429, retry in 15 s: a cut transfer passes next time) and logs |
| `too_large` | 413 | a body over 32 MiB, or a gzip body inflating past 256 MiB | the same |
| `unavailable` | 503, `Retry-After` | the lead has no store for this node yet (300 s), its InfluxDB does not answer (10 s), the node's body stalled or took over 120 s (10 s), or four writes are already in flight (5 s) | answers its InfluxDB 429 with the same `Retry-After` (InfluxDB honors it only on a 429) |

A refusal of one kind for one node is logged once a minute at most: a
node whose agent did not hold the refusal would retry every few seconds.

### Compatibility rules

- **Versions are negotiated on every request.** A request says the range it
  speaks (`protocol_min` to `protocol`); the lead answers in the highest
  version both speak and says which in the response's `protocol`. With none
  in common it answers `protocol_unsupported` with its own range. Nothing is
  stored, so a lead and its agents upgrade independently: an older agent gets
  answers in its version, a newer agent gets the lead's newest.
- **Unknown fields are ignored**, at every level, by both sides. A newer
  version may add an optional field without a version bump; adding a
  required field, removing one or changing a meaning is a new version.
- **Known fields are strict**: a wrong type, a value out of range, a
  malformed id or a missing required field rejects the whole message
  (`bad_request`, with the failing fields' paths).
- **Open vocabularies** (lead mode, edition, profiles, capabilities, the
  `type` of a directive, the `code` of an error) accept any lowercase token;
  a value the receiver does not know is kept as-is and treated as "other".
  `lead_mode: elected` will need no version bump.
- **Unknown directives are not applied.** The agent reports each one in its
  next heartbeat as `ignored`, and the lead decides what to do about an agent
  too old for it. A known directive whose arguments fail validation is
  reported `invalid`; the rest of the response still applies.
- **A directive without a usable `id`** cannot be reported back: the agent
  drops it and logs why, and the rest of the response still applies
  (`revoked` first). The lead never sends one; seeing one is a lead bug.
- **Unknown error codes** are handled as `internal`: back off and retry.
- **Optional fields** may be omitted or `null`, both meaning absent; a
  required field is never `null`.
- **Patterns are matched whole, in ASCII**: an id with a trailing newline or
  another script's digits is malformed. Names are the exception: node and
  site names may use any script ("Zürich", "東京"), in NFC form.
- **Bodies are at most 256 KiB**, both ways; a larger one is refused unread
  (`too_large`).

### Heartbeats and directives on the wire

The agent sends a heartbeat every `next_heartbeat` seconds (10 to 3600; the
lead chooses), one at a time. It carries what the lead needs to see a node
from afar: the inventory (version, edition, profiles and capabilities, the
last doctor's counts, whether it is measuring, the uplink interface), the
replication's state as InfluxDB reports it (bytes waiting, last response
code and message) plus whether the log said "queue is full" (a full queue
drops the newest points, silently otherwise), the history seed's progress,
and what it did with the previous response's directives.

When no lead answers, the agent backs off from 30 s, doubling with jitter, up
to 30 minutes, and nothing else on the node changes: the agent is never in
the measurement path.

The response may carry directives, applied in order:

| Directive | The agent |
| --- | --- |
| `revoked` | deletes its replication and remote (a revoked node otherwise retries forever), stops sending, keeps its local data. Overrides the rest. |
| `repoint_store` | updates its remote and replication in place, which keeps the queue (delete and re-create would discard it). |
| `lead_endpoints` | takes the new lead list if its epoch is higher than the one it holds. |
| `renew_now` | renews its certificate now. |
| `start_seed` | copies its local history in a time range to the store, rate-limited (replication only carries new writes). |

`leave` waits, for a bounded time, until the replication queue is empty
before deleting anything, and says whether it got there.

### Reference

Generated from `shared/modules/fleet/fleet/protocol.py`; a test fails when
this section and the code differ.

<!-- protocol-reference:start (generated by shared/modules/fleet/write_reference.py) -->

Protocol versions spoken by this release: 1 to 1.
Types: *time* is UTC `YYYY-MM-DDTHH:MM:SSZ`; *token* is an open vocabulary value matching `[a-z][a-z0-9_-]{0,31}` (whole, ASCII); *name* is 1 to 64 letters and digits of any script, spaces and `. _ - ' ( )`, in NFC form; *secret* never appears in a log, a status or `repr`. Optional fields may be omitted or null, both meaning absent; required fields are never null. Bodies are at most 262144 bytes.

#### JoinString

What ``smoking-pi fleet token`` prints on the lead and ``fleet join`` takes on the node: ``spfleet1_`` + base64url (unpadded) of a compact JSON object with these fields. The token is single-use and short-lived; the lead stores only its SHA-256. ``root_sha256`` is the fingerprint the node pins the root certificate to before it trusts anything the lead says.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `fleet_id` | UUID | yes | The fleet's id, created by `fleet init` on the lead. |
| `lead_urls` | list of https URL | yes | Where to enroll: the lead's base URLs, in order of preference. (1..8 items) |
| `token` | string, secret | yes | Single-use enrollment token (32-128 base64url characters). (≤ 128 chars) |
| `root_sha256` | string | yes | SHA-256 of the fleet root certificate's DER, lowercase hex. |
| `expires_at` | time | no | When the token expires (informative: the lead decides). |

#### RootResponse

``GET /fleet/root``: the root certificate. The node accepts it only if its DER's SHA-256 equals the join string's ``root_sha256``.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `protocol_max` | integer | yes | Highest version the lead speaks. (1..65535) |
| `root_pem` | PEM certificate | yes | The fleet root certificate. |

#### EnrollRequest

``POST /fleet/enroll``. The CSR's key was generated on the node and never leaves it; the lead ignores the CSR's subject and issues a certificate for ``node_id`` (CN ``node-<id>``, SAN ``urn:smoking-pi:node:<id>``, EKU clientAuth).

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Highest protocol version the sender speaks. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `join_token` | string, secret | yes | The join string's token. (≤ 128 chars) |
| `fleet_id` | UUID | yes | The fleet the join string names. |
| `node_id` | UUID | yes | This installation's id (FLEET_NODE_ID). |
| `instance_id` | UUID | yes | This agent process's id (see Heartbeat). |
| `node_name` | name | yes | FLEET_NODE_NAME. |
| `site_name` | name | yes | FLEET_SITE_NAME. |
| `csr_pem` | PEM CSR | yes | P-256 certificate signing request. |
| `software` | `Software` | yes | What the node runs. |

#### Software

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `version` | string | yes | Smoking Pi version. |
| `edition` | token | yes | Edition. (known: `basic`, `standard`, `pro`) |

#### EnrollResponse

The node stores ``cert_chain`` (leaf first, then the issuing intermediate: the trust anchor it pinned is the root, which a lead change never changes) and presents the whole chain on every mTLS request.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `fleet_id` | UUID | yes | The fleet. |
| `node_id` | UUID | yes | Echoes the request. |
| `site_id` | UUID | yes | The site the lead filed this node under. |
| `cert_chain` | list of PEM certificates | yes | Client certificate, then its issuing intermediate(s). (2..4 items) |
| `not_after` | time | yes | When the leaf expires. |
| `lead_endpoints` | `LeadEndpoints` | yes | The lead list. |
| `heartbeat_interval` | integer | yes | Seconds to the first heartbeat. (10..3600) |
| `store` | `StoreDescriptor` | no | Where to replicate; null until the lead has a store. |

#### LeadEndpoints

Where the leads are. Agents never assume a single lead: they hold this list, send to ``current``, try the others in order when it does not answer, and replace their copy only with a list of a higher ``epoch``. A lead change (mode 2 move, mode 3 election) is a new epoch.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `epoch` | integer | yes | Version of this list; only a higher one replaces it. (1..9007199254740992) |
| `current` | https URL | yes | The lead to send to now. |
| `urls` | list of https URL | yes | Every lead endpoint, in order of preference; contains `current`. (1..16 items) |
| `lead_mode` | token | yes | How the lead role is held (open: an unknown value means 'other'). (known: `dedicated`, `node`, `elected`) |
| `lead_id` | UUID | no | The lead `current` belongs to: its id in the fleet's lead roster. An agent reports it back in its heartbeats (`HeartbeatRequest.lead_id`). |
| `lead_intermediates` | list of string | no | SHA-256 (DER, lowercase hex) of the intermediate of every lead in `urls`. When present, the agent talks only to a lead whose TLS chain carries one of them; absent or empty, any lead whose chain reaches the fleet root. (0..16 items) |

#### StoreDescriptor

Where a node replicates (InfluxDB 2 native replication) and with what. The write token is scoped to this node's bucket only, write-only, and is shown by InfluxDB 2.9 only when created: this message is the one place it travels, and the node keeps it in ``store-token`` (layout.py).

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `store_id` | UUID | yes | Identifies this store; a different id means repoint. |
| `url` | https URL | yes | The store's InfluxDB base URL (TLS, fleet CA or `ca_pem`). |
| `org_id` | string | yes | Remote organization ID (16 hex). |
| `bucket_id` | string | yes | This node's bucket on the store (16 hex). |
| `bucket_name` | string | yes | Its name, `node-<node_id>`, for display. |
| `write_token` | string, secret | yes | Write-only token for that bucket alone. (≤ 256 chars) |
| `ca_pem` | PEM certificate | yes | The certificate that anchors the store's TLS chain. |
| `max_queue_bytes` | integer | no | Replication queue size the node should set (InfluxDB --max-queue-bytes). (1048576..1099511627776) |

#### HeartbeatRequest

``POST /fleet/heartbeat``, every ``next_heartbeat`` seconds. ``instance_id`` is random per agent process start and never stored: a restart is a new instance that replaces the old one, and an instance the lead saw replaced that speaks again means two live installations share this ``node_id`` (a backup restored onto a second machine): the lead answers ``duplicate_node`` to every instance until an operator resolves it. The agent never sends two heartbeats at once.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Highest protocol version the sender speaks. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `node_id` | UUID | yes | This installation's id. |
| `instance_id` | UUID | yes | This agent process's id. |
| `sent_at` | time | yes | When the agent sent it. |
| `lead_epoch` | integer | yes | Epoch of the lead list the agent holds. (0..9007199254740992) |
| `lead_id` | UUID | no | `lead_id` of the lead list the agent holds; absent when that list has none. |
| `store_id` | UUID | no | Store the agent replicates to, if any. |
| `inventory` | `Inventory` | yes | What the node is. |
| `replication` | `ReplicationState` | no | Replication state; null when not replicating. |
| `seed` | `SeedProgress` | no | History seed; null when none. |
| `reconcile` | `ReconcileReport` | no | Verifying the lead's copy; null until the lead asked for it. |
| `directive_results` | list of `DirectiveResult` | no | Outcomes of the previous response's directives. (0..64 items) |

#### Inventory

What the node is, sent with every heartbeat.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `node_name` | name | yes | The node's human name (FLEET_NODE_NAME). |
| `site_name` | name | yes | The site's human name (FLEET_SITE_NAME). |
| `version` | string | yes | Smoking Pi version. |
| `edition` | token | yes | Edition. (known: `basic`, `standard`, `pro`) |
| `profiles` | list of token | yes | Compose profiles enabled. (0..64 items) |
| `capabilities` | list of token | yes | What the node can do (open vocabulary). (0..64 items; known: `influxdb`, `clickhouse`, `replication`, `seed`, `reconcile`, `alerts_by_lead`) |
| `doctor` | `DoctorSummary` | no | Last doctor run. |
| `measuring` | `Freshness` | no | Measurement freshness. |
| `uplink` | `Uplink` | no | Uplink interface. |

#### DoctorSummary

The last `smoking-pi doctor --live` on the node, counted.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `ok` | integer | yes | Checks that passed. (0..10000) |
| `warn` | integer | yes | Checks that warned. (0..10000) |
| `fail` | integer | yes | Checks that failed. (0..10000) |
| `skipped` | integer | yes | Checks skipped. (0..10000) |
| `at` | time | yes | When the doctor ran. |

#### Freshness

"Is it measuring": what the node's targets last produced.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `state` | token | yes | Overall answer. (known: `measuring`, `stale`, `unknown`) |
| `targets` | integer | yes | Targets in the generated configuration. (0..100000) |
| `stale` | integer | yes | Of those, how many produced nothing for two steps. (0..100000) |
| `newest_age_seconds` | integer | no | Age of the newest measurement. (0..2147483648) |

#### Uplink

The interface the node measures through.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `interface` | string | yes | Interface name. |
| `kind` | token | yes | Link type. (known: `wifi`, `ethernet`, `other`) |

#### ReplicationState

The node's replication as InfluxDB reports it, plus what the agent saw in the log. ``latest_response_code`` 0 means a network or TLS failure (InfluxDB's convention); a full queue drops the *newest* points, and only the log says so, hence ``queue_full_seen``.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `store_id` | UUID | yes | The store this replication points at. |
| `remaining_bytes` | integer | yes | remainingBytesToBeSynced. (0..9007199254740992) |
| `latest_response_code` | integer | yes | Last HTTP status from the store (0: network). (0..599) |
| `latest_error` | string | no | Last error message InfluxDB recorded, truncated. (≤ 512 chars) |
| `queue_full_seen` | boolean | yes | A 'queue is full' log line since the last heartbeat. |
| `queue_full_last_at` | time | no | When the last one was seen. |
| `max_queue_bytes` | integer | yes | The queue's size limit. (0..9007199254740992) |
| `stalled_since` | time | no | Since when queued data has not moved (nothing reached the store); absent while the queue moves or is empty. |

#### SeedProgress

Copying pre-existing history to the store (replication only carries new writes).

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `state` | token | yes | Where the seed is. (known: `pending`, `running`, `done`, `failed`, `paused`) |
| `since` | time | yes | Oldest point to copy. |
| `until` | time | yes | Newest point to copy (the replication's start). |
| `cursor` | time | no | Copied up to here. |
| `bytes_sent` | integer | yes | Bytes sent so far. (0..9007199254740992) |
| `error_id` | string | no | Set when state is failed: the node's log id. |

#### ReconcileReport

Where verifying the lead's copy of this node stands, and the hours newly counted, for the lead to compare with its own copy. Sent once the lead asked for it (directive ``reconcile``).

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `store_id` | UUID | yes | The store the copy is verified against. |
| `since` | time | yes | Where the lead's copy is meant to start (the lead's `since`). |
| `verified_through` | time | yes | Every hour from `since` to this one is confirmed complete on the lead. |
| `counted_through` | time | yes | Every hour before this one was counted here. |
| `holes` | integer | yes | Hours the lead lacks (being repaired, or unrepairable). (0..2147483648) |
| `unrepairable` | integer | yes | Of those, hours that three repairs did not fill. (0..2147483648) |
| `oldest_hole` | time | no | The oldest such hour's start. |
| `hole_found_at` | time | no | When the oldest hole still open was found. |
| `digests` | list of `WindowDigest` | no | Hours counted since the last report, oldest first. (0..48 items) |

#### WindowDigest

One hour of the node's bucket, counted (docs/fleet-reference.md, "Verifying the lead's copy").

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `start` | time | yes | The hour's start (the hour is [start, start + 1 h)). |
| `counts` | list of `MeasurementCount` | yes | Per measurement; measurements with nothing are absent. (1..64 items) |

#### MeasurementCount

How many field values one measurement holds in an hour.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `m` | string | yes | Measurement name, or `_other` for the rest. |
| `n` | integer | yes | Field values in the hour. (0..9007199254740992) |

#### DirectiveResult

What the agent did with a directive of the previous response.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `id` | string | yes | The directive's id. |
| `status` | token | yes | Outcome. (known: `done`, `failed`, `ignored`, `invalid`) |
| `error_id` | string | no | For failed: the node's log id. |

#### HeartbeatResponse

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `server_time` | time | yes | The lead's clock (the agent logs a skew over 60 s). |
| `next_heartbeat` | integer | yes | Seconds until the next heartbeat. (10..3600) |
| `directives` | list of object | no | Instructions, applied in order (types below); `revoked` overrides the rest. Read-only toward the node's configuration: none changes what or how the node measures. One without a usable `id` is dropped and logged by the agent (the lead never sends one); the others still apply. (0..32 items) |
| `lead_alerts` | boolean | no | Whether this lead's alerter runs and alerts for the probes that keep no store (the ones whose inventory says `alerts_by_lead`); absent from a lead older than this field, which a probe reads as no. |
| `loss_episode` | `LossEpisode` | no | The shared loss episode under way on this probe, for its path meter; only to a probe that says `alerts_by_lead`, from a lead whose alerter runs. Absent from a lead older than this field: the probe then traces no episode. |

#### LossEpisode

What the lead knows of a shared loss episode on a probe that keeps no store, whose loss only the lead holds. A fact, not an order: the probe's path meter decides whether it traces, what (its own targets) and how much (its own hourly cap). Present without `since`, the lead watches and sees none now.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `since` | time | no | When the episode under way began; absent when there is none. |

#### Revoked — directive `revoked`

Stop: this node is no longer in the fleet. The agent deletes its replication and remote (a revoked node otherwise retries forever), stops heartbeating and keeps its local data. Overrides every other directive of the same response. Only a new join undoes it.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `type` | token | yes | `revoked` |
| `id` | string | yes | Directive id. |
| `reason` | token | yes | Why (open). (known: `operator`, `left`) |

#### RepointStore — directive `repoint_store`

Replicate to this store from now on. The agent updates its remote and replication in place (never delete + create, which discards the queue).

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `type` | token | yes | `repoint_store` |
| `id` | string | yes | Directive id. |
| `store` | `StoreDescriptor` | yes | The new store. |

#### SetLeadEndpoints — directive `lead_endpoints`

A new lead list; applied only when its epoch is higher than held.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `type` | token | yes | `lead_endpoints` |
| `id` | string | yes | Directive id. |
| `lead_endpoints` | `LeadEndpoints` | yes | The list. |

#### RenewNow — directive `renew_now`

Renew the client certificate now, whatever its age.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `type` | token | yes | `renew_now` |
| `id` | string | yes | Directive id. |

#### StartSeed — directive `start_seed`

Copy local history in [since, until) to the store, at most ``max_bytes_per_second`` and within the measurement budget.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `type` | token | yes | `start_seed` |
| `id` | string | yes | Directive id. |
| `since` | time | yes | Oldest point. |
| `until` | time | yes | Newest point. |
| `max_bytes_per_second` | integer | yes | Rate limit. (1024..1073741824) |

#### Reconcile — directive `reconcile`

Verify this node's copy on the store from ``since`` on, hour by hour (the node sends its counts in ``HeartbeatRequest.reconcile``), and the lead's verdicts on hours counted before. Sent only to a node whose capabilities hold ``reconcile``. Hours the lead lacks are sent again through the store route, at most ``max_bytes_per_second``.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `type` | token | yes | `reconcile` |
| `id` | string | yes | Directive id. |
| `store_id` | UUID | yes | The store this is about (the node applies it only to the store it replicates to). |
| `since` | time | yes | Where the lead's copy is meant to start (an hour's start). |
| `max_bytes_per_second` | integer | yes | Rate limit for repairs. (1024..1073741824) |
| `verdicts` | list of `WindowVerdict` | no | Verdicts on hours the node counted. (0..64 items) |

#### WindowVerdict

The lead's answer about one hour a node counted.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `start` | time | yes | The hour's start. |
| `status` | token | yes | `complete`: the lead holds at least what the node counted, for every measurement; `missing`: it holds less (the node sends the hour again). Any other value: ask again later. (known: `complete`, `missing`) |
| `probe_total` | integer | yes | The node's total for the hour, as counted (a verdict on an older count is ignored). (0..9007199254740992) |
| `lead_total` | integer | no | The lead's total for the hour. (0..9007199254740992) |

#### RenewRequest

``POST /fleet/renew``, with the current certificate. The old one stays valid until it expires, so a lost response costs nothing.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Highest protocol version the sender speaks. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `node_id` | UUID | yes | This installation's id. |
| `instance_id` | UUID | yes | This agent process's id. |
| `csr_pem` | PEM CSR | yes | A new CSR (a new key, generated on the node). |

#### RenewResponse

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `cert_chain` | list of PEM certificates | yes | The new leaf, then its issuing intermediate(s). (2..4 items) |
| `not_after` | time | yes | When the new leaf expires. |

#### LeaveRequest

``POST /fleet/leave``. The agent first waits (bounded) for the replication queue to drain, because deleting a replication discards its queue; it says whether it did.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Highest protocol version the sender speaks. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `node_id` | UUID | yes | This installation's id. |
| `instance_id` | UUID | yes | This agent process's id. |
| `drained` | boolean | yes | The queue reached 0 before the agent gave up waiting. |
| `remaining_bytes` | integer | yes | What was left when it stopped waiting. (0..9007199254740992) |

#### LeaveResponse

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `state` | token | yes | The node's state on the lead now. (known: `left`) |

#### LeadJoinString

What ``smoking-pi fleet lead token`` prints on the active lead and ``fleet lead join`` takes on the host that becomes a standby lead: ``spfleetlead1_`` + base64url (unpadded) of a compact JSON object with these fields. Like a node's join string, single use and short-lived (the lead keeps its SHA-256 only), and it pins the fleet root.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `fleet_id` | UUID | yes | The fleet's id. |
| `lead_urls` | list of https URL | yes | The active lead's base URLs, in order of preference. (1..8 items) |
| `token` | string, secret | yes | Single-use token (32-128 base64url characters). (≤ 128 chars) |
| `root_sha256` | string | yes | SHA-256 of the fleet root certificate's DER, lowercase hex. |
| `expires_at` | time | no | When the token expires (informative: the lead decides). |

#### LeadEnrollRequest

``POST /fleet/lead/enroll`` from a host becoming a standby lead, over TLS verified against the pinned root, with the lead join string's token. The CSR is for the standby's own intermediate: its key is made on the standby and never leaves it. Sent again, unchanged, until the answer is ``approved``: the token is spent only then. The active lead never signs it itself: a person approves it on the active lead (`smoking-pi fleet lead approve`), where the root key is (or is brought on stdin).

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Highest protocol version the sender speaks. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `join_token` | string, secret | yes | The lead join string's token. (≤ 128 chars) |
| `fleet_id` | UUID | yes | The fleet the lead join string names. |
| `lead_id` | UUID | yes | The new lead's id, made by it. |
| `lead_name` | name | yes | Its name in the roster. |
| `urls` | list of https URL | yes | Where probes would reach it (its FLEET_LEAD_URLS). (1..8 items) |
| `csr_pem` | PEM CSR | yes | P-256 request for its intermediate. |
| `software` | `Software` | yes | What it runs. |

#### LeadEnrollResponse

``pending``: nobody approved it yet; send the same request again after ``retry_after``. ``approved``: the intermediate the root signed, the roster with this lead in it as a standby, and the lead list (a new epoch) the active lead now hands its probes.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `fleet_id` | UUID | yes | The fleet. |
| `lead_id` | UUID | yes | Echoes the request. |
| `state` | token | yes | pending or approved. (known: `pending`, `approved`) |
| `retry_after` | integer | no | pending: seconds before asking again. (1..3600) |
| `fleet_name` | name | no | approved: the fleet's name. |
| `intermediate_pem` | PEM certificate | no | approved: this lead's intermediate. |
| `leads` | list of `RosterEntry` | no | approved: the roster. (0..16 items) |
| `lead_endpoints` | `LeadEndpoints` | no | approved: the lead list now published. |

#### RosterEntry

One lead of the fleet's roster, as a standby receives it (enrollment, registry copy). Public: no key, no token.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `lead_id` | UUID | yes | The lead's id. |
| `role` | token | yes | Its role (open). (known: `active`, `standby`, `retired`) |
| `urls` | list of https URL | yes | Its base URLs. (1..8 items) |
| `intermediate_sha256` | string | yes | SHA-256 of its intermediate's DER. |
| `intermediate_pem` | PEM certificate | no | Its intermediate certificate. |
| `name` | name | no | Its name: given at `fleet lead join`, or later by `fleet lead name`. |

#### LeadHandoverRequest

``POST /fleet/lead/handover``, over mTLS with the caller's lead client certificate: a standby (or a retired lead moving back) asks the active lead for the role. The answer is the final registry copy (the snapshot's JSON, with the new lead list): the active lead has retired by then. Sent again, the same request gets the same answer.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Highest protocol version the sender speaks. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `lead_id` | UUID | yes | The caller's lead id (its certificate names it too). |
| `held_epoch` | integer | yes | The epoch of the lead list the caller holds. (0..9007199254740992) |

#### LeadStateRequest

``POST /fleet/lead/state``, over mTLS with the caller's lead client certificate, to any lead of the roster: who leads, as that lead knows it. A lead that serves asks the others at start and every minute, so one that comes back after another took the role without it (`fleet lead promote --old-lead-gone`) steps down by itself; it then asks once more with ``stepped_down`` so the new lead stops warning about it.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Highest protocol version the sender speaks. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `lead_id` | UUID | yes | The caller's lead id (its certificate names it too). |
| `held_epoch` | integer | yes | The epoch of the lead list the caller holds. (0..9007199254740992) |
| `stepped_down` | boolean | yes | The caller has just stepped down (it was replaced while away). |
| `revoked` | list of `RevokedNode` | no | With stepped_down: the nodes an operator revoked on the caller (the new lead applies those made after its copy; a revocation only ever adds a restriction). (0..4096 items) |
| `published_epoch` | integer | no | With stepped_down: the epoch of the last lead list the caller published before it stepped down. The lead it stepped down to publishes once above it (at most 8 above its own), so probes still holding the caller's list take its own. Added without a version bump. (1..9007199254740992) |
| `registry` | list of `RegistryEntry` | no | With stepped_down: every node of the caller's registry, as it stood when it stepped down (at most 1024; none when it has more). The lead that receives it, when it confirms the step-down, compares it with its own and keeps the differences to show (`fleet status`, the doctor); it applies none. An entry that does not validate is dropped and counted, never stored or shown; a list of more entries is not looked at (said so). Added without a version bump: an older lead ignores it. (0..1024 items) |

#### RevokedNode

A node an operator revoked on the lead that sends it.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `node_id` | UUID | yes | The node. |
| `revoked_at` | time | yes | When it was revoked there. |

#### RegistryEntry

One node of the registry of a lead that steps down, as it stood then. Display only: the lead that receives it applies nothing of it.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `node_id` | UUID | yes | The node. |
| `state` | token | yes | Its state there. (known: `active`, `revoked`, `left`, `conflict`) |
| `node_name` | name | yes | Its name there. |
| `site_name` | name | no | Its site's name there. |

#### LeadStateResponse

What the answering lead knows: its role, whether it serves, the lead list it holds and its roster (intermediates included: no key).

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `lead_id` | UUID | yes | The answering lead. |
| `role` | token | yes | Its role (open). (known: `active`, `standby`, `retired`, `unlisted`) |
| `serving` | boolean | yes | It serves probes now. |
| `lead_endpoints` | `LeadEndpoints` | yes | The lead list it holds. |
| `leads` | list of `RosterEntry` | yes | Its roster. (0..16 items) |
| `active_since_epoch` | integer | no | Sent by an active lead that knows it: the lead list epoch at which its current term as the active lead began (its first setup, the planned move to it, or its `fleet lead promote --old-lead-gone`). Two active leads that each list the other retired compare it: the one whose term began lower (then, at equal epochs, the lower lead id) steps down. Absent: the comparison is not made (a lead of an older release, or whose term began before this field existed). Added without a version bump. (1..9007199254740992) |
| `stepped_down_confirmed` | boolean | no | Answering a request with stepped_down: true when this lead took the role from the caller without it and now holds its step-down as confirmed (now or earlier); false when it does not (it was not waiting for the caller). Absent from an older release, which says nothing either way. Added without a version bump. |
| `registry_kept` | boolean | no | With stepped_down_confirmed: whether this lead compared the caller's registry digest and keeps what differs (`fleet status`, DIFFERS). Added without a version bump. |
| `no_store_probes` | list of `NoStoreProbe` | no | From a lead that leads or led: its active probes whose history would not follow the lead role, since they keep no measurements to send again. `fleet lead promote` names them before it asks for the handover. Empty: none. Absent: an older release, which does not say. Added without a version bump. (0..64 items) |
| `no_store_probes_not_listed` | integer | no | How many more there are, when the list is full. (1..2147483648) |

#### NoStoreProbe

A probe that cannot send its history to another lead.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `node_id` | UUID | yes | The probe. |
| `node_name` | name | yes | Its name on the answering lead. |
| `keeps_history` | boolean | no | False: it keeps no measurements (capability `replication` without `seed`). Absent: the answering lead has no heartbeat from it and cannot tell. |

#### ErrorResponse

Every non-2xx body. ``message`` is a fixed sentence chosen by ``code``, never derived from an exception; ``error_id`` finds the detail in the sender's log. The optional fields belong to specific codes.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `code` | token | yes | What went wrong (open; unknown = internal). (known: `bad_request`, `protocol_unsupported`, `unauthenticated`, `token_invalid`, `revoked`, `node_exists`, `duplicate_node`, `lead_exists`, `lead_removed`, `not_current_lead`, `too_large`, `rate_limited`, `internal`, `unavailable`) |
| `message` | string | yes | A fixed, human sentence. (≤ 300 chars) |
| `error_id` | string | yes | Find the detail in the sender's log. |
| `reasons` | list of string | no | bad_request: which fields failed (schema paths). (0..32 items) |
| `supported_min` | integer | no | protocol_unsupported: lowest the lead speaks. (1..65535) |
| `supported_max` | integer | no | protocol_unsupported: highest the lead speaks. (1..65535) |
| `retry_after` | integer | no | rate_limited, unavailable: seconds to wait. (1..86400) |
| `lead_endpoints` | `LeadEndpoints` | no | not_current_lead: where the lead is. |

#### Error codes

| Code | HTTP | Agent action | Message |
| --- | --- | --- | --- |
| `bad_request` | 400 | fix_request | The request did not match the protocol. |
| `protocol_unsupported` | 400 | renegotiate | No protocol version in common. |
| `unauthenticated` | 401 | stop | A valid client certificate is required. |
| `token_invalid` | 403 | stop | The join token is unknown, used or expired. |
| `revoked` | 403 | stop | This node is revoked. |
| `node_exists` | 409 | stop | A node with this id is already enrolled. |
| `duplicate_node` | 409 | stop | Two installations are using this node id. |
| `lead_exists` | 409 | stop | That lead id or address is already one of this fleet's leads. |
| `lead_removed` | 403 | stop | This lead was removed from the fleet's leads. |
| `not_current_lead` | 421 | next_lead | This lead is not the current one. |
| `too_large` | 413 | fix_request | The request body is too large. |
| `rate_limited` | 429 | backoff | Too many requests. |
| `internal` | 500 | backoff | The lead failed; see its log. |
| `unavailable` | 503 | backoff | The lead is not ready. |

<!-- protocol-reference:end -->

## Not built yet, in detail

The guide's [Planned, not built](fleet.md#planned-not-built) is the short list. The technical items:

- **On the node**: reporting the doctor's counts, measurement freshness
  and the uplink interface in heartbeats.
- **An elected lead** (etcd style): the role taken over without a person,
  by an election among candidates. The planned move ([Moving the lead
  role](#moving-the-lead-role)) and taking the role without the old lead
  ([Taking the role without the old lead](#taking-the-role-without-the-old-lead))
  are built, both by command.
- **Renewing the intermediate**: it lasts five years, and there is no
  command to renew it, nor to replace one that expired; with the root key
  offline that will mean restoring the root key first.
- **Rotating the root** (it lasts twenty years): no command, and nodes pin
  it, so a new root means every node joins again.
- **Resolving a `conflict` node** other than by revoking it, and deleting
  nodes from the registry (revoked and left nodes stay listed).
- **A node on ClickHouse sends no data** (Fleet's data plane is InfluxDB
  replication); it joins and heartbeats.
- **The forwarder's counts reach only the node's own `fleet status`**
  (turned away, cut, unreachable, busy, rejected), not the heartbeat: the
  lead sees such a node only as a replication queue that grows.
- **A full queue is inferred**, not read: InfluxDB reports it only in its
  log, which the agent does not read; a queue that filled and emptied
  between two looks (one a minute) goes unseen.
- **Fleet views on a ClickHouse lead**, a **consensus signal** across
  nodes and **a light probe** that only measures and sends
  ([Later](fleet.md#planned-not-built)). The storage-and-views half of
  decoupled planes is the dedicated lead ([The lead role](#the-lead-role)).
- **A role chosen at install**: the install's screens do not ask for it;
  `role lead` follows a Pro install.
- **Re-asking for a history copy** that failed: the lead asks once per
  bucket (and once after a rejoin); a failed copy is shown in
  `fleet nodes --json` but not retried.
- **Election** (topology 3).
