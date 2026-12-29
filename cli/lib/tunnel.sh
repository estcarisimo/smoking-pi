# shellcheck shell=bash
# smoking-pi tunnel: public addresses through Cloudflare. `start` and `stop`
# are the quick tunnels, for a look without an account; `enable`, `disable`,
# `check` and `sso` are Grafana at a name of yours, behind Cloudflare Access.
# Sourced by cli/smoking-pi, never run on its own.

# A quick tunnel (TryCloudflare) needs no account: cloudflared asks for a
# random https://<words>.trycloudflare.com and forwards it to one service.
# Anyone with the URL reaches the page, protected only by that page's own
# login, and the URL changes on every restart. For assistants use
# `connect --tailscale`; for links in alerts, a named tunnel
# (shared/cloudflare-tunnel). The pin follows that compose file's.
TUNNEL_IMAGE="${SMOKING_PI_TUNNEL_IMAGE:-cloudflare/cloudflared:2026.5.0}"
# The label that marks a quick tunnel's container, so stop and status find
# them by identity rather than by a name some other container may have.
TUNNEL_LABEL=io.smoking-pi.quick-tunnel

tunnel_targets() {
    # One line per page this edition serves: name, URL as seen from the
    # tunnel's network, the network, extra `docker run` arguments.
    local proj="$1"
    case "$SMOKING_PI_EDITION" in
        basic)
            echo "smokeping http://smokeping:80 ${proj}_smokeping-net" ;;
        standard)
            echo "smokeping http://smokeping:80 ${proj}_smokeping-net"
            echo "webadmin http://web-admin:8080 ${proj}_smokeping-net" ;;
        pro)
            # SmokePing runs on the host network in Pro: reached through the
            # host's gateway address from the default bridge.
            # Only the pages this host's role runs: a dedicated lead has
            # Grafana alone, a light probe everything but Grafana.
            if [ "$(host_role)" != lead ]; then
                echo "smokeping http://host.docker.internal:80 bridge --add-host=host.docker.internal:host-gateway"
                echo "webadmin http://web-admin:8080 ${proj}_default"
            fi
            [ "$(host_role)" = probe ] || echo "grafana http://grafana:3000 ${proj}_default" ;;
    esac
}

tunnel_url() {
    # The tunnel's CURRENT hostname: the last one in its log, not the first.
    # A restarted cloudflared asks for a new one and the log keeps the old.
    # api.trycloudflare.com is cloudflared's own endpoint, logged when the
    # request for a tunnel fails: never a page's address.
    { docker logs "$1" 2>&1 || true; } \
        | { grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' || true; } \
        | { grep -v '^https://api\.' || true; } | tail -1
}

tunnel_containers() {
    # "page container" per running or stopped quick tunnel of this host.
    docker ps -a --filter "label=$TUNNEL_LABEL" --format "{{.Label \"$TUNNEL_LABEL\"}} {{.Names}}" 2>/dev/null || true
    # And the ones shared/scripts/create-tunnel.sh started before this
    # command replaced it (v2.28.0): no label, named tunnel-<page>, and
    # running cloudflared -- a container of yours that only shares the
    # name is not one.
    docker ps -a --format '{{.Names}} {{.Image}}' 2>/dev/null \
        | awk '$1 ~ /^tunnel-(smokeping|webadmin|grafana)$/ && $2 ~ /^cloudflare\/cloudflared(:|$)/ { p = $1; sub(/^tunnel-/, "", p); print p, $1 }'
}

tunnel_status() {
    local page name url any=0
    while read -r page name; do
        [ -n "$name" ] || continue
        any=1
        url="$(tunnel_url "$name")"
        printf '  %-10s %s\n' "$page" "${url:-(no URL yet: docker logs $name)}"
    done < <(tunnel_containers)
    if [ "$any" = 0 ]; then
        echo "No quick tunnels. Start them: $(cli_name) tunnel start"
        return 0
    fi
    echo
    echo "Public: anyone with a URL reaches that page and its login. Stop them: $(cli_name) tunnel stop"
}

tunnel_start() {
    local yes=0
    while [ $# -gt 0 ]; do
        case "$1" in --yes|-y) yes=1; shift ;; *) echo "unknown option $1" >&2; return 2 ;; esac
    done
    need_edition
    local proj existing
    proj="$(project)" || proj=""
    [ -n "$proj" ] || { echo "Compose could not name the project: is the stack installed? ($(cli_name) status)" >&2; return 1; }
    existing="$(tunnel_containers)"
    # Every page already has its tunnel: nothing to ask. A page whose
    # tunnel failed last time is started now, the others are left alone.
    if [ -n "$existing" ] && ! tunnel_targets "$proj" | awk '{ print $1 }' | grep -vxF -f <(awk '{ print $1 }' <<<"$existing") >/dev/null; then
        echo "Quick tunnels are already running:"
        tunnel_status
        return 0
    fi
    echo "This publishes the $SMOKING_PI_EDITION edition's web pages on the Internet, at random"
    echo "trycloudflare.com addresses: whoever has a URL reaches the page and its login."
    if [ "$yes" = 0 ]; then
        [ -t 0 ] || { echo "Confirm with --yes." >&2; return 2; }
        local a
        read -r -p "Start them? [y/N] " a
        case "$a" in y|Y|yes) ;; *) echo "Nothing started."; return 1 ;; esac
    fi
    local page target network extra name i url failed=0
    while read -r page target network extra; do
        name="${proj}-tunnel-$page"
        if awk -v p="$page" '$1 == p { found = 1 } END { exit !found }' <<<"$existing"; then
            printf '  %-10s %s\n' "$page" "$(tunnel_url "$(awk -v p="$page" '$1 == p { print $2; exit }' <<<"$existing")") (already running)"
            continue
        fi
        # shellcheck disable=SC2086  # extra: zero or one word
        if ! docker run -d --name "$name" --label "$TUNNEL_LABEL=$page" \
                --network "$network" $extra --restart unless-stopped \
                "$TUNNEL_IMAGE" tunnel --no-autoupdate --url "$target" >/dev/null; then
            echo "Could not start the $page tunnel (is the stack up? $(cli_name) status)" >&2
            failed=1
            continue
        fi
        url=""
        for i in $(seq 1 30); do
            url="$(tunnel_url "$name")"
            [ -n "$url" ] && break
            sleep 1
        done
        printf '  %-10s %s\n' "$page" "${url:-(no URL within 30 s: docker logs $name)}"
    done < <(tunnel_targets "$proj")
    echo
    echo "These change on every restart, and keep running when the stack is down."
    echo "Stop them: $(cli_name) tunnel stop"
    return "$failed"
}

