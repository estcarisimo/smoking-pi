# shellcheck shell=bash
# smoking-pi core: the stack itself: Compose, its lock, volumes, profiles, the doctor,
# the address this host answers on.
# Sourced by cli/smoking-pi, never run on its own.

env_locked() {
    # The env file is there, but this user cannot read it. A packaged
    # install keeps it in /etc/smoking-pi, root's and 0750 because it holds
    # the passwords, so without sudo the file cannot even be seen: `-f` and
    # `-e` are false, and every reader here took that for "not installed"
    # (the bare command said to run install; config said every key was
    # unset; dns status said the observer was down). The edition file sits
    # beside it, so the edition is unknown too.
    [ "$(id -u)" != 0 ] || return 1
    [ -r "$ENV_FILE" ] && return 1
    [ -e "$ENV_FILE" ] && return 0
    local dir
    dir="$(dirname "$ENV_FILE")"
    [ -d "$dir" ] && [ ! -x "$dir" ]
}

need_edition() {
    [ -d "$EDITION_DIR" ] || { echo "no edition at $EDITION_DIR" >&2; exit 1; }
}

profiles() {
    # This host's list, as Compose gets it. Everything that reads the setting
    # reads it here, so that no command and Compose disagree about a service.
    profiles_clean "$(env_value COMPOSE_PROFILES)"
}

# Where this host's measurements go (MEASUREMENT_SINK): spool only on a
# light probe that keeps no store (cli/lib/role.sh); influxdb otherwise,
# whatever the file says.
probe_sink() {
    [ "$(host_role)" = probe ] || { echo influxdb; return 0; }
    case "$(env_value MEASUREMENT_SINK)" in
        spool) echo spool ;;
        *) echo influxdb ;;
    esac
}

host_role() {
    # What this installation is for (cli/lib/role.sh): all (the default,
    # and every edition but Pro), lead or probe. Any other value is printed
    # as it is, for `role` to say it is unknown; only `lead` and `probe`
    # change the stack.
    [ "$SMOKING_PI_EDITION" = pro ] || { echo all; return 0; }
    local r; r="$(env_value SMOKING_PI_ROLE)"
    echo "${r:-all}"
}

STACK_LOCKED=0

stack_lock() {
    # One command at a time may change the containers. Two `compose up`s on
    # one project race each other's recreates: Compose replaces a container
    # by creating "<old id>_<name>", stopping and removing the old one, then
    # renaming -- two runs that saw the same old container pick the same
    # temporary name, and the second is refused ("Conflict. The container
    # name "/<id>_pro-influxdb-1" is already in use"), or finds the old one
    # already being removed. Both v2.13.2 and v2.13.7 upgrades on the
    # reference Pi hit it: a second session's `upgrade` or `config set` was
    # running at the same time. Held on the edition directory (readable by
    # the root of a package install and the user of a clone alike, nothing
    # to create or leave behind) until this command exits. No flock (macOS):
    # no lock, as before.
    [ "$STACK_LOCKED" = 1 ] && return 0
    command -v flock >/dev/null 2>&1 || return 0
    exec 9<"$EDITION_DIR"
    if ! flock -n 9; then
        echo "Another smoking-pi command is changing this stack; waiting for it to finish." >&2
        flock 9
    fi
    STACK_LOCKED=1
}

compose() {
    need_edition
    case "${1:-}" in
        up|down|create|start|stop|restart|rm|kill) stack_lock ;;
    esac
    case "${1:-}" in
        up|start|restart)
            tunnel_checked_or_off || return
            # (Not at the connector's own start: `enable` has looked at Grafana.)
            if [ -z "${TUNNEL_STARTS:-}" ] && tunnel_sso_apply && [ "$TUNNEL_SSO_RC" = 2 ]; then
                # Without Grafana, which `restart` would start as it was made.
                # And when Docker does not remove a container that `up` replaces,
                # Compose starts none of the others (seen with 5.8.1).
                local -a kept=()
                compose_but_grafana "$@" || return
                if [ "${#kept[@]}" = 0 ]; then return 0; fi
                set -- "$1" "${kept[@]}"
            fi ;;
    esac
    # The connector publishes Grafana, so only the command that checks the
    # name for a login first starts it by name (cli/lib/tunnel.sh). Compose
    # starts a stopped container by name with its profile off.
    local arg
    case "${1:-}" in
        # (Not `run`: its later arguments are the container's, and no command
        # here runs this service.)
        up|start|restart)
            for arg in "${@:2}"; do
                if [ "$arg" = cloudflared ] && [ -z "${TUNNEL_STARTS:-}" ] && ! profile_on tunnel; then
                    echo "cloudflared is started with $(cli_name) tunnel enable, which checks that the public name asks for a login. Nothing was started." >&2
                    return 2
                fi
            done ;;
    esac
    if [ "${1:-}" = up ]; then compose_up "${@:2}" || return
    else compose_exec "$@" || return
    fi
    # Compose leaves a container whose profile is off, and this one publishes.
    if [ "${1:-}" = down ] && edition_has_profile tunnel; then
        # (No Grafana is there now, and none has to be.)
        TUNNEL_SSO_RC=0; TUNNEL_SSO_DOWN=0
        profile_on tunnel || tunnel_remove
    fi
}

