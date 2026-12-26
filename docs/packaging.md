# Packaging

Smoking Pi ships as one package that manages a Docker Compose deployment. The
package holds the stack definition, the `smoking-pi` command and a systemd
unit. The images are pulled from GitHub's registry on first start.
[Getting started](getting-started.md) has the install lines. Every
[GitHub release](https://github.com/estcarisimo/smoking-pi/releases) also
carries the `.deb`, which `sudo apt install ./smoking-pi_<version>_all.deb`
installs without the repository.

The package does not install SmokePing, Grafana, InfluxDB and PostgreSQL as
host services. That would mean re-packaging four upstream projects, and the
stack would still need Docker. Debian and Raspberry Pi OS do not accept a
package that pulls container images at first start, so the package lives in
this project's own apt repository.

## The packaged layout

| Path | What it holds |
| --- | --- |
| `/opt/smoking-pi` | The tree: editions, shared modules, docs. Replaced by every upgrade |
| `/usr/lib/smoking-pi`, `/usr/bin/smoking-pi` | The command |
| `/lib/systemd/system/smoking-pi.service` | The unit |
| `/etc/default/smoking-pi` | Settings for the command and the unit (a conffile) |
| `/etc/smoking-pi/env` | Secrets and settings |
| `/etc/smoking-pi/config` | The YAML that config-manager imports and exports |
| `/etc/smoking-pi/edition` | The edition `install` recorded |
| `/var/lib/smoking-pi/output` | The generated SmokePing `Targets` and `Probes` |
| Docker volumes | The measurements and the database |

`/etc/smoking-pi` is root-only (`0750`), because it holds the secrets. On a
package install, run the commands with `sudo`. Without it, a command that
reads the env file stops and names the `sudo` command to run. `version`,
`--help`, `doctor`, `discover` and `link` work without it. From a clone the
env file is your own, and no `sudo` is needed.

Edit `/etc/default/smoking-pi` only to pin something on purpose. dpkg keeps
an edited conffile, and when the shipped one also changes, the upgrade stops
at dpkg's conffile prompt, which a non-interactive `apt` cannot answer.

### Relocatable state

Three variables decide where the state the stack rewrites lives. Unset,
everything stays beside the edition's compose file, untracked by git.

| Variable | What | From a clone | Packaged |
| --- | --- | --- | --- |
| `SMOKING_PI_ENV_FILE` | Secrets and settings | `editions/<edition>/.env` | `/etc/smoking-pi/env` |
| `SMOKING_PI_CONFIG_DIR` | `targets.yaml`, `probes.yaml`, `sources.yaml` | `editions/<edition>/config-manager/config` | `/etc/smoking-pi/config` |
| `SMOKING_PI_OUTPUT_DIR` | Generated `Targets` and `Probes` (Pro; Standard uses a volume) | `editions/pro/config-manager/output` | `/var/lib/smoking-pi/output` |

The compose files read the two directories themselves, so a bare
`docker compose` works when they are exported or in the env file. Relative
values are relative to the edition directory. Compose finds only `./.env` on
its own, so a relocated env file must be passed with `--env-file` on every
call. The `smoking-pi` command and `setup.sh` do that.

The package sets all three in `/etc/default/smoking-pi`. The unit loads that
file, and the command reads it too, with the environment taking precedence.
A fresh config directory is empty: config-manager copies the three YAML files
from its `templates/` on first start, then generates the output.

### Packaged mode

From a clone, the compose files bind-mount parts of the checkout into the
containers as development overlays. Edit an exporter or a dashboard and the
container sees it without a rebuild. Every such directory is also baked into
its image.

A package must not have those mounts, or an `apt upgrade` would change code
under a running container. `docker-compose.packaged.yml` (Pro and Standard)
drops them: the exporters, the Grafana provisioning directories, the web
admin's `app` package, and the PostgreSQL and ClickHouse init SQL. The
edition's `custom-cont-init.d` scripts stay mounted, because they are
configuration.

`SMOKING_PI_PACKAGED=1`, set by the package, makes the command and `setup.sh`
add the file last in the `-f` order. `smoking-pi paths` prints the mode. The
file replaces each service's whole volume list, because Compose cannot
remove one entry, and its `!override` needs Compose 2.24 or later.
`packaging/check-packaged-override.py` (CI) fails if the file drops or adds
anything but bind mounts of `shared/modules`.

### Published images

Every service an edition builds also names its published image:

```yaml
    build: ../../shared/modules/config-manager
    image: ${SMOKING_PI_REGISTRY:-ghcr.io/estcarisimo/smoking-pi}/config-manager:${SMOKING_PI_VERSION:-dev}
    pull_policy: missing
```

Compose pulls that name first and builds only when the pull fails. The
release never publishes `:dev`, so an unset version builds the checkout. The
command sets the version:

| Install | `SMOKING_PI_VERSION` | Result |
| --- | --- | --- |
| Package | The version in `/opt/smoking-pi` | Pulls that release |
| Clone on a release tag | The tag; a final release wins over a candidate | Pulls that release |
| Clone off any tag | Unset, so `dev` | Builds the checkout |
| Any, with `SMOKING_PI_VERSION=dev` | `dev` | Builds the checkout |

ClickHouse and `cloudflared` are third-party images. The compose files pin their
versions, the release does not publish them, and Dependabot does not follow them.

`smoking-pi paths` prints which. A bare `docker compose` always means `:dev`.
`SMOKING_PI_REGISTRY` points a fork at its own registry. The package does not
write the version into `/etc/default/smoking-pi`, because dpkg keeps an
edited conffile and the line would pin every upgrade to the first release.
Setting it there yourself is a pin, for a test build or a fork.

`release.yml` builds the images on a `vX.Y.Z` tag. Each architecture,
`linux/amd64` and `linux/arm64`, builds natively on its own GitHub-hosted
runner, and a `merge` job joins the two into one manifest per service,
tagged `:<version>`. The `promote` job moves `:latest` only after every
supported host installed and started the release. The workflow refuses a
tag whose version differs from `CITATION.cff`.

A candidate tag `vX.Y.Z-rc.N` publishes `:X.Y.Z-rc.N` images and an
`X.Y.Z~rc.N` package on a GitHub pre-release, never `:latest` and never in
`/apt` ([Release acceptance](release-acceptance.md#releasing-step-by-step)).
A `test-*` tag runs the same pipeline for a throwaway image tag. Delete the
tag and its package versions afterwards. `packaging/release-version.sh`
decides which tags are accepted.

Every PR builds every image for both architectures without pushing them
(`Images build (all)`). `packaging/image-context.sh` says where each image
builds from, for both workflows. `packaging/check-images.py` (CI) fails when
the compose files, the Dockerfiles and the release matrix disagree. The
`mcp-server` image carries the `io.modelcontextprotocol.server.name` label.
Nothing here publishes `server.json`.

## The command

`smoking-pi` runs the whole lifecycle. On a package install it is
`/usr/bin/smoking-pi`. From a clone, `smoking-pi link` puts a link to the
checkout's `cli/smoking-pi` in `/usr/local/bin`, else `~/.local/bin`, and
`setup.sh`, `install` and `upgrade` run it for you.

| Step | Command | What happens |
| --- | --- | --- |
| Install | `sudo apt install smoking-pi` | The code, the command and the unit. Nothing runs yet |
| Configure | `sudo smoking-pi install` | Edition, backend, profiles, secrets; pulls, starts, enables the unit, prints the address |
| Boot | The unit | `smoking-pi up` after Docker starts, `smoking-pi down` at shutdown |
| Status | `sudo smoking-pi status`, `url`, `doctor --live` | Compose state, the address, the doctor's checks |
| Upgrade | `sudo apt upgrade && sudo smoking-pi upgrade` | Pulls the release, recreates what changed, runs the doctor |
| Back up | `sudo smoking-pi backup` | Database dump, volumes, env file and config into a directory |
| Restore | `sudo smoking-pi restore DIR` | Puts a backup back |
| Start over | `sudo smoking-pi purge` | Deletes the volumes; `--config` also the env file and config |
| Remove | `sudo apt remove` or `sudo apt purge` | See [Uninstalling](upgrades.md#uninstalling) |

`install [--edition E] [--database D] [--profiles mcp,alerts,dns] [--role lead] [--listen A] [--yes]`
asks with menus or takes flags. It refuses to run over an existing env file:
`setup.sh` would generate new secrets, and the PostgreSQL and InfluxDB
volumes keep the old ones. With `--role lead`, a host that is already a
dedicated lead keeps its env file, and the command finishes what an earlier
run left. It records the edition in `/etc/smoking-pi/edition`.

`upgrade [--skip-doctor]` pulls the release's images when a version is set,
and runs `compose build --pull` from a clone off any tag. Then it runs
`up -d --remove-orphans`. Once every container runs, and still runs ten
seconds later, it removes the images of other releases one
`docker image rm` at a time. It never runs `docker image prune`, and never
removes an image a container uses. While any container is not running it
keeps every image, so the previous release is still there. A PostgreSQL or
InfluxDB major is a data migration ([Upgrading](upgrades.md)).

`backup [DIR] [--online]` writes into `DIR`, by default
`./smoking-pi-backup-<date>-<time>`:

- `postgres.sql`, the `pg_dumpall` output.
- `volumes/<key>.tgz` for each volume the active services mount, named by
  its Compose key, such as `postgres-data.tgz`.
- `env` (mode 600), `config/`, and a `manifest` with the edition and version.

It stops the stack for the tarballs, about a minute, and starts it again
even if a tar fails. `--online` skips the stop, and the tarballs may then be
inconsistent, and the manifest says so. The directory is mode 700, because it
holds every secret. Keep a copy off the Pi's SD card.

`restore DIR [--force] [--no-start] [--yes]` refuses a directory with no
manifest or of another edition. It also refuses one that was cut before its end,
or that has a damaged tarball, before it changes anything. It puts back the env file and config only
where they are missing, and `--force` overwrites them. It maps each tarball's key
to the volume this stack mounts for it, so a fixed-name volume of Basic or
Standard lands in the right place. It stops the stack, replaces each volume's
contents, and starts it again. `--no-start` leaves it stopped. It asks you to
type the project name. On a new card with only the package installed, it
takes the backup's edition and records it.

`purge [--config] [--yes]` stops the stack and removes the active services'
volumes, after you type the project name. `--config` also removes the env
file, the edition record, and the config and output directories, which is
what `install` needs gone to start over. On a package install it disables
the unit first.

!!! warning "One env file per stack"
    Every command takes the env file from `SMOKING_PI_ENV_FILE`. On a host
    with more than one env file, read `smoking-pi paths` before `upgrade`.
    An upgrade with the wrong env file recreates the containers with the
    wrong secrets, and they cannot open their own volumes until `up` runs
    with the right file.

`cli/tests/cli.bats` runs the command against a stubbed `docker` in CI.

## Supported hosts

Every pull request and every release installs the package in containers, with
each host's own `apt`: Debian 12 and 13 on arm64 and amd64, and Ubuntu 22.04,
24.04, and 26.04 on amd64 only. Both call
`.github/workflows/package-hosts.yml`. A release also starts Basic on Ubuntu
VMs of both architectures, because that needs the published images. The
`Proven by` column says how far that goes. For a given release, read its run
rather than this table.

| Host | Install | Proven by |
| --- | --- | --- |
| Raspberry Pi OS (Debian 12), arm64 | Install Docker's repository first: Debian 12 has no Compose v2 | CI, Debian 12 container, package level; the stack on the reference Pi |
| Debian 13, arm64 and amd64 | From Debian's own archive | CI, Debian 13 container, package level |
| Ubuntu 22.04, amd64 and arm64 | Yes | Release CI, VM: Basic started with the release's images |
| Ubuntu 24.04, amd64 and arm64 | Yes | Release CI, VM, as above; one run with Docker's own engine |
| Ubuntu 26.04, amd64 and arm64 | Yes; Pro needs v2.62.1 or later | Release CI, VM, as above |
| Debian 11 (Raspberry Pi OS Legacy) | No, without Docker's repository; not tested further | Nothing |
| Raspberry Pi OS 32-bit (armhf) | Not supported: images are arm64 and amd64 only | Nothing |

The package's dependencies:

```text
Depends: docker-ce | docker.io, docker-ce-cli | docker-cli | docker.io (<< 26.1.4), docker-compose-plugin | docker-compose-v2 | docker-compose (>= 2), openssl, python3, python3-yaml, git
```

apt takes the first installable alternative, so Docker's engine wins
wherever Docker's repository is configured. Debian 13 ships its Compose v2
as `docker-compose`, and `(>= 2)` keeps out the Python Compose 1.x of
Debian 12 and Ubuntu 22.04.

A container or a VM does not prove the Raspberry Pi kernel, its Wi-Fi
driver, the real first hop, boot order against `docker.service`, or the
measurements. [Release acceptance](release-acceptance.md) covers those.
Podman is not supported: config-manager needs the Docker socket, and the
compose files use Compose v2 features.

### Testing the package

`packaging/tests/check-package.sh <deb>` is the whole check, for CI and for a
local run. It runs as root and removes the package at the end. It installs
with `--no-install-recommends`, checks which engine and Compose apt chose,
the version, the layout, the unit, the doctor's static checks, every edition
rendered with that host's Compose, and that `install` refuses an existing
env file. With `--start basic` on a host with a daemon, it also does a real
install, enables the unit, restarts Docker under it, and checks that
`apt-get remove` keeps the state.

To run it from the Pi against another OS, without touching the Pi's stack:

```bash
packaging/deb/build.sh 0.0.0~local
docker run --rm -v "$PWD:/repo:ro" debian:trixie bash -c \
  'apt-get update -qq && apt-get install -y -qq systemd >/dev/null &&
   /repo/packaging/tests/check-package.sh /repo/dist/smoking-pi_0.0.0~local_all.deb --expect-engine docker.io'
```

For Debian 12, add Docker's repository first, as `package-hosts.yml` does, and
expect `docker-ce`.

Before it renders an edition, the check writes `dummy` into the empty keys
of `.env.template`, so that required variables have a value.
`check-package.sh --fill-env TEMPLATE` prints the result, and CI's Compose
jobs use it too. A key with a type on its `#:` line, such as `ipv4` or
`int`, stays empty.

`packaging/deb/build.sh` builds from the committed tree
at `HEAD`, never the working tree.

## Homebrew

`Formula/smoking-pi.rb` is untested on a Mac.

```bash
brew tap estcarisimo/smoking-pi https://github.com/estcarisimo/smoking-pi
brew install smoking-pi
```

The formula installs the release tarball and puts Homebrew's `bash`,
`coreutils` and `gnu-sed` first on the command's PATH, because macOS ships
bash 3.2. It gives the doctor a virtualenv with PyYAML.
`brew services start smoking-pi` runs `smoking-pi up` at login. On macOS, Pro's host-network
features measure Docker Desktop's Linux VM, not the Mac, so the CPE hop and
the Wi-Fi statistics describe the VM.

After each release, the maintainer runs `packaging/homebrew/bump.sh vX.Y.Z`
and merges the change as a PR, because `brew tap` reads `main`. CI
(`packaging/homebrew/check.sh`) checks that the formula parses and that its
sha256 matches the tarball.

## The apt repository

The repository is flat (`deb [signed-by=...] <url> ./`) and served by GitHub
Pages at `https://estcarisimo.github.io/smoking-pi/apt/`.

- `docs.yml` runs when the Release workflow finishes for a `vX.Y.Z` tag. It
  downloads the `.deb` of every release and rebuilds the whole repository
  with `packaging/apt/build-repo.sh`. A manual run of the Docs workflow
  rebuilds the same repository.
- The `APT_SIGNING_KEY` Actions secret, an ASCII-armored private key with no
  passphrase, signs `InRelease` and `Release.gpg`. The public key is
  published as `smoking-pi.gpg` and `smoking-pi.asc`. Without the secret the
  site is published with no `/apt`, and a warning says so.
- CI builds and signs a repository with a throwaway key on every PR, and
  installs from it with `apt`.

To create the key, once:

```bash
export GNUPGHOME=$(mktemp -d)
gpg --batch --passphrase '' --quick-gen-key 'Smoking Pi apt repository <you@example.org>' ed25519 sign never
gpg --batch --armor --export-secret-keys | gh secret set APT_SIGNING_KEY --repo estcarisimo/smoking-pi
gpg --batch --armor --export > smoking-pi-apt.asc   # keep a copy of the PUBLIC key; the private one is now the secret
rm -rf "$GNUPGHOME"
```

The key never expires on purpose: an expiring key breaks every user's
`apt update` on the day it expires. To rotate it, set a new secret. Users
then run the `curl` line of the install again.

## Backlog

The packaging work was done in numbered steps, which comments in the code
cite. All are done, and only #8 waits for a test on a Mac.

1. Relocatable state: [Relocatable state](#relocatable-state).
2. No source bind-mounts in packaged mode: [Packaged mode](#packaged-mode).
3. Published multi-arch images: [Published images](#published-images).
4. The command's `install`, `upgrade`, `backup`, `restore` and `purge`:
   [The command](#the-command).
5. A `.deb` built by the release, and the apt repository:
   [The apt repository](#the-apt-repository).
6. Uninstall and data policy: [Uninstalling](upgrades.md#uninstalling).
7. No script guesses a container or volume name. Scripts ask Compose and its
   labels.
8. Homebrew: [Homebrew](#homebrew).