tunnel_stop() {
    local names
    names="$(tunnel_containers | awk '{print $2}')"
    if [ -z "$names" ]; then
        echo "No quick tunnels to stop."
        return 0
    fi
    # shellcheck disable=SC2086  # one word per container
    docker rm -f $names >/dev/null
    echo "Stopped: $(echo $names)"
}

# --- Grafana behind Cloudflare Access ---------------------------------------
#
# The connector is `cloudflared` in Pro's compose file (profile `tunnel`). It
# runs only while its public name asks for Access's login: Access answers before
# the request reaches a tunnel, so `enable` looks before the connector starts,
# and again after.
#
# The functions below share the caller's TUNNEL: host, team, ip, listen,
# lead-port.

# tunnel_access_read enable|check [ARGS]: what a person typed, else what the env
# file has.
tunnel_access_read() {
    local sub="$1" arg
    shift
    for arg in "$@"; do
        case "$arg" in
            *eyJ*) echo "Not as an argument: a tunnel token shows in 'ps' and the shell's history. Paste it when asked, or pipe it in." >&2; return 2 ;;
        esac
    done
    while [ $# -gt 0 ]; do
        case "$sub $1" in
            *" --team"|"check --ip"|"check --listen"|"check --lead-port")
                [ $# -ge 2 ] && [ -n "$2" ] || { echo "$1 needs a value" >&2; return 2; }
                TUNNEL[${1#--}]="$2"; shift 2 ;;
            *" -"*) echo "unknown option ${1%%=*}" >&2; return 2 ;;
            *) [ -z "${TUNNEL[host]:-}" ] || { echo "one hostname only" >&2; return 2; }
               TUNNEL[host]="$1"; shift ;;
        esac
    done
    TUNNEL[host]="${TUNNEL[host]:-$(env_get CLOUDFLARE_TUNNEL_HOST)}"
    TUNNEL[host]="${TUNNEL[host]#https://}"; TUNNEL[host]="${TUNNEL[host]%/}"; TUNNEL[host]="${TUNNEL[host],,}"
    TUNNEL[team]="${TUNNEL[team]:-$(env_get CLOUDFLARE_ACCESS_TEAM)}"
    TUNNEL[team]="${TUNNEL[team]#https://}"; TUNNEL[team]="${TUNNEL[team]%/}"; TUNNEL[team]="${TUNNEL[team],,}"
    TUNNEL[team]="${TUNNEL[team]%.cloudflareaccess.com}"
    if [ -z "${TUNNEL[host]}" ] || [ -z "${TUNNEL[team]}" ]; then
        echo "Usage: smoking-pi tunnel $sub HOSTNAME --team TEAM   (grafana.example.com, and TEAM in TEAM.cloudflareaccess.com)" >&2; return 2
    fi
    # (Neither is shown: it may be a secret that is in the wrong place.)
    [[ "${TUNNEL[host]}" =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]$ ]] \
        || { echo "That is not a public hostname: one is like grafana.example.com, with no port and no path." >&2; return 2; }
    tunnel_team_valid "${TUNNEL[team]}" \
        || { echo "--team takes the name of your Zero Trust team: TEAM in TEAM.cloudflareaccess.com." >&2; return 2; }
    [ -z "${TUNNEL[ip]:-}" ] || ipv4_valid "${TUNNEL[ip]}" || { echo "--ip takes an IPv4 address." >&2; return 2; }
    [[ "${TUNNEL[listen]:-public}" =~ ^(tailscale|public)$ ]] \
        || { echo "--listen takes tailscale or public, as 'fleet lead listen' does." >&2; return 2; }
    [ -z "${TUNNEL[listen]:-}" ] || [ -n "${TUNNEL[ip]:-}" ] || { echo "--listen says what the fleet lead's port on --ip ADDRESS should do: give both." >&2; return 2; }
    [ -z "${TUNNEL[lead-port]:-}" ] || [ -n "${TUNNEL[ip]:-}" ] || { echo "--lead-port is the fleet lead's port on --ip ADDRESS: give both." >&2; return 2; }
    # This host's own, when it is a lead.
    if [ -z "${TUNNEL[lead-port]:-}" ] && profile_on fleet-lead; then TUNNEL[lead-port]="$(env_get FLEET_LEAD_PORT)"; fi
    TUNNEL[lead-port]="${TUNNEL[lead-port]:-8443}"
    [[ "${TUNNEL[lead-port]}" =~ ^[1-9][0-9]{0,4}$ ]] && [ "${TUNNEL[lead-port]}" -le 65535 ] \
        || { echo "--lead-port takes a port number, FLEET_LEAD_PORT on the lead." >&2; return 2; }
}

# One path of the name, asked with no cookies. Status 1: something answers it
# without a login. Status 4: this does not say.
tunnel_path() {
    local url="https://${TUNNEL[host]}$1" answer code to
    # (-q: no ~/.curlrc, which can add cookies or follow the redirect.)
    answer="$(curl -q -sS -o /dev/null --max-time 15 -w '%{http_code} %{redirect_url}' "$url")" || true
    read -r code to <<< "$answer"
    if [[ "$code" = 302 && "$to" =~ ^https://([a-z0-9-]+)\.cloudflareaccess\.com/cdn-cgi/access/login/ ]]; then
        if [ "${BASH_REMATCH[1]}" = "${TUNNEL[team]}" ]; then
            echo "  $url: the login of ${TUNNEL[team]}.cloudflareaccess.com"
            return 0
        fi
        echo "  $url: the login of another team, ${BASH_REMATCH[1]}.cloudflareaccess.com"
        return 4
    fi
    case "$code" in
        ""|000) echo "  $url: no answer"; return 4 ;;
        # Cloudflare's own: nothing behind the name, or a refusal.
        403|429|5??) echo "  $url: $code, not a login"; return 4 ;;
    esac
    echo "  $url: $code, WITHOUT A LOGIN"
    return 1
}

