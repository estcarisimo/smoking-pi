# shellcheck shell=bash
# smoking-pi leadhost: `fleet lead install`: a dedicated lead on another host,
# over the operator's own SSH (docs/install-lead-over-ssh.md).
# Sourced by cli/smoking-pi, never run on its own.
#
# It runs on the operator's machine, which need not be a Smoking Pi: it reads
# no env file, needs no sudo there, and writes only its own known_hosts. On
# the host it runs what a person would type: apt, `smoking-pi install --role
# lead`, then `fleet init` or `fleet lead join`. Each of those goes on from
# what it finds, so the same command again finishes a run that was cut.
#
# With --data-device the lead's data is on a disk of its own, mounted before
# Docker is there: Docker's named volumes, /etc/smoking-pi (the env file's
# tokens are the ones that InfluxDB holds) and the newest release that ran on
# them (data_release_record, cli/lib/core.sh). A new server with that disk is
# the same lead. This command does not install Tailscale, which has to be signed
# in before. `cloud apply` installs it on the server that it creates, and keeps
# the sign-in on the disk too (lead_host_tailscale_script).
#
# Two secrets cross, a lead join string and a Tailscale auth key, and only on
# SSH's standard input. Everything else is in the remote command line, where
# anyone on the host can read it: only values checked here against a list of
# plain characters.

# The hosts of docs/packaging.md, "Supported hosts" (a test compares them).
LEAD_HOST_SYSTEMS="debian:12 debian:13 ubuntu:22.04 ubuntu:24.04 ubuntu:26.04"
# InfluxDB alone may take 768 MiB. A "2 GB" machine reports a little less.
LEAD_HOST_RAM_MB=1800
LEAD_HOST_DISK_MB=10240
LEAD_HOST_PORTS="3000 8086 8443"
# The apt repository; another one for a fork, or for CI's own build.
LEAD_HOST_APT="${SMOKING_PI_APT_URL:-https://estcarisimo.github.io/smoking-pi/apt}"

# lead_ssh COMMAND: run COMMAND on LEAD_HOST_SSH, with this function's
# standard input as its own. Never a password prompt, never the operator's
# agent on the host, and only a host key pinned in this command's own file
# (ControlPath: a connection the operator has open would skip that check).
# Status 75 of a smoking-pi there is a success that has said why
# (tunnel_sso_report).
lead_ssh() {
    local rc=0
    ssh -T -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 \
        -o ForwardAgent=no -o ClearAllForwardings=yes -o ControlPath=none -o LogLevel=ERROR \
        -o StrictHostKeyChecking=accept-new -o "UserKnownHostsFile=\"$LEAD_HOST_KNOWN\"" \
        -- "$LEAD_HOST_SSH" "$1" || rc=$?
    [ "$rc" != 75 ] || return 0
    return "$rc"
}

# lead_ssh_failed STATUS STEP: what to do after a step that failed. ssh's own
# status for a connection that failed or dropped is 255.
lead_ssh_failed() {
    if [ "$1" = 255 ]; then
        echo "The SSH connection to $LEAD_HOST_SSH failed or dropped ($2)." >&2
    else
        echo "$LEAD_HOST_SSH: $2 failed. Its own words are above. Fix that first." >&2
    fi
    echo "To go on from what is already there, run the same command again." >&2
}

# The version this command installs: its own release. Empty from a clone that
# is not on a release tag.
lead_host_own_version() {
    if [ -e "$SMOKING_PI_HOME/.git" ]; then clone_release; else installed_version; fi
}

# A join string among the arguments.
lead_string_refused() {
    echo "Not as an argument: the lead join string holds a token, and arguments show in 'ps' and the shell's history. Give --join, and paste it when asked or pipe it in." >&2
    return 2
}

# --name, as a fleet takes one.
lead_host_name_valid() {
    fleet_valid name "$1" && return 0
    echo "Fleet names: 1 to 64 letters, digits, spaces and . _ - ( ), no quotes or other signs." >&2
    return 2
}

# Whether the apt repository has smoking-pi $1. Status 2: it did not answer.
lead_host_published() {
    local index
    index="$(curl -fsS --max-time 30 "$LEAD_HOST_APT/Packages")" || return 2
    awk -v want="$1" '/^Package: /{ p = $2 } /^Version: /{ if (p == "smoking-pi" && $2 == want) f = 1 } END { exit !f }' <<< "$index"
}

