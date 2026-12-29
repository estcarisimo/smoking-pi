# AGENTS.md

Guidance for AI coding agents working in this repository. Humans should read
[CONTRIBUTING.md](CONTRIBUTING.md), which covers the same ground in more
detail. `CLAUDE.md` is a shorter orientation for Claude Code specifically;
where they overlap, this file wins.

## What this project is

A Docker Compose network-monitoring stack around SmokePing, in three editions
(Basic, Standard, Pro), built for a Raspberry Pi. Pro adds a web admin,
PostgreSQL as the config source of truth, Grafana over InfluxDB or ClickHouse,
an alerting engine, an MCP server, and an instrumentation doctor.
It is a *measurement* system: much of its value is months of continuous
recorded history, which constrains what may be changed casually.

## Commands

```bash
# Per module (cd shared/modules/<module>); pytest/ruff are in the `dev` extra
uv sync --extra dev                           # or: pip install -e ".[dev]"
uv run pytest tests/ -q                       # seconds; mocks everything external
uv run ruff check .                           # module config, line length 88

# Repository-wide
ruff check --select E9,F63,F7,F82 shared/modules editions      # what CI enforces
pip install -e shared/modules/doctor                            # once; the doctor needs PyYAML
python -m doctor --repo-root .                                  # static checks (CI runs this)
python -m doctor --repo-root . --live                           # ...against the running stack

# The OpenTofu modules, from shared/cloud/hetzner; init downloads the provider
export TF_PLUGIN_CACHE_DIR=~/.cache/tofu-plugins; mkdir -p "$TF_PLUGIN_CACHE_DIR"
tofu fmt -check -recursive .
for m in keep host; do tofu -chdir=$m init -backend=false -lockfile=readonly && tofu -chdir=$m test; done
uvx --with-requirements tests/requirements.txt pytest tests     # offline; skips without the provider
bats ../../../cli/tests/cloud.bats                              # `smoking-pi cloud` over them; the same
# shared/cloud/cloudflare is one module: init, test and pytest there, and cli/tests/access.bats

# Deploy one service, from editions/pro
docker compose build <service> && docker compose up -d <service>
```

Python 3.14. **Every PR runs CI, and a check that can run on a PR runs on
the PR** (decision of 2026-09-23, reversing "CI only for releases": what is
deferred to the tag becomes a pile of release blockers). PR CI: ruff, shell
syntax, compose config ×3 with the packaging guards, doctor, every module's
tests, the strict docs build, CodeQL, **every image built for arm64 and
amd64** (not pushed; `Images build (all)` is the required check), and the
`.deb` built and installed in Debian and Ubuntu containers
(`package-hosts.yml`, which `release.yml` calls too), and the OpenTofu
modules against fakes of Hetzner's and Cloudflare's APIs (`cloud-modules.yml`). All must be
green; CodeQL on a PR is diff-only, so "0 results" on a PR means *no new
alerts*, not "fixed". The release adds what only a release can prove:
`release.yml` publishes the fourteen images to GHCR from the tag, starts the
installed `.deb` with them on Ubuntu VMs, and `docs.yml` deploys the site.
Where each image builds from is `packaging/image-context.sh`, read by both
workflows. A Dockerfile change is still deployed on the reference Pi before
merge: CI proves it builds, the Pi proves it runs.

## Layout