# The three requests. /api/health first: Grafana answers it to anybody.
tunnel_paths() {
    local path got rc=0
    for path in /api/health / /d/access-check; do
        got=0
        tunnel_path "$path" || got=$?
        [ "$got" = 0 ] || [ "$rc" = 1 ] || rc="$got"
    done
    return "$rc"
}

# The connector's containers. Asked by label, not of Compose: after a `purge`
# there is no env file to ask it with.
tunnel_ids() {
    docker ps -aq --filter "label=com.docker.compose.project=$(project_assumed)" \
        --filter label=com.docker.compose.service=cloudflared
}

# Whether this host has the connector: yes, no, or unknown. Docker is asked,
# because the profile says only what the next `up` does.
tunnel_connector() {
    local ids
    if ! edition_has_profile tunnel || ! command -v docker >/dev/null 2>&1; then echo no
    elif ! ids="$(tunnel_ids 2>/dev/null)"; then echo unknown
    elif [ -n "$ids" ]; then echo yes
    else echo no
    fi
}

tunnel_remove() {
    local ids
    # shellcheck disable=SC2086  # one word per container
    if ! ids="$(tunnel_ids)" || { [ -n "$ids" ] && ! docker rm -f $ids >/dev/null; }; then
        echo "Docker did NOT remove the connector, so Grafana may still be public. Try again: $(cli_name) tunnel disable. Or: docker ps, then docker stop NAME" >&2
        return 1
    fi
}

# Which machine this is, as a hash: the machine id, or the hardware's on macOS,
# and a Raspberry Pi's serial number, because a copied card has the same machine
# id. Status 1: it has neither id.
tunnel_machine() {
    local id serial=""
    id="$(cat "$HOST_ETC/machine-id" 2>/dev/null)" || id=""
    if ! [[ "$id" =~ ^[0-9a-f]{32}$ ]]; then
        id="$(PATH="$PATH:$HOST_SBIN" ioreg -rd1 -c IOPlatformExpertDevice 2>/dev/null | sed -n 's/.*"IOPlatformUUID" = "\([^"]*\)".*/\1/p')" || id=""
    fi
    [ -n "$id" ] || return 1
    [ ! -r "$HOST_SERIAL" ] || serial="$(tr -d '\0' < "$HOST_SERIAL")"
    printf 'smoking-pi tunnel %s %s' "$id" "$serial" \
        | python3 -c 'import hashlib, sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest()[:32])'
}

# Whether this machine is the one that looked at the name.
tunnel_checked_here() {
    local here
    here="$(tunnel_machine)" && [ "$(env_get CLOUDFLARE_TUNNEL_CHECKED_ON)" = "$here" ]
}

# Before the stack starts: the tunnel only if this machine is the one that
# looked at the name. The settings may have come on another machine's disk.
# Status 1: the profile is still on, so nothing may start.
tunnel_checked_or_off() {
    if [ -n "${TUNNEL_STARTS:-}" ] || ! profile_on tunnel || ! edition_has_profile tunnel; then return 0; fi
    ! tunnel_checked_here || return 0
    tunnel_unchecked "this machine has not checked that the name asks for a login" || ! profile_on tunnel \
        || { echo "Nothing was started." >&2; return 1; }
}

# No machine as the one that looked, so no start brings the connector back.
tunnel_forget() {
    [ -z "$(env_get CLOUDFLARE_TUNNEL_CHECKED_ON)" ] || env_set CLOUDFLARE_TUNNEL_CHECKED_ON ""
}

# The profile, and which machine had looked at the name.
tunnel_profile_off() {
    local list
    tunnel_forget || return
    profile_on tunnel || return 0
    list="$(profiles_from "$(profiles)" remove tunnel)" && env_set COMPOSE_PROFILES "$list"
}

# --- Grafana's sign-in with Access's token (`tunnel sso`) ---

# The team and the audience tag whose tokens Grafana is to accept, or nothing.
# $1 and $2, if given: a setting, and a value to take in place of the env file's.
# Compose gets docker-compose.access-login.yml by this and nothing else, so with
# the tunnel off, for any reason, Grafana has only its own login.
tunnel_sso_wanted() {
    local list team aud
    edition_has_profile tunnel || return 0
    list="$(profiles)"; team="$(env_get CLOUDFLARE_ACCESS_TEAM)"; aud="$(env_get CLOUDFLARE_ACCESS_AUD)"
    case "${1:-}" in
        COMPOSE_PROFILES) list="$(profiles_clean "$2")" ;;
        CLOUDFLARE_ACCESS_TEAM) team="$2" ;;
        CLOUDFLARE_ACCESS_AUD) aud="$2" ;;
    esac
    [[ ",$list," == *,tunnel,* ]] || return 0
    # (Both go into a JSON value: Grafana does not start with a broken one.)
    if tunnel_team_valid "$team" && tunnel_aud_valid "$aud"; then echo "$team $aud"; fi
}

tunnel_team_valid() { [[ "$1" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]]; }

# As Cloudflare writes one: a SHA-256, in hex.
tunnel_aud_valid() { [[ "$1" =~ ^[0-9a-f]{64}$ ]]; }

# The JWT settings that Grafana's container is to have, one per line and sorted:
# all that the overlay sets, or none. $@: as for tunnel_sso_wanted.
tunnel_sso_settings() {
    local wanted
    wanted="$(tunnel_sso_wanted "$@")"
    [ -n "$wanted" ] || return 0
    sed -n "s/^ *\\(GF_AUTH_JWT_[A-Z_]*\\): [\"']\\(.*\\)[\"']\$/\\1=\\2/p" "$EDITION_DIR/docker-compose.access-login.yml" \
        | sed "s/\${CLOUDFLARE_ACCESS_TEAM:?}/${wanted% *}/g; s/\${CLOUDFLARE_ACCESS_AUD:?}/${wanted#* }/g" | LC_ALL=C sort
}