# What the host is, as "KEY VALUE" lines. It only reads. POSIX sh, since the
# host may be one this command refuses, and in braces: the shell reads all of
# it before it runs any, and nothing in it can swallow the rest. Argument: the
# data device, or nothing.
#
# `data` is one of: busy (another run is at work on it), missing, another (is
# in use already), twin (another carries the label), mounted (elsewhere),
# divided, foreign, content, blank, ours, unused (ours, and nobody named it),
# or absent (this host's own, not attached), with a detail.
lead_host_facts_script() {
    cat <<'SH'
{
say() { printf '%s %s\n' "$1" "$2"; }
[ ! -r /etc/os-release ] || . /etc/os-release
say system "${ID:-}:${VERSION_ID:-}"
say system_name "${PRETTY_NAME:-$(uname -s)}"
say arch "$(dpkg --print-architecture 2>/dev/null || uname -m)"
if [ "$(id -u)" = 0 ]; then as=""; say sudo root
elif sudo -n true 2>/dev/null; then as="sudo -n"; say sudo yes
else as=false; say sudo no
fi
say ram_mb "$(awk '/^MemTotal:/ { print int($2 / 1024) }' /proc/meminfo)"
data=/var/lib/docker; [ -d "$data" ] || data=/var/lib
say disk_mb "$(df -Pm "$data" | awk 'NR == 2 { print $4 }')"
say listening "$(cat /proc/net/tcp /proc/net/tcp6 2>/dev/null | awk '$4 == "0A" { sub(/.*:/, "", $2); print $2 }' | sort -u | tr '\n' ' ')"
say uplink "$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1)"
say addresses "$(ip -4 -o addr show 2>/dev/null | awk '{ sub("/.*", "", $4); print $4 }' | tr '\n' ' ')"
say public_v6 "$(ip -6 -o addr show scope global 2>/dev/null | awk '$4 ~ /^[23]/ { sub("/.*", "", $4); print $4 }' | head -n 1)"
say tailnet "$(tailscale ip -4 2>/dev/null | head -n 1)"
told() { tailscale status --json --peers=false 2>/dev/null | sed -n "s/^ *\"$1\": *\"\([^\"]*\)\".*/\1/p" | head -n 1; }
say tailscale "$(told BackendState)"
say tailnet_expires "$(told KeyExpiry)"
[ ! -e /var/lib/tailscale ] || ! $as test -e /var/lib/tailscale/.smoking-pi-data || say tailnet_kept yes
say package "$(dpkg-query -W -f '${db:Status-Status} ${Version}' smoking-pi 2>/dev/null | sed -n 's/^installed //p')"
# (Whether this command can go on with that package.)
case "$(smoking-pi fleet --help 2>/dev/null)" in *"--data-device"*) say settles yes ;; esac
at=/var/lib/smoking-pi-data rule=/etc/systemd/system/docker.service.d/smoking-pi-data.conf
on="$(findmnt -nro SOURCE -M "$at")"
labeled() { $as blkid -c /dev/null -o device -t LABEL=smoking-pi-data | xargs -r readlink -f; }
data_kind() {
    [ -b "$dev" ] || { echo missing; return; }
    mounts="$(findmnt -nro TARGET -S "$dev")"
    other="$(printf '%s\n' "$mounts" | grep -vxF -e "$at" -e /var/lib/docker/volumes -e /etc/smoking-pi -e /var/lib/tailscale | head -n 1)"
    known="$($as blkid -p -o value -s TYPE -s PTTYPE "$dev" 2>/dev/null | tr '\n' ' ')"
    twin="$(labeled 2>/dev/null | grep -vxF "$dev" | head -n 1)"
    if [ -n "$on" ] && [ "$on" != "$dev" ]; then echo "another $on"
    elif [ -z "$on" ] && [ -n "$twin" ]; then echo "twin $twin"
    elif [ -n "$other" ]; then echo "mounted $other"
    elif [ "$(lsblk -nro NAME "$dev" | wc -l)" -gt 1 ]; then echo divided
    elif [ "$($as blkid -p -o value -s LABEL "$dev" 2>/dev/null)" = smoking-pi-data ]; then echo ours
    elif [ -n "$known" ]; then echo "foreign $known"
    elif [ -n "$($as wipefs -n "$dev" 2>&1)" ]; then echo "foreign more than one"
    elif $as cmp -s -n 1048576 "$dev" /dev/zero; then echo blank
    else echo content
    fi
}
data="" dev="" lock=/run/smoking-pi-data.lock
# A run whose connection dropped goes on alone. It may be formatting the
# device now, and half a filesystem reads as somebody's data.
if [ -e "$lock" ] && ! $as flock -s -w 60 "$lock" true; then data=busy
elif [ -n "${1:-}" ]; then
    dev="$(readlink -f "$1")"
    data="$(data_kind)"
elif [ -n "$on" ]; then data=ours
elif [ -e /dev/disk/by-label/smoking-pi-data ]; then data="unused $(readlink -f /dev/disk/by-label/smoking-pi-data)"
elif [ -e "$rule" ]; then data=absent
fi
say data "$data"
[ ! -b "$dev" ] || say data_size "$(lsblk -dnro SIZE "$dev")"
ask() { $as docker "$@"; }
waits=""
if [ -e "$rule" ]; then
    if [ -n "$on" ] && $as test -e /var/lib/docker/volumes/.smoking-pi-data && $as test -e /etc/smoking-pi/.smoking-pi-data; then
        say data_ready yes
    else
        # docker.socket listens all the same, and a question there waits for a
        # Docker that cannot start.
        waits=yes
        ask() { false; }
    fi
elif [ -z "$on" ]; then
    # What the mounts would hide. With Docker's rule there, nothing is.
    say own "$($as find /etc/smoking-pi/env /var/lib/docker/volumes /var/lib/docker/containers -maxdepth 1 \
        \( -type f -name env -o -type d -path '/var/lib/docker/*/*' \) 2>/dev/null | head -n 1)"
fi
# A lead's settings: here, or on its device, which debugfs reads without
# mounting it.
kept() { $as cat "/etc/smoking-pi/${1#etc/}"; }
kept_volumes() { :; }
if [ "$data" = ours ] && [ -n "$on" ]; then
    kept() { $as cat "$at/$1"; }
    kept_volumes() { $as find "$at/docker-volumes" -mindepth 1 -maxdepth 1 -type d | sed 's/.*\///'; }
elif [ "$data" = ours ]; then
    kept() { $as debugfs -R "cat /$1" "$dev"; }
    kept_volumes() { $as debugfs -R "ls -p /docker-volumes" "$dev" | awk -F/ '$3 ~ /^04/ && $6 !~ /^[.]/ { print $6 }'; }
fi
projects=""
env="$(kept etc/env 2>/dev/null)"
if [ -n "$env" ]; then
    say env yes
    edition="$(kept etc/edition 2>/dev/null | head -n 1)"
    say edition "$edition"
    setting() { printf '%s\n' "$env" | sed -n "s/^$1=//p" | tail -n 1; }
    projects="$(setting COMPOSE_PROJECT_NAME | tr -cd 'a-z0-9_-')"
    projects="${projects:-$edition}"
    role="$(setting SMOKING_PI_ROLE)"
    say role "${role:-all}"
    say urls "$(setting FLEET_LEAD_URLS)"
    say data_release "$(kept release 2>/dev/null)"
    if [ "$role" = lead ] && [ -z "$waits" ]; then
        say fleet "$($as smoking-pi fleet status --json 2>/dev/null | tr -d '\n')"
    fi
fi
# What Docker holds of it, by Compose's own label: volume names differ by edition.
# (/var/lib/docker with nothing but the mounted volumes: Docker is not here yet.)
if command -v docker >/dev/null 2>&1 || $as ls -A /var/lib/docker 2>/dev/null | grep -qvx volumes; then
    if ask version >/dev/null 2>&1; then say docker yes
    elif [ -e "$rule" ]; then say docker waits
    else say docker no
    fi
    say docker_root "$(ask info -f '{{.DockerRootDir}}' 2>/dev/null)"
fi
say traces "$({ kept_volumes; for p in ${projects:-basic standard pro}; do
    ask ps -a --filter "label=com.docker.compose.project=$p" --format '{{.Names}}'
    ask volume ls -q --filter "label=com.docker.compose.project=$p"
done; } 2>/dev/null | sort -u | tr '\n' ' ')"
} </dev/null
SH
}

# lead_host_read: the facts, into LEAD_HOST. The host's answer is data: only
# the keys known here, printable characters only.
lead_host_read() {
    local out key value
    LEAD_HOST=()
    out="$(lead_host_facts_script | lead_ssh "sh -s${LEAD_HOST_DEVICE:+ -- '$LEAD_HOST_DEVICE'}")" || return
    while read -r key value; do
        case "$key" in
            system|system_name|arch|sudo|ram_mb|disk_mb|listening|uplink|addresses|public_v6|tailnet|package|env|edition|role|settles|fleet|docker|traces|\
            data|data_size|data_ready|data_release|docker_root|own|urls|tailscale|tailnet_expires|tailnet_kept)
                LEAD_HOST[$key]="$value" ;;
        esac
    done <<< "$(printf '%s\n' "$out" | LC_ALL=C tr -cd '[:print:]\n')"
    LEAD_HOST_SUDO="sudo -n "
    [ "${LEAD_HOST[sudo]:-}" != root ] || LEAD_HOST_SUDO=""
}

# The first connection pins the host's key: shown, so that a person can
# compare it. $1: how many lines the file had before.
lead_host_key_shown() {
    local new
    new="$(tail -n "+$(($1 + 1))" "$LEAD_HOST_KNOWN" 2>/dev/null)" || return 0
    [ -n "$new" ] || return 0
    echo "First connection to $LEAD_HOST_SSH. Its host key:"
    # (Without the host's name, which the file may hold hashed.)
    ssh-keygen -l -f - <<< "$new" | awk '{ print "  " $2, $NF }'
    echo "Compare it with the one the provider's console shows. It is now pinned in"
    echo "$LEAD_HOST_KNOWN, and this command accepts no other for this host."
}

# lead_host_row ok|no NAME TEXT: one line of the checks; a "no" is counted.
lead_host_row() {
    printf '  %-3s %-11s %s\n' "$1" "$2" "$3"
    [ "$1" = ok ] || LEAD_HOST_REFUSED=$((LEAD_HOST_REFUSED + 1))
}

# Whether the host still needs the package: any but a lead's. `upgrade` there
# takes a backup and waits for what runs. A lead that came with its data
# device has none yet.
lead_host_needs_package() {
    [ "${LEAD_HOST[role]:-}" != lead ] || { [ -z "${LEAD_HOST[package]:-}" ] && [ "${LEAD_HOST[data]:-}" = ours ]; }
}

