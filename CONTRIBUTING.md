# Contributing to Smoking Pi

Thanks for your interest in improving this project. It started as a SmokePing
container for one Raspberry Pi and grew into a multi-edition monitoring stack
with alerting, dashboards and an MCP server, so contributions of every size
are welcome — including documentation fixes, a test for something that has
none, and "this sentence in the docs was wrong".

Please also read the [Code of Conduct](CODE_OF_CONDUCT.md).

## Requirements

- **Docker Engine with the Compose v2 plugin** (`docker compose version`).
  Everything runs in containers; nothing is installed on the host.
- **Python 3.14** for running a module's tests locally. The images ship 3.14
  and CI tests on 3.14 — an older interpreter may pass locally and fail in CI.
- [uv](https://docs.astral.sh/uv/) is recommended but not required; every
  module that has tests has a `pyproject.toml` that works with plain `pip`
  too (`common/` is a shared package copied into images and has none — it is
  tested through the modules that use it).
- A Linux host (a Raspberry Pi is the reference target, ARM64; x86-64 works).
  The `smokeping` and `alerter` services use `network_mode: host`, which
  Docker Desktop on macOS does not fully support.

## Setting up

```bash
git clone https://github.com/estcarisimo/smoking-pi.git
cd smoking-pi

# Bring up the Pro edition; install writes editions/pro/.env with generated secrets
./cli/smoking-pi link && smoking-pi install --edition pro --yes
```

Each test-bearing module under `shared/modules/` is its own package. Work in
the module you are changing; `pytest` and `ruff` live in the `dev` extra, so
ask for it:

```bash
cd shared/modules/alerter
uv sync --extra dev         # or: python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"
uv run pytest tests/ -q     # ~220 tests, a few seconds, no network
                            # (without uv: pytest tests/ -q inside the venv)
```

The module directories with tests, and what they are:

| Module | What it is | Tests |
| --- | --- | --- |
| `config-manager` | Flask API: YAML ↔ PostgreSQL ↔ generated SmokePing config | ~75 |
| `web-admin` | Flask UI: targets, sources, countries, AI assistant | ~105 |
| `alerter` | Rules, verdict, charts, digest, delivery | ~220 |
| `mcp-server` | MCP tools over the config API and InfluxDB | ~135 |
| `smokeping-exporters` | RRD → InfluxDB/ClickHouse, CPE microcut detector | ~40 |
| `doctor` | Static + live instrumentation checks | ~55 |
| `common` | Code two containers share (Flux, charts, links, mutes, OpenClaw) | tested through its users |

## Development workflow

```bash
# In a module directory (after `uv sync --extra dev` or `pip install -e ".[dev]"`)
uv run pytest tests/ -q
uv run ruff check .                 # the module's full ruff config (line length 88)

# Repository-wide, what CI enforces on every file
ruff check --select E9,F63,F7,F82 shared/modules editions

# The doctor is its own package (it needs PyYAML). Install it once into
# whichever environment you use, then it runs from anywhere:
pip install -e shared/modules/doctor          # or, with uv: cd shared/modules/doctor && uv sync
python -m doctor --repo-root . --verbose      # dashboards, exporters, compose defaults, env docs agree
python -m doctor --repo-root . --live         # ...and against the running stack

# The OpenTofu modules, in shared/cloud/hetzner. This needs OpenTofu 1.12 or
# later. `tofu init` downloads the provider into the cache directory. The
# pytest suite, and the bats suite of `smoking-pi cloud`, read it there, and
# skip their tests when it is missing.
export TF_PLUGIN_CACHE_DIR=~/.cache/tofu-plugins; mkdir -p "$TF_PLUGIN_CACHE_DIR"
tofu fmt -check -recursive .
for m in keep host; do tofu -chdir=$m init -backend=false -lockfile=readonly && tofu -chdir=$m test; done
uvx --with-requirements tests/requirements.txt pytest tests
bats ../../../cli/tests/cloud.bats

# The Cloudflare module, in shared/cloud/cloudflare, with the same cache. Its
# provider takes 200 MB there.
tofu init -backend=false -lockfile=readonly && tofu test
uvx --with-requirements tests/requirements.txt pytest tests
bats ../../../cli/tests/access.bats
```

CI runs, on every PR: ruff (critical rules), shell syntax for every `.sh`,
`docker compose config` for all three editions with the packaging guards,
the doctor's static checks, every module's test suite on Python 3.14, the
strict docs build, CodeQL, every image built for arm64 and amd64
(nothing pushed), the `.deb` built and installed in containers of each
supported Debian (arm64 and amd64) and Ubuntu (amd64 only), and the OpenTofu
modules in `shared/cloud/` against fakes of Hetzner's and Cloudflare's APIs. All of it has to be
green. The release adds on top of that, never instead: `release.yml`
publishes the nine images to
`ghcr.io/estcarisimo/smoking-pi/<service>` from the `vX.Y.Z` tag, installs
the `.deb` and starts it with those images on Ubuntu VMs. A check that can
run on a PR belongs on the PR, so problems are fixed in the change that caused
them, not collected into a release.

### Tests do not touch the network, the database, or Docker

Every suite mocks InfluxDB, the config-manager API, OpenClaw, and the Docker
socket. `web-admin` has a test that fails if the Docker SDK is even importable
from the app. Follow the fixtures in each module's `tests/conftest.py`; if a new
test needs an environment variable, add it to the conftest's scrub list so the
suite stays hermetic regardless of the developer's shell.

Tests that **reintroduce a bug** are the house style: when you fix something,
add the test that fails with the fix reverted, and say so in its docstring.

### Runtime state is not in the tree

A running stack rewrites `editions/<edition>/config-manager/config/*.yaml`
and `config-manager/output/*` (PostgreSQL is the source of truth; the YAML
is import/export). Those directories are gitignored (only a `.gitkeep` is
tracked) and can be moved out of the tree entirely with
`SMOKING_PI_CONFIG_DIR` / `SMOKING_PI_OUTPUT_DIR` / `SMOKING_PI_ENV_FILE`
(`docs/packaging.md`, *Relocatable state*). The seed YAML lives in
`shared/modules/config-manager/templates/` — edit it there. Still: never
`git add -A`; add the files you changed by name. The `tests/fixtures/`
directories hold the goldens.

### Secrets

`.env` files hold real passwords and tokens and are gitignored. Every value in
`.env.template` ships empty and is documented inline. If a change adds a
setting, add it to `.env.template` **and** the compose file — the doctor's
`alerter-env-declared` check fails when they disagree.

## Where things are

```text
cli/                             The smoking-pi command: entry, lib/<area>.sh, tests
editions/{basic,standard,pro}/   Compose files, setup.sh (run by `install`), per-edition config
shared/modules/<module>/         one container image each; see the table above
shared/modules/common/           the only code shared between images (copied in at build)
shared/cloud/                    OpenTofu modules for a lead on a rented server, and their tests
shared/scripts/                  setup helpers, container management, tunnels, skill install
docs/                            alerting, MCP, OpenClaw, doctor, ClickHouse, IPv6, upgrades
examples/openclaw/               the agent skill
```

**Containers cannot import across each other.** If two images need the same
code it goes in `shared/modules/common/`, which each Dockerfile copies in. The
build context for those images is `shared/`, not the module directory.

### Things that look wrong but are load-bearing

A few facts in this codebase are easy to "fix" into a bug. They are documented
where they live; the short list:

- **Loss units differ by measurement.** `latency` and `dns_latency` store loss
  as a 0–1 ratio; `cpe_latency` stores a 0–100 percent. Latency is seconds in
  the first two and milliseconds in `cpe_latency`.
- **Two category vocabularies.** The database says `top_sites` /
  `netflix_oca` / `dns_resolvers`; the InfluxDB tag says `topsites` /
  `netflix` / `dns`. `common/links.py` maps between them. Do not unify one
  side without checking both consumers.
- **Error responses never carry exception text.** Routes return a static
  message plus an `error_id`; the detail goes to the log under that id (see
  `error_response()` in `config-manager/api.py` and `web-admin/app/errors.py`).
  CodeQL flags anything derived from the exception object, so the message has
  to be chosen in code.
- **Request-named files go through `safe_path.confine()`** in web-admin; a
  regex allow-list alone is not enough.
- **The CPE gateway rate-limits ICMP**, so `cpe_latency` has a permanent loss
  floor. Thresholds that count "any loss" on it are a bug.
- **`get_chart` is the only MCP tool that returns an image**, and only when
  called. Do not attach images to other tools' answers.

## Pull requests

1. Branch from `main`.
2. Keep the change focused; separate mechanical cleanups from behavioral
   changes.
3. Make sure the module's tests, ruff, and the doctor pass locally.
4. Add an entry under `## [Unreleased]` in [CHANGELOG.md](CHANGELOG.md) for
   anything user-visible. Entries here say **why** — what was wrong, what it
   would have cost, and what the change does about it — not just what moved.
5. Describe what you changed and why. If it touches measurement, alert rules,
   or the generated SmokePing config, say how you verified it against a real
   stack.
6. Use **American English** in every name and every sentence — function,
   method and variable names, docs, comments, agent instructions:
   `initialize`, `analyze`, `color`, `behavior`. Reviews flag British
   spellings as defects. A name that has already shipped (an API field, an
   env var) is not renamed for spelling alone; see AGENTS.md.
7. Do not blame a named network for a fault you measured, and do not publish
   addresses that locate a house. AGENTS.md has the full rule, *Public text
   blames no network and locates no house*.

Every PR gets an **independent review** before merge — a reviewer who did
not write the change, human or a fresh model session (the maintainer uses a
cold Sonnet session per PR). Its findings and how each was resolved go in a
PR comment; do not merge over an unanswered finding. GitHub Copilot review is
not used.

### Commit messages

New commits follow [Conventional Commits](https://www.conventionalcommits.org/):

```text
feat: a chart you can hand to someone who cannot log in
fix: doctor warned about the very DNS pin that was added to fix DNS
docs: a README that reads like the project it describes
ci: give GITHUB_TOKEN only what the workflow uses
chore(docker): bump grafana/grafana-oss
release: v2.8.0
```

The subject line is a sentence about the outcome, not a label; the body says
why. The history before mid-2026 predates this convention.

### Releases

Maintainer's job, and one checklist:
[docs/release-acceptance.md](docs/release-acceptance.md), *Releasing, step
by step*. In short: a `release/vX.Y.Z` branch converts `[Unreleased]` into a
dated section with an intro paragraph and bumps `version` and
`date-released` in [CITATION.cff](CITATION.cff) (CI fails if they lag the
newest CHANGELOG section); after the merge, a **candidate** tag
`vX.Y.Z-rc.N` and a GitHub *pre-release* for it; the Pi acceptance on that
candidate's artifacts; then `vX.Y.Z` on the same commit and `gh release
create` with notes that end with the **Validation** section, untested
combinations named. Minor bump per batch of features, patch for a hotfix.

The tag is what publishes, and `packaging/release-version.sh` says which
tags are accepted. `release.yml` builds the nine images for arm64 and amd64
(refusing a tag that disagrees with `CITATION.cff`) and publishes them
under the version, then builds the `.deb` and installs it with each
supported host's own `apt` — Ubuntu 22.04/24.04/26.04 VMs on both
architectures, where the Basic edition is also started with the release's
images and upgraded from the previous release, and Debian and Ubuntu containers without
a daemon (Debian is what Raspberry Pi OS is built on)
([docs/packaging.md](docs/packaging.md), *Supported hosts*). Only when every
host passed: a release moves `latest` to its images, and a release or
candidate gets the `.deb` and an evidence file (commit, run, every image
digest, the package's sha256) attached to the release you created. A
candidate must be a pre-release and a release must not; `attach` refuses
the other way round. If `attach` runs before the release exists, the `.deb`
is the run's `smoking-pi-deb` artifact — create the release and re-run that
job. `docs.yml` deploys the site and `/apt` for a release, never for a
candidate. A container is not a Raspberry Pi: the release is still
deployed and accepted on the reference Pi. After the release:
`packaging/homebrew/bump.sh vX.Y.Z` and a PR with the bumped
`Formula/smoking-pi.rb` (`brew tap` reads `main`; the tarball's checksum
cannot exist before the tag).

## Reporting bugs

Open an issue using the bug report template. Because behavior depends on the
edition, the database backend and the host, please include:

- the edition and the git tag or commit (`git describe --tags`)
- `docker compose ps` and the relevant `docker compose logs <service>` lines
- for an alert or chart problem, the `error_id` from the response, so the
  log line can be found
- the doctor's output (`python -m doctor --repo-root . --live`, after
  `pip install -e shared/modules/doctor`) if the monitoring itself looks
  wrong

Please redact hostnames, IP addresses and tokens you would rather not publish.

For security issues, do **not** open a public issue — see
[SECURITY.md](SECURITY.md).