# For compose(), the arguments $2... of command $1 without Grafana, in `kept`: the
# other services by name when none is named, and nothing when only Grafana is.
compose_but_grafana() {
    local services arg grafana=0 others=0
    services="$(compose_exec config --services)" || return
    for arg in "${@:2}"; do
        if [ "$arg" = grafana ]; then grafana=1; continue; fi
        if grep -qxF -- "$arg" <<<"$services"; then others=1; fi
        kept+=("$arg")
    done
    if [ "$grafana" = 0 ] && [ "$others" = 1 ]; then return 0; fi
    echo "Grafana is left out of this start, for the reason above." >&2
    if [ "$others" = 1 ]; then return 0; fi
    if [ "$grafana" = 1 ]; then kept=(); return 0; fi
    mapfile -t -O "${#kept[@]}" kept < <(grep -vx grafana <<<"$services")
}

# Where `fleet lead install --data-device` mounts a lead's data device
# (cli/lib/leadhost.sh); on any other host there is nothing. Overridable for
# the tests.
HOST_DATA="${SMOKING_PI_HOST_DATA:-/var/lib/smoking-pi-data}"

data_release_record() {
    # The newest release whose services ran on the data device, written on the
    # device before they run, spelled as its package (X.Y.Z~rc.N): the install
    # on a new server refuses an older one. SMOKING_PI_VERSION, the images'
    # tag, can be a pin that differs from the package.
    [ -d "$HOST_DATA/etc" ] || return 0
    local file="$HOST_DATA/release" kept="" mine
    [ ! -f "$file" ] || kept="$(head -n 1 "$file")"
    mine="${SMOKING_PI_VERSION:-}"
    [[ "$mine" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-rc\.[0-9]+)?$ ]] || mine="$(installed_version)"
    mine="${mine/-rc./\~rc.}"
    [ "$mine" != "$kept" ] || return 0
    [ "$(printf '%s\n' "$kept" "$mine" | sort -V | tail -n 1)" = "$mine" ] || return 0
    printf '%s\n' "$mine" > "$file.new" && mv "$file.new" "$file"
}

compose_exec() {
    case "${1:-}" in
        up|run) data_release_record || echo "warning: the release that runs now could not be recorded on the data device ($HOST_DATA/release)" >&2 ;;
    esac
    local p; p="$(profiles)"
    # ROLE_KEPT=1: the services this host's role leaves out are rendered
    # too, by the profile their overlay gives them -- for the volumes they
    # kept (`backup`, `restore`, `purge`: volumes() below), never to start
    # one.
    if [ "${ROLE_KEPT:-0}" = 1 ]; then
        case "$(host_role)" in
            lead|probe) p="${p:+$p,}role-$(host_role)-excluded" ;;
        esac
    fi
    local extra=(--env-file "$ENV_FILE" -f docker-compose.yml)
    if [ "$SMOKING_PI_EDITION" = pro ] && [[ "$p" == *clickhouse* ]]; then
        extra+=(-f docker-compose.clickhouse.yml)
    fi
    # A dedicated lead (SMOKING_PI_ROLE=lead, `smoking-pi role`) measures
    # nothing: the overlay leaves every measuring service out of this host.
    # With the role `all` (the default) the file is not read, so the stack
    # renders exactly as before roles existed. Before the Fleet views'
    # overlay, which a lead always has on InfluxDB.
    if [ "$(host_role)" = lead ] && [ -f "$EDITION_DIR/docker-compose.role-lead.yml" ]; then
        extra+=(-f docker-compose.role-lead.yml)
    fi
    # A light probe (SMOKING_PI_ROLE=probe) shows nothing of its own: the
    # overlay leaves Grafana, the MCP server and inference out of this host
    # and points the alerter's and the web admin's links at the lead. Read
    # only with that role, like the lead's.
    if [ "$(host_role)" = probe ] && [ -f "$EDITION_DIR/docker-compose.role-probe.yml" ]; then
        extra+=(-f docker-compose.role-probe.yml)
    fi
    # A fleet lead's Grafana shows the Fleet folder (docs/fleet.md, "Seeing
    # the fleet"); without the fleet-lead profile the file is not read, so a
    # standalone install or a node renders exactly as before. A ClickHouse
    # lead has no store, so no folder: no overlay, and Grafana is left alone.
    if [ "$SMOKING_PI_EDITION" = pro ] && [[ ",$p," == *,fleet-lead,* ]] \
            && [[ ",$p," != *,clickhouse,* ]] \
            && [ -f "$EDITION_DIR/docker-compose.fleet-lead.yml" ]; then
        extra+=(-f docker-compose.fleet-lead.yml)
    fi
    # Grafana signs in whoever Cloudflare Access let through (cli/lib/tunnel.sh).
    if [ -n "$(tunnel_sso_wanted)" ]; then extra+=(-f docker-compose.access-login.yml); fi
    # Every port bound to one address (SMOKING_PI_LISTEN_ADDRESS, `fleet
    # lead listen`): each is published on loopback too, where the
    # host-network services, this command and the doctor reach InfluxDB,
    # Grafana and ClickHouse. Unset, the file is not read.
    if [ -n "$(listen_address)" ] && [ -f "$EDITION_DIR/docker-compose.listen.yml" ]; then
        extra+=(-f docker-compose.listen.yml)
    fi
    # Packaged mode: no source bind-mounts (docs/packaging.md, "Packaged
    # mode"). Last, so its !override wins over the ClickHouse overlay.
    if [ "${SMOKING_PI_PACKAGED:-0}" = 1 ] && [ -f "$EDITION_DIR/docker-compose.packaged.yml" ]; then
        extra+=(-f docker-compose.packaged.yml)
    fi
    # A light probe with no store (MEASUREMENT_SINK=spool, `role probe
    # --no-store`): no InfluxDB or alerter here, the writers spool and the
    # agent ships. Only on a light probe, and after packaged mode: that
    # file replaces SmokePing's volumes whole (!override), which dropped
    # the spool from it on every packaged install.
    if [ "$(host_role)" = probe ] && [ "$(probe_sink)" = spool ] \
            && [ -f "$EDITION_DIR/docker-compose.role-probe-no-store.yml" ]; then
        extra+=(-f docker-compose.role-probe-no-store.yml)
    fi
    if [[ ",$p," == *",*,"* ]]; then
        local file files=()
        for file in "${extra[@]:2}"; do [ "$file" = -f ] || files+=("$EDITION_DIR/$file"); done
        p="$(profiles_expanded "$p" "${files[@]}")"
    fi
    # Compose takes a variable of the shell before the env file's, and the tunnel
    # is checked, and Grafana compared, with the env file's.
    # 9<&-: the lock is this command's, not something a child could keep.
    ( cd "$EDITION_DIR" && unset CLOUDFLARE_TUNNEL_TOKEN CLOUDFLARE_ACCESS_TEAM CLOUDFLARE_ACCESS_AUD && COMPOSE_PROFILES="$p" docker compose "${extra[@]}" "$@" 9<&- )
}