# Whether this run installs the package there: $1 is the version. One that is
# there and too old is asked for again, and refused again.
lead_host_installs_package() {
    lead_host_needs_package && [ "${LEAD_HOST[package]:-}:${LEAD_HOST[settles]:-}" != "$1:yes" ]
}

# Whether the data device holds a lead that has a fleet (its addresses are
# written after the fleet), and nothing serves it: a new server with an old
# one's device.
lead_host_returns() {
    [ "${LEAD_HOST[data]:-}:${LEAD_HOST[role]:-}" = ours:lead ] && [ -n "${LEAD_HOST[urls]:-}" ] \
        && [ -z "$(fleet_json_get "${LEAD_HOST[fleet]:-}" lead role)" ]
}

# The addresses that lead has already, when each of $1 is one of them.
lead_host_kept_urls() {
    local have="${LEAD_HOST[urls]:-}" u us
    [[ "$have" =~ ^[]A-Za-z0-9:/.,_[-]+$ ]] || return 1
    IFS=, read -ra us <<< "$1"
    for u in "${us[@]}"; do case ",$have," in *",$u,"*) ;; *) return 1 ;; esac; done
    printf '%s\n' "$have"
}

# --data-device. Only a device that reads as blank is ever formatted, and that
# is read to its end only then (lead_host_data_script).
lead_host_check_data() {
    local data="${LEAD_HOST[data]:-}" at="${LEAD_HOST[data_size]:-}" detail
    detail="${data#* }"
    if [ "$data" = busy ]; then
        lead_host_row no data "another run of this command is at work on the host's data device. Give it some minutes, then run this again"
        return 0
    fi
    if [ -z "$LEAD_HOST_DEVICE" ]; then
        case "${data%% *}:${LEAD_HOST[role]:-}" in
            *:lead) ;;
            unused:*) lead_host_row no data "$detail holds a lead's data, and nothing here uses it: --data-device $detail" ;;
            absent:*) lead_host_row no data "this host's data device is not attached: attach it, and give --data-device" ;;
        esac
        return 0
    fi
    at="$LEAD_HOST_DEVICE${at:+, $at}"
    if [ -n "${LEAD_HOST[own]:-}" ]; then
        lead_host_row no data "the host's own disk has data already (${LEAD_HOST[own]}), and this command moves none: use a new host"
        return 0
    elif [ "${LEAD_HOST[docker_root]:-/var/lib/docker}" != /var/lib/docker ]; then
        lead_host_row no data "Docker keeps its data in ${LEAD_HOST[docker_root]} there, not in /var/lib/docker: use a host without Docker"
        return 0
    fi
    case "${data%% *}" in
        blank) lead_host_row ok data "$at: it looks blank, so it is read to its end and then formatted" ;;
        ours)
            if [ "${LEAD_HOST[role]:-}" = lead ]; then lead_host_row ok data "$at: it holds a lead's data"
            else lead_host_row ok data "$at: formatted by this command, with no lead on it yet"
            fi ;;
        missing) lead_host_row no data "$LEAD_HOST_DEVICE is not a disk of this host. 'lsblk' there lists them" ;;
        another) lead_host_row no data "$at: this host keeps its lead's data on $detail already" ;;
        twin) lead_host_row no data "$at: $detail of this host has the label smoking-pi-data already, so it may hold a lead's data. Give that one, or detach it" ;;
        mounted) lead_host_row no data "$at: in use, mounted on $detail" ;;
        divided) lead_host_row no data "$at: it has partitions, or something else is built on it: give a whole disk that is blank" ;;
        foreign) lead_host_row no data "$at: it holds something else ($detail), and only a blank disk is formatted. $(lead_host_blank_hint)" ;;
        *) lead_host_row no data "$at: it is not blank, and what it holds is not known. $(lead_host_blank_hint)" ;;
    esac
}

lead_host_blank_hint() {
    echo "To erase it, on the host: sudo wipefs --all $LEAD_HOST_DEVICE && sudo blkdiscard --zeroout $LEAD_HOST_DEVICE"
}

# Never a release older than the data: $1 is the one that will run on it.
lead_host_check_release() {
    local runs="$1" wrote="${LEAD_HOST[data_release]:-}"
    [ -n "$wrote" ] || return 0
    if [ "$(printf '%s\n' "$wrote" "$runs" | sort -V | tail -n 1)" = "$runs" ]; then
        lead_host_row ok release "smoking-pi $wrote wrote the data, and $runs reads it"
    elif lead_host_needs_package; then
        lead_host_row no release "smoking-pi $wrote wrote the data, and $runs is older: --version $wrote, or a newer one"
    else
        lead_host_row no release "smoking-pi $wrote wrote the data, and $runs, installed there, is older: on the host, sudo apt update && sudo apt install smoking-pi"
    fi
}

# A lead that returns is where its probes look for it, or it is not back. $1:
# the addresses this command would give a new one.
lead_host_check_address() {
    local have="${LEAD_HOST[urls]}"
    if lead_host_kept_urls "$1" >/dev/null; then
        lead_host_row ok address "probes reach this lead at ${have//,/, }"
    else
        lead_host_row no address "probes reach this lead at ${have//,/, }, and here it would be at ${1//,/, }. Give the host that address back. If $have leads here all the same (a name, a translated address), say so: --url ${have//,/ --url }"
    fi
}

# What is installed there. A host that measures, or that holds another
# installation's data, is not made a lead by this command.
lead_host_check_installed() {
    local traces="${LEAD_HOST[traces]:-}" role="${LEAD_HOST[role]:-all}" edition="${LEAD_HOST[edition]:-pro}"
    local installed="${LEAD_HOST[env]:-no}" package="${LEAD_HOST[package]:-of a version not known}"
    if [ "$installed" = yes ] && [ "$edition" != pro ]; then
        lead_host_row no installed "the $edition edition is installed here, and a lead needs Pro: install the lead on another host"
    elif [ "$installed" = yes ] && [ "$role" = lead ]; then
        if lead_host_needs_package; then
            lead_host_row ok installed "a dedicated lead, on the data device: its settings and passwords stay"
        elif [ "${LEAD_HOST[settles]:-}" = yes ]; then
            lead_host_row ok installed "a dedicated lead already, smoking-pi $package: its settings stay"
        else
            lead_host_row no installed "a dedicated lead already, but smoking-pi $package is too old for this command: on the host, sudo apt update && sudo apt upgrade && sudo smoking-pi upgrade"
        fi
    elif [ "${LEAD_HOST[docker]:-yes}" = no ]; then
        lead_host_row no installed "Docker does not answer there, so whether it holds a Smoking Pi's data is not known: sudo systemctl start docker"
    elif [ -z "$traces" ]; then
        if [ "$installed" = yes ]; then
            lead_host_row ok installed "an install that stopped before it started anything: it begins again"
        else
            lead_host_row ok installed "no Smoking Pi yet"
        fi
    elif [ "$installed" != yes ]; then
        lead_host_row no installed "containers or volumes of a Smoking Pi whose settings are not here (${traces% }): restore or remove them on the host first"
    else
        lead_host_row no installed "a Smoking Pi with the role $role: install the lead on another host, or see 'smoking-pi role' there"
    fi
}

lead_host_check_ports() {
    local hex p busy=""
    for hex in ${LEAD_HOST[listening]:-}; do
        [[ "$hex" =~ ^[0-9A-F]{4}$ ]] || continue
        for p in $LEAD_HOST_PORTS; do
            [ "$((16#$hex))" != "$p" ] || busy="${busy:+$busy, }$p"
        done
    done
    if [ -n "$busy" ]; then
        lead_host_row no ports "in use by something else: $busy"
    else
        lead_host_row ok ports "${LEAD_HOST_PORTS// /, } are free"
    fi
}