# Whether the settings name the tunnel or an audience tag. Without them Grafana
# has only its own login.
tunnel_sso_set() {
    edition_has_profile tunnel && { profile_on tunnel || [ -n "$(env_get CLOUDFLARE_ACCESS_AUD)" ]; }
}

# Grafana's containers, one per line: "ID STATE KIND". The kind is `right`, when
# its JWT settings are those of the settings; `tokens`, when it takes others, or
# any that it should not; `none`, when it takes none and should; or `unknown`.
# Status 4: Docker did not say. $@: as for tunnel_sso_wanted.
tunnel_sso_look() {
    local ids id want got kind
    ids="$(docker ps -aq --filter "label=com.docker.compose.project=$(project_assumed)" \
        --filter label=com.docker.compose.service=grafana 2>/dev/null 9>&-)" || return 4
    want="$(tunnel_sso_settings "$@")"
    for id in $ids; do
        # (Only these settings: the others hold passwords.)
        if ! got="$(docker inspect -f '{{.State.Status}}{{range .Config.Env}}{{if ge (len .) 12}}{{if eq (slice . 0 12) "GF_AUTH_JWT_"}}{{println}}{{.}}{{end}}{{end}}{{end}}' "$id" 9>&-)"; then
            echo "$id unknown unknown"
            continue
        fi
        kind="$(sed 1d <<<"$got" | LC_ALL=C sort)"
        if [ "$kind" = "$want" ]; then kind=right; elif [ -n "$kind" ]; then kind=tokens; else kind=none; fi
        echo "$id ${got%%$'\n'*} $kind"
    done
}

# The rule of the functions below: no Grafana runs that takes tokens which the env
# file does not describe. So the old container is removed first, then the settings
# are written, and the new container is made last. A command can be interrupted
# anywhere in between.

# What tunnel_sso_make has to make: a Grafana that is `running`, or `stopped`.
TUNNEL_SSO_OWED=""
TUNNEL_SSO_SAID=""
# 1: the caller starts a Grafana that Docker does not remove again, as it was.
TUNNEL_SSO_BACK=""

# Removes the Grafana that takes tokens against the settings. Its data is in a
# volume. $@: as for tunnel_sso_wanted, for a setting about to change. Status 1: it
# is still there, or Docker did not say.
tunnel_sso_revoke() {
    local look ids how="may STILL RUN"
    if ! look="$(tunnel_sso_look "$@")" || grep -q ' unknown$' <<<"$look"; then
        # (With nothing set, Compose says it when something starts.)
        tunnel_sso_set || return 0
        tunnel_sso_warn "Docker did not say how Grafana signs people in."
        return 1
    fi
    look="$(grep -E ' (tokens|none)$' <<<"$look")" || return 0
    if grep -qE '^[^ ]+ (running|restarting|paused) ' <<<"$look"; then TUNNEL_SSO_OWED=running
    else TUNNEL_SSO_OWED="${TUNNEL_SSO_OWED:-stopped}"
    fi
    ids="$(awk '$3 == "tokens" { print $1 }' <<<"$look")"
    [ -n "$ids" ] || return 0
    # shellcheck disable=SC2086  # one word per container
    if docker stop -t 30 $ids >/dev/null 9>&-; then how="is stopped"; fi
    # shellcheck disable=SC2086
    if docker rm -f $ids >/dev/null 9>&-; then return 0; fi
    if [ -n "$TUNNEL_SSO_BACK" ]; then tunnel_sso_warn "Docker did not remove Grafana's container (Docker says why above), so its sign-in cannot change."
    else tunnel_sso_warn "Docker did not remove Grafana's container, which would take Access's tokens against the settings (Docker says why above). It $how."
    fi
    return 1
}

# Once per command.
tunnel_sso_warn() {
    [ -n "$TUNNEL_SSO_SAID" ] || echo "WARNING: $1" >&2
    TUNNEL_SSO_SAID=1
}

# Whether this host's role has no Grafana: `up` removes the one that is there.
tunnel_sso_left_out() { [[ " $(role_excluded_services) " == *" grafana "* ]]; }

# Makes the Grafana that tunnel_sso_revoke found not to be as the settings say.
# compose_up, not compose, which would come back here. A failure is said, and
# TUNNEL_SSO_OWED keeps it. $1: `back` when the settings did not change.
tunnel_sso_make() {
    local why="because how it signs people in changes"
    local -a how=(--no-start --no-deps)
    [ -n "$TUNNEL_SSO_OWED" ] || return 0
    if tunnel_sso_left_out; then TUNNEL_SSO_OWED=""; return 0; fi
    if [ "$TUNNEL_SSO_OWED" = running ]; then
        [ "${1:-}" != back ] || why="as it was"
        echo "Restarting Grafana, $why (at most three minutes)." >&2
        how=(-d --no-deps --wait --wait-timeout 180)
    fi
    if compose_up "${how[@]}" grafana >&2; then
        TUNNEL_SSO_OWED=""
        if [ "${1:-}" = back ] && [ -n "$(tunnel_sso_wanted)" ]; then
            echo "The settings are unchanged, and Grafana still takes Access's sign-in." >&2
        fi
        return 0
    fi
    echo "WARNING: Docker did not make Grafana again, or it is not ready (Docker says why above). To try again: $(cli_name) up" >&2
}

# env_set, for the settings that say whose tokens Grafana takes. When $1=$2 changes
# that, the old container goes first, and the new one comes last. The env file is
# read only once the old one is gone, which takes up to 30 seconds: another command
# may write another setting meanwhile. Status 1: nothing was written.
# TUNNEL_SSO_ANYWAY: written also when the old container stays.
tunnel_sso_env_set() {
    local rc=0 TUNNEL_SSO_BACK=""
    # Not over what another command writes while this one waits for it.
    if tunnel_sso_set; then stack_lock; fi
    if [ "$(tunnel_sso_wanted)" = "$(tunnel_sso_wanted "$1" "$2")" ]; then env_put "$1" "$2"; return; fi
    stack_lock
    if [ -z "${TUNNEL_SSO_ANYWAY:-}" ] && ! tunnel_sso_left_out; then TUNNEL_SSO_BACK=1; fi
    if tunnel_sso_revoke "$1" "$2"; then env_put "$1" "$2" || rc=1
    elif [ -z "$TUNNEL_SSO_BACK" ]; then
        TUNNEL_SSO_OWED=""
        env_put "$1" "$2"
        return
    else
        rc=1
        echo "$1 could not be written: $ENV_FILE is as it was." >&2
    fi
    if [ "$rc" = 0 ]; then tunnel_sso_make; else tunnel_sso_make back; fi
    return "$rc"
}