| Path | Role |
| --- | --- |
| `editions/{basic,standard,pro}/` | Compose files, `setup.sh`, `.env.template`, per-edition config |
| `shared/modules/config-manager/` | Flask API; YAML ↔ PostgreSQL ↔ generated SmokePing `Targets`/`Probes` |
| `shared/modules/web-admin/` | Flask UI; talks to config-manager and PostgreSQL |
| `shared/modules/alerter/` | Rules → verdict → chart → delivery (OpenClaw / webhook), weekly summary — with `OPENCLAW_PUSH=agent` the weekly is the OpenClaw automation's (`smoking-pi openclaw automations`), never both |
| `shared/modules/mcp-server/` | MCP tools over the config API and InfluxDB; deep links |
| `shared/modules/smokeping-exporters/` | RRD → InfluxDB/ClickHouse; CPE microcut detector |
| `shared/modules/doctor/` | Static + live checks that the pieces agree |
| `shared/modules/dns-observer/` | AdGuard Home (pinned binary) + supervisor: canary through the router, self-test restarts, `status.json` heartbeat |
| `shared/modules/mdns/` | Multicast DNS responder (stdlib only, host network): claims `smoking-pi.local`, probes, falls back to `-2` |
| `shared/modules/inference/` | Pro, experimental (profile `inference`, off by default): persistent congestion with Jitterbug as published (BCP + KS) and loss degradation (BCP on loss), written to InfluxDB, shaded on Target Detail; never in the alert path. Python 3.13 image (ruptures has no 3.14 wheels) |
| `shared/modules/netmeter/` | Pro: uplink bytes per service via a counter-only nftables table (CAP_NET_ADMIN, host cgroupns); container map from config-manager `/meter/containers` |
| `shared/modules/pathmeter/` | Pro, experimental (profile `pathmeter`, off by default): hourly Paris traceroute (ICMP, scamper) to every destination, shared first hops traced once; `path_trace`/`path_hop` in InfluxDB, Target Detail's Path row; host network, NET_RAW + scamper's privsep caps |
| `shared/modules/fleet/` | Pro, in progress (profiles `fleet` and `fleet-lead`, off by default): one image, `python -m fleet.agent` and `python -m fleet.lead`; `fleet/protocol.py` is the versioned agent↔lead contract (stdlib only), and docs/fleet-reference.md's protocol section is generated from it (`write_reference.py`). Node id in the env file (`FLEET_NODE_ID`), secrets only where `fleet/layout.py` says |
| `shared/modules/common/` | The only code shared between images: Flux, charts, links, mutes, OpenClaw client, AS lookup (`asn.py`) |
| `shared/modules/grafana/provisioning/` | Dashboards as JSON; separate trees for InfluxDB and ClickHouse |
| `shared/cloud/hetzner/` | OpenTofu modules for a dedicated lead's machine on Hetzner Cloud: `keep/` (volume, and the IPv4 in public mode) and `host/` (server, firewall, SSH key), each with its own state so that destroying the host cannot reach the data. No secret goes in a variable or in `cloud-init.yaml`. `tests/` runs them against a fake API. `smoking-pi cloud` (`cli/lib/cloud.sh`, `cloud_hetzner.py`) applies them. `cloud destroy --with-data` is the only path that sets `protect_volume=false`; keep it that way (a test looks) |
| `shared/cloud/cloudflare/` | OpenTofu module for Grafana behind Cloudflare Access: policy, application, tunnel, its route, DNS record. That order is its dependencies, so the name never answers without the login: keep every `depends_on`. The names in it are how `cloud_access.py` finds what a killed run left: change both. No tunnel secret and no token data source, which would write one to the state. `smoking-pi cloud access` (`cli/lib/cloudaccess.sh`, `cloud_access.py`) applies it |
| `docs/` | getting-started, fleet (the guide) and fleet-reference, alerting, mcp-server, openclaw-integration, remote-openclaw, wifi, http-probes, dns-probes, doctor, clickhouse, ipv6-gating, dns-observer, upgrades, packaging, release-acceptance |
| `cli/` | The `smoking-pi` command: `smoking-pi` (bootstrap + dispatch), `lib/<area>.sh` (one file per command area), `tests/cli.bats`, and `tests/cloud.bats` and `tests/access.bats` for `cloud`, which need OpenTofu. Anything a user runs goes here, not into a new script |
| `packaging/` | The shipped install path since v2.12.0: the systemd unit, the `.deb` builder, the apt repository builder, the Homebrew formula and their tests — see `docs/packaging.md` |

## Constraints

**American English, everywhere a name or an instruction lives.** Function,
method, variable and parameter names, agent instructions (this file, the
OpenClaw skill, `CLAUDE.md`), docs and comments use US spelling:
`initialize`, `analyze`, `normalize`, `color`, `behavior`, `center`, `gray`.
This is a project-wide rule, not a preference; a review should flag
`colour` the way it flags a failing test. Existing *public* names are not
renamed for spelling alone — an API field or env var that is already
shipped keeps its spelling until a change that breaks it anyway, and then
the rename is documented with the old name still accepted for a release.
(`cancelled` in the web-admin AI result is the one such holdout.)

**Everything a person runs is a `smoking-pi` command.** A new
user-facing step goes in `cli/lib/<area>.sh` with tests in
`cli/tests/cli.bats`, and the docs name the command, never a script path
or a hand-edited env file. `shared/scripts/` and `editions/*/` hold only
what the command or `setup.sh` runs internally, plus maintainer tools
(`build-openclaw-skill.py`, `acceptance-record.sh`). The env file is the
command's to write (`config set`, `enable`, `alerts`, `links`…); a
setting a person changes by editing it is a missing command.