# The host is in its tailnet. An address alone does not say so: Tailscale keeps
# it when the sign-in ended, and has it before an administrator approves the host.
lead_host_in_tailnet() {
    [ "${LEAD_HOST[tailscale]:-}" = Running ] && ipv4_valid "${LEAD_HOST[tailnet]:-}"
}

# --listen, against the addresses the host holds. Sets LEAD_HOST_AT, where
# the lead's port will listen (empty: every address). No choice here puts
# Grafana or InfluxDB on a public address: `public` is the lead's port alone.
lead_host_check_listen() {
    local want="$1" a public="${LEAD_HOST[public_v6]:-}"
    LEAD_HOST_AT=""
    for a in ${LEAD_HOST[addresses]:-}; do
        if ipv4_valid "$a" && v4_is_public "$a"; then public="$a"; fi
    done
    case "$want" in
        all)
            if [ -n "$public" ]; then
                lead_host_row no listen "one of its addresses is public ($public), and Grafana and InfluxDB would be there too: --listen public, or one ADDRESS that is not"
            else
                lead_host_row ok listen "every address, none of them public"
            fi ;;
        tailscale)
            LEAD_HOST_AT="${LEAD_HOST[tailnet]:-}"
            if lead_host_in_tailnet; then
                lead_host_row ok listen "the tailnet address $LEAD_HOST_AT only"
            else
                LEAD_HOST_AT=""
                lead_host_row no listen "Tailscale is not connected there. This command does not install it: https://tailscale.com/download, then 'sudo tailscale up' on the host"
            fi ;;
        public)
            LEAD_HOST_AT="${LEAD_HOST[uplink]:-}"
            if ipv4_valid "$LEAD_HOST_AT" && v4_is_public "$LEAD_HOST_AT"; then
                lead_host_row ok listen "8443 on the public address $LEAD_HOST_AT, the others on the host's loopback"
            else
                lead_host_row no listen "the host's uplink holds ${LEAD_HOST_AT:-no address}, not a public one (the provider translates it): --listen ${LEAD_HOST_AT:-ADDRESS} --url https://PUBLIC-ADDRESS:8443, with only 8443 open in the provider's firewall"
                LEAD_HOST_AT=""
            fi ;;
        *)
            case " ${LEAD_HOST[addresses]:-} " in
                *" $want "*)
                    LEAD_HOST_AT="$want"
                    if v4_is_public "$want"; then
                        lead_host_row no listen "$want is public, and Grafana and InfluxDB would be there too: --listen public puts only 8443 there"
                    else
                        lead_host_row ok listen "$want only"
                    fi ;;
                *) lead_host_row no listen "$want is not an address of this host (it holds: ${LEAD_HOST[addresses]:-none})" ;;
            esac ;;
    esac
}

lead_host_check_version() {
    local want="$1" rc=0
    lead_host_published "$want" || rc=$?
    case "$rc" in
        0) lead_host_row ok version "smoking-pi $want is in the apt repository" ;;
        2) lead_host_row no version "the apt repository did not answer this machine: $LEAD_HOST_APT" ;;
        *) lead_host_row no version "smoking-pi $want is not in the apt repository: --version with a published release" ;;
    esac
}

# The fleet the host is in already, against --init or --join, and against the
# fleet of a join string piped in ($2).
lead_host_check_fleet() {
    local mode="$1" their="$2" role id
    role="$(fleet_json_get "${LEAD_HOST[fleet]:-}" lead role)"
    id="$(fleet_json_get "${LEAD_HOST[fleet]:-}" lead fleet_id)"
    case "$mode:$role" in
        *:) ;;
        --join:standby)
            if [ -z "$their" ] || [ "$their" = "$id" ]; then
                lead_host_row ok fleet "standby lead of fleet $id already"
            else
                lead_host_row no fleet "a standby lead of fleet $id already, and the lead join string is for fleet $their: to change fleets, 'sudo smoking-pi fleet lead leave' there first"
            fi ;;
        --init:active) lead_host_row ok fleet "$role lead of fleet $id already" ;;
        --init:*) lead_host_row no fleet "a $role lead of fleet $id already, so it creates none: --join" ;;
        *) lead_host_row no fleet "the $role lead of fleet $id already, so it joins none: --init" ;;
    esac
}

# Every check, one line each. Status 1 when any says no.
lead_host_check() {
    local listen="$1" version="$2" mode="$3" their="$4" urls="$5" installed=1
    LEAD_HOST_REFUSED=0
    ! lead_host_needs_package || installed=0
    echo "Host $LEAD_HOST_SSH:"
    case " $LEAD_HOST_SYSTEMS " in
        *" ${LEAD_HOST[system]:-none} "*) lead_host_row ok system "${LEAD_HOST[system_name]:-}" ;;
        *) lead_host_row no system "${LEAD_HOST[system_name]:-not known}: not a supported host (docs/packaging.md, \"Supported hosts\")" ;;
    esac
    case "${LEAD_HOST[arch]:-}" in
        amd64|arm64) lead_host_row ok processor "${LEAD_HOST[arch]}" ;;
        *) lead_host_row no processor "${LEAD_HOST[arch]:-not known}: the images are amd64 and arm64 only" ;;
    esac
    if [ "${LEAD_HOST[sudo]:-no}" = no ]; then
        lead_host_row no sudo "this user has no sudo without a password: log in as one that has, or as root"
    else
        lead_host_row ok sudo "no password asked"
    fi
    if [ "$installed" = 0 ]; then
        lead_host_row "$([ "${LEAD_HOST[ram_mb]:-0}" -ge "$LEAD_HOST_RAM_MB" ] && echo ok || echo no)" memory \
            "${LEAD_HOST[ram_mb]:-?} MB (a lead needs $LEAD_HOST_RAM_MB)"
        lead_host_row "$([ "${LEAD_HOST[disk_mb]:-0}" -ge "$LEAD_HOST_DISK_MB" ] && echo ok || echo no)" disk \
            "${LEAD_HOST[disk_mb]:-?} MB free (a lead needs $LEAD_HOST_DISK_MB)"
        lead_host_check_ports
    fi
    # (Without sudo the host's settings cannot be read, so nothing is said of them.)
    if [ "${LEAD_HOST[sudo]:-no}" != no ]; then
        lead_host_check_data
        lead_host_check_installed
    fi
    lead_host_check_listen "$listen"
    if [ "$installed" = 0 ]; then
        lead_host_check_version "$version"
        lead_host_check_release "$version"
    else
        lead_host_check_release "${LEAD_HOST[package]:-}"
        lead_host_check_fleet "$mode" "$their"
    fi
    ! lead_host_returns || [ -z "$urls$LEAD_HOST_AT" ] || lead_host_check_address "${urls:-https://$LEAD_HOST_AT:8443}"
    [ "$LEAD_HOST_REFUSED" = 0 ]
}

