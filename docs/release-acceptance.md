# Release acceptance on a Raspberry Pi

The release checklist: how a release is cut, what it must show on real
Raspberry Pi hardware before it is tagged, and how the result is recorded.
The release workflow proves the package on Ubuntu VMs and in Debian and Ubuntu
containers ([Supported hosts](packaging.md#supported-hosts)). Only a Pi shows the
kernel, the Wi-Fi driver, the first hop, boot order against
`docker.service`, and whether the measurements are still right.

The acceptance runs on the reference Pi, which is also the production
monitor, until a second Pi is a self-hosted runner. The backup and the
rollback path below are what protect its data. Do not skip them.

## What a release proves that a PR does not

Every PR already runs every check that can run on a PR: lint, shell syntax,
the module and CLI tests, Compose for the three editions, Grafana
provisioning, the docs build, the apt repository, the Homebrew formula,
every image built for arm64 and amd64, CodeQL, and the `.deb` built and
installed in Debian and Ubuntu containers. A release adds only what a release
alone can show:

| Only a release shows | Where |
| --- | --- |
| Every image published to GHCR as one multi-arch manifest, from the tagged commit | `release.yml`: `build`, `merge` |
| The `.deb` from the tagged tree, the file that ships, installs with each host's own `apt` | `release.yml`: `package`, `debian` |
| It installs, starts Basic, and upgrades from the previous release keeping its secrets | `release.yml`: `host` (Ubuntu VMs) |
| `backup`, `purge --config` and `restore` bring back the same secrets, config and data | `release.yml`: `host`, `check-package.sh` steps 6b and 8 |
| The stack comes back by itself when Docker restarts, or stops and starts | `release.yml`: `host`, `check-package.sh` step 6c |
| It works on a Raspberry Pi | This checklist, on the reference Pi |
| It stays up for 24 hours with no restart and no unexplained gap | This checklist, *Stability* |
| `latest` points at it, only after every install test passed | `release.yml`: `promote` |
| What shipped, tied to the commit: digests, checksum, run | The evidence file `attach` puts on the release |

## Releasing, step by step

A release is cut from a candidate. A `vX.Y.Z-rc.N` tag runs the whole
release workflow and produces exactly the artifacts the release ships, so the
Pi tests those. The final tag goes on the same commit.

1. Prepare. On a `release/vX.Y.Z` branch, convert `[Unreleased]` into the
   dated section with its intro. Bump `version` and `date-released` in
   `CITATION.cff`, and `version` and the image tag in
   `packages[0].identifier` in `server.json`. CI fails the PR if either
   disagrees with `CITATION.cff`. The date is the day the candidate is cut,
   because the release is that same commit. Open the PR, get CI green and the
   review, and merge.
2. Tag the candidate on that merge commit, and create its release as a
   pre-release:

    ```bash
    git tag -a vX.Y.Z-rc.1 -m "vX.Y.Z candidate 1" && git push origin vX.Y.Z-rc.1
    gh release create vX.Y.Z-rc.1 --prerelease --verify-tag --title "vX.Y.Z-rc.1" --notes "Candidate for vX.Y.Z."
    ```

    It must be a pre-release. The apt repository and the upgrade test skip
    pre-releases, and `attach` refuses a candidate on anything else.
3. Watch the Release run. Every `host` and `debian` job must be green.
   `attach` puts the package and `smoking-pi_X.Y.Z-rc.1_evidence.md` on the
   pre-release. The package's version is `X.Y.Z~rc.1`, but GitHub turns `~`
   into `.` in an asset name, so the file is `smoking-pi_X.Y.Z.rc.1_all.deb`.
   `latest` does not move, and the site is not redeployed.
4. Accept it on the Pi, below, with the candidate's own artifacts.
    - A package install: `sudo apt install ./smoking-pi_X.Y.Z.rc.1_all.deb`,
      then `sudo smoking-pi upgrade`. apt reads the version from inside the
      file, so it installs `X.Y.Z~rc.1`.
    - A clone, such as the reference Pi: `git checkout vX.Y.Z-rc.1`, then
      `smoking-pi upgrade`. A clone on a release tag pulls that tag's images, and
      `smoking-pi paths` shows which.

    Start the 24-hour stability clock.
5. Fix anything found through a normal PR, tag `vX.Y.Z-rc.2` on the new
   merge, and start again from step 3. Never delete a candidate: candidates
   are the record of what was tried.
6. Tag the release on the accepted candidate's commit:
   `git tag -a vX.Y.Z <sha of vX.Y.Z-rc.N> -m "vX.Y.Z"`, push it, and run
   `gh release create vX.Y.Z --verify-tag` with the notes and the
   **Validation** section below. The run rebuilds from the same commit, runs
   every install test again, moves `latest`, and attaches the `.deb` and the
   evidence. The docs site and `/apt` follow (`docs.yml`).
7. After: the Homebrew bump (`packaging/homebrew/bump.sh vX.Y.Z`, as a PR),
   the roadmap's release row, the posts.

## Before

- [ ] The candidate is a `vX.Y.Z-rc.N` tag on a merged `main` (every PR
  reviewed, CI green) whose Release run is green, with `[Unreleased]`
  converted and `CITATION.cff` and `server.json` bumped.
- [ ] `smoking-pi backup` completed, and the directory is somewhere other
  than the Pi's SD card. Note its path in the record.
- [ ] Run `shared/scripts/acceptance-record.sh --tag X.Y.Z-rc.N` on the Pi
  from the live checkout, or `/opt/smoking-pi/shared/scripts/acceptance-record.sh`
  on a package install. It prints the *Validation* block below with the tag,
  commit, Pi model, OS, kernel and architecture filled in, each container's
  image, restart count and uptime, and the doctor's summary. It names any
  container that is not on the candidate's image tag. The rest stays
  `<fill>`. Run it again after the 24 hours for the *Stability* line.
- [ ] The rollback is one command away: the previous tag checked out and
  `smoking-pi upgrade`, or the backup restored. Write down which.

## Clean install and upgrade

The reference Pi is always an upgrade. A clean install is proven by the
release's `host` jobs on Ubuntu VMs and, for Raspberry Pi OS, by the `debian`
containers at the package level only. Until a spare Pi exists, the record
says "clean install on Raspberry Pi OS: untested".

- [ ] Upgrade with the candidate's own artifacts (*Releasing*, step 4).
  Check that every container runs a `:X.Y.Z-rc.N` image
  (`docker compose images`): a `:dev` image was built, not pulled. Note the
  wall time, and whether any container restarted more than once
  (`docker compose ps`, `docker compose logs --since 10m | grep -i error`).
- [ ] Configuration and credentials survived: `smoking-pi passwords
  --show-secrets` shows the same values as before, the web admin's target
  list is intact, and Grafana shows history from before the upgrade.

## Startup and recovery

- [ ] `sudo reboot`. Within five minutes, `systemctl status smoking-pi` (a
  package) or `docker compose ps` shows every service that was up before as
  up, none restarting. `docker compose logs --since 10m` has no repeated
  errors.
- [ ] The stack came up after `docker.service` and the network
  (`journalctl -b -u smoking-pi`, or the first lines of each container's
  log).

## Service health and data

- [ ] `sudo smoking-pi doctor --live` reports `0 fail`, and the record says
  why for every warn.
- [ ] Data is arriving: in Grafana, the latency panels have points in the
  last five minutes for every probe the edition enables (ICMP, DNS,
  HTTP/1.1–3, TCP, the CPE hop, the Wi-Fi link).
- [ ] The web admin (Standard, Pro) lists the targets and can toggle one.
  The change appears in SmokePing within a probe cycle. Toggle it back.
- [ ] The [Wi-Fi](wifi.md) panel shows signal and rate for the uplink, and
  the radio has not hung since boot
  ([When the radio hangs](wifi.md#when-the-radio-hangs)).

## Detections and integrations

- [ ] `get_loss_events` and `get_microcut_stats` over the last 24 hours
  return without error, and their classifications agree with the alerter's
  rules ([Detection reliability](detection-reliability.md)). If the day had
  no event, say so. Do not fabricate one.
- [ ] Every profile the Pi runs answers: the MCP server (`get_chart`, one
  question through OpenClaw), and the alerter (`NOTIFY_MODE` as configured,
  a dry-run notification if the mode allows).
- [ ] `sudo smoking-pi openclaw` completes all five steps against the
  OpenClaw version the host runs, and `openclaw mcp probe smokeping` lists the
  tools. The tests stub `openclaw`, so only a real one catches a change in
  its configuration schema. Record the OpenClaw version.
- [ ] The DNS observer (`dns` profile): send a few hundred queries through
  it from another machine. After the next wizard pass, 10 minutes later, the
  DNS Wizard's *Queries (last hour)* includes them, although AdGuard writes
  its log only every 1,000 queries. Then send more than 1,000, and check
  that the `count` field of `dns_resolution` includes them. Names SmokePing
  measures and the Pi's own traffic are left out by design, so count what
  should remain.

## Editions and backends

The reference Pi runs one combination: Pro, InfluxDB, profiles
`alerts,mcp`. Basic, Standard and ClickHouse are untested on a Pi unless
the record says otherwise. The release workflow starts Basic on Ubuntu.
Standard and Pro are rendered on every host but started only here. Write
the combinations not exercised into the record, so no reader infers
coverage.

## Stability

- [ ] The candidate runs on the reference Pi for at least 24 hours before
  the tag, through at least one day and one night of Wi-Fi conditions. No
  container restarted on its own (`docker inspect --format
  '{{.RestartCount}}'` is 0 for all), the doctor still passes, and the panels
  have no gap that the loss events do not explain.
- [ ] Anything found is fixed on a branch and the clock restarts. The record
  lists what was found.

## Rollback

If an item fails and it is not a documentation error, roll back. On a
clone: `git checkout <previous tag> && smoking-pi upgrade`. On a package:
`apt install` of the previous `.deb`. Run `smoking-pi restore <backup>` only
if the data was touched. Record what failed. The release waits.

## The record

Every release gets a **Validation** section in its GitHub release notes, and
a row in the roadmap's release table, filled from the checklist:

```markdown
## Validation

- Tag / commit: vX.Y.Z / <sha> — accepted as vX.Y.Z-rc.N (same commit)
- Artifacts: images ghcr.io/estcarisimo/smoking-pi/*:X.Y.Z, smoking-pi_X.Y.Z_all.deb; digests and checksum in smoking-pi_X.Y.Z_evidence.md (release assets)
- Release workflow: <run URL> — host 7/7, debian 4/4, upgrade from vX.Y.(Z-1): pass | none yet; candidate run: <run URL>
- Reference Pi: <model>, Raspberry Pi OS <version> (Debian N), kernel <uname -r>, arm64
- Upgrade on the Pi from vX.Y.(Z-1): pass — <minutes>, restarts 0; credentials and targets intact
- Reboot recovery: pass — up in <minutes>
- doctor --live: <n> ok, <n> warn (why), 0 fail
- Data: all enabled probes writing; Wi-Fi panel live; no radio hang since boot
- Detections: get_loss_events / get_microcut_stats agree with the alerter; events that day: <what>
- Stability: <hours> on the Pi, restarts 0
- Untested this release: clean install on Raspberry Pi OS; Basic/Standard on a Pi; ClickHouse
- Known limitations: <anything found and deferred, with the issue link>
- Backup used: <path>; rollback path: <which>
```

"Untested" is a valid entry. A release with an honest untested list is
acceptable. A release that implies coverage is not.