# Before something starts: for a container that is not as the settings say all the
# same, after an env file edited by hand or a disk from another machine. $@: what is
# asked of Compose, if anything. Status 1: Grafana must not be started.
tunnel_sso_guard() {
    if [ ! -f "$ENV_FILE" ] || ! edition_has_profile tunnel; then return 0; fi
    stack_lock
    if ! tunnel_sso_revoke; then TUNNEL_SSO_OWED=""; return 1; fi
    # (An `up` of the whole stack makes it, and does not wait for it.)
    case "$*" in
        up|"up -d"|"up -d --remove-orphans") TUNNEL_SSO_OWED="" ;;
        *) tunnel_sso_make ;;
    esac
}

# How Grafana signs people in, from its container. Status 3: not as the settings
# say, or there is none that runs.
tunnel_sso_status() {
    local wanted aud look state
    wanted="$(tunnel_sso_wanted)"; aud="$(env_get CLOUDFLARE_ACCESS_AUD)"
    if ! look="$(tunnel_sso_look)" || grep -q ' unknown$' <<<"$look"; then
        echo "Grafana's sign-in: not known, because Docker did not answer."; return 3
    fi
    if [ -z "$look" ]; then
        echo "Grafana's sign-in: Grafana has NO CONTAINER here. Start it: $(cli_name) up"; return 3
    fi
    if grep -qv ' right$' <<<"$look"; then
        echo "Grafana's sign-in: its container does NOT have the JWT settings that it should. Put it right: $(cli_name) up"; return 3
    fi
    state="$(cut -d' ' -f2 <<<"$look" | head -n 1)"
    if [ "$state" != running ]; then
        echo "Grafana's sign-in: Grafana DOES NOT RUN (its container is $state). Start it: $(cli_name) up. Why it stopped: $(cli_name) logs grafana"; return 3
    fi
    if [ -n "$wanted" ]; then
        echo "Grafana's sign-in: whoever Access lets through is a Viewer (team ${wanted% *}, audience tag ${wanted#* })."
    elif ! profile_on tunnel; then
        echo "Grafana's sign-in: its own login only, because the tunnel is off.${aud:+ 'tunnel enable' brings the sign-in with Access back.}"
    elif [ -z "$aud" ]; then
        echo "Grafana's sign-in: its own login, after Access's. For one login: $(cli_name) tunnel sso TAG, with the audience tag of the Access application"
    elif ! tunnel_team_valid "$(env_get CLOUDFLARE_ACCESS_TEAM)"; then
        echo "Grafana's sign-in: its own login only, because the team in $ENV_FILE is not one. Set the team again: $(cli_name) tunnel enable HOST --team TEAM"
        return 3
    else
        echo "Grafana's sign-in: its own login only, because the audience tag in $ENV_FILE is not one. Set the tag again: $(cli_name) tunnel sso TAG"
        return 3
    fi
}

tunnel_sso() {
    local aud="${1:-}" kept rc=0
    [ $# -le 1 ] || { echo "Usage: smoking-pi tunnel sso [TAG | off]" >&2; return 2; }
    need_edition
    edition_has_profile tunnel || { echo "This is about Grafana, which only the Pro edition has." >&2; return 2; }
    [ -f "$ENV_FILE" ] || { echo "Not installed on this machine yet: $(cli_name) install" >&2; return 1; }
    [ -n "$aud" ] || { tunnel_sso_status; return; }
    aud="${aud,,}"
    if [ "$aud" = off ]; then
        aud=""
    else
        # (Not shown: it may be the tunnel's token, in the wrong place.)
        tunnel_aud_valid "$aud" || { echo "That is not an audience tag: one has 64 characters, 0 to 9 and a to f. Nothing was changed." >&2; return 2; }
        profile_on tunnel || { echo "The tunnel is off, so nobody comes through Access. First: $(cli_name) tunnel enable. Nothing was changed." >&2; return 2; }
    fi
    stack_lock
    kept="$(env_get CLOUDFLARE_ACCESS_AUD)"
    if [ "$aud" = "$kept" ]; then tunnel_sso_guard || return 5
    else env_set CLOUDFLARE_ACCESS_AUD "$aud" || return 5
    fi
    if [ -n "$TUNNEL_SSO_OWED" ]; then
        # Off stays off.
        if [ -n "$aud" ] && [ "$aud" != "$kept" ] && env_set CLOUDFLARE_ACCESS_AUD "$kept"; then
            echo "The audience tag is what it was before: ${kept:-none}." >&2
        fi
        tunnel_sso_status >&2 || true
        return 5
    fi
    tunnel_sso_status || rc=$?
    [ -n "$aud" ] || return "$rc"
    echo "WARNING: each of them can read all the measurements and the target list, not only what a dashboard shows, because Grafana sends any query of a Viewer to its data sources. The data sources can only read. With InfluxDB, a query can also send what it reads to a public address. A query can make the PostgreSQL data source fail until Grafana restarts. Let in only people who may see all of that. To administer Grafana, sign in as its admin on port 3000 of this host."
    return "$rc"
}

# The connector removed, and its profile off, so that no later `up` or boot
# starts it. Status 1: it may still run or come back, and `disable` tries again.
# $1: `strict` keeps the profile on when Docker does not remove a Grafana that takes
# Access's tokens. Without it, the tunnel is off all the same, with a warning.
tunnel_off() {
    local rc=0 TUNNEL_SSO_ANYWAY=1
    [ "${1:-}" != strict ] || TUNNEL_SSO_ANYWAY=""
    stack_lock
    # First, so that no start brings the connector back, whatever stops this. The
    # connector goes before the profile, which restarts Grafana.
    tunnel_forget || true
    tunnel_remove || rc=1
    if profile_on tunnel; then tunnel_profile_off || true
    else tunnel_sso_guard || [ -n "$TUNNEL_SSO_ANYWAY" ] || rc=1
    fi
    [ "$rc" = 0 ] || return "$rc"
    profile_on tunnel || return 0
    echo "The connector was removed, but its profile is STILL ON, for the reason above. Once that is put right: $(cli_name) tunnel disable" >&2
    return 1
}

# Settings that came from somewhere else (a backup, another server's disk) may
# say the tunnel is on, but nobody has looked at the name since. $1: why. $2: 1
# when they said so and the profile is off already.
tunnel_unchecked() {
    edition_has_profile tunnel || return 0
    if [ "${2:-0}" = 0 ] && ! profile_on tunnel && [ "$(tunnel_connector)" != yes ]; then return 0; fi
    tunnel_off || return
    echo "The tunnel to Grafana is turned off: $1. To turn it on again, with its token still set: $(cli_name) tunnel enable" >&2
}

# After an answer without a login: this host's connector, whatever name it was
# enabled for, because one tunnel can have a route for many names.
tunnel_stop_open() {
    case "$(tunnel_connector)" in
        no) echo "This host has no connector of 'tunnel enable', so nothing was stopped. On the host that does: sudo smoking-pi tunnel disable" >&2
            return ;;
        unknown)
            if [ ! -f "$ENV_FILE" ]; then
                echo "Docker did not say whether this host has a connector, so nothing was stopped. On the host that has it: sudo smoking-pi tunnel disable" >&2
                return
            fi
            echo "Docker did not say whether this host has a connector. Turning it off." >&2 ;;
    esac
    tunnel_off || return
    echo "This host's connector was STOPPED and turned off: https://${TUNNEL[host]} answered without a login, and the tunnel can serve that name. Once Access protects every name of the tunnel: $(cli_name) tunnel enable" >&2
}