**Containers cannot import across each other.** Shared code goes in
`shared/modules/common/`, which each Dockerfile copies in. Build context for
those images (alerter, dns-observer, fleet, inference, mcp-server, netmeter,
pathmeter, web-admin) and for smokeping (which bakes in
`shared/modules/smokeping-exporters`) is `shared/` in every edition's
compose file, and `packaging/image-context.sh` says so to both CI's
`image-build` and the release. **Source bind-mounts are
development overlays**: anything mounted from `shared/modules` must also be
baked into the image, and `docker-compose.packaged.yml` must drop it —
`packaging/check-packaged-override.py` (run in CI) enforces both halves.
`clickhouse` and `cloudflared` (profile `tunnel`) are third-party images
pinned in the compose file, not among the thirteen that the release publishes.

**Never make real network, database or Docker calls in tests.** Every suite
mocks them; `web-admin` fails a test if the Docker SDK is importable. New env
vars a test reads go into the module conftest's scrub list.

**Error responses never derive from the exception object.** Use
`error_response(status, message, exc)` (`config-manager/api.py`,
`web-admin/app/errors.py`): static message + `error_id`, detail to the log.
CodeQL taints `str(e)`, f-strings with `e`, and attribute reads on `e`; a
regex or type check does not clear it. Validation reasons are lists of
literal strings, not exception text.

**Request-named files go through `web-admin/app/services/safe_path.confine()`**
(normalize + base-directory prefix). config-manager resolves `config_type`
through the `CONFIG_FILES` literal table. A regex allow-list alone is not a
sanitizer to CodeQL and should not be one to you.

**CodeQL is `.github/workflows/codeql.yml`, not GitHub's default setup**
(since 2026-09-23). Default setup analyzed only PRs targeting `main`, so a
stacked PR showed every check green and had no CodeQL at all. The workflow
runs on every PR whatever its base; `CodeQL analysis (all)` says it ran, and
GitHub's own `CodeQL` check says whether it found something new. Keep its
languages and `/language:<lang>` categories as they are: they are what
default setup used, and changing a category orphans every existing alert.

**Do not "unify" the two category vocabularies.** Database:
`top_sites`/`netflix_oca`/`dns_resolvers`; InfluxDB tag:
`topsites`/`netflix`/`dns`. `common/links.py` maps between them; both sides
have consumers.

**Units.** `latency`/`dns_latency`: latency in seconds, loss as a 0–1 ratio.
`cpe_latency`: latency in milliseconds, loss as 0–100 percent. Probes send 10
pings (FPing) or 5 (DNS) on a 300 s step; any alert window must span ≥ 3
steps. The CPE gateway rate-limits ICMP, giving it a permanent loss floor —
`MICROCUT_LOSS_PCT` exists so that floor is not an alert.

**`get_chart` is the only MCP tool that returns an image, and only on
request.** The server instructions and the OpenClaw skill both say so. Do not
attach images to other tools, and do not add public/snapshot URLs — Grafana
snapshots are deliberately disabled (see CHANGELOG 2.7.0).

**Never commit runtime state or secrets.** A running stack rewrites
`editions/*/config-manager/{config,output}`; those are gitignored (`.gitkeep`
only) and relocatable via `SMOKING_PI_CONFIG_DIR`/`_OUTPUT_DIR`/`_ENV_FILE`
(docs/packaging.md). The seed YAML is `config-manager/templates/`, the one
copy. Add files by name, never `git add -A`. `.env` is gitignored;
`.env.template` values ship empty. A new setting goes in `.env.template`
*and* the compose file, or the doctor fails. The template is also the
settings' schema for `smoking-pi config`: the key goes under a `## Section`,
and gets a `#:` line when its consumer parses it (`int min=1`, `bool`,
`enum:a|b`, `time`, `tz`, `url`…; `secret`, `install`) — typed from the
code that reads it, not from the comment. The doctor's `settings-schema`
check enforces the shape.

**Public text blames no network and locates no house.** Public text is
everything on GitHub and the docs site: code, tests, commits, PRs, review
comments, release notes, docs, and pictures.

- You can name a network to say what it is or how it works: its AS, its
  CDN, its anycast. You can also say what a probe to a target measured.
- Do not attribute a real fault (loss, congestion, a slow hop) to a named
  network. The probes of one house give a lead, not a verdict. Write "a
  transit network" and blur the hop labels in the picture. The full case
  goes in the maintainer's private notes.
- When a fault was injected, say so in the sentence that names the network.
- Never publish a public address of the house or of its ISP's routers, a
  router hostname that spells one, a tailnet name or address, or the name
  of a borrowed server. Private addresses (192.168.x, 10.x) are fine. Write
  `<ISP gateway>`, or an address from 203.0.113.0/24. When a test needs a
  globally routable address, use a public resolver's range, such as
  9.9.9.0/24.

GitHub keeps the old text of an edited PR or comment in its edit history.
Check the text before you post it.

**Stateful majors are not routine bumps.** `postgres` and `influxdb` major
versions are excluded from Dependabot on purpose; a PG major over a live
volume initializes an empty cluster while the real data sits orphaned, and CI
cannot catch it because CI has no data volume.