# The host's /etc, overridable so the tests never touch the real one.
HOST_ETC="${SMOKING_PI_HOST_ETC:-/etc}"
# A Raspberry Pi's serial number; other machines have no such file.
HOST_SERIAL="${SMOKING_PI_HOST_SERIAL:-/proc/device-tree/serial-number}"
# macOS has ioreg here, and not every PATH does.
HOST_SBIN="${SMOKING_PI_HOST_SBIN:-/usr/sbin}"

host_ready() {
    # What the stack bind-mounts from the host's /etc must be there as a
    # file: Docker creates a missing bind source as an empty DIRECTORY, and
    # every container that has the file in its image then fails to start
    # ("not a directory"). Up to v2.62.0 the Pro compose file mounted
    # /etc/timezone, which Ubuntu 26.04 no longer ships: the first install
    # there started three services of fourteen and left /etc/timezone an
    # empty directory. The mount is gone (TZ and /etc/localtime carry the
    # zone); that directory is removed here -- only when it is a real,
    # empty directory, which no package ever puts at that path (Debian's is
    # a one-line file) and rmdir cannot lose anything from -- so a re-run
    # works without anyone deleting it by hand, and the host's own tools
    # that read /etc/timezone stop failing on it.
    local tzpath="$HOST_ETC/timezone"
    if [ -d "$tzpath" ] && [ ! -L "$tzpath" ] && [ -z "$(ls -A "$tzpath" 2>/dev/null)" ]; then
        if rmdir "$tzpath" 2>/dev/null; then
            echo "Removed $tzpath: an empty directory Docker made for an older Smoking Pi's mount (the zone is in /etc/localtime)."
        elif [ -t 2 ]; then
            # Said to a person only: harmless to the stack, so not a line in
            # the boot unit's journal at every start.
            echo "note: $tzpath is an empty directory an older Smoking Pi's Docker mount left; it is harmless to the stack. To remove it: sudo rmdir $tzpath" >&2
        fi
    fi
    # /etc/localtime is still mounted: it is how every container keeps the
    # host's local time. Missing, Docker would make it a directory too.
    # -e follows the link: a link to no zone file counts as missing, which
    # is what Docker would see too.
    if [ ! -e "$HOST_ETC/localtime" ]; then
        if [ -L "$HOST_ETC/localtime" ]; then
            echo "$HOST_ETC/localtime points to $(readlink "$HOST_ETC/localtime"), which does not exist: the containers" >&2
            echo "take the local time from it, and Docker would create it as a directory. Set the time zone" >&2
            echo "first, then run this again:" >&2
            echo "  sudo timedatectl set-timezone UTC   (or your zone: timedatectl list-timezones)" >&2
            return 1
        fi
        echo "$HOST_ETC/localtime is missing: the containers take the local time from it, and Docker would" >&2
        echo "create it as a directory. Set the time zone first, then run this again:" >&2
        echo "  sudo timedatectl set-timezone UTC   (or your zone: timedatectl list-timezones)" >&2
        return 1
    fi
}

# --- where the published ports listen (SMOKING_PI_LISTEN_ADDRESS) -----------
#
# Pro publishes InfluxDB, Grafana, the web admin and the fleet lead on every
# address of the host unless SMOKING_PI_LISTEN_ADDRESS names one
# (`fleet lead listen`, cli/lib/fleet.sh; docs/fleet.md, "A lead outside your
# home"). A port bound to an address the host does not hold cannot be
# published: Docker refuses to start that container ("cannot assign
# requested address"). At boot that is the usual case for a tailnet
# address: Docker starts before Tailscale has its address, so the
# containers it restores fail, and its restart policy never tries again.
# `up` -- what the smoking-pi unit runs at every boot -- waits for the
# address first (listen_ready), then starts them.