# Whether standard input is a tunnel token: base64 of a JSON object with the
# account, the tunnel and its secret, as cloudflared reads it.
tunnel_token_valid() {
    python3 -c '
import base64, json, re, sys
try:
    token = json.loads(base64.b64decode(sys.stdin.read(), validate=True))
    good = (re.fullmatch("[0-9a-f]{32}", token["a"]) and re.fullmatch("[0-9a-f-]{36}", token["t"])
            and base64.b64decode(token["s"], validate=True))
except (ValueError, KeyError, TypeError):
    good = False
sys.exit(not good)'
}

# The token, on standard output: typed unseen or piped in, else the kept one.
tunnel_token_read() {
    local token="" kept
    kept="$(env_get CLOUDFLARE_TUNNEL_TOKEN)"
    [ ! -t 0 ] || printf 'Tunnel token (it is not shown%s): ' "${kept:+; Enter keeps the one that is set}" >&2
    IFS= read -rs token || true
    [ ! -t 0 ] || echo >&2
    token="${token//[[:space:]]/}"
    if [ -z "${token:=$kept}" ]; then
        echo "No tunnel token: paste it when asked, or pipe it in. Nothing was changed." >&2
        return 2
    fi
    if ! printf '%s' "$token" | tunnel_token_valid; then
        echo "That is not a tunnel token. One is a long string that starts with eyJ: the last word of the install command that Cloudflare shows for the tunnel. Nothing was changed." >&2
        return 2
    fi
    printf '%s' "$token"
}

# What `enable` found, for the ways it can fail: the four settings, and
# whether the connector ran. Global, for the exit trap.
declare -A TUNNEL_BEFORE=()

tunnel_remember() {
    local key
    for key in CLOUDFLARE_TUNNEL_TOKEN CLOUDFLARE_TUNNEL_HOST CLOUDFLARE_ACCESS_TEAM CLOUDFLARE_ACCESS_AUD; do
        TUNNEL_BEFORE[$key]="$(env_get "$key")"
    done
    TUNNEL_BEFORE[ran]=no
    if profile_on tunnel; then TUNNEL_BEFORE[ran]="$(tunnel_connector)"; fi
}

tunnel_settings() {
    # The tag is of one team, so Grafana never gets the old one with a new team.
    [ "$3" = "$(env_get CLOUDFLARE_ACCESS_TEAM)" ] || env_set CLOUDFLARE_ACCESS_AUD "" || return
    env_set CLOUDFLARE_TUNNEL_TOKEN "$1" && env_set CLOUDFLARE_TUNNEL_HOST "$2" \
        && env_set CLOUDFLARE_ACCESS_TEAM "$3" && env_set CLOUDFLARE_ACCESS_AUD "$4"
}

tunnel_settings_back() {
    tunnel_settings "${TUNNEL_BEFORE[CLOUDFLARE_TUNNEL_TOKEN]}" "${TUNNEL_BEFORE[CLOUDFLARE_TUNNEL_HOST]}" "${TUNNEL_BEFORE[CLOUDFLARE_ACCESS_TEAM]}" "${TUNNEL_BEFORE[CLOUDFLARE_ACCESS_AUD]}"
}

# The exit trap from the first change until the name has passed the second
# look: Ctrl-C, a dropped SSH session, or an error in between.
tunnel_interrupted() {
    local rc=$?
    trap - EXIT
    trap '' INT TERM HUP PIPE
    # (`|| true`: the terminal may be gone, and nothing below may stop here.)
    echo "It did not finish: turning the connector off." >&2 || true
    tunnel_stopped || true
    # (What stopped this may have stopped Compose too, while it made Grafana.)
    tunnel_sso_make
    exit "$rc"
}

# The tunnel off and the settings that were there, and what that left. Off first,
# so that Grafana does not get their sign-in for a moment.
tunnel_stopped() {
    local rc=0
    tunnel_off || rc=1
    tunnel_settings_back || true
    [ "$rc" != 0 ] || tunnel_is_off
}

# What a failed `enable` left, after tunnel_off.
tunnel_is_off() {
    if [ "${TUNNEL_BEFORE[ran]}" = no ]; then echo "The connector is off." >&2
    else echo "The tunnel was on before, and is OFF now. To turn it on again: $(cli_name) tunnel enable" >&2
    fi
}