**One answering guide for every assistant.** How to answer from the tools
lives in `shared/modules/common/guide.py`: the MCP server sends it as its
instructions to every MCP client (OpenClaw, Claude, ChatGPT, Grok…), and the
web admin's chat uses it as its system prompt after a short header about
its own tools (`web-admin/app/routes/ai.py`), so do not write per-assistant
prompts. The OpenClaw skill
(`examples/openclaw/smokeping-monitoring/SKILL.md`) is **generated** from it
plus `openclaw-header.md` (OpenClaw/Telegram only): edit those, run
`python3 shared/scripts/build-openclaw-skill.py` (the MCP tests fail on a
stale copy), then `./shared/scripts/install-openclaw-skill.sh --reload`;
`--check` reports a stale installed copy. The gateway caches the tool set
per session.

## Process

Every change: branch → PR → CI green → **independent review** → merge →
deploy on the reference Pi (`docker compose build <svc> && up -d <svc>`) →
smoke test → doctor `--live`. The CHANGELOG entry under `[Unreleased]` says
what was wrong, what it would have cost, and what the change does about it.

**Every PR gets an independent review before merge.** Not a self-review:
a fresh model session that has not seen the authoring conversation (the
maintainer uses a cold Sonnet session per PR), or a human. The reviewer reads
the whole diff against this file's contracts and reports findings with
severity; the author addresses each one or says why not, and records the
review's findings and their resolution in a PR comment. GitHub Copilot review
is not requested — it is costly and its request API silently no-ops on this
repository. Nobody can formally approve a sole-maintainer PR, so a green
review is the CI checks plus an answered review, not an "Approved" badge.

Commits follow Conventional Commits; the subject is a sentence about the
outcome. Releases follow `docs/release-acceptance.md`, *Releasing, step by
step*: a `release/vX.Y.Z` branch converts `[Unreleased]` to a dated section
with an intro and updates `version`/`date-released` in `CITATION.cff` (CI
checks they match); merge; a candidate tag `vX.Y.Z-rc.N` with a GitHub
**pre-release**; the Pi acceptance on that candidate's artifacts; then
`vX.Y.Z` on the same commit and `gh release create` (notes = the changelog
section + the Validation section). Tags other than `vX.Y.Z`,
`vX.Y.Z-rc.N` (N from 1) and `test-*` are refused
(`packaging/release-version.sh`, tested in `release-version.bats`). The tag
triggers `release.yml` — fourteen images × two architectures to
`ghcr.io/estcarisimo/smoking-pi/<service>:<version>` (it refuses a tag that
disagrees with `CITATION.cff`), then the `.deb` built from the tagged tree
and installed with each supported host's own `apt` (Ubuntu 22.04/24.04/26.04
VMs, both architectures, Basic started with the release's images; Debian
and Ubuntu containers, package-level — `docs/packaging.md`, *Supported hosts*).
That same publish is the only one: `mcp-server` is in the matrix, and its
image carries `io.modelcontextprotocol.server.name` (the Dockerfile label,
repeated on the release build). `server.json` names that image and is not
published by CI.
Only after every host passed: `promote` moves `:latest` (releases only),
and `attach` puts the `.deb` and `smoking-pi_<version>_evidence.md`
(commit, run, digests, sha256) on the release you created. A candidate's
release must be a pre-release and a release's must not, or `attach` fails
(if the release does not exist yet, the `.deb` is the run's
`smoking-pi-deb` artifact: create the release and re-run that job). For a
release, `docs.yml` then deploys the site and `/apt`; for a candidate it
does not. Watch both to green before announcing.

## Gotchas

- `gh pr checks --json bucket` is invalid in some `gh` builds and yields empty
  output silently — a polling loop then looks like "no checks yet" forever.
  Use plain `gh pr checks <n>`.
- The Pi has **no global IPv6**. IPv6 targets are gated out of the generated
  config automatically (`IPV6_MODE`); IPv6 targets at 100% loss in old data
  are real, not a bug to fix.
- Bare `amazon.com` does not answer ICMP and charts a flat 100% forever; use
  `www.` hosts. A dead-flat 100% with no variance is a monitoring artifact.
- Grafana 13 removed the standalone `grafana-cli` binary; use `grafana cli`.
- ClickHouse's `/docker-entrypoint-initdb.d` never runs (Docker seeds the
  volume from the image); the exporter creates the schema on connect.
- The `mcp-server` and `alerter` services run on the host network because
  the OpenClaw gateway binds loopback only. `MCP_HOST=127.0.0.1` keeps the
  MCP server off the LAN; do not change either without reading the comment.