# The data device, on the host: formatted when it is blank, mounted where the
# lead's data goes, and Docker made to wait for it. Before Docker is there, or
# with nothing in it. Argument: the device.
lead_host_data_script() {
    cat <<'SH'
{
set -euo pipefail
export LC_ALL=C
device="$1" at=/var/lib/smoking-pi-data
no() { printf '%s\n' "$*" >&2; exit 1; }
exec 9>/run/smoking-pi-data.lock
flock -n 9 || { echo "An earlier run is still preparing the device. Waiting for it."; flock 9; }
dev="$(readlink -f "$device")"
[ -b "$dev" ] || no "$device is not a disk of this host."
mounts() { awk -v w="$1" '$1 !~ /^#/ && $2 == w { print $1; exit }' /etc/fstab; }
if [ "$(blkid -p -o value -s LABEL "$dev" || true)" != smoking-pi-data ]; then
    for where in "$at" /var/lib/docker/volumes /etc/smoking-pi; do
        [ -z "$(mounts "$where")" ] || no "/etc/fstab already mounts $(mounts "$where") on $where."
    done
    # The one step that destroys. A signature tells what is known to be there;
    # only the bytes tell that nothing is. A new volume reads as zeros.
    size="$(blockdev --getsize64 "$dev")"
    echo "Reading all $(numfmt --to=iec "$size") of $device: it is formatted only if every byte is zero."
    cmp -s -n "$size" "$dev" /dev/zero || no "$device is not blank: some of its bytes are not zero. Nothing was written to it."
    mkfs.ext4 -q -L smoking-pi-data "$dev"
    udevadm trigger --settle "$dev"
    echo "Formatted: ext4, with the label smoking-pi-data."
fi
# First Docker's own rule. Over an empty directory it would create an empty
# database, and the lead would look new.
install -d -m 0755 /etc/systemd/system/docker.service.d
cat > /etc/systemd/system/docker.service.d/smoking-pi-data.conf <<'UNIT'
# Smoking Pi's data device (smoking-pi fleet lead install --data-device):
# Docker does not start without it.
[Unit]
RequiresMountsFor=/var/lib/docker/volumes /etc/smoking-pi
# For a path with no line in /etc/fstab, RequiresMountsFor= requires nothing.
# These two files are on the device only.
AssertPathExists=/var/lib/docker/volumes/.smoking-pi-data
AssertPathExists=/etc/smoking-pi/.smoking-pi-data
UNIT
# By UUID: a device's name can change at any boot. nofail: without the device
# the host still boots, and answers SSH.
new=""
while read -r what where rest; do
    have="$(mounts "$where")"
    if [ -z "$have" ]; then new="$new$what $where $rest"$'\n'
    elif [ "$have" != "$what" ]; then no "/etc/fstab already mounts $have on $where."
    fi
done <<FSTAB
UUID=$(blkid -p -o value -s UUID "$dev") $at ext4 defaults,nofail 0 2
$at/docker-volumes /var/lib/docker/volumes none bind,nofail 0 0
$at/etc /etc/smoking-pi none bind,nofail 0 0
FSTAB
# (After a last line without an end, a new one would be part of it.)
if [ -n "$new" ] && [ -n "$(tail -c 1 /etc/fstab)" ]; then new=$'\n'"$new"; fi
printf '%s' "$new" >> /etc/fstab
systemctl daemon-reload
# Nothing is printed from here to the end: a dropped connection would stop the
# script at its next line, with Docker down.
docker_here() { [ "$(systemctl show -p LoadState --value docker.service)" = loaded ]; }
if [ ! -e /var/lib/docker/volumes/.smoking-pi-data ] && docker_here; then
    systemctl stop docker.socket docker.service >/dev/null 2>&1 || true
    ! systemctl is-active -q docker.service || no "Docker is running and does not stop."
fi
install -d -m 0755 "$at"
mountpoint -q "$at" || mount "$at"
chmod 0700 "$at"
install -d -m 0701 "$at/docker-volumes"
install -d -m 0750 "$at/etc"
touch "$at/docker-volumes/.smoking-pi-data" "$at/etc/.smoking-pi-data"
[ -d /var/lib/docker ] || install -d -m 0710 /var/lib/docker
for where in /var/lib/docker/volumes /etc/smoking-pi; do
    [ ! -e "$where/.smoking-pi-data" ] || continue
    # (Without the disk's own line, systemd mounts a directory of the host's disk.)
    ! mountpoint -q "$where" || umount "$where"
    mkdir -p "$where"
    mount "$where"
done
! docker_here || systemctl start docker.service
echo "$device is mounted for /var/lib/docker/volumes and /etc/smoking-pi, and Docker waits for it at every boot."
} </dev/null
SH
}

# lead_host_prepare_data: the script above, over SSH, and the host read again.
# Mounted, a disk that lost its server shows what was written last.
lead_host_prepare_data() {
    local rc=0
    echo; echo "== Preparing $LEAD_HOST_DEVICE on $LEAD_HOST_SSH"
    lead_host_data_script | lead_ssh "${LEAD_HOST_SUDO}bash -s -- '$LEAD_HOST_DEVICE'" || rc=$?
    [ "$rc" = 0 ] || { lead_ssh_failed "$rc" "preparing the data device"; return 1; }
    lead_host_read || { lead_ssh_failed 255 "looking at the host again"; return 1; }
}

# The lead stopped and its data device let go, for a server that is about to
# lose it (cloud_carry_out, cli/lib/cloud.sh). Each step may be done already.
lead_host_release_script() {
    cat <<'SH'
{
set -euo pipefail
export LC_ALL=C
no() { printf '%s\n' "$*" >&2; exit 1; }
# Nothing is printed until the end: a dropped connection would stop the script
# at its next line, half-way.
exec 9>/run/smoking-pi-data.lock
flock -w 300 9 || no "Another run of this command is still at work on the data device."
systemctl stop smoking-pi.service >/dev/null 2>&1 || true
# (The socket too: a question to Docker would start it again.)
systemctl stop docker.socket docker.service >/dev/null 2>&1 || true
! systemctl is-active -q docker.service || no "Docker is running and does not stop."
! mountpoint -q /var/lib/tailscale || systemctl stop tailscaled.service >/dev/null 2>&1 || true
for where in /var/lib/tailscale /etc/smoking-pi /var/lib/docker/volumes /var/lib/smoking-pi-data; do
    ! mountpoint -q "$where" || umount "$where" || no "$where is in use there, and could not be unmounted."
done
sync
echo "The lead is stopped, and the volume is unmounted."
} </dev/null
SH
}

# For the scripts that install packages: apt-get, and what waits for another one.
lead_host_apt_functions() {
    cat <<'SH'
get() { apt-get -q -o DPkg::Lock::Timeout=300 "$@"; }
# A new machine updates itself at its first boot, and a run whose connection
# dropped goes on alone: wait for either, five minutes at most.
# (Lock::Timeout is not for the package lists, nor for dpkg.)
unlocked() {
    local out
    for _ in $(seq 60); do
        if out="$("$@" 2>&1)"; then return 0; fi
        case "$out" in *"Could not get lock"*|*"locked by "*) sleep 5 ;; *) break ;; esac
    done
    printf '%s\n' "$out" >&2
    return 1
}
SH
}