tunnel_restarts() {
    local ids
    # shellcheck disable=SC2086  # one word per container
    ids="$(tunnel_ids)" && [ -n "$ids" ] && docker update --restart "$1" $ids >/dev/null
}

# The connector, which Docker starts again by itself only once tunnel_keep has
# said so: a power cut before that leaves it stopped, with its profile off.
# Status 3: it was not started.
tunnel_connect() {
    # Recreated: Compose does not see that a secret changed.
    if ! TUNNEL_STARTS=1 compose up --no-start --force-recreate cloudflared || ! tunnel_restarts no; then
        echo "Docker could not prepare the connector (it says why above), so it was not started." >&2
        return 3
    fi
    TUNNEL_STARTS=1 compose up -d --wait --wait-timeout 60 cloudflared
}

# After the second look: Docker's restart policy as the compose file has it,
# this machine as the one that looked, and the profile on.
tunnel_keep() {
    local here
    if ! tunnel_restarts unless-stopped; then
        echo "Docker did not set the connector to start again after a reboot (it says why above)." >&2
        return 1
    fi
    here="$(tunnel_machine)" && env_set CLOUDFLARE_TUNNEL_CHECKED_ON "$here" \
        && env_set COMPOSE_PROFILES "$(profiles_from "$(profiles)" add tunnel)"
}

# After a connector that did not connect: the one that ran before, with the
# settings it had. Status 1: it does not run as it did, so it has to go off.
tunnel_back() {
    local rc=0
    echo "Starting the connector again with the settings that it had." >&2
    tunnel_connect || return 1
    TUNNEL[host]="${TUNNEL_BEFORE[CLOUDFLARE_TUNNEL_HOST]}"
    TUNNEL[team]="${TUNNEL_BEFORE[CLOUDFLARE_ACCESS_TEAM]}"
    tunnel_paths || rc=$?
    [ "$rc" = 0 ] || return 1
    tunnel_keep
}

tunnel_enable() {
    local rc=0 token aud
    local -A TUNNEL=()
    need_edition
    edition_has_profile tunnel || { echo "This publishes Grafana, which only the Pro edition has. For $SMOKING_PI_EDITION: docs/cloudflare-tunnel-setup.md" >&2; return 2; }
    [ -f "$ENV_FILE" ] || { echo "Not installed on this machine yet: $(cli_name) install" >&2; return 1; }
    if role_refuses_profile tunnel; then return 2; fi
    if ! tunnel_machine >/dev/null; then
        echo "This machine has no id ($HOST_ETC/machine-id), so its settings on another machine could not be told from here. The connector was not started." >&2
        return 2
    fi
    tunnel_access_read enable "$@" || return

    echo "Before the connector starts, the name has to ask for a login:"
    tunnel_paths || rc=$?
    if [ "$rc" != 0 ]; then
        [ "$rc" != 1 ] || tunnel_stop_open || true
        echo "https://${TUNNEL[host]} did not answer with the Access login of ${TUNNEL[team]}.cloudflareaccess.com every time, so the connector was not started. Create the Access application for the name first (docs/cloudflare-tunnel-setup.md), then run this again." >&2
        return "$rc"
    fi
    token="$(tunnel_token_read)" || return

    tunnel_remember
    # What replacing it needs, tried on the one that runs, which has it already.
    if [ "${TUNNEL_BEFORE[ran]}" = yes ] && ! tunnel_restarts unless-stopped; then
        echo "Docker does not change the connector's restart policy (it says why above), which a new one needs. Nothing was changed." >&2
        return 2
    fi
    trap tunnel_interrupted EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    trap 'exit 141' PIPE
    # The audience tag is of one Access application, so of one name.
    aud="${TUNNEL_BEFORE[CLOUDFLARE_ACCESS_AUD]}"
    if [ "${TUNNEL[host]} ${TUNNEL[team]}" != "${TUNNEL_BEFORE[CLOUDFLARE_TUNNEL_HOST]} ${TUNNEL_BEFORE[CLOUDFLARE_ACCESS_TEAM]}" ]; then
        aud=""
        # (The first change: when it is refused, all is as it was.)
        if ! env_set CLOUDFLARE_ACCESS_AUD ""; then trap - EXIT INT TERM HUP PIPE; return 5; fi
    fi
    # Not the profile, which would take Grafana's sign-in away and give it back:
    # with no machine recorded, the next start turns the tunnel off.
    tunnel_forget || return
    tunnel_settings "$token" "${TUNNEL[host]}" "${TUNNEL[team]}" "$aud" || return
    echo "Starting the connector (at most a minute)."
    tunnel_connect || rc=$?
    if [ "$rc" != 0 ]; then
        if [ "$rc" != 3 ]; then
            echo "The connector did not connect to Cloudflare. Its last lines:" >&2
            compose logs --no-log-prefix --tail 5 cloudflared >&2 || true
            echo "An 'Unauthorized' above is a token that Cloudflare no longer takes; a timeout is a network that blocks outbound port 7844." >&2
        fi
        if [ "${TUNNEL_BEFORE[ran]}" = yes ] && tunnel_settings_back && tunnel_back; then
            echo "Nothing new was kept. The connector runs with the settings that it had, and https://${TUNNEL[host]} asks for the login." >&2
        else
            tunnel_stopped || true
        fi
        trap - EXIT INT TERM HUP PIPE
        return 5
    fi
    echo "Connected. The name again, now that Grafana is behind it:"
    tunnel_paths || rc=$?
    if [ "$rc" != 0 ]; then
        echo "https://${TUNNEL[host]} did not ask for the login every time." >&2
        if tunnel_off; then echo "The connector was STOPPED and turned off." >&2; fi
        trap - EXIT INT TERM HUP PIPE
        return "$rc"
    fi
    if ! tunnel_keep; then
        echo "The name asks for the login, but the connector cannot stay on, for the reason above." >&2
        if tunnel_off; then tunnel_is_off; fi
        trap - EXIT INT TERM HUP PIPE
        return 5
    fi
    trap - EXIT INT TERM HUP PIPE
    echo
    echo "https://${TUNNEL[host]} asks for Access's login, and the connector is on. Behind the login is what your route at Cloudflare names, which has to be http://grafana:3000. Look again after every change at Cloudflare: $(cli_name) tunnel check"
    [ -n "$aud" ] || [ -z "${TUNNEL_BEFORE[CLOUDFLARE_ACCESS_AUD]}" ] \
        || echo "The audience tag that was set belongs to the name or the team before, so it was removed."
    tunnel_sso_status || true
    [ "$(host_role)" = lead ] || echo "For links to it in alerts and answers: $(cli_name) config set GRAFANA_TUNNEL_URL https://${TUNNEL[host]}"
}

