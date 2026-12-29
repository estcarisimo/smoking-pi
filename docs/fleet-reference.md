# Fleet reference

This page is for an operator debugging a fleet or a contributor changing
it: states, guarantees, where each thing is stored, and what happens to a
refused write. For what to run, read the [Fleet guide](fleet.md).

A *node*, or probe, is one Pro installation in a fleet. The *lead* is the
installation the nodes report to. The *store* is the lead's InfluxDB, where
it keeps the nodes' data. A *join string* is the one-time code that
`smoking-pi fleet token` prints.

## The services

| Service | Profile | Turned on by | Role |
| --- | --- | --- | --- |
| `fleet-agent` | `fleet` | `smoking-pi fleet join` or `enable fleet` | Reports to a lead. Its forwarder sends the data. |
| `fleet-lead` | `fleet-lead` | `smoking-pi fleet init` or `enable fleet-lead` | The CA, the node registry, the HTTPS endpoints and the store. |

Both services run the `fleet` image (`shared/modules/fleet/`) with no
capability, a read-only root filesystem and one volume each,
`fleet-agent-state` and `fleet-lead-state`. The entry points are
`python -m fleet.agent` and `python -m fleet.lead`. The `smoking-pi fleet`
commands run `fleet.admin`, `fleet.join` and `fleet.leave` inside that
image, so the host needs no Python package. The lead publishes
`FLEET_LEAD_PORT` (8443) on every IPv4 address, or on its listen address
([Where the lead listens](#where-the-lead-listens)).

## Three topologies

1. A dedicated lead that does not measure: the role `lead`, with
   `FLEET_LEAD_MODE=dedicated` ([The lead role](#the-lead-role)).
2. A measuring node that holds the lead role: `FLEET_LEAD_MODE=node`, the
   default. The lead is a node of its own fleet.
3. A lead elected among candidates. It is not built, and would need at
   least three candidates that reach each other directly.

The role moves between leads by command
([Moving the lead role](#moving-the-lead-role)). The protocol already
leaves room for an election: the lead mode is an open value, and agents
take a newer lead list from any lead.

### The lead role

`SMOKING_PI_ROLE` in the env file is `all` (the default), `lead` or
`probe`, and only `smoking-pi role` writes it. A role is one more compose
file. With `lead`, the command adds
`editions/pro/docker-compose.role-lead.yml`, which gives every measuring
service a profile nothing enables
(`profiles: !override [role-lead-excluded]`). Only `influxdb`, `grafana`,
`fleet-lead` and `mdns`
run, whatever `COMPOSE_PROFILES` says, and CI checks that. Volumes are
untouched, so `role all` brings the services back over their data.

On a dedicated lead, Grafana opens on **Fleet – Nodes** and drops the local
dashboards and the PostgreSQL datasource. At each start it deletes the
local dashboards' folders once they are empty, matching by title, so an
empty folder of your own titled `Network` or `Targets` goes too.

`role lead` refuses a host on ClickHouse, a host whose DNS observer is on,
and a host that has measured unless `--stop-measuring` is given. A host has
measured when the volume `<project>_smokeping-data` exists.

### The light probe role

With `SMOKING_PI_ROLE=probe` ([the guide](fleet.md#a-light-probe)), the
command adds `editions/pro/docker-compose.role-probe.yml`. It leaves out
`grafana`, `mcp-server` and `inference` (profile `role-probe-excluded`),
and sets `SMOKING_PI_ROLE`,
`FLEET_NODE_ID` and `FLEET_LEAD_GRAFANA_URL` on `alerter` and `web-admin`.
Nothing else differs.

`role probe` refuses, changing nothing, unless all of these hold:

- `COMPOSE_PROFILES` has `influxdb` and `fleet`, and neither `clickhouse`
  nor `fleet-lead`;
- `SMOKING_PI_ROLE` is `all`;
- neither `OPENCLAW_PUSH` nor `OPENCLAW_WEEKLY` is `agent`;
- the agent is `enrolled`, with a data plane that has a route
  (`python -m fleet.status` in `fleet-agent`).

It then takes `mcp` and `inference` out of `COMPOSE_PROFILES`.

Grafana links in alerts and the web admin (`common/links.py`) point at the
per-node twin of the Overview, Connectivity & Quality and Target Detail on
`FLEET_LEAD_GRAFANA_URL`, with `var-node=node-<FLEET_NODE_ID>`. Other
dashboards get no link. Without that setting every Grafana link is left
out. `smoking-pi links --lead-grafana URL|off` writes it, and refuses
loopback, because the readers run in containers.

The doctor's `light-probe` check warns when a Grafana container runs, when
the agent is not running, or when its last heartbeat is more than six
hours old.

## Identity

| Id | Created by | Stored in |
| --- | --- | --- |
| `node_id` | `smoking-pi`, once per installation (a UUID) | `FLEET_NODE_ID` in the env file |
| node name, site name | you: `smoking-pi config set FLEET_NODE_NAME "Kitchen Pi"`, `FLEET_SITE_NAME` | the env file |
| `site_id` | the lead, at enrollment | the agent's volume |
| `fleet_id` | the lead, when the fleet is created | the lead's volume, the join string |
| `instance_id` | the agent, at every start | memory only |

The node id is in the env file because upgrades never rewrite that file and
backups carry it. `smoking-pi config set FLEET_NODE_ID` is refused. Names
may change at any time.

Measurements carry none of these ids. A node's data lands in its own bucket
on the lead, `node-<node_id>`, and the bucket is the attribution.

### Two installations, one node id

A backup restored onto a second machine while the first runs gives two
installations one node id. The lead tells them apart by the instance id,
which each agent makes at start and never writes to disk.

- A new instance replaces the old one, as after a restart.
- A replaced instance that speaks again means two copies are alive. The
  lead marks the node `conflict` and answers `duplicate_node` (409) to
  every instance of it. The agents stop sending. To resolve it, revoke the
  node and join the installation you keep. The other one needs a new node
  id first.
- Enrolling a node id the lead already has is refused with `node_exists`.

On the node, an enrollment made under another node id than `FLEET_NODE_ID`
is `identity_mismatch`, and an unreadable one is `state_corrupt`. The agent
sends nothing and never enrolls over either. Two copies of which only one
ever talks to the lead are not detected.

## Enrollment and certificates

### The trust model

- The fleet has a private CA: a root, and one intermediate per lead. Nodes
  trust only the root, which stays the same when the lead changes. Every
  certificate travels as a chain, leaf then intermediate.
- A join string, `spfleet1_…`, holds the fleet id, the lead URLs, a
  single-use token that expires in minutes, and the root's SHA-256.
- Every request after enrollment is mutual TLS. Revocation is a flag in the
  lead's registry, checked on every request. There is no CRL.
- The agent always opens the connection, so a node behind NAT needs no open
  port. The lead never changes a node's configuration.
- Data uses the same port and mutual TLS. The lead takes a write only from
  an active node's certificate and only for that node's bucket. InfluxDB
  then checks the node's write-only token.

### What `fleet join` does

1. It refuses an installation that is already in a fleet, or holds a
   corrupt or revoked enrollment. Run `fleet leave` first.
2. It runs the enrollment in the fleet image, with the join string on
   stdin. The token is held in memory, sent once, and never written,
   logged or printed.
3. It fetches `/fleet/root` and refuses a root whose SHA-256 is not the
   join string's, before it sends anything. From then on that root is the
   only certificate it trusts.
4. It makes a P-256 key, which never leaves the node, and sends a
   certificate request with the token.
5. It writes the root, the key (0600), the chain and the enrollment, the
   enrollment last. The command then writes the lead list to
   `FLEET_LEAD_URLS` and turns the agent on.

On a Pi that holds lead state, `FLEET_LEAD_URLS` is that lead's own
addresses, and the join leaves it as it is.

### How the lead checks each request

- On heartbeat, renew and leave, the lead looks the client certificate up
  in its registry. One it did not issue, for another node, expired or
  revoked is refused. Revoking a node revokes every certificate it ever
  held.
- Join tokens are 256 random bits, stored as SHA-256 only, and spent in the
  transaction that issues the certificate. A valid token always enrolls.
  From the fifth invalid token one address sends in 15 minutes, its invalid
  tokens get `rate_limited`. Nothing locks enrollment out, because behind
  Docker's port publishing every client may share one address.
- Errors carry a fixed sentence per code and an `error_id`. The detail is
  in the lead's log under that id.

The lead's own TLS certificate covers the hosts of its URLs, and is
reissued 30 days before it expires or when the URLs change.

### Renewal

A node certificate lasts 90 days. From day 60 the agent renews it with a
new key, over mutual TLS. The new pair replaces the old one only once both
files are synced to disk. A failed renewal is retried every 15 minutes,
which leaves a month of margin.

### The root key and a second lead

The guide's [The root key](fleet.md#the-root-key) has the commands. The
serving lead never loads the root key, and its intermediate signs node
certificates, so the lead works without the root key. The root key signs
only a new lead's intermediate ([A standby lead](#a-standby-lead)).

- `fleet ca offline-root FILE` refuses a RAM-backed place, such as `/tmp`
  or any tmpfs. It deletes the lead's copy only after the file is synced
  and checked.
- `fleet ca export-root` writes the key to stdout. It refuses a terminal,
  and refuses when the lead service is stopped, since the fallback
  container would log the key to disk. Over `ssh` without `-t`, a
  forgotten `| <store>` is not caught.
- `fleet ca remove-root -` reads the stored copy from stdin, never into a
  file or an argument. It deletes the lead's key only when the copy is the
  key file byte for byte, so a copy with a login banner around it is
  refused.
- `fleet ca restore-root FILE|-` puts back only the same key.
- `fleet lead approve NAME --root-key - --confirm LEAD_ID:KEY_SHA256` reads
  the key the same way, and signs only the lead id and key SHA-256 named.

## The lead roster and the epoch

A node holds a lead list (`LeadEndpoints`) and replaces it only with a list
of a higher `epoch`. The epoch and the roster of the fleet's leads live in
`lead/fleet.json` (`fleet/roster.py`), so the whole fleet has one order. A
fleet with one lead has a roster of one.

`fleet.json` is not secret (mode 0644). Besides the fleet's and this lead's
ids, it holds:

| Key | Holds |
| --- | --- |
| `leads` | The roster: each lead's `lead_id`, `role` (`active`, `standby`, `retired`), `urls` and `intermediate_sha256`. Exactly one is `active`. |
| `lead_list` | The list as last published, with its epoch. |
| `active_since` | The epoch this lead's term began at. |
| `promoted_at`, `handover_from`, `led_at` | When this lead took the role, and from whom. |
| `unplanned` | A takeover without the old lead, and the lead it awaits (`unconfirmed`). |
| `stepped_down`, `superseded` | This lead stepped down, or was replaced. |
| `removed_leads` | The last 64 removed lead ids. |

The list names the active lead's URLs first, then the standbys', then the
retired leads', at most 16. It pins the intermediate of every lead it
lists (`lead_intermediates`).

Only the active lead publishes, and only when the list's content changes:
its URLs, the lead mode or the roster. Each change adds one to the epoch. A
restart with nothing changed publishes nothing.

### Pinning

A node talks only to a lead whose verified TLS chain carries a pinned
intermediate. This holds for the control routes and the store writes, and
is checked before anything is sent. Any other lead under the fleet root
fails as `not_pinned`, and `fleet status` names it. A lead's intermediate
must be in the list before the lead uses it. An agent of v2.58.0 or older
does not pin.

### A lead that does not serve

A standby, a retired, a superseded lead and one missing from its own
roster answer only `GET /fleet/root`, `POST /fleet/lead/handover` and
`POST /fleet/lead/state`. A lead that led also answers for
[its history](#the-history-another-lead-reads). They refuse the rest:

| Route | Answer | The node |
| --- | --- | --- |
| enroll, heartbeat, renew, leave, snapshot | `not_current_lead` (421), with the list for a verified client | tries the next lead, takes a higher list |
| the store route | `unavailable` (503, `Retry-After: 60`) | keeps the write queued |

### A node ahead of its lead

Each heartbeat reports the epoch the node holds and whose list it is. When
the epoch is above the lead's own, the lead acts on whose list it is:

| The node holds | The lead |
| --- | --- |
| this lead's own list, as after a restore from a backup | publishes at the node's epoch + 1, at most 64 ahead (`CATCH_UP_MAX`) and once in 10 minutes |
| the list of the lead it replaced without it | publishes above it, within the takeover's budget |
| another roster lead's list | was replaced: records `superseded` and stops serving for good |
| a list from an older agent or an unknown lead | counts the node (`nodes_ahead`) |

A claim too far ahead is ignored and recorded (`catch_up_refused`,
`catch_up_refused_last`), and the doctor warns for a day. A superseded lead
stops serving even if it cannot write the record, and the doctor fails on
it.

`smoking-pi fleet lead catch-up`, with the lead's service stopped,
publishes one above the highest epoch an active probe reported. Never run
it while another lead serves. On two serving leads in turn it raises the
epoch without end ([Two leads serve](fleet.md#two-leads-serve)).

A node can also hold another lead's list at the lead's very epoch, after
`--old-lead-gone`. If that list is from the lead this one replaced without
it, the lead publishes at the next epoch. Any other lead's list is only
counted (`nodes_other_list`, the `lead list:` line of `fleet status`).

### Bounds after a takeover

After a takeover without the old lead, both leads serve if the old one was
not really gone. Each could publish above the other for as long as probes
reach both. The `unplanned` record bounds that:

- only the lead named in the record can make this lead move;
- at most 3 moves per takeover (`MOVES_ABOVE_MAX`), counted in
  `fleet.json`, so a restart does not renew them;
- only for a list at most 8 above this lead's (`RETIRED_AHEAD_MAX`);
- at most one move in 10 minutes.

Past the budget the lead only records `replaced_publishing`. `fleet status`
says `TWO LEADS:`, and the doctor fails for a day after the last report.
[Two leads serve](fleet.md#two-leads-serve) says what to do. A new budget
comes only with a new takeover.

A lead that does not serve answers a heartbeat with 421 before reading it,
so a returning old lead never moves the epoch. Heartbeats carry the node's
own certificate, so a replayed one is below the epoch it moved. A lead
never trusts an epoch alone: only a node naming a roster lead can tell it
that it was replaced.

### Dropping the store, staying in the fleet

`python -m fleet.dropstore` deletes a node's replication and remote, and
removes the store from its enrollment. It keeps the key, the certificate
and the lead list. `fleet lead promote` runs it with `--force` on the new
lead, whose data is then the lead's own bucket.

## A standby lead

A standby is a second lead of the fleet, with the role `standby`. The
guide's [A second lead](fleet.md#a-second-lead) has the commands.

### Joining as a standby

1. `smoking-pi fleet lead join` runs `fleet/standby.py` with a lead join
   string (`spfleetlead1_…`) on stdin. It refuses a host that leads or has
   led a fleet, runs ClickHouse, or is a probe of another fleet. A lead
   service that holds no fleet yet (`role lead`, `enable fleet-lead`) is
   not lead state. On a standby of the same fleet the command joins
   nothing: it sets `FLEET_LEAD_URLS`, starts the lead service and makes
   its InfluxDB credential, whichever is missing. It takes the string there
   too, to tell the fleets apart, and refuses one from another fleet or cut
   short. On a terminal, Enter stands for the fleet the prompt names.
2. It checks the root against the string's SHA-256, makes its own
   intermediate key, and sends `POST /fleet/lead/enroll`. The active lead
   records the request as `pending`, and the new lead asks again every
   10 s, up to `--wait` (30 minutes).
3. A person runs `smoking-pi fleet lead approve` on the active lead. It
   shows the lead id and key SHA-256, which the new lead also prints, and
   signs exactly that with the root key.
4. At the next ask the active lead adds the standby to the roster and
   publishes the list with both intermediates pinned.

If the join stops, run it again. When the new lead had saved its state, it
is a standby and the command finishes the rest. Otherwise it kept nothing,
and the active lead answers `token_invalid`: the string is tied to the lead
id and key of the request that stopped. Then run `fleet lead remove` on the
active lead if its `fleet lead list` names the new lead, and use a new join
string. The key is not kept across runs, so that a join that did not finish
leaves no lead key on the host.

### The routes between leads

| Route | Served by | Caller | Answer |
| --- | --- | --- | --- |
| `POST /fleet/lead/enroll` | the active lead | a new lead, with a lead join token | `LeadEnrollResponse` |
| `GET /fleet/lead/snapshot` | the active lead | a standby | the registry copy |
| `POST /fleet/lead/handover` | the active lead | a standby, or a retired lead moving back | the final registry copy |
| `POST /fleet/lead/state` | every lead | any roster lead | `LeadStateResponse` |
| `POST /fleet/lead/history`, `/count` and `/points` | a lead that leads or led | the one lead [named on it](#the-history-another-lead-reads) | `LeadHistoryResponse`, `LeadHistoryCount`, line protocol |

All but enrollment need a lead client certificate, issued by the caller's
own intermediate, which names a lead (`urn:smoking-pi:lead:<id>`). A node's
certificate gets `unauthenticated`, and a removed lead's gets
`lead_removed`. The certificate lasts 30 days, is renewed 10 days before
its end, and lives in `lead/tls/lead-client.pem` (0600). It opens no node
route.

### The registry copy

A standby takes a copy every 600 s from the leads in its list, the active
one first, and keeps it in `lead/snapshot.json` (0600). A copy with a
higher list epoch also gives it the roster and the list, which is how it
learns where the lead is and that it was removed. The active lead shows
each standby's last copy (`snapshot_at`) in `fleet lead list` and
`fleet status`. The copy is JSON, at most 16 MiB:

| Key | Holds |
| --- | --- |
| `snapshot`, `fleet_id`, `fleet_name`, `taken_at` | the format (1), the fleet, and when |
| `lead_list`, `leads` | the list and the roster, with the active lead's `intermediate_pem` |
| `registry.sites` | `site_id`, `name`, `created_at` |
| `registry.nodes` | `node_id`, `node_name`, `name_by_operator`, `site_id`, `site_by_operator`, `state`, `state_reason`, `state_at`, `enrolled_at`, `last_seen`, `instance_id`, `version`, `edition`, `lead_epoch`, `keeps_history` (false: a [probe with no store](fleet.md#probes-with-no-store); null: no heartbeat from it yet; absent from an older release) |
| `registry.certs` | `fingerprint`, `node_id`, `serial`, `issuer`, `issued_at`, `not_after`, `revoked` |
| `registry.instances` | `node_id`, `instance_id`, `replaced_at` |

It holds no key, no join token or lead request, and none of the store's
facts. A lead that takes over has its own InfluxDB.

### Removing a lead, and leaving

`smoking-pi fleet lead remove`, on the active lead, takes a lead out of the
roster and publishes the list without it. When probes reported the removed
lead's own list, the new list goes above it, so they take it. The removed
lead learns it at its next copy, stops copying, and refuses to take the
role. A removed lead that never reaches the active lead again is not
stopped ([Security in plain words](fleet.md#security-in-plain-words)).

`smoking-pi fleet lead leave` deletes a lead's state only on a lead that
joined as a standby and either never led or was removed. It refuses the
fleet's first lead, an active or retired lead, a standby that led, and a
state it cannot read. `disable fleet-lead` turns any lead off and keeps its
state.

### A lead's name and addresses

`fleet lead name [LEAD] NEW_NAME` and
`fleet lead addresses [LEAD] URL[,URL...]` run on the active lead and move
the list to the next epoch, so standbys copy the change. Probes never hold
a lead's name.

- A name is refused when it equals another lead's name, ignoring case,
  when another lead's id starts with it, or when it looks like the label of
  an unnamed lead (`lead` and 8 hex digits). A rename a standby has not
  copied yet is lost if that standby takes the role with `--old-lead-gone`.
- An address must be HTTPS, not loopback, and not another lead's. A lead
  has at most 8. Addresses compare with the host lowercased and port 443
  dropped.
- No root key is needed: probes trust a lead by its pinned intermediate,
  whatever URL it answers at.
- A dropped address strands a probe or standby that holds only it. Keep it
  reachable until they hold the new list.

`fleet lead standby NAME` turns a retired lead back into a standby. Its
copy loop picks the change up without a restart.

### One serving process

The lead runs one gunicorn worker with threads, so one lock covers every
roster change made inside it. The commands that change `fleet.json` from
outside stop the lead's service first. Every `fleet.json` write is a
temporary file, fsync, rename, then an fsync of the directory.

## Moving the lead role

The guide's [Moving the lead](fleet.md#moving-the-lead) has the command.
The planned move needs the active lead up. Without it, see
[Taking the role without the old lead](#taking-the-role-without-the-old-lead).

### The handover

The standby sends `POST /fleet/lead/handover` to the active lead.

- In one write of `fleet.json`, the active lead becomes `retired` and the
  caller `active`. The list goes to the next epoch with the caller first
  and the retired lead last, still pinned.
- The answer is the final registry copy, read in the same transaction that
  marks the registry retired. A change that would commit after it is
  refused with `not_current_lead`, so nothing is committed where nobody
  reads it.
- The old lead then deletes every probe's write token and keeps the
  buckets.
- The same request asked again gets the same answer, with no new epoch.
  A busy registry gets `unavailable`. Either way `fleet lead promote` is
  safe to run again.

### On the new lead

`fleet lead promote` runs `fleet/promote.py` with the lead's service
stopped.

1. It imports the copy into its registry in one transaction. Every probe
   is repointed here, and each active probe gets a seed hint for its
   history, `enrolled_at − FLEET_STORE_SEED_DAYS`. So does a probe that
   left after it was at another lead, for when it joins again.
2. It writes `fleet.json` in one atomic write. That write is the commit
   point. Before it the Pi is still a standby, and running the command
   again finishes the move.
3. It stops its own agent, drops its replication to the old lead
   (`fleet.dropstore --force`), points `FLEET_LEAD_URLS` at its own roster
   URLs, and starts both services.

### The probes across a move

- At its next report, or when it returns from being offline, a probe gets
  `not_current_lead` and the new list from the retired lead.
- The new lead sends it `renew_now`, then `repoint_store`, in place so the
  queue drains here, then `start_seed` from the hint.
- No probe reads `no new data` in the first 30 minutes after a move.
- The retired lead's Fleet views stay as they were, and its stores read
  `closed (kept)`.

### The leads' own agents

A lead in mode `node` is a probe of its own fleet: `fleet init` and
`fleet lead promote` run `fleet join --self`. A failed self-join is
retried 5 times, 6 s apart, and never fails the command, which says the
step left. Its data stays its own bucket
([A lead that also measures](#a-lead-that-also-measures)), and the store
route refuses its writes. On the next lead it is an ordinary probe, whose
history copy covers the move.

A lead never takes another lead's address as its own. The active lead
ignores any address in `FLEET_LEAD_URLS` that the roster gives another
lead, logs a warning at each start, and shows a `problems:` line in
`fleet status`. A standby or retired lead names its roster addresses in its
certificate.

### Commands on a lead that does not serve

`fleet token`, `fleet revoke`, `fleet label` and the `fleet lead` commands
that change the roster act only on the active lead. Elsewhere they refuse
and name the active lead. `fleet nodes`, `fleet lead list` and `fleet ca`
work anywhere. `fleet delete-data` on a retired lead deletes the copy it
kept.

### Moving back

A retired lead takes the role back with `fleet lead promote`, as long as it
is in the roster. It needs no root key, since it kept its intermediate.
Each probe's bucket on it is reopened, and the gap since its retirement is
copied. `fleet lead remove` on the active lead takes this power away.

### The history that does not follow the role

A probe with no store has the capability `replication` without `seed`. It
has nothing to copy to a new lead. A person copies its history
[from lead to lead](#copying-another-leads-history).

- **Before the move**, `fleet.admin promote-plan` asks the active lead for
  its `no_store_probes` (`POST /fleet/lead/state`, which changes nothing)
  and prints `risks` and `notes`. A named probe is a risk, to accept by
  typing or with `--accept-risk`. A lead that does not answer, has no
  heartbeat from a probe, runs an older release or has already retired is a
  note.
- **At the import, or when a retired lead takes the role back**, a probe's
  store row gets `gap_since`: when the old lead's seed hint starts, or when
  this lead last heard from the probe if it led before. For a probe that
  left another lead, this counts once it joins again.
- **At the probe's first heartbeat that reports this store**, the mark is
  settled. With `seed`, the mark goes and the history copy is asked for as
  always. Without it, no `start_seed` is sent, the period goes into `gaps`,
  and the scope of [`reconcile`](#verifying-the-leads-copy) starts there.
  The directive's `earlier_elsewhere` tells the probe that another lead has
  what came before.
- **When no lead moved**, there is no gap. A probe that joined while the
  lead's InfluxDB was away held its points in the spool, so the scope starts
  at the join.
- **Across releases**, `gaps` and `gap_since` are columns added without a
  new schema number, and v2.71.1 ignores them. A row that v2.68.0 to
  v2.71.1 left as `replicating` after such a move is corrected at the
  probe's next heartbeat. The exception is a move back to a lead with
  `FLEET_STORE_SEED_DAYS=0`. Its row no longer says when that lead stopped
  leading, so the scope starts at the move back and no period is named. A
  probe of this release on a lead of v2.71.1 or older answers its
  `start_seed` with `ignored` and counts its verified copy from there.

### The history another lead reads

A lead can let one other lead read what it holds of every probe
(`fleet/history.py`). Nobody may until a person names that lead on it. This
opens the measurements of every probe, while the registry copy that a
standby always takes holds none.

- **Who may read**: the lead that `smoking-pi fleet lead share-history --with
  LEAD_ID:KEY_SHA256` named on the lead that is asked. Its client
  certificate has to carry that id and that key. `KEY_SHA256` is the SHA-256
  of the certificate's public key (the DER of its `SubjectPublicKeyInfo`).
  Every other lead gets `history_not_shared`, the active one too, and the log
  says why. A probe's certificate gets `unauthenticated`.
- **Why the key**: a lead that was removed from the fleet keeps its signing
  key, so it can sign a certificate for any lead id. It cannot sign a TLS
  handshake with a key that it does not have.
- **Nothing else counts**. The lead that is asked goes by no role, by no
  roster and by nothing that a lead says of itself or of another. It asks no
  other lead.
- **Where the id and the key come from**: `fleet lead copy-history` prints
  them on the lead that wants to read, and the person takes them to the other
  one. The lead that is asked never shows the key of a caller that it
  refused, because it could be anybody's.
- **It ends after 7 days**, or with `--stop`. The same command starts it
  again. The lead that is asked does not hear that the one it named was
  removed from the fleet, so a name that nobody takes back would stay good
  until that lead's key changed.
- **A new key needs a new name**. A lead makes itself a new client key about
  every 20 days, and reads nothing with it until it is named again. Before
  `copy-history` prints a key that would change within the 7 days, it makes
  the new one and prints that.
- **The setting** is `FLEET_LEAD_SHARE_HISTORY`, as
  `LEAD_ID:KEY_SHA256,SINCE`. The command writes it and restarts the lead
  service. Any other value names nobody.
- **What this does not stop**: a person can name the wrong host. The command
  shows the name that its own list gives to that id, which does not prove
  whose key it is. A lead that is removed from the fleet while it is named
  goes on reading until `--stop` or the 7 days.
- **Which leads answer**: one that leads or led, also once it is a standby
  again. One that never led has nothing to share and answers
  `not_current_lead`.
- **What it reads**: each probe's bucket, whether or not the probe left or
  was revoked, and the `fleet` bucket. The lead's own bucket is not among
  them. A lead that measures sends its own data to the next lead as any
  probe does.
- **How**: `/fleet/lead/history` lists the buckets, with the periods this
  lead does not hold itself (`lacks`). The time after it handed the role
  over is one of them. Asked about one bucket, it adds the hours of the
  first and the last point. `/count` and `/points` answer for one hour of
  one bucket.
- **What a copy keeps**: every value as it is stored, except a carriage
  return in a text, which InfluxDB leaves out of its answers. Line breaks
  are kept.
- **What it costs**: one read at a time, for at most half of the wall time,
  and none while the host has less than 256 MiB of memory available. A
  caller that comes too early waits up to 10 s, or gets `unavailable` with
  the seconds to wait. On a desktop with InfluxDB 2.9.1, an hour of 25,560
  values took 38 ms to count and 174 ms to read and encode (medians of 10),
  and is 55 kB on the wire. It was not measured on a Pi.
- **Nothing is written or deleted** on the lead that answers. Its log says
  which lead reads which bucket, once an hour for each.

### Copying another lead's history

`smoking-pi fleet lead copy-history` runs `python -m fleet.copyhistory` in a
one-off container of the `fleet-lead` service. The lead service keeps
running. The guide has [the steps](fleet.md#bringing-the-history-over).

- **One hour**: the other lead counts it and sends its points. This lead
  writes them, reads the hour back and compares it value by value (series,
  field, value and time). The hour is done when InfluxDB here took every
  point, every value that was sent is read back, and there are at least as
  many as the other lead counted. After three tries it is `failed`. A point
  written twice is one point.
- **The hour of a move** is why it does not count what it holds. This lead
  then has points of that hour that came to it directly. They can outnumber
  the other lead's, so a count here would say that the hour is complete
  without one point copied.
- **This lead's own bucket on the other lead** is compared with
  `INFLUX_BUCKET` here, where this Pi measures. Each hour is read from both, and
  only the values with no value here in their place (series, field and time) are
  written. The hour is done when none is missing. Counts are not enough: in the
  first and the last hour of a time with no store, each side can hold a
  different part and the same number. The five measurements that the inference
  service corrects by deleting (`CORRECTED` in `fleet/copyhistory.py`) are left
  out of an hour that has any point here, because InfluxDB does not replicate a
  deletion. The bucket keeps its retention.
- **Only the active lead does that.** Its agent has no replication:
  `fleet lead promote` deletes it (`fleet.dropstore`), and a lead gives its own
  node no store. A standby is a probe, and what it writes to `INFLUX_BUCKET`
  goes into its queue for the active lead (256 MB by default), which drops the
  newest points when it is full.
- **The ledger** is `lead/history-copy.db` in the lead's state volume, and
  holds no secret:

    | Table | One row per | Columns |
    | --- | --- | --- |
    | `sources` | source lead | `term` (when it stopped leading), `terms` (each time it led, the lead it took the role from and the one it handed it to) |
    | `buckets` | source lead and bucket | `bucket_id` (this lead's), `first` and `last` hour on the source, `lacks` (the periods the source does not hold), `joined` (its `joined_at`) |
    | `hours` | source lead, bucket and hour | `state` (`done`, `failed` or `gone`), `total` (the most values the source counted), `term`, `since` and `until` (its first and last point), `why` |
    | `asked` | source lead, and this lead's own bucket there or an empty name for the rest | `moves` (each move of the role to or from the source that was known when a run last read all of it, while the source did not lead, and for the own bucket while this lead did) |
    | `own_written` | hour of that bucket that needed values from the source | `empty` (nothing of the hour was here before the first write, recorded before it, so that a run stopped in between still copies the inference service's measurements) |

    An hour with no row is pending. When this lead's bucket was deleted and
    made again, its hours are pending again. An hour is `gone` when the
    source deleted points of it before this lead had them for certain: the
    source counts fewer values than before, or holds the hour no more and
    never counted it after it stopped leading. No run waits for such an hour.

- **The end of a run** comes from the ledger and the lead list (`Copy._others`),
  not from what the run did. A lead that led is finished when every hour it said
  it held is `done` or `gone`, in a bucket that is still the one here, and `moves`
  in `asked` has every move of the role to or from it that is on record now. The
  record is this lead's `terms` and those of each lead that it copied from. A
  move that is not in `moves` means that the lead led again after it was read. No
  clock decides that, because the clocks of two leads can differ. A move is known
  by its giver, its taker and the epoch of the lead list that made it
  (`since_epoch` and `until_epoch`), which both leads record alike. A term from a
  release that recorded no epoch is known by the lead that recorded it and its
  time as text. A second lead's record of the same move then reads as another
  one, and the command asks for one more run. Two things do not
  keep it open: an hour of `INFLUX_BUCKET` that failed because the retention of
  the bucket refuses it, for as long as it is older than that, and a lead that
  `fleet lead remove` took off the list. The exit code is 0 only when none is
  open.
- **While the other lead still leads**, an hour that was copied can grow,
  because a probe's queue brings old points. Such an hour has no `term`.
  Once that lead handed over, the next run counts the hour there again. The
  hour gets its `term` (when that lead stopped leading) if that count did not
  change and this lead still holds at least as many values of each
  measurement. Otherwise the hour is copied again.
- **When the record closes**: the active lead clears a time from a probe's
  `gaps` only when all of this holds (`still_missing` in
  `fleet/copyhistory.py`):
    - A lead that was copied from after it stopped leading says that it held
      that time, which is every time outside its `lacks`. Or only the role
      moved then: the time runs from the probe's last report to one lead
      until its first report to the next, and the `terms` of the two name
      each other. A probe that is silent around a move sends what it measured
      to the next lead.
    - Every hour of it that this lead held is `done`, has its `term`, and is
      still here. What an earlier run copied is counted here again, hour by
      hour, and only from the first copied point (`since`) to the last
      (`until`), because this lead gets points of its own later in the hour of
      a move. An hour with fewer values than were copied becomes `failed`, and
      another run copies it.
    - No stretch of more than an hour is without a point here. A probe
      measures at least once an hour.
- **What stays on record**: the rest, and the command prints each reason. A
  count of zero proves nothing. What a source lost before it was copied from,
  by its retention, `fleet delete-data` or an older backup of its InfluxDB,
  therefore stays. So does each outage of the probe of more than an hour,
  because the leads cannot tell it from a loss. No command takes such a
  period off the record.
- **What it does not notice**: a loss of less than an hour, between two
  points or right after the probe joined, and points that this lead loses
  after the record closed. It also does not notice a copied value that this
  lead lost, when this lead got another one between the first and the last
  copied point of that hour. An exporter that writes late does that, and so
  does a role that moves back and forth within the hour. The run compares
  numbers, and the number is the same. To tell such an hour from an intact
  one, the ledger would need a digest of the copied values, and it keeps none.
- **The time before the probe joined** is on record as well, because a probe
  can send its lead what it measured before. It goes when the lead that the
  probe joined says `joined_at`: that lead was never sent anything older.
- **A move on a release that kept no `terms`** is known only when it was the
  last one of that lead. The minutes around an earlier one can stay on
  record.
- **A lead that the probe never reported to**, because it handed the role on
  within minutes, has no bucket of it. It looks like a bucket that was
  deleted, so those minutes stay on record.
- **A record has at most 200 periods.** Past that, the two nearest ones are
  joined, with the time between them.
- **A probe with no heartbeat** to this lead yet keeps `gap_since`, so its
  period is not closed. The next `reconcile` directive goes without
  `earlier_elsewhere`, so the probe's own `fleet status` changes too.
- **A probe that left or was revoked** before this lead led will not
  report, so no period opens for it. A run after the move gives it a closed
  row, so `fleet nodes` lists its data and `fleet delete-data` finds it. The
  same rule leaves in the row's `gaps` what is not here, from
  `FLEET_STORE_SEED_DAYS` before the probe first joined until it left. The
  next lead gets them as `lacks`.
- **When such a probe joins again**, its row keeps those `gaps`, and the
  probe is asked for its own measurements as if it were new to this lead. If
  no run ended after the move, all that it sent to the other lead goes on
  record at its first report, as for a probe that stayed. This lead can hold
  part of an hour then, from a run that was stopped or that ran before the
  move, and must not tell the next lead that it holds that hour.
- **A standby that leaves** (`fleet lead leave`) keeps the buckets it
  copied, and no `smoking-pi` command deletes them there.
- **Waiting**: the command waits up to 15 minutes for a lead that restarts,
  asks to wait or is short of memory, then stops with what it has. It does
  not wait for `history_not_shared`: it prints the command that names this
  lead there, and stops.
- **Without the other lead**: when every hour that it held is `done` and has
  its `term`, the active lead asks it once for news. If it does not answer
  or does not share, the run closes what it can by the same rule. It refuses
  when `FLEET_STORE_RETENTION_DAYS` here would delete part of the copy.
- **A probe's data deleted on the source during a run** stops the run. The
  next one goes on with the other buckets.
- **Disk**: it counts 208 KiB for each hour of a probe, which is 1.7 GiB a
  year, and keeps 1 GiB free. It looks again before every hour.
- **What it costs**: on a desktop, with both leads on one InfluxDB 2.9.1,
  an hour of 23,400 values took 0.92 s from start to end
  (median of 24, from 0.70 to 1.34 s), with the pause that keeps the other
  lead at half of its time. This lead then counted the hour. To read it back
  and compare it takes 0.11 s longer (medians of 10), which with the pause
  should add half an hour to the 2.2 hours that a year takes at that rate.
  Neither was measured on a Pi.

## Taking the role without the old lead

The guide's [When the lead is lost](fleet.md#when-the-lead-is-lost) has the
decision and the command.

### The checks

`smoking-pi fleet lead promote --old-lead-gone` runs with this lead's
service stopped. Each check refuses and changes nothing.

1. This Pi is a `standby` or a `retired` lead. An active lead that already
   took the role this way answers `already`.
2. It has records to lead from: a standby's last registry copy, or a
   retired lead's own registry, frozen when it handed over.
3. The old lead is gone. The command asks `GET /fleet/root` at each of the
   old lead's URLs, 5 s each, and classifies the URL (table below). If the
   lead answers anywhere, the command refuses and points to the planned
   move. No flag skips this check.
4. Nobody else took the role. If another roster lead answers
   `POST /fleet/lead/state` as the serving active lead, the command
   refuses.
5. It shows a preview with the records' age, the probes and the risks.
   Type the fleet's name to go on, or pass `--fleet-name NAME`. Records
   more than an hour old, or a risk below, also need `--accept-risk`. A
   note names the probes whose
   [history was only on the old lead](#the-history-that-does-not-follow-the-role).
6. One write of `fleet.json` commits: the old lead `retired`, this lead
   `active`, the list one above every epoch this lead knows, and an
   `unplanned` record that awaits the old lead.

The takeover deletes nothing and needs no root key.

| What the old lead's URL gives | Verdict |
| --- | --- |
| TLS verified against the fleet root, or a chain from a roster lead's intermediate | the lead answers: refused |
| a chain from outside this fleet, or plain HTTP | not this fleet's lead: a risk |
| no readable chain, a timeout after connecting, or no DNS answer | cannot tell: a risk |
| `refused`, `connect_timeout` or `no_route`: no TCP connection made | gone |

A connect timeout is what a Pi that is off looks like, so it is not a risk.
A firewall that drops packets looks the same.

### Adoption

Probe certificates the old lead issued after the copy are unknown to the
new lead. It adopts one only when all of these hold:

- it was issued by a `retired` roster lead's intermediate, which is in the
  copy, and names a node the copy holds as `active`;
- it has not expired, spans at most 91 days, and was issued before the
  takeover;
- the takeover was less than 90 days ago, a certificate's whole life;
- the node was not adopted before and has no certificate from this lead.

Whoever holds the old lead's key chooses a certificate's dates, so the
real bounds are the window, once per node, and `fleet lead remove`, which
ends adoption at once. An adopted probe is asked to renew. Any other
unknown certificate is `unauthenticated`, and that probe must join again.
A revocation made on the old lead after the copy is lost. The `adoption`
field of `fleet status`, also in the `fleet nodes` header, says `open` or
`closed`.

A certificate another roster lead issued during this lead's own term gets
`not_current_lead`, not `unauthenticated`. It is the other lead's to judge,
and the probe tries its next lead.

### Catching up instead of stepping down

A probe holding a newer list from the lead this one replaced without it
makes this lead publish above it, never step down. Each such move spends
the takeover's budget ([Bounds after a takeover](#bounds-after-a-takeover)).
A list from any other retired lead is only counted.

### The old lead comes back

An active lead asks every other roster lead `POST /fleet/lead/state` at
start and every 60 s (`fleet/stepdown.py`).

- It steps down when one answers as the serving active lead with a higher
  list, or with a roster that lists this lead `retired`. It never steps
  down to a lead it lists `retired`, except by the rule in the next
  section. It records `stepped_down` and closes its stores.
- It then sends a notice with the nodes an operator revoked on it and its
  list of nodes. The notice is retried, from a minute up to an hour apart,
  until it is answered. Its record reads `notice: pending`, and
  `fleet status` says `NOT DELIVERED YET`. The answer sets `confirmed`,
  `not_awaited` or `older_release`, and a lead removed meanwhile sets
  `lead_gone`. `fleet lead promote` on a lead with a pending notice sends
  it first, and refuses with `notice_pending` while the lead it is for is
  still active and does not answer.
- The new lead confirms a notice only from the lead it awaits, and
  publishes above that lead's last list once. It does not apply the
  reported revocations, since a holder of the old key could claim every
  probe revoked. It keeps them in `unplanned.revocations_pending`, and
  `fleet status` lists them as `smoking-pi fleet revoke NODE` lines to run,
  at most 256.
- When the leads cannot reach each other, a probe holding the new list
  makes the old lead supersede itself.
- Data the old lead took before it stepped down stays in its buckets, and
  the new lead's history copy covers that time from the probe's disk.

### Two leads that each list the other retired

After some takeovers each lead lists the other `retired`, for example
after a planned move X → Y and then `--old-lead-gone` on X. The epoch rule
steps neither down. Each lead records the epoch its term began at
(`active_since`) and reports it on `/fleet/lead/state`. When both terms are
known, the lead with the lower term epoch, then the lower lead id, steps
down. Both leads compare the same values, so exactly one steps down.

- Equal term epochs fall to lead id, which says nothing of intent. Check
  `fleet status` on both leads, and move the role if the wrong one kept
  it.
- The lead that would step down first checks the bounds: the other's term
  began at or below its own list, that list is at most 8 above this
  lead's, and the other is not the lead this one still awaits.
- When the rule cannot decide, `fleet status` says `TWO LEADS:` with the
  reason (`no_term_here`, `no_term_there`, `term_above_list`,
  `list_far_above`, `awaited`, `refused`, `keep`), and the doctor fails.
  For `keep`, the other lead steps down when it next asks, so the doctor
  waits 10 minutes.
- A lead of v2.60.0 or older does not apply the rule.
  [Two leads serve](fleet.md#two-leads-serve) applies.

!!! warning "What a retired lead's key can still do"
    Someone holding the key of a lead that is `retired` in this lead's
    roster, and able to answer at that lead's address, can make this
    active lead step down. One forged answer is enough. The lead stops
    serving, and its probes follow the forged list. It is logged and the
    doctor warns. To take this power from a retired lead you do not keep
    as a standby, remove it: `sudo smoking-pi fleet lead remove NAME`.

### What the lead that stepped down had

The notice carries the old lead's registry, at most 1024 nodes. The lead
that kept the role compares it with its own (`fleet/differences.py`) and
keeps the differences in `lead/differences.json`, at most 128 of each kind:

| Kind | Means |
| --- | --- |
| `unknown_here` | active there, unknown here: the probe must join again |
| `state_there` | revoked or left there, active here |
| `named_there` | another name or site there |

Nothing of it is applied, since it is that lead's word. `fleet status`
shows each as a `DIFFERS:` line with a command, and the doctor warns. An
entry goes once this registry agrees.
`smoking-pi fleet lead dismiss-differences [LEAD]` drops the rest.

### Measurements across two leads

The lead that stepped down keeps its buckets and loses only its write
tokens. A probe that wrote there while both leads served now holds those
writes queued. The lead that kept the role repoints it within 5 to 15
minutes, keeping the queue, and asks for its history from that time. A
probe enrolled only on the other lead must join again, and nothing copies
its data from that time.

The doctor reports the active lead lost when a standby has gone an hour
without a copy and failed six copies in a row.

## Heartbeats and directives

### What a node reports

The agent sends a heartbeat every `next_heartbeat` seconds, which the lead
chooses (10 to 3600), one at a time, over mutual TLS.

| Field | Reported | From |
| --- | --- | --- |
| node and site names | yes | `FLEET_NODE_NAME`, `FLEET_SITE_NAME` |
| software version | yes | `SMOKING_PI_VERSION`; `dev` on a source checkout |
| edition | yes | `pro` |
| profiles, capabilities | yes | `COMPOSE_PROFILES`; `influxdb` or `clickhouse`, plus `replication`, `seed` and `reconcile` on a node that sends data (a no-store probe: `alerts_by_lead` instead of `seed`) |
| the lead list it holds | yes | its epoch and `lead_id` |
| replication, seed, verification | yes | [Data: what a node sends](#data-what-a-node-sends) |
| results of the last directives | yes | the agent |
| the doctor's counts, freshness, uplink | not yet | |

### Directives

A heartbeat answer may carry directives, applied in order. The agent
reports each result in its next heartbeat: `done`, `failed`, `ignored` for
a type it does not know, or `invalid` for bad arguments.

| Directive | The agent |
| --- | --- |
| `revoked` | deletes its replication and remote, stops for good, and keeps its local data. Overrides the rest. |
| `lead_endpoints` | takes the new lead list if its epoch is higher. |
| `renew_now` | renews its certificate now. Within 15 minutes of a failed renewal it answers `failed` without trying again. |
| `repoint_store` | updates its replication in place, keeping the queue. A failure is retried every 5 minutes. |
| `start_seed` | copies its history for a time range ([The history seed](#the-history-seed)). |
| `reconcile` | starts or continues [Verifying the lead's copy](#verifying-the-leads-copy). |

### When the lead is away

Nothing on the node changes, and it keeps measuring. The agent tries each
lead in order: the one that answered last, then the lead list, then any
`FLEET_LEAD_URLS` entry missing from the list. When none answers it waits
30 s, doubling with jitter up to 30 minutes. After 10 minutes without an
answer, the link is `failing` (`lead_link` in `fleet status --json`). The
container stays `healthy` in `docker ps`, because its health says only
whether the agent runs.

A certificate that expires while the lead is away cannot renew, since
renewal uses it. The way back is `smoking-pi fleet leave --force` and a new
join. The lead lets a node whose certificates all expired join again.

### Agent states

`smoking-pi fleet status` shows the agent's state. No state restarts the
agent or makes its container unhealthy. The guide's
[What `fleet status` shows on a probe](fleet.md#what-fleet-status-shows-on-a-probe)
says what to do in each.

| State | Means |
| --- | --- |
| `not_enrolled` | not in a fleet |
| `enrolled` | heartbeats going, or retrying |
| `stopped` | the current lead answered a code that means stop; tried again after 6 hours or at a restart |
| `revoked` | the lead revoked the node; nothing is sent again |
| `cert_expired` | the certificate expired while the lead was away |
| `state_corrupt` | the enrollment cannot be used |
| `identity_mismatch` | the volume holds another node id's enrollment |

Only the lead the list names as current can stop the agent. The same
answer from another lead makes it try the next one.

## Data: what a node sends

A node sends the lead a copy of its measurements and keeps its own
InfluxDB, dashboards and history. Nothing here is in the measurement path:
if the lead, the network or the agent stops, the node measures as a
standalone one and catches up later. `smoking-pi fleet join` gives the node
a store, and the agent sets up the rest within a minute.

### What leaves the node, and what never does

Leaves the node:

- every point written to `INFLUX_BUCKET` from the moment it joined,
  exactly as stored, with no tag added;
- once, on the lead's request, the history from before it joined, by
  default 30 days;
- with each heartbeat, the replication's state.

Never leaves the node:

- the InfluxDB operator token, the node's private key, the env file and
  any password;
- Grafana, PostgreSQL (targets, settings, alert rules), logs and the DNS
  observer's queries;
- deletions: deleting data on the node does not delete the lead's copy.

The agent holds the stack's InfluxDB operator token (`INFLUX_TOKEN`), which
can change everything in the node's InfluxDB. It uses it only to set up and
watch the replication and to read history, and never sends it. A narrower
token for the agent is not built.

### How it travels

```text
node's InfluxDB ──replication──▶ forwarder ──mutual TLS──▶ lead :8443/fleet/store ──▶ lead's InfluxDB
 (queues while away)             (in the fleet-agent        (checks the node's          (bucket node-<id>,
                                  container, port 8186,       certificate, then          checks the token)
                                  compose network only)       passes the write on)
```

1. The agent sets up InfluxDB's own replication: a remote and a
   replication, both named `smoking-pi-fleet`, from the measurement bucket
   to the node's bucket on the lead. The `influxdb` service is not
   restarted.
2. The replication sends each write to the forwarder at
   `http://fleet-agent:8186`, which nothing publishes.
3. The forwarder reads the write whole into memory, because the lead needs
   its size and InfluxDB does not send one. It takes at most 16 MiB a
   write and 24 MiB in flight. It passes the write unchanged to the lead,
   trying the leads in the agent's order.
4. While no lead can be reached, InfluxDB keeps the writes in a queue on
   the node's disk and sends them in order later.

The lead takes four writes at once from all nodes together, so "busy"
(`unavailable`, retry in 5 s) is normal with many nodes.

### The forwarder's connections

InfluxDB 2.9's replication opens a new connection for every queued write.
When a write fails, it starts again from its last committed position. So
the forwarder answers one request per connection (`Connection: close`),
which frees its thread at once. With keep-alive, idle connections held
every thread and a backlog never drained.

- Every refusal is sent after the body is read, up to 64 MiB, because a
  socket closed with unread bytes is reset and the answer lost. A larger
  body is closed unanswered and counted as `cut`.
- A body has 2 minutes in all.
- At most 64 connections are served at once. One more is closed
  unanswered and counted as `saturated` in `fleet status`.

The agent reads the replication once a minute. Queued data that has not
moved for 10 minutes is a stall: `STALLED:` in `fleet status`,
`stalled_since` in the heartbeat, and the doctor's `fleet-probe-sending`.

### When the lead or the network is away

Nothing is lost while the queue has room. The queue holds 256 MiB by
default on the node's InfluxDB volume, set for every node by the lead's
`FLEET_STORE_QUEUE_MB`. That is an estimated two weeks without the lead,
not run to the limit. Catching up after a 10-minute cut takes seconds.

When the queue is full, InfluxDB drops the newest points for the lead. The
node's own copy is untouched. InfluxDB says so only in its log, so the
agent infers it from a queue within 2 % of its limit, and `fleet status`
shows `QUEUE FULL`. [Verifying the lead's copy](#verifying-the-leads-copy)
finds that gap and sends it again.

After InfluxDB restarts, it resends its queue only once the next point is
written.

### What happens to a write the lead does not take

Every write either reaches the lead or stays queued on the node, except
points the lead's InfluxDB rejects as invalid. Answers the lead itself
makes carry `X-Fleet-Refused`, and other answers come from its InfluxDB.
InfluxDB's replication waits for `Retry-After` only on a `429`, and drops a
write on a `400` (`dropNonRetryableData`). So the forwarder answers `429`
with `Retry-After` to hold a write ("held" below), and `400` only to drop
one.

| Answer | Cause | On the node |
| --- | --- | --- |
| `204` | stored | done |
| no answer, or cut mid-write | network, TLS, a lead restart | InfluxDB resends; the next lead is tried |
| lead `unavailable` (503) | no store yet, the lead's InfluxDB away, or busy | held for its `Retry-After` (5 to 300 s) |
| lead `bad_request` (400) | a body cut on the way, or not this node's write | held 15 s; `refused:` in `fleet status` |
| lead `too_large` (413) | a write over 32 MiB | held 60 s |
| lead `revoked` (403) | the node is out of the fleet | held 60 s; the agent asks the lead, then deletes the replication |
| lead `unauthenticated` (401) | the certificate is not accepted | held 60 s; the agent asks the lead |
| lead `internal` (500), unknown code | the lead failed | passed on; InfluxDB retries |
| InfluxDB `429`, or `503` with `Retry-After` | busy | held for its `Retry-After` |
| other `5xx` | the lead's InfluxDB is failing | passed on; InfluxDB retries |
| InfluxDB `401`, `403`, `404` | the token or the bucket is gone | held 60 s; the lead sends a new token |
| InfluxDB `400`, `422` | invalid points | answered `400`: the write is dropped, counted as `rejected:` |
| forwarder `404`, `405`, `411`, `413`, `415`, `501` | not the expected write call | InfluxDB retries; counted as `turned away:` |
| forwarder busy | four writes or 24 MiB in flight | held 5 s |
| a write cut short, slow or badly chunked | the node's InfluxDB restarting | closed unanswered; InfluxDB resends; `cut:` |
| no lead reachable | network, TLS, a lead restart | closed unanswered; InfluxDB retries; `unreachable:` |

A rejected write is missing from the lead's copy only. Holding it would
block every later write until the queue filled. A turned-away write stays
at the head of the queue and blocks what follows, so the `queue:` line
grows until it is fixed. The forwarder's counts appear only in the node's
own `fleet status`, not in the heartbeat.

### A probe with no store: the spool

On a probe with no store (`smoking-pi role probe --no-store`, which sets
`MEASUREMENT_SINK=spool`), a spool replaces the replication.
[A probe with no store](probe-no-store.md) covers its dead letters, its
alerts and its loss episodes.

- The spool is `/spool/measurements.db` (`SPOOL_PATH`), SQLite on the
  compose volume `spool`. SmokePing, the traffic meter and the path meter
  write to it, and the agent sends from it. The file is mode 0666 because
  the writers run as root and the agent as `nobody`. It holds no secret.
- Each write is one row, deleted only once the lead stored it.
- The spool holds at most 1 GiB, and never takes the disk below 512 MiB
  free. A write past either is refused at the writer and counted.
- The agent sends the oldest rows first, about 1 MiB per request, through
  the same forwarder and store route. A `400`, `422` or `413` is split down
  to the single refused lines, which become dead letters. Other failures
  are retried after `Retry-After` or a backoff of 5 to 600 s.
- A switch between modes waits for the queue or the spool to drain. It
  writes the measurement `upgrade` (`phase`, `result`,
  `change=no_store|store`) where the points go at that moment.

### The history seed

Replication carries only new writes. For what the node measured before it
joined, or while it was out, the lead asks once for a history copy
(`start_seed`) of the last `FLEET_STORE_SEED_DAYS` days (30).

- The agent reads its bucket one hour at a time and sends gzip batches
  through the forwarder. It resumes from the hour reached after a restart.
  A point sent twice is one point on the lead.
- It sends at most the lower of the lead's ask and `FLEET_SEED_KIBPS` (64
  KiB/s each). A month is 0.15 to 0.2 GiB, under an hour. On a thin uplink,
  lower it: `smoking-pi config set FLEET_SEED_KIBPS 16`.

| State | Means |
| --- | --- |
| `pending` | accepted, waiting for the store |
| `running` | copying, hour by hour |
| `paused` | the lead or InfluxDB is away; it continues by itself |
| `done` | the whole range is on the lead |
| `failed` | a refusal a retry cannot fix; the error id is in `smoking-pi logs fleet-agent` |

The lead asks once per bucket, and once after a rejoin. It does not ask
again after a failure.

### Verifying the lead's copy

A full queue, a dropped `400` and writes from before the replication
existed leave holes in the lead's copy. The node and the lead count each
hour's values per measurement, and the node sends again what the lead
lacks (`fleet/reconcile.py`, `fleet/audit.py`).

```flux
from(bucket: B) |> range(start: S, stop: E) |> count()
  |> group(columns: ["_measurement"]) |> sum()
  |> group() |> keep(columns: ["_measurement", "_value"])
```

- Each query spans one hour, a fixed span. A query over a day made a Pi 4
  stop answering until its watchdog reset it.
- Counting takes at most 5 % of the wall time, and waits while the host
  has less than 256 MiB of memory available. An hour that takes 5 s or
  more suspends counting for 6 hours (`suspended for 6 h` in
  `fleet status`).
- The node counts an hour only after its replication queue drained, 30
  minutes past the hour's end, so a delay is never taken for a hole. Every
  12 hours it recounts the last 24 hours.
- The lead answers each hour `complete` when it holds at least as many
  values per measurement, else `missing`. A missing hour is sent again.
  After three tries it is `unrepairable`, the doctor warns, and it is tried
  once a day.
- The node decides what is missing, never what the lead keeps. Nothing
  here deletes a point.

`verified_through` is the end of the confirmed hours, kept in the node's
`reconcile.json`. Points the lead loses after an hour was verified are not
noticed. On a loaded Pi 4 one hour's count takes about 0.6 s, and the first
pass over 30 days spreads 7 minutes of counting over 2.5 hours.

### Reading `fleet status`

The guide explains each line of `smoking-pi fleet status`. The `store:`
line can also say:

| Text | Means |
| --- | --- |
| `none named by the lead yet` | the lead has no store: its InfluxDB is away, or it runs ClickHouse |
| `received, not set up yet` | the node's InfluxDB has not taken the replication |
| `this host's own InfluxDB` | a lead that measures sends nothing to itself |
| `has not answered from this node since the agent started` | this probe reaches only some lead addresses; fine for a network this site cannot reach |
| `answered until <time> and not since` | an address that used to answer from here |
| `the last write did not get through` | one write lost on the way, which InfluxDB sends again |
| `NOT REACHING THE LEAD` | three or more writes in a row reached no address |

`smoking-pi fleet status --json` has the same under `data`: `store_url`,
`replication` (`remaining_bytes`, `max_queue_bytes`,
`latest_response_code`, `latest_error`, `queue_full`), `seed`, `forwarder`
(the counts, `last_refused`, `last_accepted_at`, `last_store`,
`unreachable_streak`), `spool` and `error`.

### Leaving, with data

Removing the replication discards its queue. So `smoking-pi fleet leave`
first waits up to 15 minutes for the queue to empty (`--wait SECONDS`). If
it does not empty, nothing is removed and the node stays in the fleet.
`--force` leaves at once and drops the queue. The points stay in the node's
data, and a rejoin copies the gap. Leaving never deletes a measurement on
the node.

### Revoked

A revoked node's writes are refused at once. At the next refused write or
heartbeat the agent deletes its replication and remote, since InfluxDB
would otherwise retry the dead token forever. What was queued is dropped.
The node measures on as a standalone one.

## Data: what the lead stores

### Where a node's data lands

The lead's InfluxDB holds one bucket per node, `node-<node_id>`, with the
measurements as the node wrote them. When a node joins, the lead creates
its bucket and a token that can write that bucket and nothing else. The
lead checks each write's client certificate and bucket, then passes it
unchanged to InfluxDB, which checks the token.

Nodes need only `FLEET_LEAD_PORT`. The Pro stack also publishes InfluxDB
on 8086 for your own network, and a node's token would work there for its
own bucket. If nodes reach the lead over a network that is not yours, keep
8086 closed to that network.

### Nothing in front of the lead

Put nothing that answers on its own in front of the lead's port. A node
takes a `400` without `X-Fleet-Refused` for the lead's InfluxDB rejecting
the points, and its replication drops that write. A reverse proxy or load
balancer that answers `400` for a transport problem would make nodes lose
data. Forward the port as plain TCP, and let the lead end TLS, as mutual
TLS needs anyway.

### Where the lead listens

`SMOKING_PI_LISTEN_ADDRESS` is the one host address every port Pro
publishes binds to: InfluxDB 8086, Grafana 3000, the web admin 8080, the
lead's `FLEET_LEAD_PORT`, and ClickHouse 8123 and 9000. The config API
(5000) and PostgreSQL (5432) stay on `127.0.0.1`. The guide is
[A lead outside your home](fleet.md#a-lead-outside-your-home).

`FLEET_LEAD_LISTEN_ADDRESS` gives `FLEET_LEAD_PORT` an address of its own.
Empty, the lead's port follows the other ports.

`smoking-pi fleet lead listen tailscale | public | ADDRESS | all` sets
both, and `config set` refuses them:

- `tailscale` takes the first line of `tailscale ip -4`. It is refused
  when no interface holds that address, as with
  `tailscaled --tun=userspace-networking`.
- `public` sets `FLEET_LEAD_LISTEN_ADDRESS` to the uplink's address, and
  `SMOKING_PI_LISTEN_ADDRESS` to `127.0.0.1`. It is refused when the
  uplink holds no public address.
- `ADDRESS` must be an IPv4 address the host holds now. IPv6 is not taken,
  and `0.0.0.0` is refused in favor of `all`.
- `all` clears both settings. `tailscale` and `ADDRESS` clear the lead's.
- On a lead, an address none of the lead URLs resolves to is refused,
  unless `--force` is given for a port forward.

The command recreates the services that publish ports. `--no-apply` only
writes the settings, for a stack not started yet. `smoking-pi install
--listen` takes the same values and writes the settings before the
first start.

SmokePing's web page (port 80) is not a published port. SmokePing runs on
the host network, so on a host that measures the page stays on every
address. A dedicated lead does not run it. The mDNS responder is on the host
network too, and follows the address ([mDNS settings](mdns.md#settings)).

With `SMOKING_PI_LISTEN_ADDRESS` set, `smoking-pi` adds
`docker-compose.listen.yml`, which also publishes the ports on `127.0.0.1`
for what uses `localhost`. If you run `docker compose` by hand, add `-f docker-compose.listen.yml`. Unset,
the rendered stack is byte for byte what it is without the setting, and CI
checks that.

At boot, a container whose address is not up yet fails to start, and
Docker does not retry it. So the unit is ordered
`After=tailscaled.service`, and its `smoking-pi up` waits up to
`SMOKING_PI_LISTEN_WAIT` seconds (300) for the address. It then recreates
the containers that failed to bind, because a restart does not repair
them. When the wait runs out it starts the rest, and the next
`smoking-pi up` after the address is back finishes the job. The doctor's `listen-address` check (`--live`) fails when the host
does not hold the address or a port answers elsewhere.

### What it costs

Measured in the Fleet spike on amd64 (InfluxDB 2.9, a node at the 300 s
step). Take them as orders of magnitude for a Pi.

| What | Per node |
| --- | --- |
| Lead disk | about 5 MiB a day, 1.7 GiB a year |
| Node uplink | about 50 MiB a day up, 10 MiB down |
| History copy | 0.15 to 0.2 GiB once, under an hour |
| Node queue | up to 256 MiB while the lead is away |
| Lead CPU | about 1 % of a core |

The lead keeps everything by default, so its disk grows for as long as
nodes send: 10 nodes take about 17 GiB a year. On a small disk, set a limit
([Retention](fleet.md#retention-what-the-lead-keeps)). The uplink figure is
mostly per-request overhead. It is not in the measurement budget's
estimate, but the uplink meter counts it.

### Seeing where each node stands

The DATA column of `smoking-pi fleet nodes`:

| DATA | Means |
| --- | --- |
| `local bucket` | this lead itself; its data is its own bucket |
| `local (unconfirmed)` | this lead itself, but its InfluxDB did not answer |
| `replicating` | the node's last heartbeat says it replicates here |
| `token sent` | the node has its token and does not replicate yet |
| `pending` | the bucket exists, no token yet |
| `closed (kept)` | revoked, left, or on a retired lead: no token, data kept |
| `NO STORE here yet` | no token that writes here; the next heartbeat brings one |
| `no store: the lead's InfluxDB is not available` | the same, while this lead's InfluxDB is away |
| `- (sends no data: no replication)` | the node cannot replicate, by design |
| `STALLED: its queue does not move` | the node's queue has not moved for 10 minutes |
| `no new data` | no new point from the node for 30 minutes |
| `replicating (not checked)` | the lead's service is stopped |
| `-` | no data on this lead |
| `…, history here starts DATE`, `…, lacks DATE to DATE` | after any of the above: part of this node's history is on another lead, until [it is copied](#copying-another-leads-history) |

A node that can replicate but reports no store here gets a fresh token, at
most every 15 minutes. It gets one at once when it holds none that writes
here. The lead cannot tell why a node has `no new data`. Only the node's
own report makes it `STALLED`.

### `fleet nodes --json` {#fleet-nodes-json}

`smoking-pi fleet nodes --json` prints one object per node with
`node_id`, `node_name`, `site_name`, `name_set_by`, `site_set_by`
(`operator` or `node`), `state` (`active`, `revoked`, `left`, `conflict`,
or `null` for a lead whose agent has not joined), `last_seen`, `version`,
`lead_epoch` and `is_lead`, plus:

| Field | Holds |
| --- | --- |
| `data` | `location`, `state` (the DATA column as a word: `local`, `unknown`, `replicating`, `stalled`, `no_new_data`, `unchecked`, `token_sent`, `pending`, `closed`, `no_store`, `store_unavailable`, `no_replication`, `none`), `stalled_since`, `newest_point`, `bucket_name`, `bucket_id`, `token_issued_at`, `closed_at` |
| `replication` | the node's last report: bytes queued, last answer and error, a full queue, `reported_at` |
| `seed` | the history copy's progress, with `reported_at` |
| `seed_requested` | what the lead asked: `since`, `until`, `sent_at`, and the node's `result` |
| `keeps_history` | `false`: a probe with no store; `null`: no heartbeat from it yet |
| `history` | null, or what this lead lacks because another lead led then and it was not copied: `starts` (null on a lead that led before too) and `missing`, a list of `since` and `until` periods |

### Revoking and deleting, in detail

- Revoking refuses the node's writes at once and deletes its token. A token
  the lead made just before a crash is found and deleted within the hour.
- Leaving deletes the token and keeps the data. Joining again reuses the
  bucket with a new token, and the lead asks for the gap.
- `fleet delete-data` checks, in the same transaction, that the node is
  not active, so a node that rejoins meanwhile keeps its data. It deletes
  only a bucket named `node-<node_id>`, never the `fleet` bucket.
- The lead applies `FLEET_STORE_RETENTION_DAYS` at its restart, to every
  node bucket and to the `fleet` bucket.

### A lead that also measures

With `FLEET_LEAD_MODE=node`, the lead's data is its own bucket. It gets no
`node-` bucket and never replicates to itself. `fleet nodes` lists it
first, as `this lead`, or `active (this lead)` once its own agent joined.
Until then its name comes from its env file, and `fleet label` refuses it.

### A lead on ClickHouse

A lead with `TSDB_TYPE=clickhouse` has no store and no Fleet views. Nodes
join and heartbeat, but no data is collected:

```text
  store:      none: this lead runs ClickHouse, and Fleet's data plane is InfluxDB (nodes enroll and heartbeat; no data is collected)
```

### When the lead's InfluxDB is away

Nodes still join and heartbeat. Writes get `503` with `Retry-After` and
wait in the node's queue. `fleet status` shows `store: unreachable` until
InfluxDB answers, and the lead asks again every minute.

## The lead's views, inside

The guide's [Seeing the fleet](fleet.md#seeing-the-fleet) shows the six
dashboards. With the `fleet-lead` profile on an InfluxDB install, the
command adds `editions/pro/docker-compose.fleet-lead.yml`, which sets
`FLEET_VIEWS=on`. Grafana's entrypoint then adds the Fleet dashboards,
baked into the image. Other hosts never recreate Grafana for Fleet. The
views add no plugin, datasource or port.

### Headline quality

Every 5 minutes the lead takes each node's latest ICMP measurement per
target within the last 30 minutes, leaving out the DNS wizard's targets.
It writes the median of the targets' medians and the mean of their loss.
Nodes that measure different targets have different headlines. The lines
start when the lead began writing them: a copied history fills a node's
own views, not these lines.

![Fleet – Nodes over seven days: the node table, then Median latency per node and Loss per node with one line per node on one axis, and Queued on each node for this lead with one spike on the probe Cabin](img/fleet-nodes.png)

*The headline lines on Fleet – Nodes, from invented data: three nodes over
a week.*

### How the dashboards are generated

`shared/scripts/build-fleet-dashboards.py` generates the four per-node
views from the standalone dashboards, and a test fails until they are
regenerated. Each `bucket: "smokeping"` becomes the bucket the **Node**
picker chose, and links to other standalone dashboards are dropped. A
panel that needs a node's optional service shows an empty state naming
that service. `shared/scripts/check-fleet-flux.py` runs every Fleet query
against a real InfluxDB 2, since no unit test can run Flux.

`smoking-pi fleet doc-images` retakes the pictures in these docs from a
repository clone. It runs a throwaway InfluxDB and Grafana on loopback
(ports 18086 and 13000) with a week of invented data, then removes them.
It refuses on an installed package and never touches a running stack. The
pictures are never captures of a real fleet.

No row links to a probe's own Grafana, because the registry holds no
address for a probe.

### How names and states get there

The lead writes a node directory every minute into its own bucket,
`fleet`:

| Measurement | Written | Holds |
| --- | --- | --- |
| `fleet_node` | every minute per node | name, site, state, version, data state, queue, seed, newest point |
| `fleet_quality` | every 5 minutes per node | the headline quality |
| `fleet_category` | with it | the same per category |
| `fleet_target` | every hour per node | the targets each node measures, per layer |
| `fleet_episode` | by the lead's alerter | a no-store probe's loss episode |

Points are tagged with the node id only, so a rename never starts a new
series. The `fleet` bucket follows the lead's retention, and
`fleet delete-data` never touches it. The lead's queries into node buckets
run on their own thread, so a slow InfluxDB never delays heartbeats.

### Limits of the views

- InfluxDB only ([A lead on ClickHouse](#a-lead-on-clickhouse)).
- Fleet – Compare draws 8 nodes at a time.
- Headline quality is ICMP, and is not rebuilt for the past.
- The directory is as fresh as the lead's last write. When `fleet-lead`
  stops, the table empties within five minutes and **Directory written**
  turns red. The data in the node buckets is untouched.

## Secrets in detail {#secrets-in-detail}

The files in the two volumes are mode 0600. No secret appears in a log, a
status or a message.

| Secret | Where |
| --- | --- |
| Join token | nowhere on the node, and never an argument; the lead keeps its SHA-256 in `lead/registry.db` |
| Node private key | `fleet-agent-state`: `node/key.pem` |
| Store write token | `fleet-agent-state`: `node/store-token`, and the node's `smoking-pi-fleet` remote; on the lead, only InfluxDB's id for it |
| InfluxDB operator token | the env file (`INFLUX_TOKEN`); passed to `fleet-agent`, never to `fleet-lead` |
| Root key | `fleet-lead-state`: `lead/ca/root-key.pem`, until taken offline |
| Intermediate key | `fleet-lead-state`: `lead/ca/intermediate-key.pem` |
| Lead TLS key | `fleet-lead-state`: `lead/tls/server-key.pem` |
| Lead client key | `fleet-lead-state`: `lead/tls/lead-client.pem` |
| Grafana's InfluxDB read token | `grafana-data`: `influxdb-read-token`; reads every bucket, the nodes' included, and writes none |
| The lead's InfluxDB credential | the env file (`FLEET_LEAD_INFLUX_TOKEN`), written by the command |

`fleet/layout.py` is the one list of these paths. The secrets that travel
are typed `Secret`: `repr` and `str` are redacted, and only the wire
encoder reveals them. A `Secret` refuses to be pickled, so use `encode()`,
`redacted()` or `dataclasses.replace()` on a message that holds one. The
tests fill every secret file with a marker and check that no status, log
line or `repr` shows it.

`smoking-pi backup` copies the running services' volumes, so a node's
backup holds its key. Keep backups as private as the env file they hold.

### Who holds which credential {#who-holds-which-credential}

The `fleet-lead` container is the one service the probes reach. It runs on
its own InfluxDB credential, a token of the user `smoking-pi-fleet-lead`.
`smoking-pi` mints it as the operator in a one-off container
(`fleet/credential.py`), never in the serving one, and writes the user's id
to `FLEET_LEAD_INFLUX_USER`.

InfluxDB 2 grants a permission on a resource type in an org, or on one id,
never on a name. A probe's bucket is created when it enrolls, so the
credential holds:

- read on the org;
- read and write on the org's `buckets` and `authorizations`;
- read and write on its own user, which InfluxDB needs to create or delete
  that user's tokens. The user has no password and no org membership.

It cannot mint a token wider than itself, and cannot read or change other
users, the operator token, tasks, secrets, dashboards, remotes or
replications.

!!! warning "What a takeover of `fleet-lead` allows"
    Whoever takes over the container can read, overwrite and delete every
    bucket in the org, and mint tokens as wide as the credential. On a lead
    that also measures, that includes the host's own history; keep
    backups. They can also give the lead's user a password and sign in,
    and that login keeps the user's permissions. After a suspected
    takeover, run `sudo smoking-pi fleet lead credential --rotate`. An
    upgrade does not end such a login.

InfluxDB checks a request's user on every request, so `--rotate` replaces
the user rather than the token. It deletes the user with every token it
holds first, then creates a new one, mints the credential and recreates the
lead. Old sessions are refused from their next request, and probes keep
their writes queued for the seconds in between. `upgrade` and
`fleet lead credential` without `--rotate` keep the user, replace it only
when it was renamed or doubled, and delete stray tokens. They cannot see a
password, because InfluxDB has no call for that.

#### What rotation guarantees

Once `--rotate` succeeds, nothing minted, set or opened with the old
credential works: no token of the old user, no session and no password.
The probes' old write tokens go too, and each probe gets a new one at its
next heartbeat. Rotation does not undo what was done meanwhile: data read,
written or deleted.

| When | The credential |
| --- | --- |
| `enable fleet-lead`, `fleet init`, `fleet lead join`, `role lead` | minted |
| `smoking-pi upgrade` | kept when still valid and unique; minted otherwise |
| `fleet lead credential` | checked; minted when missing or wrong |
| `fleet lead credential --rotate` | its user replaced, with every token and login |
| `disable fleet-lead`, `fleet lead leave` | its user deleted, both settings cleared |
| `fleet lead promote` | unchanged; the standby already has one |

A lead upgraded from v2.66.1 or older moves to its credential during the
upgrade, and each probe gets a new token within about two minutes, its
writes held meanwhile. Until the move succeeds, the lead runs on the
operator token, and `fleet status` says `credential: this lead holds
InfluxDB's operator token`.

The probe side still gives `fleet-agent` the operator token
([Known limits](fleet.md#known-limits)).

## Protocol

HTTPS with JSON bodies. Any answer other than the one listed is an
`ErrorResponse`.

| Route | Authentication | Request → response |
| --- | --- | --- |
| `GET /fleet/root` | none; the join string pins the answer | → `RootResponse` |
| `POST /fleet/enroll` | TLS against the pinned root, plus the join token | `EnrollRequest` → `EnrollResponse` |
| `POST /fleet/heartbeat` | mTLS | `HeartbeatRequest` → `HeartbeatResponse` |
| `POST /fleet/renew` | mTLS | `RenewRequest` → `RenewResponse` |
| `POST /fleet/leave` | mTLS | `LeaveRequest` → `LeaveResponse` |
| `POST /fleet/store/api/v2/write` | mTLS, then the node's write token | InfluxDB's write call ([The store route](#the-store-route)) |
| `POST /fleet/lead/enroll` | TLS against the pinned root, plus the lead join token | `LeadEnrollRequest` → `LeadEnrollResponse` |
| `POST /fleet/lead/handover` | mTLS, lead client certificate | `LeadHandoverRequest` → the final registry copy |
| `GET /fleet/lead/snapshot` | mTLS, a standby's lead client certificate | → the registry copy |
| `POST /fleet/lead/state` | mTLS, lead client certificate | `LeadStateRequest` → `LeadStateResponse` |
| `POST /fleet/lead/history` | mTLS, lead client certificate | `LeadHistoryRequest` → `LeadHistoryResponse` |
| `POST /fleet/lead/history/count` | mTLS, lead client certificate | `LeadHistoryHourRequest` → `LeadHistoryCount` |
| `POST /fleet/lead/history/points` | mTLS, lead client certificate | `LeadHistoryHourRequest` → gzip line protocol, in nanoseconds |

### The store route

The agent's forwarder sends each write to `StoreDescriptor.url`, the lead's
URL plus `/fleet/store`, followed by `/api/v2/write?…`. Before it reads the
body, the lead checks all of this:

- `POST`, from a certificate it issued, unexpired, of an `active` node;
- a query with only `bucket` (this node's), `org` or `orgID`, and an
  optional `precision` (`ns`, `us`, `ms`, `s`), each once;
- `Authorization: Token …`, `Content-Length`, and a `Content-Encoding` of
  `gzip` or none;
- a body of at most 32 MiB, and at most 256 MiB once inflated.

It then streams the body to its InfluxDB under a query it builds from the
registry, and passes InfluxDB's answer back as it came. It allows 15 s per
read and 120 s for the whole body, and gives InfluxDB 30 s to answer.

What the lead refuses itself carries `X-Fleet-Refused: <code>`:

| Code | Status | When |
| --- | --- | --- |
| `revoked` | 403 | the node is revoked, left or in conflict |
| `unauthenticated` | 401 | no certificate, one not issued here, or expired |
| `bad_request` | 400 | anything but this node's write call |
| `too_large` | 413 | over 32 MiB, or over 256 MiB inflated |
| `unavailable` | 503 | no store for this node yet (`Retry-After: 300`), InfluxDB away or a stalled body (10), four writes in flight (5), not the serving lead (60) |

A refusal of one kind for one node is logged at most once a minute.

### Compatibility rules

- Versions are negotiated on every request. A request says the range it
  speaks (`protocol_min` to `protocol`). The lead answers in the highest
  version both speak and names it in the response's `protocol`. With none
  in common it answers `protocol_unsupported` with its own range. A lead
  and its agents upgrade independently.
- Unknown fields are ignored at every level, by both sides. A new optional
  field needs no version bump. A new required field, a removed field or a
  changed meaning is a new version.
- Known fields are strict. A wrong type, a value out of range, a malformed
  id or a missing required field rejects the whole message
  (`bad_request`, with the failing fields' paths).
- Open vocabularies, such as the lead mode, the edition, profiles,
  capabilities, a directive's `type` and an error's `code`, accept any
  lowercase token. A value the receiver does not know is kept and treated
  as "other".
- The agent reports an unknown directive as `ignored`, and one with bad
  arguments as `invalid`. It drops and logs a directive without a usable
  `id`. The rest of the response still applies.
- Unknown error codes are handled as `internal`: back off and retry.
- Optional fields may be omitted or `null`, both meaning absent.
- Patterns are matched whole, in ASCII. Node and site names may use any
  script, in NFC form.
- Bodies are at most 256 KiB both ways. A larger one is refused unread
  (`too_large`).

### Reference

Generated from `shared/modules/fleet/fleet/protocol.py`. A test fails when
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
| `earlier_elsewhere` | boolean | no | True: another lead led before `since` and has what the node measured then, which the node cannot send again. Absent: no such period, or an older release, which does not say. Added without a version bump. |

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

#### LeadHistoryRequest

``POST /fleet/lead/history``, over mTLS with the caller's lead client certificate, to a lead that leads or led: the buckets of the fleet's history it holds. Answered only to the lead that its operator named (``smoking-pi fleet lead share-history``).

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Highest protocol version the sender speaks. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `lead_id` | UUID | yes | The caller's lead id (its certificate names it too). |
| `bucket` | string | no | Only this bucket, with its first and last hour. Absent: every bucket, without them (each costs two queries). |

#### LeadHistoryResponse

The buckets, the caller's to read one hour at a time.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `role` | token | yes | `active`, or `retired` for a lead that handed the role over (also once it is a standby again): the probes write to these buckets no more. (known: `active`, `retired`) |
| `buckets` | list of `HistoryBucket` | yes | 0..1024 items |
| `terms` | list of `LeadTerm` | no | The terms the answering lead has on record, oldest first. The caller knows by them that no third lead led in between. (0..64 items) |

#### HistoryBucket

One bucket of the answering lead's history.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `name` | string | yes | `node-<node id>`, whatever became of the probe, or `fleet`. |
| `lacks` | list of `HistoryPeriod` | no | What the answering lead does not hold either. (0..256 items) |
| `joined_at` | time | no | The probe joined the fleet then, at the answering lead, which was never sent anything it measured before. Absent: it is not so, or it is not known. |
| `first_hour` | time | no | Asked about this bucket: the hour of its first point. Absent: it holds none. |
| `last_hour` | time | no | The hour of its last point. |

#### HistoryPeriod

A period of a probe's history the answering lead does not hold, because another lead led then.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `since` | time | yes | Its start: the probe's last report to the answering lead before it, or a time before the probe joined. |
| `until` | time | no | Its end. Absent: the probe has not reported to the answering lead since: it does not lead, or did not hear from it yet. |

#### LeadTerm

A time in which the answering lead led the fleet.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `since` | time | no | Its start. Absent: the fleet's setup. |
| `until` | time | no | Its end. Absent: it leads now. |
| `took_from` | UUID | no | The lead it took the role from. Absent: none, or it is not known. |
| `handed_to` | UUID | no | The lead it handed the role to, or stepped down for. Absent: none, or it is not known. |
| `since_epoch` | integer | no | The epoch of the lead list that began it. The lead it took the role from has the same one as `until_epoch`. Absent: not known. (1..9007199254740992) |
| `until_epoch` | integer | no | The epoch of the lead list that ended it. Absent: it leads now, or it is not known. (1..9007199254740992) |

#### LeadHistoryHourRequest

``POST /fleet/lead/history/count`` and ``POST /fleet/lead/history/points``: one hour of one bucket. The points come as gzip line protocol in nanoseconds, one line per point, at most 32 MiB of it.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Highest protocol version the sender speaks. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `lead_id` | UUID | yes | The caller's lead id (its certificate names it too). |
| `bucket` | string | yes | The bucket. |
| `hour` | time | yes | The hour's start, on the hour (the hour is [hour, hour + 1 h)). |

#### LeadHistoryCount

How much the answering lead holds of the hour.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `counts` | list of `MeasurementCount` | yes | Per measurement; none: the hour is empty. (0..64 items) |

#### ErrorResponse

Every non-2xx body. ``message`` is a fixed sentence chosen by ``code``, never derived from an exception; ``error_id`` finds the detail in the sender's log. The optional fields belong to specific codes.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `code` | token | yes | What went wrong (open; unknown = internal). (known: `bad_request`, `protocol_unsupported`, `unauthenticated`, `token_invalid`, `revoked`, `node_exists`, `duplicate_node`, `lead_exists`, `lead_removed`, `history_not_shared`, `not_current_lead`, `too_large`, `rate_limited`, `internal`, `unavailable`) |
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
| `history_not_shared` | 403 | stop | This lead does not share its history with the lead that asks. |
| `not_current_lead` | 421 | next_lead | This lead is not the current one. |
| `too_large` | 413 | fix_request | The request body is too large. |
| `rate_limited` | 429 | backoff | Too many requests. |
| `internal` | 500 | backoff | The lead failed; see its log. |
| `unavailable` | 503 | backoff | The lead is not ready. |

<!-- protocol-reference:end -->

## Not built yet, in detail

The guide's [Planned, not built](fleet.md#planned-not-built) is the short
list. The technical limits:

- Heartbeats do not carry the doctor's counts, measurement freshness or
  the uplink interface.
- No election. Both moves of the lead role are commands
  ([Moving the lead role](#moving-the-lead-role),
  [Taking the role without the old lead](#taking-the-role-without-the-old-lead)).
- No command renews the intermediate, which lasts five years. With the
  root key offline, renewing it will mean restoring the root key first.
- No command rotates the root, which lasts twenty years. Nodes pin it, so a
  new root means every node joins again.
- A `conflict` node is resolved only by revoking it. Revoked and left
  nodes stay in the registry.
- A ClickHouse node sends no data, and a ClickHouse lead has no Fleet
  views.
- The forwarder's counts reach only the node's own `fleet status`. The
  lead sees such a node only as a growing queue.
- A full queue is inferred, not read. A queue that fills and empties
  between two looks, one minute apart, goes unseen.
- A failed history copy is not asked for again.
- The guided install does not ask for a role. `install --role lead` sets it
  before the first start, and `role lead` after a Pro install.