# Tailscale, on the server that `cloud apply` created: its state on the data
# device, so that a server that replaces this one is the same machine in the
# tailnet, with the same address and no new key. Then its package, from its own
# apt repository. The data device is mounted already.
lead_host_tailscale_script() {
    cat <<'SH'
{
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive LC_ALL=C
at=/var/lib/smoking-pi-data own=/var/lib/tailscale
no() { printf '%s\n' "$*" >&2; exit 1; }
SH
    lead_host_apt_functions
    cat <<'SH'
if ! mountpoint -q "$own"; then
    exec 9>/run/smoking-pi-data.lock
    flock -w 300 9 || no "Another run of this command is still at work on the data device."
    mountpoint -q "$at" || no "The data device is not mounted on $at."
    systemctl stop tailscaled.service >/dev/null 2>&1 || true
    ! systemctl is-active -q tailscaled.service || no "Tailscale is running and does not stop."
    install -d -m 0700 "$at/tailscale"
    if [ ! -e "$at/tailscale/.smoking-pi-data" ]; then
        # Somebody signed this server in by hand: that is what is kept.
        [ ! -d "$own" ] || cp -a "$own/." "$at/tailscale/"
        touch "$at/tailscale/.smoking-pi-data"
    fi
    # Over an empty directory Tailscale would be a new machine, with another
    # address, so it does not start without the device. And the lead starts it.
    install -d -m 0755 /etc/systemd/system/tailscaled.service.d /etc/systemd/system/smoking-pi.service.d
    cat > /etc/systemd/system/tailscaled.service.d/smoking-pi-data.conf <<'UNIT'
# Smoking Pi's data device (smoking-pi cloud apply): Tailscale's state is on it.
[Unit]
RequiresMountsFor=/var/lib/tailscale
AssertPathExists=/var/lib/tailscale/.smoking-pi-data
UNIT
    cat > /etc/systemd/system/smoking-pi.service.d/tailscale.conf <<'UNIT'
# smoking-pi cloud apply: the lead's ports listen on the tailnet address.
[Unit]
Wants=tailscaled.service
UNIT
    if ! grep -q "^$at/tailscale $own " /etc/fstab; then
        [ -z "$(tail -c 1 /etc/fstab)" ] || echo >> /etc/fstab
        echo "$at/tailscale $own none bind,nofail 0 0" >> /etc/fstab
    fi
    systemctl daemon-reload
    install -d -m 0700 "$own"
    mount "$own"
    exec 9>&-
fi
if [ "$(dpkg-query -W -f '${db:Status-Status}' tailscale 2>/dev/null)" != installed ]; then
    . /etc/os-release
    from="https://pkgs.tailscale.com/stable/$ID/$VERSION_CODENAME"
    curl -fsSL "$from.noarmor.gpg" -o /usr/share/keyrings/tailscale-archive-keyring.gpg
    curl -fsSL "$from.tailscale-keyring.list" -o /etc/apt/sources.list.d/tailscale.list
    unlocked dpkg --configure -a
    unlocked get update
    get install -y tailscale
fi
systemctl enable -q --now tailscaled.service
# With a sign-in on the device it connects by itself.
for _ in $(seq 30); do
    case "$(tailscale status --json --peers=false 2>/dev/null | sed -n 's/^ *"BackendState": *"\(.*\)".*/\1/p')" in
        Running|NeedsLogin|NeedsMachineAuth|Stopped) break ;;
    esac
    sleep 1
done
echo "Tailscale is installed, and its sign-in is kept on the data device."
} </dev/null
SH
}

# The server signed in to the tailnet. The auth key is the line after this
# script, on the same standard input: bash reads a pipe no further than the
# command that it runs. It ends with `exit`, or bash would take what comes next
# as a command, and print it.
lead_host_tailnet_script() {
    cat <<'SH'
{
IFS= read -r line
set -euo pipefail
umask 077
file=/run/smoking-pi-tailscale-key
trap 'rm -f "$file"' EXIT
printf '%s\n' "$line" > "$file"
# Never the server's DNS: a container keeps the resolver that it started with.
# No --force-reauth: with a key, `up` signs in again after a sign-in that ended.
tailscale up --accept-dns=false --timeout=60s --auth-key="file:$file" </dev/null
exit
}
SH
}

# The package, on the host: this project's apt repository, and first Docker's
# on Debian 12, which has no Compose v2 of its own (docs/packaging.md).
# Arguments: the version, and the repository's URL.
lead_host_package_script() {
    cat <<'SH'
{
set -euo pipefail
version="$1" repo="$2"
export DEBIAN_FRONTEND=noninteractive LC_ALL=C
SH
    lead_host_apt_functions
    cat <<'SH'
. /etc/os-release
# (An apt that a dropped connection killed may have left packages half set up.)
unlocked dpkg --configure -a
unlocked get update
get install -y ca-certificates curl iproute2
install -d -m 0755 /etc/apt/keyrings
if [ "$ID:$VERSION_ID" = debian:12 ] && [ -z "$(apt-cache policy docker-compose-plugin | sed -n '/Candidate: [0-9]/p')" ]; then
    curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $VERSION_CODENAME stable" \
        > /etc/apt/sources.list.d/docker.list
fi
curl -fsSL "$repo/smoking-pi.gpg" -o /etc/apt/keyrings/smoking-pi.gpg
echo "deb [signed-by=/etc/apt/keyrings/smoking-pi.gpg] $repo ./" > /etc/apt/sources.list.d/smoking-pi.list
unlocked get update
# Nothing is installed here yet, so an older version than one apt left loses nothing.
get install -y --allow-downgrades "smoking-pi=$version"
# A package that has the option also installs a dedicated lead, and records
# itself on a data device.
case "$(smoking-pi fleet --help)" in
    *"--data-device"*) ;;
    *) echo "smoking-pi $version is too old for this command: give a newer one with --version." >&2; exit 1 ;;
esac
} </dev/null
SH
}

# Whether something accepts a connection at $1 port $2, from this machine.
tcp_open() {
    timeout 3 bash -c 'exec 3<>"/dev/tcp/$1/$2"' _ "$1" "$2" 2>/dev/null
}

# The IPv4 address of a name, or nothing.
name_v4() {
    if ipv4_valid "$1"; then echo "$1"; return 0; fi
    python3 -c 'import socket, sys; print(socket.gethostbyname(sys.argv[1]))' "$1" 2>/dev/null || true
}

# The IPv4 address SSH connects to (its HostName), or nothing.
lead_host_ssh_v4() {
    name_v4 "$(ssh -G -- "$LEAD_HOST_SSH" 2>/dev/null | awk '$1 == "hostname" { print $2; exit }')"
}

# Whether port $2 may answer at $1. On a public address only the lead's: as
# the --url say it ($4, "ADDRESS:PORT ..."), or 8443 unless --listen ($3) is
# tailscale.
lead_host_port_chosen() {
    v4_is_public "$1" || return 0
    case " $4 " in *" $1:$2 "*) return 0 ;; esac
    [ "$2" = 8443 ] && [ "$3" != tailscale ]
}

