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
# One secret crosses, a lead join string, and only on SSH's standard input.
# Everything else is in the remote command line, where anyone on the host can
# read it: only values checked here against a list of plain characters.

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
lead_ssh() {
    ssh -T -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 \
        -o ForwardAgent=no -o ClearAllForwardings=yes -o ControlPath=none -o LogLevel=ERROR \
        -o StrictHostKeyChecking=accept-new -o "UserKnownHostsFile=\"$LEAD_HOST_KNOWN\"" \
        -- "$LEAD_HOST_SSH" "$1"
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

# Whether the apt repository has smoking-pi $1. Status 2: it did not answer.
lead_host_published() {
    local index
    index="$(curl -fsS --max-time 30 "$LEAD_HOST_APT/Packages")" || return 2
    awk -v want="$1" '/^Package: /{ p = $2 } /^Version: /{ if (p == "smoking-pi" && $2 == want) f = 1 } END { exit !f }' <<< "$index"
}

# What the host is, as "KEY VALUE" lines. It only reads. POSIX sh, since the
# host may be one this command refuses, and in braces: the shell reads all of
# it before it runs any, and nothing in it can swallow the rest.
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
say package "$(dpkg-query -W -f '${db:Status-Status} ${Version}' smoking-pi 2>/dev/null | sed -n 's/^installed //p')"
projects=""
if $as test -f /etc/smoking-pi/env; then
    say env yes
    edition="$($as head -n 1 /etc/smoking-pi/edition 2>/dev/null)"
    say edition "$edition"
    projects="$($as sed -n 's/^COMPOSE_PROJECT_NAME=//p' /etc/smoking-pi/env | tail -n 1 | tr -cd 'a-z0-9_-')"
    projects="${projects:-$edition}"
    role="$($as sed -n 's/^SMOKING_PI_ROLE=//p' /etc/smoking-pi/env | tail -n 1)"
    say role "${role:-all}"
    if [ "$role" = lead ]; then
        case "$(smoking-pi install --help 2>/dev/null)" in *"a dedicated lead already is finished"*) say settles yes ;; esac
        say fleet "$($as smoking-pi fleet status --json 2>/dev/null | tr -d '\n')"
    fi
fi
# What Docker holds of it, by Compose's own label: volume names differ by edition.
if command -v docker >/dev/null 2>&1 || [ -d /var/lib/docker ]; then
    if $as docker version >/dev/null 2>&1; then say docker yes; else say docker no; fi
fi
say traces "$(for p in ${projects:-basic standard pro}; do
    $as docker ps -a --filter "label=com.docker.compose.project=$p" --format '{{.Names}}'
    $as docker volume ls -q --filter "label=com.docker.compose.project=$p"
done 2>/dev/null | tr '\n' ' ')"
} </dev/null
SH
}

# lead_host_read: the facts, into LEAD_HOST. The host's answer is data: only
# the keys known here, printable characters only.
lead_host_read() {
    local out key value
    LEAD_HOST=()
    out="$(lead_host_facts_script | lead_ssh 'sh -s')" || return
    while read -r key value; do
        case "$key" in
            system|system_name|arch|sudo|ram_mb|disk_mb|listening|uplink|addresses|public_v6|tailnet|package|env|edition|role|settles|fleet|docker|traces)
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

# What is installed there. A host that measures, or that holds another
# installation's data, is not made a lead by this command.
lead_host_check_installed() {
    local traces="${LEAD_HOST[traces]:-}" role="${LEAD_HOST[role]:-all}" edition="${LEAD_HOST[edition]:-pro}"
    local installed="${LEAD_HOST[env]:-no}" package="${LEAD_HOST[package]:-of a version not known}"
    if [ "$installed" = yes ] && [ "$edition" != pro ]; then
        lead_host_row no installed "the $edition edition is installed here, and a lead needs Pro: install the lead on another host"
    elif [ "$installed" = yes ] && [ "$role" = lead ]; then
        if [ "${LEAD_HOST[settles]:-}" = yes ]; then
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
            if ipv4_valid "$LEAD_HOST_AT"; then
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
    local listen="$1" version="$2" mode="$3" their="$4" installed=0
    LEAD_HOST_REFUSED=0
    [ "${LEAD_HOST[role]:-}" != lead ] || installed=1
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
    [ "${LEAD_HOST[sudo]:-no}" = no ] || lead_host_check_installed
    lead_host_check_listen "$listen"
    if [ "$installed" = 0 ]; then lead_host_check_version "$version"; else lead_host_check_fleet "$mode" "$their"; fi
    [ "$LEAD_HOST_REFUSED" = 0 ]
}

# The package, on the host: this project's apt repository, and first Docker's
# on Debian 12, which has no Compose v2 of its own (docs/packaging.md).
# Arguments: the version, the repository's URL.
lead_host_package_script() {
    cat <<'SH'
{
set -euo pipefail
version="$1" repo="$2"
export DEBIAN_FRONTEND=noninteractive LC_ALL=C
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
case "$(smoking-pi install --help)" in
    *"--role all|lead"*) ;;
    *) echo "smoking-pi $version cannot install a dedicated lead: give a newer one with --version." >&2; exit 1 ;;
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