ipv4_valid() {
    # A dotted IPv4 address, four numbers 0-255, no leading zeros (Docker
    # and Compose read "010" as something else, or refuse it).
    local IFS=. n parts
    [[ "$1" =~ ^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$ ]] || return 1
    read -ra parts <<< "$1"
    for n in "${parts[@]}"; do
        [ "$n" -le 255 ] || return 1
        [ "$n" = 0 ] || [ "${n:0:1}" != 0 ] || return 1
    done
}

uplink_v4() {
    # The source address of the IPv4 default route: what this host's
    # uplink holds. `ip route get` is a lookup in the routing table; it
    # sends nothing. Empty when there is no route or no `ip`.
    ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1 || true
}

v4_is_public() {
    # Not public: private, CGNAT (Tailscale's 100.64.0.0/10 among them),
    # link-local, loopback, "this network", IETF protocol assignments,
    # benchmarking, multicast and reserved (doctor/live_checks.py
    # NOT_PUBLIC_V4, the same list).
    case "$1" in
        ""|0.*|10.*|127.*|169.254.*|192.168.*|192.0.0.*|198.1[89].*) return 1 ;;
        172.1[6-9].*|172.2[0-9].*|172.3[01].*) return 1 ;;
        100.6[4-9].*|100.[7-9][0-9].*|100.1[01][0-9].*|100.12[0-7].*) return 1 ;;
        22[4-9].*|2[3-4][0-9].*|25[0-5].*) return 1 ;;
    esac
    return 0
}

public_uplink_v4() {
    # The uplink's address when it is public, else nothing.
    local a
    a="$(uplink_v4)"
    if v4_is_public "$a"; then echo "$a"; fi
    return 0
}

listen_address() {
    # The address every published port listens on, or nothing (every
    # address). Pro only: the other editions do not read it. The fleet
    # lead's port can have its own: lead_listen_address.
    [ "$SMOKING_PI_EDITION" = pro ] || return 0
    env_value SMOKING_PI_LISTEN_ADDRESS
}

lead_listen_address() {
    # The address the fleet lead's port listens on, or nothing (every
    # address): its own (FLEET_LEAD_LISTEN_ADDRESS, `fleet lead listen
    # public`), else the general one, as docker-compose.yml resolves it.
    [ "$SMOKING_PI_EDITION" = pro ] || return 0
    env_value FLEET_LEAD_LISTEN_ADDRESS | grep . || listen_address
}

listen_addresses() {
    # Every address ports are published on, but for loopback, which is
    # always there.
    { listen_address; lead_listen_address; } | sort -u | grep -Ev '^$|^127\.' | paste -sd' ' - || true
}

listen_missing() {
    # Those this host does not hold now.
    local a out=""
    for a in $(listen_addresses); do
        host_has_v4 "$a" || out="${out:+$out }$a"
    done
    echo "$out"
}

host_has_v4() {
    # Whether this host holds IPv4 address $1 on an interface now
    # (`ip -4 -o addr show`: "2: eth0    inet 192.168.1.10/24 ...").
    # No `ip`, or no answer: no.
    local listed
    listed="$(ip -4 -o addr show 2>/dev/null)" || return 1
    grep -qF " inet $1/" <<< "$listed"
}

listen_on_lan() {
    # Whether the published ports answer on a LAN interface: no listen
    # address, or one that no VPN, bridge or loopback holds (the mdns
    # responder's VIRTUAL_PREFIXES, shared/modules/mdns/net.py).
    local a dev listed
    a="$(listen_address)"
    [ -n "$a" ] || return 0
    listed="$(ip -4 -o addr show 2>/dev/null)" || return 1
    dev="$(awk -v a="$a" '{ split($4, p, "/") } p[1] == a { print $2; exit }' <<< "$listed")"
    case "$dev" in
        ""|lo|docker*|br-*|veth*|tailscale*|tun*|tap*|wg*|virbr*|zt*|cni*|flannel*|podman*) return 1 ;;
    esac
}

listen_ready() {
    # Before `compose up`: the listen addresses are on this host, or this
    # command waited for them. Off a terminal (the unit at boot, a script)
    # it waits up to SMOKING_PI_LISTEN_WAIT seconds (300 by default; a
    # tailnet address comes a few seconds after tailscaled starts); on a
    # terminal it does not wait, since a person is told at once. Either
    # way it then goes on: what does not publish ports (measurement,
    # mDNS) still starts, and Compose says which containers could not.
    # Never fails `up` by itself.
    local addr waited=0 wait
    addr="$(listen_missing)"
    [ -n "$addr" ] || return 0
    # No `ip` to ask: waiting would only delay; Compose says what it can bind.
    if ! command -v ip >/dev/null 2>&1; then
        echo "Warning: no ip command here to tell whether this host holds $addr ($(cli_name) fleet lead listen); starting without waiting." >&2
        return 0
    fi
    wait="${SMOKING_PI_LISTEN_WAIT:-300}"
    [[ "$wait" =~ ^[0-9]+$ ]] || wait=300
    [ -t 0 ] && wait=0
    if [ "$wait" -gt 0 ]; then
        echo "Waiting up to ${wait}s for $addr, where published ports listen ($(cli_name) fleet lead listen), to appear on this host." >&2
        while [ "$waited" -lt "$wait" ]; do
            sleep 2; waited=$((waited + 2))
            if [ -z "$(listen_missing)" ]; then
                echo "$addr is up (after ${waited}s); starting." >&2
                return 0
            fi
        done
    fi
    echo "Warning: $addr is not an address of this host$([ "$waited" -gt 0 ] && echo " after ${waited}s"): the services that publish ports on it (Grafana, InfluxDB, the web admin, the fleet lead) cannot start until it is. If it is the tailnet address, is Tailscale up ('tailscale ip -4')? To listen on another address: $(cli_name) fleet lead listen tailscale | public | ADDRESS | all" >&2
    return 0
}