# lead_host_ports LISTEN URLS: which ports answer from this machine. 1: one
# is open on a public address that --listen did not put there. 3: the lead's
# port does not answer at a public address.
lead_host_ports() {
    local listen="$1" urls="$2" url host p v4 a open shut addrs chosen="" bad="" answers="" public=0 tries
    local us=() at=() v4s=()
    IFS=, read -ra us <<< "$urls"
    for url in "${us[@]}"; do
        host="${url#https://}"; host="${host%%/*}"
        p="${host##*:}"; [[ "$p" =~ ^[0-9]+$ ]] || p=443
        host="${host%:"$p"}"; host="${host#[}"; host="${host%]}"
        v4="$(name_v4 "$host")"
        at+=("$url $host $p"); v4s+=("$v4"); chosen="$chosen $v4:$p"
        if v4_is_public "$v4"; then public=1; fi
    done
    echo "From this machine:"
    # The lead first: it may still be starting.
    for tries in $(seq 10); do
        for a in "${at[@]}"; do
            read -r url host p <<< "$a"
            if tcp_open "$host" "$p"; then answers="$url"; break 2; fi
        done
        [ "$tries" = 10 ] || sleep 2
    done
    # (The --url's addresses too: one a provider translates is on no
    # interface of the host, and SSH may use another.)
    addrs="$(printf '%s\n' "$LEAD_HOST_AT" "$(lead_host_ssh_v4)" "${LEAD_HOST[uplink]:-}" "${v4s[@]}" | grep . | sort -u)" || addrs=""
    for a in $addrs; do
        open="" shut=""
        for p in $LEAD_HOST_PORTS; do
            if tcp_open "$a" "$p"; then
                open="$open $p"
                lead_host_port_chosen "$a" "$p" "$listen" "$chosen" || bad="$bad $a:$p"
            else
                shut="$shut $p"
            fi
        done
        echo "  $a answers on:${open:- none}${shut:+ (not on:$shut)}"
    done
    if [ -n "$bad" ]; then
        echo "Open to the Internet, and --listen $listen did not ask for it:$bad" >&2
        echo "Something else on the host or at the provider lets it through: a proxy, a forwarding rule. Close it before any probe joins." >&2
        return 1
    fi
    if [ -n "$answers" ]; then echo "  the lead answers at $answers"; return 0; fi
    echo "  the lead does not answer at $urls"
    if [ "$public" = 1 ]; then
        echo "Open port 8443 in the provider's firewall for your probes, then run this again." >&2
        return 3
    fi
    echo "  (this machine may not be on that network; every probe must be)"
}

# How to reach Grafana on a lead that listens as $1 says.
lead_host_grafana() {
    case "$1" in
        tailscale) echo "http://$LEAD_HOST_AT:3000/" ;;
        *) echo "ssh -L 3000:localhost:3000 $LEAD_HOST_SSH, then http://localhost:3000/" ;;
    esac
}

# What to do next, by hand: none of it is this command's.
lead_host_next() {
    local mode="$1" urls="$2" listen="$3" run="ssh $LEAD_HOST_SSH ${LEAD_HOST_SUDO:+sudo }smoking-pi"
    echo
    if [ "$mode" = --init ]; then
        echo "$LEAD_HOST_SSH leads a fleet at $urls, and measures nothing. Next:"
        echo "  $run fleet token --name NAME     a join string for each probe"
    else
        echo "$LEAD_HOST_SSH is a standby lead at $urls, and measures nothing. This command promotes no lead:"
        echo "  $run fleet lead promote          when it is to take over (docs/fleet.md)"
    fi
    echo "  $run passwords --show-secrets    Grafana's password"
    echo "  Grafana: $(lead_host_grafana "$listen")"
    [ "$mode" != --init ] || [ "$(fleet_json_get "${LEAD_HOST[fleet]:-}" lead root_key_online)" = False ] \
        || echo "The fleet's root key is on the host. Take it offline (docs/fleet.md, \"The root key\")."
    role_lead_no_alerts_said
}

# The lead that came with the data device, once it is started: which one it is.
# Sets LEAD_HOST_ROLE. $1: the fleet of a join string piped in, or nothing.
lead_host_returned() {
    local their="$1" id="" tries
    for tries in $(seq 20); do
        [ "$tries" = 1 ] || sleep 3
        lead_host_read || { lead_ssh_failed 255 "asking the lead for its fleet"; return 1; }
        LEAD_HOST_ROLE="$(fleet_json_get "${LEAD_HOST[fleet]:-}" lead role)"
        [ -z "$LEAD_HOST_ROLE" ] || break
    done
    if [ -z "$LEAD_HOST_ROLE" ]; then
        echo "It is started, but does not say yet which fleet it leads: ssh $LEAD_HOST_SSH ${LEAD_HOST_SUDO:+sudo }smoking-pi fleet status" >&2
        return 1
    fi
    id="$(fleet_json_get "${LEAD_HOST[fleet]:-}" lead fleet_id)"
    echo "The $LEAD_HOST_ROLE lead of fleet $id is back, with its data."
    if [ -n "$their" ] && [ "$their" != "$id" ]; then
        echo "The lead join string is for fleet $their, and it was not used: this lead's data is on the device." >&2
        return 1
    fi
}