# What to do next, by hand: none of it is this command's.
lead_host_next() {
    local mode="$1" urls="$2" listen="$3" run="ssh $LEAD_HOST_SSH ${LEAD_HOST_SUDO:+sudo }smoking-pi" at=""
    echo
    case "$listen" in
        tailscale) at="http://$LEAD_HOST_AT:3000/" ;;
        *) at="ssh -L 3000:localhost:3000 $LEAD_HOST_SSH, then http://localhost:3000/" ;;
    esac
    if [ "$mode" = --init ]; then
        echo "$LEAD_HOST_SSH leads a fleet at $urls, and measures nothing. Next:"
        echo "  $run fleet token --name NAME     a join string for each probe"
    else
        echo "$LEAD_HOST_SSH is a standby lead at $urls, and measures nothing. This command promotes no lead:"
        echo "  $run fleet lead promote          when it is to take over (docs/fleet.md)"
    fi
    echo "  $run passwords --show-secrets    Grafana's password"
    echo "  Grafana: $at"
    [ "$mode" != --init ] || echo "The fleet's root key is on the host. Take it offline (docs/fleet.md, \"The root key\")."
}

fleet_lead_install() {
    local listen="" urls="" name="" version="" mode="" plan=0 arg js="" step known pins rc=0
    # Shared with the functions above, for this command only.
    local LEAD_HOST_SSH="" LEAD_HOST_KNOWN="" LEAD_HOST_SUDO="" LEAD_HOST_AT="" LEAD_HOST_REFUSED=0
    local -A LEAD_HOST=()
    while [ $# -gt 0 ]; do
        case "$1" in
            --listen|--url|--name|--version)
                [ $# -ge 2 ] && [ -n "$2" ] || { echo "$1 needs a value" >&2; return 2; }
                case "$1" in
                    --listen) listen="$2" ;;
                    --url) urls="${urls:+$urls,}$2" ;;
                    --name) name="$2" ;;
                    --version) version="$2" ;;
                esac
                shift 2 ;;
            --init|--join)
                [ -z "$mode" ] || [ "$mode" = "$1" ] || { echo "--init creates a fleet and --join joins one: only one of them." >&2; return 2; }
                mode="$1"; shift ;;
            --plan) plan=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            spfleet*)
                echo "Not as an argument: the lead join string holds a token, and arguments show in 'ps' and the shell's history. Give --join, and paste it when asked or pipe it in." >&2
                return 2 ;;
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
            echo "Usage: smoking-pi fleet lead install USER@HOST --listen WHERE --init | --join [--plan]"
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
    [ -z "$name" ] || fleet_valid name "$name" \
        || { echo "Fleet names: 1 to 64 letters, digits, spaces and . _ - ( ), no quotes or other signs." >&2; return 2; }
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
    # nobody makes one before the host is ready.
    if [ "$mode" = --join ] && [ "$plan" = 0 ] && [ ! -t 0 ]; then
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
    if ! lead_host_check "$listen" "$version" "$mode" "$([ -z "$js" ] || fleet_lead_string_fleet "$js")"; then
        echo "$LEAD_HOST_REFUSED of these must change first. Nothing was changed on the host." >&2
        return 1
    fi
    urls="${urls:-https://$LEAD_HOST_AT:8443}"

    # What runs there, as root. A name is in single quotes: it holds none.
    local install="${LEAD_HOST_SUDO}smoking-pi install --role lead --listen $listen --yes"
    local fleet="${LEAD_HOST_SUDO}smoking-pi fleet init --yes" url us=()
    [ "$mode" = --init ] || fleet="${LEAD_HOST_SUDO}smoking-pi fleet lead join --yes"
    IFS=, read -ra us <<< "$urls"
    for url in "${us[@]}"; do fleet="$fleet --url '$url'"; done
    [ -z "$name" ] || fleet="$fleet --name '$name'"
    # Never the package of a host that is a lead already: `upgrade` there
    # takes a backup and waits for what runs.
    local package=1
    if [ "${LEAD_HOST[role]:-}" = lead ] || [ "${LEAD_HOST[package]:-}" = "$version" ]; then package=0; fi
    if [ "$plan" = 1 ]; then
        echo "Without --plan, on the host:"
        [ "$package" = 0 ] || echo "  add the apt repository $LEAD_HOST_APT, and install smoking-pi=$version"
        echo "  $install"
        echo "  $fleet$([ "$mode" = --init ] || echo "   (the join string on standard input)")"
        echo "and from this machine, look at which ports answer. Nothing was changed on the host."
        return 0
    fi

    if [ "$package" = 1 ]; then
        echo; echo "== Installing smoking-pi $version on $LEAD_HOST_SSH"
        lead_host_package_script | lead_ssh "${LEAD_HOST_SUDO}bash -s -- '$version' '$LEAD_HOST_APT'" || rc=$?
        [ "$rc" = 0 ] || { lead_ssh_failed "$rc" "installing the package"; return 1; }
    fi
    echo; echo "== Making it a dedicated lead (it pulls the images: some minutes)"
    lead_ssh "$install" </dev/null || rc=$?
    [ "$rc" = 0 ] || { lead_ssh_failed "$rc" "smoking-pi install"; return 1; }

    if [ "$mode" = --join ] && [ "$(fleet_json_get "${LEAD_HOST[fleet]:-}" lead role):$(fleet_json_get "${LEAD_HOST[fleet]:-}" lead state)" = standby:serving ]; then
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