listen_unbound() {
    # The services whose container Docker left unable to publish on the
    # listen address. At boot or on a Docker restart, Docker restores each
    # container before Tailscale has its address: a container bound to it
    # fails ("cannot assign requested address") and is never retried. Worse,
    # starting that same container again later (`compose up`, `docker
    # start`, `docker restart`) gives a container that runs with no port and
    # no network at all, healthy to Docker, reachable by nobody (seen on
    # Docker 29.1.3 and reproduced in isolation). Only a recreated container
    # publishes again. So: exited with that error, or running with ports
    # configured and no network; and only a service this stack runs now (a
    # leftover container of a profile turned off is left alone). Unset
    # address: nothing (it cannot happen, and no call is made).
    [ -n "$(lead_listen_address)" ] || return 0
    local proj ids
    proj="$(project)" || proj=""
    [ -n "$proj" ] || return 0
    ids="$(docker ps -aq --filter "label=com.docker.compose.project=$proj" 2>/dev/null)" || return 0
    [ -n "$ids" ] || return 0
    local active
    active=" $(compose_exec config --services 2>/dev/null | paste -sd' ' -) "
    # State.Error last and matched on the whole line: it is free text.
    # shellcheck disable=SC2086
    docker inspect --format '{{index .Config.Labels "com.docker.compose.service"}}|{{.State.Running}}|{{len .HostConfig.PortBindings}}|{{len .NetworkSettings.Networks}}|{{.State.Error}}' \
        $ids 2>/dev/null | awk -F'|' -v active="$active" '
        index(active, " " $1 " ") == 0 { next }
        $3 > 0 && $2 == "false" && $0 ~ /cannot assign requested address/ { print $1; next }
        $3 > 0 && $2 == "true" && $4 == 0 { print $1 }' | sort -u | paste -sd' ' -
}
compose_up() {
    host_ready || return 1
    listen_ready
    # Naming a service on `up` starts it even when its profile is off, and
    # a role's overlay removes services by profile: so a dedicated lead or
    # a light probe refuses to name one, whichever command asks
    # (cli/lib/role.sh).
    local excluded; excluded="$(role_excluded_services)"
    if [ -n "$excluded" ]; then
        local arg
        for arg in "$@"; do
            case " $excluded " in
                *" $arg "*)
                    if [ "$(host_role)" = lead ]; then
                        echo "$arg does not run on a dedicated lead: this host measures nothing ($(cli_name) role). Nothing was started." >&2
                    else
                        echo "$arg does not run on a light probe: this host shows nothing of its own, its lead does ($(cli_name) role). Nothing was started." >&2
                    fi
                    return 2 ;;
            esac
        done
    fi
    # Containers Docker could not bind to the listen address before it
    # appeared (listen_unbound) are recreated first: starting them again,
    # which is all `compose up` would do, leaves them without ports.
    # Never a service this host's role leaves out: naming it would start it.
    # Only for a plain `up` (-d, --remove-orphans), and only the services it
    # names when it names some: `up --no-start` or `up grafana` must not
    # recreate the rest. And only once the address is here: recreating
    # before would fail to bind again.
    local unbound="" svc arg plain=1 named=""
    for arg in "$@"; do
        case "$arg" in
            -d|--detach|--remove-orphans) ;;
            -*) plain=0 ;;
            *) named="$named $arg " ;;
        esac
    done
    if [ "$plain" = 1 ]; then
        for svc in $(listen_unbound); do
            case " $excluded " in *" $svc "*) continue ;; esac
            if [ -n "$named" ]; then
                case "$named" in *" $svc "*) ;; *) continue ;; esac
            fi
            unbound="${unbound:+$unbound }$svc"
        done
    fi
    if [ -n "$unbound" ]; then
        local addr; addr="$(listen_missing)"
        # (No `ip` to ask: try; Compose says if it cannot bind.)
        if ! command -v ip >/dev/null 2>&1 || [ -z "$addr" ]; then
            echo "Recreating $unbound: Docker started them before $(listen_addresses) was on this host, and only a new container publishes its ports there." >&2
            # shellcheck disable=SC2086
            compose_exec up -d --no-deps --force-recreate $unbound \
                || echo "Warning: recreating $unbound failed; Compose said why above. $(cli_name) doctor --live says what still listens nowhere." >&2
        else
            echo "Not recreating $unbound yet: $addr is not on this host, so they could not bind now either. Once it is: $(cli_name) up" >&2
        fi
    fi
    # `compose up`, then put right what an interrupted or raced recreate
    # left behind (repair_temp_names). The lock keeps two smoking-pi
    # commands apart; a `docker compose` typed by hand is not under it. When
    # `up` fails while a container of the project carries a temporary name,
    # that is such a race: wait for the other run, repair, try once more.
    local st=0
    compose_exec up "$@" || st=$?
    if [ "$st" -ne 0 ] && [ -n "$(temp_named)" ]; then
        echo "Compose failed while a container was being recreated: another Compose run was changing this stack at the same time. Waiting for it, then trying once more." >&2
        for _ in $(seq 30); do
            [ -n "$(temp_named)" ] || break
            sleep 2
        done
        repair_temp_names
        st=0
        compose_exec up "$@" || st=$?
    fi
    repair_temp_names
    return "$st"
}