fleet_lead_install() {
    local listen="" urls="" name="" version="" mode="" plan=0 arg js="" step known pins rc=0 \
        their="" given="" kept returns=0 checks
    # Shared with the functions above, for this command only.
    local LEAD_HOST_SSH="" LEAD_HOST_KNOWN="" LEAD_HOST_SUDO="" LEAD_HOST_AT="" LEAD_HOST_REFUSED=0 \
        LEAD_HOST_DEVICE="" LEAD_HOST_ROLE=""
    local -A LEAD_HOST=()
    while [ $# -gt 0 ]; do
        case "$1" in
            --listen|--url|--name|--version|--data-device)
                [ $# -ge 2 ] && [ -n "$2" ] || { echo "$1 needs a value" >&2; return 2; }
                case "$1" in
                    --listen) listen="$2" ;;
                    --url) urls="${urls:+$urls,}$2" ;;
                    --name) name="$2" ;;
                    --version) version="$2" ;;
                    --data-device) LEAD_HOST_DEVICE="$2" ;;
                esac
                shift 2 ;;
            --init|--join)
                [ -z "$mode" ] || [ "$mode" = "$1" ] || { echo "--init creates a fleet and --join joins one: only one of them." >&2; return 2; }
                mode="$1"; shift ;;
            --plan) plan=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            spfleet*) lead_string_refused; return ;;
            -*) echo "unknown option $1" >&2; return 2 ;;
            *) [ -z "$LEAD_HOST_SSH" ] || { echo "one USER@HOST only" >&2; return 2; }
               LEAD_HOST_SSH="$1"; shift ;;
        esac
    done
    if [ "$(id -u)" = 0 ] && [ -n "${SUDO_USER:-}" ]; then
        echo "Run it without sudo: it uses your own SSH agent and keys, and changes nothing on this machine." >&2
        return 2
    fi
    if [ -z "$LEAD_HOST_SSH" ] || [ -z "$listen" ] || [ -z "$mode" ]; then
        {
            echo "Usage: smoking-pi fleet lead install USER@HOST --listen WHERE --init | --join [--data-device DEVICE] [--plan]"
            [ -n "$listen" ] || echo "  --listen says where the lead's ports listen, before they do: tailscale (recommended), public (8443 only), a private ADDRESS of the host, or all"
            [ -n "$mode" ] || echo "  --init creates a fleet, --join makes the host a standby lead of the one you have"
        } >&2
        return 2
    fi
    [[ "$LEAD_HOST_SSH" =~ ^[A-Za-z0-9_][A-Za-z0-9_.@:%-]*$ ]] \
        || { echo "'$LEAD_HOST_SSH' is not a USER@HOST that ssh takes." >&2; return 2; }
    [[ "$listen" =~ ^(tailscale|public|all)$ ]] || ipv4_valid "$listen" \
        || { echo "--listen $listen: tailscale, public, all, or an IPv4 address of the host." >&2; return 2; }
    [ "$listen" != 0.0.0.0 ] || listen=all
    [ -z "$LEAD_HOST_DEVICE" ] || [[ "$LEAD_HOST_DEVICE" =~ ^/dev/[A-Za-z0-9_.:+@/-]+$ ]] \
        || { echo "--data-device $LEAD_HOST_DEVICE: a disk of the host, like /dev/disk/by-id/scsi-0HC_Volume_12345." >&2; return 2; }
    [ -z "$name" ] || lead_host_name_valid "$name" || return
    if [ "$listen" = all ] && [ -z "$urls" ]; then
        echo "--listen all: say where probes reach the lead, --url https://ADDRESS:8443" >&2; return 2
    fi
    # The addresses as a lead takes them; this machine's own settings, if it
    # has any, say nothing about that host's port.
    [ -z "$urls" ] || urls="$(ENV_FILE=/dev/null; fleet_urls_checked "$urls" --url)" || return 2
    version="${version:-$(lead_host_own_version)}"
    if [ -z "$version" ]; then
        echo "This checkout is not on a release, so say which one to install there: --version X.Y.Z" >&2; return 2
    fi
    version="${version/-rc./\~rc.}"
    [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+(~rc\.[0-9]+)?$ ]] || { echo "--version $version: X.Y.Z, a published release." >&2; return 2; }
    [[ "$LEAD_HOST_APT" =~ ^https?://[A-Za-z0-9._~:/%-]+$ ]] || { echo "SMOKING_PI_APT_URL=$LEAD_HOST_APT is not a plain http(s) address." >&2; return 2; }
    for arg in ssh ssh-keygen curl python3 timeout; do
        command -v "$arg" >/dev/null 2>&1 || { echo "This command needs $arg on this machine." >&2; return 1; }
    done
    # Piped in, the join string is checked before anything is touched. On a
    # terminal it is asked for when it is needed: it lasts an hour, and
    # nobody makes one before the host is ready. (`cloud apply` sets
    # LEAD_HOST_IN_FLEET after it saw that the host's lead needs none.)
    if [ "$mode" = --join ] && [ "$plan" = 0 ] && [ ! -t 0 ] && [ -z "${LEAD_HOST_IN_FLEET:-}" ]; then
        js="$(fleet_lead_string_read "")"
        fleet_lead_string_check "$js" || return
    fi

    known="${XDG_STATE_HOME:-$HOME/.local/state}/smoking-pi"
    LEAD_HOST_KNOWN="$known/known_hosts"
    ( umask 077 && mkdir -p "$known" && touch "$LEAD_HOST_KNOWN" ) || return 1
    pins="$(wc -l < "$LEAD_HOST_KNOWN")"
    lead_host_read || rc=$?
    lead_host_key_shown "$pins"
    if [ "$rc" != 0 ]; then
        echo "Could not look at $LEAD_HOST_SSH over SSH (above). This command uses your SSH agent and ~/.ssh/config, and asks for no password: 'ssh $LEAD_HOST_SSH true' must work without one." >&2
        return 1
    fi
    [ -z "$js" ] || their="$(fleet_lead_string_fleet "$js")"
    if ! lead_host_check "$listen" "$version" "$mode" "$their" "$urls"; then
        echo "$LEAD_HOST_REFUSED of these must change first. Nothing was changed on the host." >&2
        return 1
    fi

    if [ "$plan" = 0 ] && [ -n "$LEAD_HOST_DEVICE" ] && [ "${LEAD_HOST[data_ready]:-}" != yes ]; then
        lead_host_prepare_data || return
        if ! checks="$(lead_host_check "$listen" "$version" "$mode" "$their" "$urls")"; then
            printf '%s\n' "$checks"
            echo "The device is mounted, and nothing else was changed on the host." >&2
            return 1
        fi
    fi

    ! lead_host_returns || returns=1
    given="$urls"
    urls="${given:-https://$LEAD_HOST_AT:8443}"
    # A lead that has a fleet keeps every address it has.
    kept="$(lead_host_kept_urls "$urls")" && urls="$kept"

    # What runs there, as root. A name is in single quotes: it holds none.
    local install="${LEAD_HOST_SUDO}smoking-pi install --role lead --listen $listen --yes"
    local move="${LEAD_HOST_SUDO}smoking-pi fleet lead listen $listen --force --no-apply"
    local fleet="${LEAD_HOST_SUDO}smoking-pi fleet init --yes" url us=()
    [ "$mode" = --init ] || fleet="${LEAD_HOST_SUDO}smoking-pi fleet lead join --yes"
    IFS=, read -ra us <<< "$urls"
    for url in "${us[@]}"; do fleet="$fleet --url '$url'"; done
    [ -z "$name" ] || fleet="$fleet --name '$name'"
    if [ "$plan" = 1 ]; then
        echo "Without --plan, on the host:"
        if [ -n "$LEAD_HOST_DEVICE" ] && [ "${LEAD_HOST[data_ready]:-}" != yes ]; then
            [ "${LEAD_HOST[data]:-}" = ours ] || echo "  read $LEAD_HOST_DEVICE to its end, and format it (ext4) if every byte is zero"
            echo "  mount $LEAD_HOST_DEVICE for /var/lib/docker/volumes and /etc/smoking-pi, and make Docker wait for it"
        fi
        ! lead_host_installs_package "$version" || echo "  add the apt repository $LEAD_HOST_APT, and install smoking-pi=$version"
        if [ "$returns" = 1 ]; then
            [ -z "$given" ] || echo "  $move"
            echo "  $install"
            echo "  (its fleet is on the data device: none is created or joined)"
        else
            echo "  $install"
            echo "  $fleet$([ "$mode" = --init ] || echo "   (the join string on standard input)")"
        fi
        echo "and from this machine, look at which ports answer. Nothing was changed on the host."
        return 0
    fi

    if lead_host_installs_package "$version"; then
        echo; echo "== Installing smoking-pi $version on $LEAD_HOST_SSH"
        lead_host_package_script | lead_ssh "${LEAD_HOST_SUDO}bash -s -- '$version' '$LEAD_HOST_APT'" || rc=$?
        [ "$rc" = 0 ] || { lead_ssh_failed "$rc" "installing the package"; return 1; }
    fi
    if [ "$returns" = 1 ] && [ -n "$given" ]; then
        # The person said that these addresses lead here, wherever it listens.
        lead_ssh "$move" </dev/null || rc=$?
        [ "$rc" = 0 ] || { lead_ssh_failed "$rc" "smoking-pi fleet lead listen"; return 1; }
    fi
    if [ "$returns" = 1 ]; then echo; echo "== Starting the lead that is on the data device (it pulls the images: some minutes)"
    else echo; echo "== Making it a dedicated lead (it pulls the images: some minutes)"
    fi
    lead_ssh "$install" </dev/null || rc=$?
    [ "$rc" = 0 ] || { lead_ssh_failed "$rc" "smoking-pi install"; return 1; }

    if [ "$returns" = 1 ]; then
        lead_host_returned "$their" || return 1
        step=""
        mode=--init; [ "$LEAD_HOST_ROLE" = active ] || mode=--join
    elif [ "$mode" = --join ] && [ "$(fleet_json_get "${LEAD_HOST[fleet]:-}" lead role):$(fleet_json_get "${LEAD_HOST[fleet]:-}" lead state)" = standby:serving ]; then
        step=""
    elif [ "$mode" = --join ]; then
        echo; echo "== Joining the fleet as a standby lead"
        if [ -z "$js" ]; then
            js="$(fleet_lead_string_read "On the active lead: sudo smoking-pi fleet lead token. Paste its lead join string here (it is not shown): ")"
            fleet_lead_string_check "$js" || return
        fi
        printf '%s\n' "$js" | lead_ssh "$fleet" || rc=$?
        js=""; step="smoking-pi fleet lead join"
    else
        echo; echo "== Creating the fleet"
        lead_ssh "$fleet" </dev/null || rc=$?
        step="smoking-pi fleet init"
    fi
    [ "$rc" = 0 ] || { lead_ssh_failed "$rc" "$step"; return 1; }

    echo
    lead_host_ports "$listen" "$urls" || rc=$?
    [ "$rc" != 1 ] || return 1
    lead_host_next "$mode" "$urls" "$listen"
    return "$rc"
}