tunnel_disable() {
    [ $# = 0 ] || { echo "tunnel disable takes no arguments" >&2; return 2; }
    if ! profile_on tunnel && [ "$(tunnel_connector)" = no ]; then
        echo "The tunnel to Grafana is off already."
        tunnel_sso_guard
        return
    fi
    tunnel_off strict || return
    echo "The tunnel to Grafana is off.$([ -z "$(env_get CLOUDFLARE_TUNNEL_TOKEN)" ] || echo " Its token is still in $ENV_FILE; to remove it: $(cli_name) config unset CLOUDFLARE_TUNNEL_TOKEN")"
}

# The ports of --ip, which a connector does not need open. Status 3: one is not
# as it should be.
tunnel_ports() {
    local ip="${TUNNEL[ip]}" lead="${TUNNEL[lead-port]}" port rc=0
    echo "Ports of $ip, from this computer:"
    for port in 3000 8086; do
        if tcp_open "$ip" "$port"; then echo "  $port: OPEN, and it goes around the login"; rc=3
        else echo "  $port: does not answer"
        fi
    done
    case "${TUNNEL[listen]:-}" in
        public)
            # (-k: the fleet has its own authority, which this computer does not know.)
            if [ "$(curl -q -sk -o /dev/null --max-time 15 -w '%{http_code}' "https://$ip:$lead/fleet/root")" = 200 ]; then
                echo "  $lead: the fleet lead answers, as --listen public asks"
            else echo "  $lead: THE FLEET LEAD DOES NOT ANSWER, and --listen public asks for it"; rc=3
            fi ;;
        *)
            if ! tcp_open "$ip" "$lead"; then echo "  $lead: does not answer"
            elif [ -z "${TUNNEL[listen]:-}" ]; then echo "  $lead: open. That is right for a fleet lead with --listen public, and for nothing else"
            else echo "  $lead: OPEN, and --listen tailscale asks for it closed"; rc=3
            fi ;;
    esac
    return "$rc"
}

tunnel_check() {
    local rc=0
    local -A TUNNEL=()
    tunnel_access_read check "$@" || return
    if [ -n "${TUNNEL[ip]:-}" ]; then
        command -v timeout >/dev/null 2>&1 || { echo "--ip needs the timeout command on this computer." >&2; return 1; }
        if host_has_v4 "${TUNNEL[ip]}"; then
            echo "${TUNNEL[ip]} is this host's own address, so a connection to it from here passes no firewall. Run this on another computer." >&2
            return 2
        fi
    fi
    echo "https://${TUNNEL[host]}, asked without cookies:"
    tunnel_paths || rc=$?
    case "$rc" in
        1) tunnel_stop_open || true ;;
        4) echo "Not every answer was the login of ${TUNNEL[team]}.cloudflareaccess.com. This does not say whether Grafana is open to others, and nothing was stopped." >&2 ;;
    esac
    # This host's own Grafana, when this host has that tunnel.
    if [ "$(env_get CLOUDFLARE_TUNNEL_HOST)" = "${TUNNEL[host]}" ] && edition_has_profile tunnel; then
        tunnel_sso_status || [ "$rc" != 0 ] || rc=3
    fi
    if [ -n "${TUNNEL[ip]:-}" ]; then
        tunnel_ports || [ "$rc" != 0 ] || rc=3
    else
        echo "Ports 3000 and 8086 were not looked at. From a computer outside this network: smoking-pi tunnel check ${TUNNEL[host]} --team ${TUNNEL[team]} --ip PUBLIC-ADDRESS"
    fi
    echo "Not seen by this check: an Access exception on another path of the name (a Bypass policy, a second application), who your policy lets in, and ports on an IPv6 address."
    return "$rc"
}

tunnel_access_status() {
    local host connector
    host="$(env_get CLOUDFLARE_TUNNEL_HOST)"
    connector="$(tunnel_connector)"
    if [ "$connector" = unknown ] && { [ -n "$host" ] || profile_on tunnel; }; then
        echo "Grafana behind Cloudflare Access: Docker did not answer, so whether its connector runs here is not known."
        return 0
    fi
    if [ "$connector" = yes ] && ! profile_on tunnel; then
        echo "Grafana behind Cloudflare Access: turned off, but its connector is STILL HERE. Remove it: $(cli_name) tunnel disable"
        return 0
    fi
    [ -n "$host" ] || return 0
    if profile_on tunnel; then
        echo "Grafana behind Cloudflare Access: https://$host, connector $(compose ps --format '{{.Status}}' cloudflared 2>/dev/null | grep . || echo "not running"). Check it: $(cli_name) tunnel check"
        tunnel_checked_here || echo "This machine has not checked the name, or 'tunnel enable' did not finish, so the next start turns the tunnel off. To keep it: $(cli_name) tunnel enable"
    else
        echo "Grafana behind Cloudflare Access: off (https://$host). Turn it on: $(cli_name) tunnel enable"
    fi
    tunnel_sso_status || true
}

cmd_tunnel() {
    local action="${1:-status}"; [ $# -gt 0 ] && shift
    case "$action" in
        status) tunnel_access_status; tunnel_status ;;
        start) tunnel_start "$@" ;;
        stop) tunnel_stop ;;
        enable) tunnel_enable "$@" ;;
        disable) tunnel_disable "$@" ;;
        check) tunnel_check "$@" ;;
        sso) tunnel_sso "$@" ;;
        -h|--help) usage ;;
        *) echo "unknown tunnel action: $action (status, start, stop, enable, disable, check, sso)" >&2; return 2 ;;
    esac
}