project_containers() {
    # "name state" per container of the project, stopped ones included.
    local proj
    proj="$(project)" || proj=""
    [ -n "$proj" ] || return 0
    docker ps -a --filter "label=com.docker.compose.project=$proj" \
        --format '{{.Names}} {{.State}}' 2>/dev/null || true
}

temp_named() {
    # Containers under Compose's temporary recreate name, "<12 hex>_<name>".
    project_containers | grep -E '^[0-9a-f]{12}_' || true
}

repair_temp_names() {
    # A recreate that did not reach its rename leaves the new container as
    # "<old id>_<name>". Compose does not fix it later -- the next `up` says
    # "Running" -- and everything that finds a container by name (docker
    # exec pro-postgres-1, the doctor) misses it. Reproduced with two
    # concurrent `up`s on Compose v2.38.2: both replaced services stayed
    # under their temporary names. Rename it when its name is free; remove
    # it when it never started and the name is taken (the service runs under
    # its name; the next `up` recreates it if it is out of date); anything
    # else is for a person to decide.
    local listed name state final
    listed="$(project_containers)"
    [ -n "$listed" ] || return 0
    while read -r name state; do
        [[ "$name" =~ ^[0-9a-f]{12}_(.+)$ ]] || continue
        final="${BASH_REMATCH[1]}"
        if ! awk -v n="$final" '$1 == n {f=1} END {exit !f}' <<<"$listed"; then
            if docker rename "$name" "$final" >/dev/null; then
                echo "Renamed $name to $final (a Compose recreate had stopped before its last step)."
            else
                echo "warning: could not rename $name to $final (docker ps -a)" >&2
            fi
        elif [ "$state" = created ]; then
            if docker rm "$name" >/dev/null; then
                echo "Removed $name, a recreate's copy that never started ($final is the service's container)."
            else
                echo "warning: could not remove $name (docker ps -a)" >&2
            fi
        else
            echo "warning: $name ($state) and $final both exist, left by an interrupted Compose recreate. Keep one: docker rm -f <the other>, then smoking-pi up" >&2
        fi
    done <<<"$listed"
}

project_assumed() {
    # Without asking Compose, which needs an env file that renders.
    local proj="${COMPOSE_PROJECT_NAME:-$(env_value COMPOSE_PROJECT_NAME)}"
    echo "${proj:-$SMOKING_PI_EDITION}"
}

project() {
    # The Compose project name decides the volume names (pro_postgres-data)
    # and the labels; ask Compose rather than assume the directory name, so
    # a COMPOSE_PROJECT_NAME in the env file is honored.
    compose config --format json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])'
}

volumes() {
    # With --kept / --kept-all, also the spool of a probe with no store
    # (`role probe --no-store`). The fleet agent mounts it on any fleet
    # host, but a host whose fleet agent is off mounts it nowhere, and what
    # it may still hold must not be left behind by `purge`, nor out of a
    # `backup`. Listed when it exists (always with --kept-all).
    case "${1:-}" in
        --kept|--kept-all)
            local listed proj
            listed="$(volumes_listed "$1")" || return
            [ -z "$listed" ] || echo "$listed"
            grep -q '^spool ' <<<"$listed" && return 0
            proj="$(project 2>/dev/null)" || proj=""
            [ -n "$proj" ] || return 0
            if [ "$1" = --kept-all ] || docker volume inspect "${proj}_spool" >/dev/null 2>&1; then
                echo "spool ${proj}_spool"
            fi
            return 0 ;;
    esac
    volumes_listed "$@"
}

volumes_listed() {
    # --kept: also the volumes of the services this host's role leaves out
    # (a dedicated lead's SmokePing and PostgreSQL, a light probe's
    # Grafana), when they exist: what `backup` copies and `purge` deletes,
    # so a backup taken under a role keeps what `role all` brings back.
    # --kept-all: the same, existing or not (`restore`: a backup's Grafana
    # goes into its volume even on a probe that never had one).
    local kept=0
    case "${1:-}" in --kept) kept=1 ;; --kept-all) kept=2 ;; esac
    if [ "$kept" != 0 ] && [ -n "$(role_excluded_services)" ]; then
        local key name active err
        active="$(volumes)"
        while read -r key name; do
            [ -n "$key" ] || continue
            if grep -qx "$key $name" <<<"$active" || [ "$kept" = 2 ]; then
                echo "$key $name"
            elif err="$(docker volume inspect "$name" 2>&1 >/dev/null)"; then
                echo "$key $name"
            elif ! grep -qi "no such volume" <<<"$err"; then
                # Not "absent": Docker did not answer. Say so rather than
                # leave a kept volume out of a backup without a word.
                echo "Could not tell whether $name exists (Docker: ${err:-no answer}); it is left out." >&2
            fi
        done < <(ROLE_KEPT=1 volumes)
        return 0
    fi
    # The volumes the ACTIVE services mount, by their Docker names -- the
    # set `backup` copies and `purge` deletes. Not "every volume with this
    # project's label": the base file declares the ClickHouse volumes with
    # fixed names whether or not that profile is on, and the first offline
    # backup on the reference Pi spent ten minutes of downtime tarring a
    # 5.9 GB leftover from a ClickHouse trial that no running service used.
    #
    # Prints "key name" per line: the Compose key (postgres-data) and the
    # Docker name it resolves to here (pro_postgres-data, or the fixed
    # `name:` -- Basic's and Standard's volumes all have one). backup files
    # tarballs by KEY and restore resolves the name from the config it is
    # restoring INTO, so a backup moves between project names and editions'
    # fixed names without guessing from a string.
    compose config --format json 2>/dev/null | python3 -c '
import json, sys
cfg = json.load(sys.stdin)
decl = cfg.get("volumes") or {}
seen = {}
for svc in (cfg.get("services") or {}).values():
    for v in svc.get("volumes") or []:
        if v.get("type") != "volume":
            continue
        key = v["source"]
        seen.setdefault(key, (decl.get(key) or {}).get("name") or cfg["name"] + "_" + key)
for key, name in seen.items():
    print(key, name)'
}

volume_names() { volumes "$@" | cut -d" " -f2; }


volume_sizes() {
    # One `docker system df -v` for all of them: a person deciding whether
    # to stop the stack should see "5.9 GB" before, not after.
    local df; df="$(docker system df -v 2>/dev/null)"
    local v
    for v in "$@"; do
        echo "  $v  $(echo "$df" | awk -v n="$v" '$1 == n {print $NF}')"
    done
}

config_dir() { echo "${SMOKING_PI_CONFIG_DIR:-$EDITION_DIR/config-manager/config}"; }
output_dir() { echo "${SMOKING_PI_OUTPUT_DIR:-$EDITION_DIR/config-manager/output}"; }

has_service() {
    # Whether the edition defines the service at all (postgres: Standard and
    # Pro, not Basic), profiles included. Not `compose ... | grep -q`: under
    # pipefail, grep leaving at the first match can make Compose fail on the
    # closed pipe (postgres is listed first), and the answer was "no" one
    # time in five -- `backup` then skipped its database dump in silence.
    grep -qx "$1" <(compose config --services 2>/dev/null)
}

remove_disabled() {
    # `up --remove-orphans` removes containers of services the compose files
    # no longer define. A service that IS defined but whose profile is off
    # is not an orphan to Compose, so its container keeps running on
    # whatever image it had: on the reference Pi, ai-insights stayed on :dev
    # for days after an upgrade moved everything else to 2.13.0-rc.3,
    # because the `ai` profile was off. Stop and remove the project's
    # containers whose service is not enabled now. Volumes are kept.
    local proj enabled
    proj="$(project)" || proj=""
    # Nothing to compare against is not "nothing is enabled": an empty list
    # here would remove the whole stack.
    enabled="$(compose config --services 2>/dev/null)" || enabled=""
    if [ -z "$proj" ] || [ -z "$enabled" ]; then
        echo "warning: Compose could not list the enabled services; containers of disabled profiles were not checked" >&2
        return 0
    fi
    local listed svc name stale=()
    if ! listed="$(docker ps -a --filter "label=com.docker.compose.project=$proj" \
                       --format '{{.Label "com.docker.compose.service"}} {{.Names}}' 2>/dev/null)"; then
        echo "warning: docker could not list the $proj containers; containers of disabled profiles were not checked" >&2
        return 0
    fi
    while read -r svc name; do
        [ -n "$name" ] || continue
        # A `compose run` one-off of an enabled service carries its label: kept.
        grep -Fqx "$svc" <<<"$enabled" || stale+=("$name")
    done <<<"$listed"
    [ "${#stale[@]}" -gt 0 ] || return 0
    echo "Removing containers of services no enabled profile runs: ${stale[*]}"
    docker stop "${stale[@]}" >/dev/null || true
    docker rm "${stale[@]}" >/dev/null || echo "warning: could not remove ${stale[*]} (docker ps -a)" >&2
}

confirm_typed() {
    # A destructive step asks for the project name, not y/n: typing "pro"
    # is a decision, Enter on a default is a reflex.
    local expected="$1" answer
    read -r -p "Type '$expected' to continue, anything else to abort: " answer || answer=""
    [ "$answer" = "$expected" ] || { echo "aborted."; exit 1; }
}

run_doctor() {
    # The doctor needs PyYAML: the package depends on python3-yaml; a clone
    # may have `uv sync`ed a venv in the module instead. Either works.
    local py=python3
    [ -x "$SMOKING_PI_HOME/shared/modules/doctor/.venv/bin/python" ] && py="$SMOKING_PI_HOME/shared/modules/doctor/.venv/bin/python"
    if [ -d "$SMOKING_PI_HOME/shared/modules/doctor" ] && "$py" -c 'import yaml' 2>/dev/null; then
        # No bytecode: under sudo it would be root's __pycache__ inside the
        # package's /opt tree, which dpkg does not own and never removes.
        # SMOKING_PI_CLI_DIR: a package install has no cli/ under the home;
        # the doctor reads the watchdog's writes from the command's lib/.
        # SMOKING_PI_ROLE: on a dedicated lead the live checks excuse what
        # is absent by design (no SmokePing, no config API, no PostgreSQL).
        # SMOKING_PI_COMPOSE_PROJECT: the live checks find this stack's
        # containers by service AND project, never another project's
        # service of the same name. Empty when Compose cannot say: then by
        # service alone.
        local proj=""
        [[ " $* " != *" --live "* ]] || proj="$(project 2>/dev/null)" || proj=""
        ( cd "$SMOKING_PI_HOME" && PYTHONDONTWRITEBYTECODE=1 SMOKING_PI_ROLE="$(host_role)" SMOKING_PI_CLI_DIR="$CLI_DIR" SMOKING_PI_COMPOSE_PROJECT="$proj" PYTHONPATH="$SMOKING_PI_HOME/shared/modules/doctor${PYTHONPATH:+:$PYTHONPATH}" "$py" -m doctor --repo-root . "$@" )
    else
        echo "(doctor skipped: PyYAML not installed -- apt install python3-yaml)"
    fi
}

env_value() {
    # One key from the env file, quotes stripped; empty when absent.
    [ -f "$ENV_FILE" ] && sed -n "s/^$1=//p" "$ENV_FILE" | tail -1 | tr -d "\"'" || true
}

ssh_client() {
    # The address of the computer this session is typed from, when it is
    # an SSH session. SSH_CONNECTION is the direct answer, but `sudo`
    # drops it (env_reset), and `sudo smoking-pi install` is the packaged
    # way in; `who -m` reads the terminal's utmp entry, which sudo keeps.
    local c=""
    if [ -n "${SSH_CONNECTION:-}" ]; then
        c="${SSH_CONNECTION%% *}"
    else
        c="$(who -m 2>/dev/null | sed -n 's/.*(\(.*\)).*/\1/p' | head -1)"
        # A local X/Wayland session reports its display (":0"), not a host.
        case "$c" in :*|"") c="" ;; esac
    fi
    echo "$c"
}

host_address() {
    # The address to print in a URL, in order of how sure we are that it
    # reaches this machine from where the person is sitting:
    #  1. Over SSH: the address their client connected to, proven to work
    #     from that computer a moment ago -- or, under sudo, the source
    #     address this machine uses to reach that client, which is the
    #     same interface seen from the other side.
    #  2. The source address of the default route: what the LAN sees.
    #  3. localhost: nothing better is known.
    # Not `hostname -I | awk '{print $1}'` (show-passwords.sh's choice):
    # that is whichever interface the kernel listed first, and on a Pi
    # running Docker and Tailscale it can be a bridge or the tailnet.
    # `ip route get` is a lookup in the routing table; it sends nothing.
    local a="" client
    # The published ports listen on one address only (`fleet lead
    # listen`): it is the only one a URL can name. The lead's own port may
    # have another: lead_host_address.
    a="$(listen_address)"
    if [ -n "$a" ]; then echo "$a"; return 0; fi
    if [ -n "${SSH_CONNECTION:-}" ]; then
        a="$(echo "$SSH_CONNECTION" | awk '{print $3}')"
    else
        client="$(ssh_client)"
        # utmp can hold a resolved hostname rather than an address (sshd's
        # UseDNS); `ip route get` takes only addresses, so a name falls
        # through to the default route below, which is usually the same
        # interface anyway.
        [ -n "$client" ] && a="$(ip route get "$client" 2>/dev/null | sed -n 's/.* src \([^ ]*\).*/\1/p' | head -1)"
    fi
    # Loopback is no answer, and a link-local v6 address needs a zone id
    # that browsers do not accept in a URL.
    case "$a" in 127.*|::1|fe80:*|FE80:*) a="" ;; esac
    # IPv4 first, even when the SSH session came in over v6: Pro publishes
    # the web admin as 0.0.0.0:8080, which Docker binds on v4 only, so a v6
    # URL there gets no answer (seen on the reference Pi). v6 is the answer
    # only on a host with no v4 route at all.
    case "$a" in
        ""|*:*) a="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1 | grep . || echo "$a")" ;;
    esac
    case "$a" in "") echo localhost ;; *:*) echo "[$a]" ;; *) echo "$a" ;; esac
}

lead_host_address() {
    # The address to print in a lead URL: where the lead's port listens.
    lead_listen_address | grep . || host_address
}

http_answers() {
    # Whether anything answers HTTP at $1: any status at all counts (the
    # web admin answers 302 to its login page). curl prints 000 when
    # nothing is listening or the connection times out.
    local code
    code="$(curl -s -o /dev/null -m 3 -w '%{http_code}' "$1" 2>/dev/null || true)"
    [ -n "$code" ] && [ "$code" != 000 ]
}

# The port of the page a person opens first, as each edition's compose file
# maps it: Pro's web admin is fixed there, the others read the env file.
# Basic has no web admin, so it is SmokePing's own page.
ui_port() {
    local port=""
    # A dedicated lead has no web admin: Grafana is its first page.
    if [ "$(host_role)" = lead ]; then echo 3000; return 0; fi
    case "$SMOKING_PI_EDITION" in
        basic) port="$(env_value SMOKEPING_PORT)" ;;
        standard) port="$(env_value WEB_ADMIN_PORT)" ;;
    esac
    echo "${port:-8080}"
}
