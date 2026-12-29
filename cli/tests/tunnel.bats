#!/usr/bin/env bats
# `smoking-pi tunnel enable | disable | check | sso`: Grafana behind Cloudflare
# Access, against local HTTPS servers that answer as Cloudflare and as an open
# Grafana do (fake_edge.py), and a fake docker. Nothing here reaches
# Cloudflare: the fake curl sends every request to one of those servers.
#   bats cli/tests/tunnel.bats
#
# As in cli.bats, "this never happens" is `if cmd; then false; fi`.

setup() {
    REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
    CLI="$REPO/cli/smoking-pi"
    cd "$BATS_TEST_TMPDIR"
    # A tree of its own, because the stack lock is on the edition's directory: a
    # `smoking-pi` that somebody runs from this checkout does not wait for a test.
    mkdir -p tree/editions/pro
    ln -s "$REPO"/{shared,cli,packaging,docs,CITATION.cff} tree/
    ln -s "$REPO"/editions/{basic,standard} tree/editions/
    ln -s "$REPO"/editions/pro/{*,.env.template} tree/editions/pro/
    export HOME="$PWD/home" SMOKING_PI_HOME="$PWD/tree" SMOKING_PI_DEFAULTS=/dev/null
    export SMOKING_PI_ENV_FILE="$PWD/env" SMOKING_PI_HOST_DATA="$PWD/none"
    export SMOKING_PI_HOST_ETC="$PWD/etc" SMOKING_PI_HOST_SERIAL="$PWD/serial"
    export CALLS="$PWD/calls" DOCKER_ENV="$PWD/docker-env" EDGE="$PWD/edge" CONNECTOR="$PWD/connector" GRAFANA="$PWD/grafana"
    export REQUESTS="$PWD/requests"
    unset SMOKING_PI_PACKAGED SMOKING_PI_EDITION
    # Not the repository's, which `purge --config` would empty.
    export SMOKING_PI_CONFIG_DIR="$PWD/config" SMOKING_PI_OUTPUT_DIR="$PWD/output"
    export SMOKING_PI_VERSION=9.9.9 SMOKING_PI_AVAHI_FILE="$PWD/avahi/smoking-pi.service"
    mkdir "$HOME" bin etc
    echo 0123456789abcdef0123456789abcdef > etc/machine-id
    : > etc/localtime
    : > "$CALLS"; : > "$DOCKER_ENV"; : > "$REQUESTS"
    # An env file of before this command: without its three keys.
    printf 'COMPOSE_PROFILES=influxdb,mcp\nGF_SECURITY_ADMIN_PASSWORD=x\n' > "$SMOKING_PI_ENV_FILE"
    chmod 600 "$SMOKING_PI_ENV_FILE"

    ACCOUNT=0123456789abcdef0123456789abcdef
    TOKEN="$(token "$ACCOUNT")"

    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 2 \
        -keyout key.pem -out cert.pem -subj /CN=grafana.example.com \
        -addext subjectAltName=DNS:grafana.example.com 2>/dev/null
    python3 "$REPO/cli/tests/fake_edge.py" cert.pem key.pem ports "$REQUESTS" 3>&- &
    FAKE_PID=$!
    for _ in $(seq 200); do [ ! -f ports ] || break; sleep 0.05; done
    [ -f ports ]
    edge access

    # Every program the command runs, with its arguments, which `ps` shows.
    local real name
    for name in awk cat chmod cut dirname flock grep head mktemp paste python3 sed sort tail tr; do
        real="$(command -v "$name")"
        printf '#!/bin/sh\nprintf "%%s\\n" "%s $*" >> "$CALLS"\nexec "%s" "$@"\n' "$name" "$real" > "bin/$name"
    done
    cat > bin/curl <<STUB
#!/bin/sh
echo "curl \$*" >> "$CALLS"
[ "\$1" = -q ] || exit 97
shift
exec "$(command -v curl)" -q --noproxy '*' --cacert "$PWD/cert.pem" \
    --connect-to "grafana.example.com:443:127.0.0.1:\$(cat "$EDGE")" \
    --connect-to "203.0.113.9:\${LEAD_AT:-8443}:127.0.0.1:\${LEAD_PORT:-1}" "\$@"
STUB
    REAL_TIMEOUT="$(command -v timeout)"
    # tcp_open's: the last two arguments are the address and the port. One of
    # OPEN_PORTS is a server's here, and any other is port 1, where none listens.
    cat > bin/timeout <<STUB
#!/bin/sh
while [ \$# -gt 2 ]; do shift; done
case "\$1 \$OPEN_PORTS " in "203.0.113.9 "*" \$2 "*|"203.0.113.9 \$2 "*) port="$(port grafana)" ;; *) port=1 ;; esac
exec "$(command -v timeout)" 3 bash -c 'exec 3<>"/dev/tcp/127.0.0.1/\$1"' _ "\$port"
STUB
    # UP_FAILS: the connector does not connect; a token here fails only that
    # one. OPENS: the name loses its login once the connector is up. SIGNAL: what
    # reaches the command, whose process is in the file `pid`, meanwhile.
    # The file GRAFANA is Grafana's container: its JWT settings. With it,
    # GRAFANA.stopped: it does not run. GRAFANA_FAILS: `sso`, Compose does not make
    # one that takes tokens; a tag, one that takes this tag's; `own`, one that takes none. GRAFANA_STAYS: no `rm`.
    # STATE: how a Grafana that is not stopped is, for `running`.
    # SIGNAL_AT: `CALL before` or `CALL after`: Ctrl-C, to every program of the command
    # (whose process group is in `pid`), once, before or after what CALL does: ps,
    # inspect, stop, rm or up of Grafana here, or mv of the env file.
    # STOP_WAITS: `stop` ends once this file is there, or after 20 seconds.
    # GRAFANA_SIGNAL: what reaches the command (in `pid`) while Grafana is made, once:
    # `before` the new container is there, or `after` it runs.
    cat > bin/docker <<'STUB'
#!/bin/sh
echo "docker $*" >> "$CALLS"
env >> "$DOCKER_ENV"
grafana_made() {
    case "$*" in *" -f docker-compose.access-login.yml "*)
        [ "$GRAFANA_FAILS" != sso ] || exit 1
        [ -z "$GRAFANA_FAILS" ] || ! grep -qx "CLOUDFLARE_ACCESS_AUD=$GRAFANA_FAILS" "$SMOKING_PI_ENV_FILE" || exit 1
        team="$(sed -n 's/^CLOUDFLARE_ACCESS_TEAM=//p' "$SMOKING_PI_ENV_FILE")"
        aud="$(sed -n 's/^CLOUDFLARE_ACCESS_AUD=//p' "$SMOKING_PI_ENV_FILE")"
        sed -n "s/^ *\(GF_[A-Z_]*\): ['\"]\(.*\)['\"]\$/\1=\2/p" "$SMOKING_PI_HOME/editions/pro/docker-compose.access-login.yml" \
            | sed "s/\${CLOUDFLARE_ACCESS_TEAM:?}/$team/g; s/\${CLOUDFLARE_ACCESS_AUD:?}/$aud/g" > "$GRAFANA" ;;
    *) [ "$GRAFANA_FAILS" != own ] || exit 1; : > "$GRAFANA" ;;
    esac
}
case "$*" in
    "ps -aq "*service=grafana) "$BATS_TEST_TMPDIR/bin/ctrl_c" ps before || trap '"$BATS_TEST_TMPDIR/bin/ctrl_c" ps after || true' EXIT ;;
    "inspect -f "*" ba9876543210") "$BATS_TEST_TMPDIR/bin/ctrl_c" inspect before || trap '"$BATS_TEST_TMPDIR/bin/ctrl_c" inspect after || true' EXIT ;;
    "stop -t 30 ba9876543210") "$BATS_TEST_TMPDIR/bin/ctrl_c" stop before || trap '"$BATS_TEST_TMPDIR/bin/ctrl_c" stop after || true' EXIT ;;
    "rm -f ba9876543210") "$BATS_TEST_TMPDIR/bin/ctrl_c" rm before || trap '"$BATS_TEST_TMPDIR/bin/ctrl_c" rm after || true' EXIT ;;
    *" up "*" grafana") "$BATS_TEST_TMPDIR/bin/ctrl_c" up before || trap '"$BATS_TEST_TMPDIR/bin/ctrl_c" up after || true' EXIT ;;
esac
grafana_starts() { grafana_made "$*"; rm -f "$GRAFANA.stopped"; }
case "$*" in
    *" -f docker-compose.role-probe.yml "*" config --services") printf 'influxdb\npostgres\nsmokeping\n' ;;
    *" exec -T fleet-agent python -m fleet.status"*) echo '{"state":"enrolled","enrolled":true,"data":{"capable":true}}' ;;
    *" config --services") printf 'influxdb\ngrafana\npostgres\nsmokeping\n' ;;
    # The connector's restart policy is what its file holds.
    *" up --no-start "*" cloudflared") echo unless-stopped > "$CONNECTOR" ;;
    "update --restart $UPDATE_FAILS 0123456789ab") echo "update refused" >&2; exit 1 ;;
    "update --restart "*" 0123456789ab") echo "$3" > "$CONNECTOR" ;;
    *" up "*" cloudflared")
        [ -e "$CONNECTOR" ] || echo unless-stopped > "$CONNECTOR"
        [ -z "$OPENS" ] || echo "$OPENS" > "$EDGE"
        [ -z "$SIGNAL" ] || kill -s "$SIGNAL" "$(cat "$BATS_TEST_TMPDIR/pid")"
        [ "$UP_FAILS" != 1 ] || exit 1
        # (`once`: only the first one.)
        if [ "$UP_FAILS" = once ] && [ ! -e "$BATS_TEST_TMPDIR/failed" ]; then touch "$BATS_TEST_TMPDIR/failed"; exit 1; fi
        [ -z "$UP_FAILS" ] || ! grep -q "=$UP_FAILS$" "$SMOKING_PI_ENV_FILE" || exit 1 ;;
    "rm -f 0123456789ab") [ -z "$RM_FAILS" ] || exit 1; rm -f "$CONNECTOR" ;;
    *" restart "*cloudflared) touch "$CONNECTOR" ;;
    "ps -aq "*project=pro*service=grafana) [ -z "$PS_FAILS" ] || exit 1; [ ! -e "$GRAFANA" ] || echo ba9876543210 ;;
    "inspect -f "*" ba9876543210")
        [ -z "$INSPECT_FAILS" ] || exit 1
        if [ -e "$GRAFANA.stopped" ]; then echo exited; else echo "${STATE:-running}"; fi
        cat "$GRAFANA" ;;
    "stop -t 30 ba9876543210")
        [ "$GRAFANA_STAYS" != running ] || exit 1
        touch "$GRAFANA.stopped"
        waits=400
        while [ -n "$STOP_WAITS" ] && [ ! -e "$STOP_WAITS" ] && [ "$waits" -gt 0 ]; do waits=$((waits - 1)); sleep 0.05; done ;;
    "rm -f ba9876543210") [ -z "$GRAFANA_STAYS" ] || exit 1; rm -f "$GRAFANA" "$GRAFANA.stopped" ;;
    *" up --no-start "*" grafana") grafana_made "$*"; touch "$GRAFANA.stopped" ;;
    *" up "*" grafana")
        sent=0
        if [ -n "$GRAFANA_SIGNAL" ] && [ ! -e "$BATS_TEST_TMPDIR/signaled" ]; then
            touch "$BATS_TEST_TMPDIR/signaled"; sent=1
            [ "$GRAFANA_SIGNAL" != before ] || { kill -s TERM "$(cat "$BATS_TEST_TMPDIR/pid")"; exit 1; }
        fi
        grafana_starts "$*"
        [ "$sent" = 0 ] || kill -s TERM "$(cat "$BATS_TEST_TMPDIR/pid")" ;;
    # (As it was made.)
    *" restart influxdb"*|*" restart smokeping") ;;
    *" restart"*) rm -f "$GRAFANA.stopped" ;;
    *" down"*) rm -f "$GRAFANA" "$GRAFANA.stopped" ;;
    *" up "*" influxdb"*|*" up "*" smokeping") ;;
    # The whole stack: the connector too, with its profile.
    *" up "*) grafana_starts "$*"
        case ",$COMPOSE_PROFILES," in *,tunnel,*|*\**) touch "$CONNECTOR" ;; esac ;;
    "volume ls "*) [ -z "$VOLUMES" ] || echo pro_influxdb-data ;;
    *":/to alpine"*" tar czf /to/"*)
        all="$*"; to="${all%%:/to alpine*}"; name="${all##* /to/}"
        tar czf "${to##* }/${name%% *}" -T /dev/null ;;
    # A service that the profiles do not have, which `up` leaves there.
    "ps -a --filter "*project=pro" --format "*) echo "mcp-server pro-mcp-server-1" ;;
    *" config "*) echo '{"name":"pro","volumes":{"influxdb-data":{"name":"pro_influxdb-data"}},"services":{"influxdb":{"volumes":[{"type":"volume","source":"influxdb-data"}]}}}' ;;
    "ps -aq "*project=pro*service=cloudflared) [ -z "$PS_FAILS" ] || exit 1; [ ! -e "$CONNECTOR" ] || echo 0123456789ab ;;
    *" logs "*" cloudflared") echo "ERR Unauthorized: Invalid tunnel secret" ;;
    *" ps --format "*" cloudflared") echo "Up 2 minutes (healthy)" ;;
esac
STUB
    cat > bin/ctrl_c <<'STUB'
#!/bin/sh
[ "$SIGNAL_AT" = "$1 $2" ] && [ ! -e "$BATS_TEST_TMPDIR/signaled" ] || exit 1
touch "$BATS_TEST_TMPDIR/signaled"
kill -s INT -- "-$(cat "$BATS_TEST_TMPDIR/pid")"
sleep 0.3
STUB
    cat > bin/mv <<STUB
#!/bin/sh
echo "mv \$*" >> "$CALLS"
case "\$*" in *" $SMOKING_PI_ENV_FILE") "$PWD/bin/ctrl_c" mv before ;; esac
"$(command -v mv)" "\$@" || exit
case "\$*" in *" $SMOKING_PI_ENV_FILE") "$PWD/bin/ctrl_c" mv after ;; esac
exit 0
STUB
    printf '#!/bin/sh\necho "2: eth0    inet 192.0.2.10/24 brd 192.0.2.255"\n' > bin/ip
    printf '#!/bin/sh\nexit 1\n' > bin/systemctl
    chmod +x bin/*
    PATH="$PWD/bin:$PATH"
}

teardown() {
    # A `stop` that a failed test left waiting.
    touch "$BATS_TEST_TMPDIR/go"
    [ -z "${STOPPING:-}" ] || wait "$STOPPING" || true
    [ -z "${FAKE_PID:-}" ] || kill "$FAKE_PID" 2>/dev/null || true
    # (Not in a test whose last step is a Docker that refuses, or an edit by hand.)
    [ -e stale ] || described
}

# What holds after any command, however it ended: no Grafana runs that takes tokens
# which the env file does not describe.
described() {
    [ -e "$GRAFANA" ] && [ ! -e "$GRAFANA.stopped" ] && grep -q GF_AUTH_JWT_ "$GRAFANA" || return 0
    profiles_have_tunnel && [ "$(accepts)" = "$(setting CLOUDFLARE_ACCESS_TEAM) $(setting CLOUDFLARE_ACCESS_AUD)" ]
}

# `smoking-pi $@` in a process group of its own, as on a terminal, with SIGNAL_AT $1.
interrupted() {
    rm -f signaled
    # shellcheck disable=SC2016
    SIGNAL_AT="$1" run setsid -w bash -c 'echo $$ > "$BATS_TEST_TMPDIR/pid"; exec "$0" "$@"' "$CLI" "${@:2}"
    [ -e signaled ]
    [ "$status" -ne 0 ]
    described
    # No copy of the passwords, but in the moment before it becomes the env file.
    [ "$1" = "mv before" ] || [ -z "$(compgen -G "$BATS_TEST_TMPDIR/.env.*")" ]
    rm -f "$BATS_TEST_TMPDIR"/.env.*
}

# A tunnel token as Cloudflare makes one, for account $1.
token() {
    python3 -c '
import base64, json, sys
secret = base64.b64encode(b"not a real secret, 32 bytes long").decode()
print(base64.b64encode(json.dumps({"a": sys.argv[1], "t": "11111111-2222-4333-8444-555555555555", "s": secret}).encode()).decode())' "$1"
}

port() { awk -v n="$1" '$1 == n { print $2 }' "$BATS_TEST_TMPDIR/ports"; }

# Which server answers at the public name.
edge() { port "$1" > "$EDGE"; }

enable() { "$CLI" tunnel enable grafana.example.com --team example <<< "$TOKEN"; }

profiles_have_tunnel() { [[ ",$(setting COMPOSE_PROFILES)," == *,tunnel,* ]]; }

setting() { sed -n "s/^$1=//p" "$SMOKING_PI_ENV_FILE"; }

@test "enable starts the connector when the name asks for Access's login, and remembers all it needs" {
    run enable
    [ "$status" -eq 0 ]
    [ -e "$CONNECTOR" ]
    [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp,tunnel ]
    [ "$(setting CLOUDFLARE_TUNNEL_TOKEN)" = "$TOKEN" ]
    [ "$(setting CLOUDFLARE_TUNNEL_HOST)" = grafana.example.com ]
    [ "$(setting CLOUDFLARE_ACCESS_TEAM)" = example ]
    [ "$(stat -c %a "$SMOKING_PI_ENV_FILE")" = 600 ]
    # Asked before the connector starts, and after.
    [ "$(cat "$REQUESTS")" = "$(for _ in 1 2; do printf 'access %s -\n' /api/health / /d/access-check; done)" ]
    # Only the connector is started: no other service is named or recreated.
    [ "$(grep -c '^docker compose .* up .* cloudflared$' "$CALLS")" -eq "$(grep -c '^docker compose .* up ' "$CALLS")" ]
    # A new token needs a new container.
    grep -q ' up --no-start --force-recreate cloudflared$' "$CALLS"
    [ "$(cat "$CONNECTOR")" = unless-stopped ]
    [[ "$output" == *"config set GRAFANA_TUNNEL_URL https://grafana.example.com"* ]]
}

@test "the token is in no program's arguments, in nothing docker is given, and in no output" {
    run enable
    [ "$status" -eq 0 ]
    printf '%s\n' "$output" > said
    # A second token over the first one: the other way env_set writes.
    local first="$TOKEN"
    TOKEN="$(token fedcba9876543210fedcba9876543210)"
    run enable
    [ "$status" -eq 0 ]
    [ "$(setting CLOUDFLARE_TUNNEL_TOKEN)" = "$TOKEN" ]
    printf '%s\n' "$output" >> said
    "$CLI" tunnel >> said
    "$CLI" config list >> said
    "$CLI" config get CLOUDFLARE_TUNNEL_TOKEN >> said
    # (The shims do record arguments, and docker its environment.)
    grep -q '^awk -v k=CLOUDFLARE_TUNNEL_TOKEN' "$CALLS"
    grep -q '^COMPOSE_PROFILES=influxdb,mcp,tunnel' "$DOCKER_ENV"
    # (Not with grep: its shim would record the token.)
    local seen
    seen="$(cat "$CALLS" "$DOCKER_ENV" "$REQUESTS" said)"
    [[ "$seen" != *"$first"* && "$seen" != *"$TOKEN"* ]]
}

@test "on a terminal the token is asked for and not shown, and Enter keeps the one that is set" {
    run bash -c "printf '%s\n' '$TOKEN' | SHELL=/bin/bash '$(command -v script)' -qec '$CLI tunnel enable grafana.example.com --team example' /dev/null"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Tunnel token (it is not shown): "* ]]
    [ "$(setting CLOUDFLARE_TUNNEL_TOKEN)" = "$TOKEN" ]
    run bash -c "printf '\n' | SHELL=/bin/bash '$(command -v script)' -qec '$CLI tunnel enable' /dev/null"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Enter keeps the one that is set"* ]]
    [ "$(setting CLOUDFLARE_TUNNEL_TOKEN)" = "$TOKEN" ]
}

@test "what is not a tunnel token is refused, not repeated, and changes nothing" {
    local before wrong
    before="$(cat "$SMOKING_PI_ENV_FILE")"
    for wrong in "" hunter2-hunter2 "${TOKEN:0:60}" "cloudflared service install $TOKEN" \
                 "$(printf '{"a": "x"}' | base64)" "$(token not-an-account)"; do
        run "$CLI" tunnel enable grafana.example.com --team example <<< "$wrong"
        [ "$status" -eq 2 ]
        [[ "$output" == *"Nothing was changed."* ]]
        [ -z "$wrong" ] || [[ "$output" != *"$wrong"* ]]
        [ "$(cat "$SMOKING_PI_ENV_FILE")" = "$before" ]
        [ ! -e "$CONNECTOR" ]
    done
    run "$CLI" tunnel enable grafana.example.com --team example "$TOKEN"
    [ "$status" -eq 2 ]
    [[ "$output" == *"Not as an argument"* && "$output" != *"$TOKEN"* ]]
}

@test "enable starts nothing at a name that Access does not protect" {
    local before kind want
    before="$(cat "$SMOKING_PI_ENV_FILE")"
    while read -r kind want; do
        edge "$kind"
        run enable
        [ "$status" -eq "$want" ]
        [[ "$output" == *"the connector was not started"* ]]
        [ ! -e "$CONNECTOR" ]
        [ "$(cat "$SMOKING_PI_ENV_FILE")" = "$before" ]
    done <<< "grafana 1
partial 1
nothing 4
other 4"
    if grep -q '^docker compose .* up ' "$CALLS"; then false; fi
}

@test "a name that loses its login once the connector runs has the connector stopped" {
    OPENS="$(port grafana)" run enable
    [ "$status" -eq 1 ]
    [[ "$output" == *"https://grafana.example.com/api/health: 200, WITHOUT A LOGIN"* ]]
    [[ "$output" == *"STOPPED"* ]]
    [ ! -e "$CONNECTOR" ]
    [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp ]
}

@test "a connector that does not connect is turned off, with its last lines" {
    UP_FAILS=1 run enable
    [ "$status" -eq 5 ]
    [[ "$output" == *"Invalid tunnel secret"* ]]
    [ ! -e "$CONNECTOR" ]
    [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp ]
}

@test "check passes on a name behind Access, sends no cookie, and says what it does not see" {
    enable
    "$CLI" up
    # What a person's own curl would add.
    printf 'cookie = "CF_Authorization=x"\nlocation\n' > "$HOME/.curlrc"
    : > "$REQUESTS"
    run "$CLI" tunnel check
    [ "$status" -eq 0 ]
    [ "$(grep -c 'the login of example.cloudflareaccess.com' <<< "$output")" -eq 3 ]
    [[ "$output" == *"Ports 3000 and 8086 were not looked at"* ]]
    [[ "$output" == *"Not seen by this check: an Access exception on another path"* ]]
    if grep -v ' -$' "$REQUESTS"; then false; fi
    [ -e "$CONNECTOR" ]
}

@test "check stops the connector of a name that answers without a login, for good" {
    enable
    local kind
    for kind in grafana partial; do
        edge access; enable
        edge "$kind"
        run "$CLI" tunnel check
        [ "$status" -eq 1 ]
        [[ "$output" == *"WITHOUT A LOGIN"* ]]
        [[ "$output" == *"STOPPED"* ]]
        [ ! -e "$CONNECTOR" ]
        # No later `up` starts it.
        [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp ]
    done
}

@test "check stops the connector for an open name that it was not enabled for" {
    # Another route of the same tunnel, with no Access application.
    enable
    sed -i 's/^CLOUDFLARE_TUNNEL_HOST=.*/CLOUDFLARE_TUNNEL_HOST=other.example.com/' "$SMOKING_PI_ENV_FILE"
    edge grafana
    run "$CLI" tunnel check grafana.example.com --team example
    [ "$status" -eq 1 ]
    [[ "$output" == *"STOPPED"* ]]
    [ ! -e "$CONNECTOR" ]
    [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp ]
}

@test "check and disable find a connector that the profile does not name" {
    local action
    for action in check disable; do
        edge access; enable
        sed -i 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=influxdb/' "$SMOKING_PI_ENV_FILE"
        run "$CLI" tunnel
        [[ "$output" == *"STILL HERE"* ]]
        edge grafana
        run "$CLI" tunnel "$action"
        [[ "$output" != *"no connector"* && "$output" != *"off already"* ]]
        [ ! -e "$CONNECTOR" ]
    done
    # Docker does not say: not the same as none.
    touch "$CONNECTOR"
    PS_FAILS=1 run "$CLI" tunnel check
    [ "$status" -eq 1 ]
    [[ "$output" == *"Docker did not say"*"Docker did NOT remove the connector"* ]]
    [[ "$output" != *"STOPPED"* ]]
}

@test "a connector that Docker does not remove is never called stopped, and disable tries again" {
    failed() {
        [[ "$output" == *"Docker did NOT remove the connector"* ]]
        [[ "$output" != *"STOPPED"* && "$output" != *"connector is off"* && "$output" != *"is off"* ]]
        [ -e "$CONNECTOR" ]
    }
    enable
    edge grafana
    RM_FAILS=1 run "$CLI" tunnel check
    [ "$status" -eq 1 ]
    failed
    RM_FAILS=1 run "$CLI" tunnel disable
    [ "$status" -eq 1 ]
    failed
    # No boot starts it meanwhile.
    [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp ]
    run "$CLI" tunnel disable
    [ "$status" -eq 0 ]
    [ ! -e "$CONNECTOR" ]
    edge access
    RM_FAILS=1 UP_FAILS=1 run enable
    [ "$status" -eq 5 ]
    failed
    RM_FAILS=1 OPENS="$(port grafana)" run enable
    [ "$status" -eq 1 ]
    failed
}

@test "restore leaves the tunnel off, keeps its token, and says how to turn it on" {
    local list
    for list in influxdb,tunnel "influxdb, tunnel"; do
        # Taken with the tunnel on; off since, and the name has lost its login.
        rm -rf b; mkdir -p b/volumes
        printf 'edition=pro\nproject=pro\nonline=0\n' > b/manifest
        printf "COMPOSE_PROFILES='%s'\nCLOUDFLARE_TUNNEL_TOKEN=%s\nCLOUDFLARE_TUNNEL_HOST=grafana.example.com\nCLOUDFLARE_ACCESS_TEAM=example\nCLOUDFLARE_TUNNEL_CHECKED_ON=x\n" "$list" "$TOKEN" > b/env
        tar czf b/volumes/influxdb-data.tgz -T /dev/null
        run "$CLI" restore b --force --yes
        [ "$status" -eq 0 ]
        [[ "$output" == *"The tunnel to Grafana is turned off"*"tunnel enable"* ]]
        [ ! -e "$CONNECTOR" ]
        [ "$(setting COMPOSE_PROFILES)" = influxdb ]
        [ "$(setting CLOUDFLARE_TUNNEL_TOKEN)" = "$TOKEN" ]
        [ -z "$(setting CLOUDFLARE_TUNNEL_CHECKED_ON)" ]
        run "$CLI" up
        [ ! -e "$CONNECTOR" ]
    done
    # One that runs meanwhile goes too: `down` leaves it, its profile being off.
    touch "$CONNECTOR"
    run "$CLI" restore b --force --yes --no-start
    [ "$status" -eq 0 ]
    [ ! -e "$CONNECTOR" ]
}

# The profiles that the stub of `docker compose` was given last.
handed() { grep '^COMPOSE_PROFILES=' "$DOCKER_ENV" | tail -1 | cut -d= -f2; }

@test "the CLI and Compose read every list alike, and no way to write it starts the connector" {
    local value on
    while IFS='|' read -r on value; do
        # (A tab, which this table could not show.)
        printf 'COMPOSE_PROFILES=%b\nCLOUDFLARE_TUNNEL_TOKEN=%s\n' "$value" "$TOKEN" > "$SMOKING_PI_ENV_FILE"
        echo "$value"
        : > "$DOCKER_ENV"
        "$CLI" logs
        case ",$(handed)," in *,tunnel,*) [ "$on" = yes ] ;; *) [ "$on" = no ] ;; esac
        [[ "$(handed)" != *[\"\'[:space:]]* ]]
        run "$CLI" enable
        case "$on" in
            yes) grep -qE '^ *tunnel +on ' <<< "$output" ;;
            *) grep -qE '^ *tunnel +off ' <<< "$output" ;;
        esac
        run "$CLI" up
        [ "$status" -eq 0 ]
        [ ! -e "$CONNECTOR" ]
        [ "$on" = no ] || [[ "$output" == *"has not checked"* ]]
        run "$CLI" enable
        grep -qE '^ *tunnel +off ' <<< "$output"
    done <<'TABLE'
yes|"influxdb,tunnel"
yes|"tunnel,influxdb"
yes|influxdb,"tunnel"
yes|'influxdb,tunnel'\x20
yes|influxdb,tunnel
yes|influxdb, tunnel
yes|influxdb,\ttunnel\t,mcp
yes|influxdb,'tunnel',"mcp"
yes|"influxdb,'tunnel'"
yes|" tunnel ",influxdb
yes|*,tunnel
yes|"*,tunnel"
yes|influxdb\nCOMPOSE_PROFILES=influxdb,tunnel
no|influxdb,tunnel\nCOMPOSE_PROFILES=influxdb
no|*
no|'*'
no|"influxdb, *"
no|influxdb,tunnels
no|influxdb,Tunnel
no|influxdb
no|
no|""
TABLE
    # The two others that write the list.
    printf 'COMPOSE_PROFILES=influxdb\nCLOUDFLARE_TUNNEL_TOKEN=%s\n' "$TOKEN" > "$SMOKING_PI_ENV_FILE"
    for value in '"influxdb,tunnel"' "influxdb,'tunnel'" 'influxdb,"tunnel"'; do
        run "$CLI" config set COMPOSE_PROFILES "$value"
        [ "$status" -eq 2 ]
        rm -rf b; mkdir -p b/volumes
        printf 'edition=pro\nproject=pro\nonline=0\n' > b/manifest
        printf 'COMPOSE_PROFILES=%s\nCLOUDFLARE_TUNNEL_TOKEN=%s\n' "$value" "$TOKEN" > b/env
        tar czf b/volumes/influxdb-data.tgz -T /dev/null
        run "$CLI" restore b --force --yes
        [ "$status" -eq 0 ]
        [ ! -e "$CONNECTOR" ]
        [ "$(setting COMPOSE_PROFILES)" = influxdb ]
    done
}

@test "a list with * runs as before, and is never the tunnel" {
    local list args
    for list in "*" "influxdb, *"; do
        rm -rf b
        printf 'COMPOSE_PROFILES=%s\n' "$list" > "$SMOKING_PI_ENV_FILE"
        for args in up restart "upgrade --skip-doctor" "backup b" "restore b --force --yes" "config set COMPOSE_PROFILES alerts,*"; do
            : > "$DOCKER_ENV"
            set -f
            # shellcheck disable=SC2086
            run "$CLI" $args
            set +f
            echo "$args: $output"
            [ "$status" -eq 0 ]
            [[ "$output" != *"unnel to Grafana"* ]]
            [ "$(handed)" = alerts,clickhouse,dns,fleet,fleet-lead,inference,influxdb,mcp,pathmeter ] || { handed; false; }
            [ ! -e "$CONNECTOR" ]
        done
        [ "$(setting COMPOSE_PROFILES)" = "alerts,*" ]
    done
    # A light probe's overlay has a profile of its own for what it leaves out.
    echo SMOKING_PI_ROLE=probe >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" up
    [[ "$(handed)" == *mcp* && "$(handed)" != *excluded* ]]
    # With the tunnel's name beside it, after its check.
    printf 'COMPOSE_PROFILES=*\n' > "$SMOKING_PI_ENV_FILE"
    enable
    [ "$(setting COMPOSE_PROFILES)" = "*,tunnel" ]
    run "$CLI" up
    [[ ",$(handed)," == *,tunnel,* ]]
    run "$CLI" tunnel disable
    [ "$status" -eq 0 ]
    [ "$(setting COMPOSE_PROFILES)" = "*" ]
    run "$CLI" up
    [ ! -e "$CONNECTOR" ]
}

@test "a restore that cannot remove the connector stops, says so, and leaves its profile off" {
    rm -rf b; mkdir -p b/volumes
    printf 'edition=pro\nproject=pro\nonline=0\n' > b/manifest
    printf 'COMPOSE_PROFILES=influxdb,tunnel\nCLOUDFLARE_TUNNEL_TOKEN=%s\n' "$TOKEN" > b/env
    tar czf b/volumes/influxdb-data.tgz -T /dev/null
    enable
    RM_FAILS=1 run "$CLI" restore b --force --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"The restore stopped before the config and the volumes"* ]]
    [ "$(setting COMPOSE_PROFILES)" = influxdb ]
    [ -z "$(find . -maxdepth 1 -name '.env.*')" ]
    # Again, over the env file that the first one put there.
    RM_FAILS=1 run "$CLI" restore b --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"The restore stopped before the volumes"* ]]
    run "$CLI" restore b --yes
    [ "$status" -eq 0 ]
    [ ! -e "$CONNECTOR" ]
}

@test "restore says that a backup has no env file" {
    rm -rf b; mkdir -p b/volumes
    printf 'edition=pro\nproject=pro\nonline=0\n' > b/manifest
    tar czf b/volumes/influxdb-data.tgz -T /dev/null
    run "$CLI" restore b --force --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"nothing was changed: the backup has no env file"* ]]
}

# A machine with the settings of the one that checked the name.
other_machine() { echo fedcba9876543210fedcba9876543210 > etc/machine-id; }

@test "the tunnel starts only on the machine that checked the name" {
    local args how
    for how in "machine id" "serial number" "no id" "not recorded"; do
        echo 0123456789abcdef0123456789abcdef > etc/machine-id
        printf '100000000001\0' > serial
        enable
        # The same one, with the containers gone.
        "$CLI" down
        rm -f "$CONNECTOR"
        run "$CLI" up
        [ "$status" -eq 0 ]
        [ -e "$CONNECTOR" ]
        profiles_have_tunnel
        case "$how" in
            "machine id") other_machine ;;
            # A copied card.
            "serial number") printf '100000000002\0' > serial ;;
            "no id") rm etc/machine-id ;;
            "not recorded") sed -i /CLOUDFLARE_TUNNEL_CHECKED_ON/d "$SMOKING_PI_ENV_FILE" ;;
        esac
        rm "$CONNECTOR"
        run "$CLI" up
        [ "$status" -eq 0 ]
        [[ "$output" == *"this machine has not checked"*"tunnel enable"* ]]
        [ ! -e "$CONNECTOR" ]
        if profiles_have_tunnel; then false; fi
        [ "$(setting CLOUDFLARE_TUNNEL_TOKEN)" = "$TOKEN" ]
    done
    # The others that start the stack.
    for args in "upgrade --skip-doctor" "restart" "enable pathmeter"; do
        echo 0123456789abcdef0123456789abcdef > etc/machine-id
        enable
        other_machine
        # shellcheck disable=SC2086
        run "$CLI" $args
        [[ "$output" == *"this machine has not checked"* ]]
        [ ! -e "$CONNECTOR" ]
    done
    # The recorded value is no machine id, and nobody sets it by hand.
    enable
    if grep -q "$(cat etc/machine-id)" "$SMOKING_PI_ENV_FILE"; then false; fi
    run "$CLI" config set CLOUDFLARE_TUNNEL_CHECKED_ON x
    [ "$status" -eq 2 ]
}

@test "nothing starts while the profile stays on for a name that this machine has not checked" {
    enable
    other_machine
    local real
    real="$(PATH="${PATH#*:}" command -v awk)"
    printf '#!/bin/sh\ncase "$*" in *k=COMPOSE_PROFILES*) exit 2 ;; esac\nexec "%s" "$@"\n' "$real" > bin/awk
    : > "$CALLS"
    run "$CLI" up
    [ "$status" -eq 1 ]
    [[ "$output" == *"Nothing was started."* ]]
    if grep -q '^docker compose .* up ' "$CALLS"; then false; fi
}

@test "enable needs a machine id: the system's, or on macOS the hardware's" {
    rm etc/machine-id
    printf '#!/bin/sh\nexit 1\n' > bin/ioreg; chmod +x bin/ioreg
    run enable
    [ "$status" -eq 2 ]
    [[ "$output" == *"has no id"* ]]
    [ ! -e "$CONNECTOR" ]
    printf '#!/bin/sh\necho "    \\"IOPlatformUUID\\" = \\"11111111-2222-3333-4444-555555555555\\""\n' > bin/ioreg
    run enable
    [ "$status" -eq 0 ]
    [ -n "$(setting CLOUDFLARE_TUNNEL_CHECKED_ON)" ]
    run "$CLI" up
    profiles_have_tunnel
    # Where macOS keeps it, with a PATH that does not have that.
    mkdir sbin; mv bin/ioreg sbin/ioreg
    SMOKING_PI_HOST_SBIN="$PWD/sbin" run "$CLI" up
    profiles_have_tunnel
}

@test "install --role lead changes a tunnel only where another machine checked the name" {
    # After `down`, refused or not, on the machine that did.
    local args
    enable
    "$CLI" down
    rm -f "$CONNECTOR"
    for args in "" "--database clickhouse" "--profiles mcp"; do
        # shellcheck disable=SC2086
        VOLUMES=1 run "$CLI" install --role lead $args --yes
        [ "$status" -ne 0 ]
        [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp,tunnel ]
    done
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\nFLEET_LEAD_URLS=https://192.0.2.99:8443\n' > "$SMOKING_PI_ENV_FILE"
    enable
    "$CLI" down
    rm -f "$CONNECTOR"
    run "$CLI" install --role lead --yes
    [ -e "$CONNECTOR" ]
    [ "$(setting COMPOSE_PROFILES)" = influxdb,fleet-lead,tunnel ]
    # Its disk on a new server, which the install refuses, then `up`.
    other_machine
    rm "$CONNECTOR"
    run "$CLI" install --role lead --listen 192.0.2.10 --yes
    [ "$status" -ne 0 ]
    run "$CLI" up
    [ ! -e "$CONNECTOR" ]
    [ "$(setting COMPOSE_PROFILES)" = influxdb,fleet-lead ]
}

@test "down and purge remove a connector whose profile is off, and disable finds one with no env file" {
    touch "$CONNECTOR"
    run "$CLI" down
    [ "$status" -eq 0 ]
    [ ! -e "$CONNECTOR" ]
    touch "$CONNECTOR"
    RM_FAILS=1 run "$CLI" purge --config --yes
    [ "$status" -ne 0 ]
    [[ "$output" == *"Docker did NOT remove the connector"* ]]
    [ -e "$SMOKING_PI_ENV_FILE" ]
    run "$CLI" purge --config --yes
    [ ! -e "$CONNECTOR" ]
    [ ! -e "$SMOKING_PI_ENV_FILE" ]
    touch "$CONNECTOR"
    run "$CLI" tunnel disable
    [ "$status" -eq 0 ]
    [[ "$output" != *"off already"* ]]
    [ ! -e "$CONNECTOR" ]
    [ ! -e "$SMOKING_PI_ENV_FILE" ]
}

@test "enable says which step failed, and keeps a connector that it cannot replace" {
    # Before it starts.
    UPDATE_FAILS=no run enable
    [ "$status" -eq 5 ]
    [[ "$output" == *"could not prepare the connector"* && "$output" != *"7844"* ]]
    [ ! -e "$CONNECTOR" ]
    # After the name has passed.
    UPDATE_FAILS=unless-stopped run enable
    [ "$status" -eq 5 ]
    [[ "$output" == *"did not set the connector to start again"*"cannot stay on"* ]]
    [[ "$output" != *"did not finish"* && "$output" != *"7844"* ]]
    [ ! -e "$CONNECTOR" ]
    if profiles_have_tunnel; then false; fi
    # Over one that runs.
    enable
    local before
    before="$(cat "$SMOKING_PI_ENV_FILE")"
    UPDATE_FAILS=unless-stopped run enable
    [ "$status" -eq 2 ]
    [[ "$output" == *"Nothing was changed"* ]]
    [ -e "$CONNECTOR" ]
    [ "$(cat "$SMOKING_PI_ENV_FILE")" = "$before" ]
    UPDATE_FAILS=no run enable
    [ "$status" -eq 5 ]
    [[ "$output" == *"OFF now"* ]]
}

@test "commands that change other profiles, and a new install, do not turn the tunnel on" {
    enable
    "$CLI" tunnel disable
    local args
    for args in "disable mcp" "enable pathmeter mcp" "upgrade --skip-doctor" up "role lead --stop-measuring"; do
        # shellcheck disable=SC2086
        run "$CLI" $args
        [ "$status" -eq 0 ]
    done
    [[ "$(setting COMPOSE_PROFILES)" == *fleet-lead* ]]
    [ ! -e "$CONNECTOR" ]
    if profiles_have_tunnel; then false; fi
    rm "$SMOKING_PI_ENV_FILE"
    local list
    for list in tunnel "mcp,tunnel" "*"; do
        run "$CLI" install --yes --profiles "$list"
        [ "$status" -eq 2 ]
        [ ! -e "$SMOKING_PI_ENV_FILE" ]
    done
}

@test "a new setting starts its own line when the env file has no last newline" {
    printf 'COMPOSE_PROFILES=influxdb\nGF_SECURITY_ADMIN_PASSWORD=secret' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" config set DIGEST_TZ UTC --no-apply
    [ "$status" -eq 0 ]
    [ "$(setting GF_SECURITY_ADMIN_PASSWORD)" = secret ]
    [ "$(setting DIGEST_TZ)" = UTC ]
    if grep -q '^$' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "the name of the connector is refused as a service, not as another command's argument" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet token --name cloudflared
    [[ "$output" != *"tunnel enable"* ]]
    grep -q '^docker compose .*fleet-lead python -m fleet.admin .*cloudflared' "$CALLS"
    run "$CLI" restart cloudflared
    [ "$status" -eq 2 ]
}

@test "an env file that cannot be written stays whole, and disable says that the profile is on" {
    enable
    local before real name
    before="$(cat "$SMOKING_PI_ENV_FILE")"
    # A full disk: what replaces a line fails, and what copies the file does.
    for name in awk cat; do
        real="$(PATH="${PATH#*:}" command -v "$name")"
        printf '#!/bin/sh\ncase "$*" in *k=COMPOSE_PROFILES*|*k=CLOUDFLARE_*|"$SMOKING_PI_ENV_FILE") exit 2 ;; esac\nexec "%s" "$@"\n' "$real" > "bin/$name"
    done
    run "$CLI" tunnel disable
    [ "$status" -eq 1 ]
    [[ "$output" == *"its profile is STILL ON"* && "$output" != *"is off"* ]]
    [ "$("$real" "$SMOKING_PI_ENV_FILE")" = "$before" ]
    [ ! -e "$CONNECTOR" ]
    # A key that the file does not have yet, under `||`.
    run bash -c 'ENV_FILE="$SMOKING_PI_ENV_FILE"; . "$0/cli/lib/env.sh"; env_set NEW_KEY x || echo refused' "$REPO"
    [[ "$output" == *"refused"* ]]
    [ "$("$real" "$SMOKING_PI_ENV_FILE")" = "$before" ]
    [ -z "$(find . -maxdepth 1 -name '.env.*')" ]
}

@test "an interrupted enable leaves no connector, no profile and the settings that were there" {
    local signal want
    while read -r signal want; do
        SIGNAL="$signal" run bash -c 'echo $$ > "$BATS_TEST_TMPDIR/pid"; exec "$0" tunnel enable grafana.example.com --team example' "$CLI" <<< "$TOKEN"
        [ "$status" -eq "$want" ]
        [[ "$output" == *"The connector is off"* ]]
        [ ! -e "$CONNECTOR" ]
        [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp ]
        [ -z "$(setting CLOUDFLARE_TUNNEL_TOKEN)" ]
    done <<< "INT 130
TERM 143
HUP 129"
    # Nothing can catch this one, as a power cut: Docker does not start the
    # connector again, no `up` does, and disable finds it.
    SIGNAL=KILL run bash -c 'echo $$ > "$BATS_TEST_TMPDIR/pid"; exec "$0" tunnel enable grafana.example.com --team example' "$CLI" <<< "$TOKEN"
    [ "$status" -eq 137 ]
    [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp ]
    [ "$(cat "$CONNECTOR")" = no ]
    run "$CLI" tunnel disable
    [ ! -e "$CONNECTOR" ]
}

@test "a connector that does not connect gives way to the one that ran before" {
    local first="$TOKEN"
    enable
    # The same token: to change the name, say.
    UP_FAILS=once run enable
    [ "$status" -eq 5 ]
    [[ "$output" == *"The connector runs with the settings that it had"* ]]
    [ "$(cat "$CONNECTOR")" = unless-stopped ]
    [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp,tunnel ]
    TOKEN="$(token fedcba9876543210fedcba9876543210)"
    UP_FAILS="$TOKEN" run enable
    [ "$status" -eq 5 ]
    [[ "$output" == *"The connector runs with the settings that it had, and https://grafana.example.com asks for the login."* ]]
    [ "$(setting CLOUDFLARE_TUNNEL_TOKEN)" = "$first" ]
    [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp,tunnel ]
    [ -e "$CONNECTOR" ]
    # The old one does not connect either.
    UP_FAILS=1 run enable
    [ "$status" -eq 5 ]
    [[ "$output" == *"The tunnel was on before, and is OFF now"* ]]
    [ "$(setting CLOUDFLARE_TUNNEL_TOKEN)" = "$first" ]
    [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp ]
    [ ! -e "$CONNECTOR" ]
}

@test "check stops nothing when the answer is neither a login nor an open Grafana" {
    enable
    edge nothing
    run "$CLI" tunnel check
    [ "$status" -eq 4 ]
    [[ "$output" == *"nothing was stopped"* ]]
    [ -e "$CONNECTOR" ]
    # Nobody listens there.
    echo 1 > "$EDGE"
    run "$CLI" tunnel check
    [ "$status" -eq 4 ]
    [[ "$output" == *"no answer"* ]]
    # Only what was seen.
    [[ "$output" == *"does not say whether Grafana is open"* ]]
    [[ "$output" != *"not an open Grafana"* ]]
    [ -e "$CONNECTOR" ]
}

@test "check runs on a computer with no Smoking Pi, and reports the ports of --ip" {
    rm "$SMOKING_PI_ENV_FILE"
    run "$CLI" tunnel check grafana.example.com --team example --ip 203.0.113.9
    [ "$status" -eq 0 ]
    [ "$(grep -c 'does not answer' <<< "$output")" -eq 3 ]
    local port
    for port in 3000 8086; do
        OPEN_PORTS="$port" run "$CLI" tunnel check grafana.example.com --team example --ip 203.0.113.9
        [ "$status" -eq 3 ]
        [[ "$output" == *"  $port: OPEN"* ]]
    done
    # An open name is the worse of the two, and there is no connector to stop.
    edge grafana
    OPEN_PORTS=3000 run "$CLI" tunnel check grafana.example.com --team example --ip 203.0.113.9
    [ "$status" -eq 1 ]
    [[ "$output" == *"This host has no connector of 'tunnel enable'"* ]]
    PS_FAILS=1 run "$CLI" tunnel check grafana.example.com --team example
    [ "$status" -eq 1 ]
    [[ "$output" == *"nothing was stopped"* ]]
    # Docker is asked for the connector, and for nothing else.
    if grep '^docker' "$CALLS" | grep -v '^docker ps '; then false; fi
    [ ! -e "$SMOKING_PI_ENV_FILE" ]
}

@test "check judges 8443 by --listen, as the fleet lead was told to listen" {
    check() { run "$CLI" tunnel check grafana.example.com --team example --ip 203.0.113.9 "$@"; }
    check --listen tailscale
    [ "$status" -eq 0 ]
    check --listen public
    [ "$status" -eq 3 ]
    [[ "$output" == *"THE FLEET LEAD DOES NOT ANSWER"* ]]
    export OPEN_PORTS=8443
    LEAD_PORT="$(port lead)"
    export LEAD_PORT
    check --listen public
    [ "$status" -eq 0 ]
    check --listen tailscale
    [ "$status" -eq 3 ]
    check
    [ "$status" -eq 0 ]
    [[ "$output" == *"8443: open."* ]]
}

@test "check looks at the port that the fleet lead has" {
    check() { run "$CLI" tunnel check grafana.example.com --team example --ip 203.0.113.9 "$@"; }
    export OPEN_PORTS=9443 LEAD_AT=9443 LEAD_PORT
    LEAD_PORT="$(port lead)"
    check --lead-port 9443 --listen tailscale
    [ "$status" -eq 3 ]
    check --lead-port 9443 --listen public
    [ "$status" -eq 0 ]
    # Only a lead's own setting counts: any other host has the default in it.
    echo FLEET_LEAD_PORT=9443 >> "$SMOKING_PI_ENV_FILE"
    check --listen public
    [ "$status" -eq 3 ]
    [[ "$output" == *"  8443: THE FLEET LEAD DOES NOT ANSWER"* ]]
    sed -i 's/^COMPOSE_PROFILES=.*/&,fleet-lead/' "$SMOKING_PI_ENV_FILE"
    check --listen public
    [ "$status" -eq 0 ]
    check --listen tailscale
    [ "$status" -eq 3 ]
}

@test "check does not take this host's own address for the outside" {
    run "$CLI" tunnel check grafana.example.com --team example --ip 192.0.2.10
    [ "$status" -eq 2 ]
    [[ "$output" == *"Run this on another computer"* ]]
}

@test "names and options that are wrong ask nobody anything" {
    local args
    for args in "" "grafana.example.com" "--team example" "192.0.2.1 --team example" \
                "grafana.example.com:3000 --team example" "grafana --team example" \
                "grafana.example.com --team ex/ample" "grafana.example.com other.example.com --team example" \
                "grafana.example.com --team example --ip nowhere" "grafana.example.com --team example --listen public" \
                "grafana.example.com --team example --ip 203.0.113.9 --listen all" "grafana.example.com --teem example" \
                "grafana.example.com --team example --lead-port 9443" \
                "grafana.example.com --team example --ip 203.0.113.9 --lead-port 70000"; do
        # shellcheck disable=SC2086
        run "$CLI" tunnel check $args
        [ "$status" -eq 2 ]
    done
    # As a person may paste them.
    run "$CLI" tunnel check https://Grafana.Example.com/ --team https://example.cloudflareaccess.com/
    [ "$status" -eq 0 ]
    [ "$(wc -l < "$REQUESTS")" -eq 3 ]
}

@test "disable removes the connector and keeps the token until it is unset" {
    enable
    run "$CLI" config unset CLOUDFLARE_TUNNEL_TOKEN
    [ "$status" -eq 2 ]
    run "$CLI" disable tunnel
    [ "$status" -eq 0 ]
    [ ! -e "$CONNECTOR" ]
    [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp ]
    [ "$(setting CLOUDFLARE_TUNNEL_TOKEN)" = "$TOKEN" ]
    run "$CLI" tunnel disable
    [ "$status" -eq 0 ]
    [[ "$output" == *"off already"* ]]
    run "$CLI" config unset CLOUDFLARE_TUNNEL_TOKEN
    [ "$status" -eq 0 ]
    [ -z "$(setting CLOUDFLARE_TUNNEL_TOKEN)" ]
}

@test "nothing turns the connector on without the check" {
    run "$CLI" config set CLOUDFLARE_TUNNEL_TOKEN <<< "$TOKEN"
    [ "$status" -eq 2 ]
    [[ "$output" == *"tunnel enable"* ]]
    # With a token that an earlier enable left. Compose ignores the spaces.
    enable
    "$CLI" tunnel disable
    local list
    for list in influxdb,tunnel "influxdb, tunnel" $'influxdb,\ttunnel ,mcp' "*,tunnel"; do
        run "$CLI" config set COMPOSE_PROFILES "$list"
        [ "$status" -eq 2 ]
    done
    run "$CLI" up cloudflared
    [[ "$output" == *"tunnel enable"* ]]
    # Compose starts a stopped one by name, whatever its profile.
    run "$CLI" restart cloudflared
    [ "$status" -eq 2 ]
    [ ! -e "$CONNECTOR" ]
    if grep -qE '^docker compose .* (up -d|restart) cloudflared' "$CALLS"; then false; fi
    # Spaces that name something else are only dropped.
    run "$CLI" config set COMPOSE_PROFILES "influxdb, mcp, alerts" --no-apply
    [ "$status" -eq 0 ]
    [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp,alerts ]
    run "$CLI" config set COMPOSE_PROFILES influxdb,mcp --no-apply
    run "$CLI" enable mcp tunnel
    [ "$status" -eq 2 ]
    edge grafana
    run "$CLI" enable tunnel
    [ "$status" -eq 1 ]
    [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp ]
    [ ! -e "$CONNECTOR" ]
}

@test "a light probe has no Grafana to publish, and a dedicated lead has" {
    echo SMOKING_PI_ROLE=probe >> "$SMOKING_PI_ENV_FILE"
    run enable
    [ "$status" -eq 2 ]
    [[ "$output" == *"light probe"* ]]
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\n' > "$SMOKING_PI_ENV_FILE"
    run enable
    [ "$status" -eq 0 ]
    # Nothing there reads the setting for links.
    [[ "$output" != *GRAFANA_TUNNEL_URL* ]]
}

@test "the status names the tunnel to Grafana" {
    run "$CLI" tunnel
    [[ "$output" != *"Cloudflare Access"* ]]
    PS_FAILS=1 run "$CLI" tunnel
    [[ "$output" != *"Cloudflare Access"* ]]
    enable
    run "$CLI" tunnel
    [ "$status" -eq 0 ]
    [[ "$output" == *"https://grafana.example.com, connector Up 2 minutes (healthy)"* ]]
    PS_FAILS=1 run "$CLI" tunnel
    [[ "$output" == *"Docker did not answer"* && "$output" != *"not running"* ]]
    # What a failed removal leaves.
    RM_FAILS=1 run "$CLI" tunnel disable
    PS_FAILS=1 run "$CLI" tunnel
    [[ "$output" == *"Docker did not answer"* && "$output" != *"off"* ]]
    "$CLI" tunnel disable
    run "$CLI" tunnel
    [[ "$output" == *"off (https://grafana.example.com)"* ]]
}

@test "the three places that name cloudflared's image name the same one" {
    local pins
    pins="$(grep -rhoE 'cloudflare/cloudflared:[0-9][0-9.]*' "$REPO/editions/pro/docker-compose.yml" \
        "$REPO/shared/cloudflare-tunnel/docker-compose.yml" "$REPO/cli/lib/tunnel.sh")"
    [ "$(wc -l <<< "$pins")" -eq 3 ]
    [ "$(sort -u <<< "$pins" | wc -l)" -eq 1 ]
}

# --- tunnel sso ---

TAG=a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4

# Whose tokens Grafana's container accepts, running or not: "TEAM TAG".
accepts() { sed -n 's/^GF_AUTH_JWT_EXPECT_CLAIMS=.*:\/\/\(.*\)\.cloudflareaccess.*\["\(.*\)"\].*/\1 \2/p' "$GRAFANA"; }

# The tunnel on, Grafana running, and its sign-in with Access on.
sso_on() {
    edge access
    enable
    "$CLI" up
    "$CLI" tunnel sso "$TAG"
    [ "$(accepts)" = "example $TAG" ]
}

@test "sso has Grafana accept the tokens of one application, and off takes that back" {
    enable
    "$CLI" up
    [ -z "$(accepts)" ]
    : > "$CALLS"
    run "$CLI" tunnel sso "${TAG^^}"
    [ "$status" -eq 0 ]
    [ "$(accepts)" = "example $TAG" ]
    [ "$(setting CLOUDFLARE_ACCESS_AUD)" = "$TAG" ]
    [[ "$output" == *"is a Viewer (team example, audience tag $TAG)"*"WARNING: each of them can read all the measurements and the target list"*"The data sources can only read."* ]]
    # Only Grafana is recreated, and once.
    [ "$(grep -c '^docker compose .* up ' "$CALLS")" -eq 1 ]
    grep -q ' up -d --no-deps --wait .* grafana$' "$CALLS"
    run "$CLI" tunnel sso "$TAG"
    [ "$status" -eq 0 ]
    [ "$(grep -c '^docker compose .* up ' "$CALLS")" -eq 1 ]
    # Any later start has it too.
    "$CLI" down
    "$CLI" up
    [ "$(accepts)" = "example $TAG" ]
    run "$CLI" tunnel sso off
    [ "$status" -eq 0 ]
    [ -z "$(accepts)" ]
    [ -z "$(setting CLOUDFLARE_ACCESS_AUD)" ]
    # The tunnel is as it was.
    [ -e "$CONNECTOR" ]
    profiles_have_tunnel
}

@test "sso refuses what is no audience tag, and a tunnel that is off, and changes nothing" {
    run "$CLI" tunnel sso "$TAG"
    [ "$status" -eq 2 ]
    [[ "$output" == *"The tunnel is off"* ]]
    enable
    "$CLI" up
    local before wrong
    before="$(cat "$SMOKING_PI_ENV_FILE")"
    for wrong in "${TAG}0" "${TAG%4}" "${TAG%4}g" "$TOKEN" 'x"], "aud": ["y' on; do
        run "$CLI" tunnel sso "$wrong"
        [ "$status" -eq 2 ]
        [[ "$output" == *"Nothing was changed."* && "$output" != *"$TOKEN"* ]]
    done
    run "$CLI" tunnel sso "$TAG" "$TAG"
    [ "$status" -eq 2 ]
    [ "$(cat "$SMOKING_PI_ENV_FILE")" = "$before" ]
    [ -z "$(accepts)" ]
    run "$CLI" config set CLOUDFLARE_ACCESS_AUD "$TAG"
    [ "$status" -eq 2 ]
}

@test "whatever turns the tunnel off has Grafana ask for its own login" {
    local how
    for how in disable "open name" "failed enable" "enable interrupted" "other machine, up" \
               "other machine, restart" "other machine, another service" "restore"; do
        echo "$how"
        echo 0123456789abcdef0123456789abcdef > etc/machine-id
        sso_on
        case "$how" in
            disable) "$CLI" tunnel disable ;;
            "open name") edge grafana; run "$CLI" tunnel check ;;
            "failed enable") UP_FAILS=1 run enable ;;
            "enable interrupted")
                SIGNAL=TERM run bash -c 'echo $$ > "$BATS_TEST_TMPDIR/pid"; exec "$0" tunnel enable' "$CLI" <<< "$TOKEN" ;;
            "other machine, up") other_machine; "$CLI" up ;;
            "other machine, restart") other_machine; "$CLI" restart ;;
            "other machine, another service") other_machine; "$CLI" enable pathmeter ;;
            restore)
                rm -rf b; mkdir -p b/volumes
                printf 'edition=pro\nproject=pro\nonline=0\n' > b/manifest
                cp "$SMOKING_PI_ENV_FILE" b/env
                tar czf b/volumes/influxdb-data.tgz -T /dev/null
                "$CLI" restore b --force --yes ;;
        esac
        [ ! -e "$CONNECTOR" ]
        [ -e "$GRAFANA" ]
        [ -z "$(accepts)" ]
        run "$CLI" tunnel
        [[ "$output" == *"its own login only, because the tunnel is off"* ]]
        # Kept, as the token is: enable brings it back.
        edge access
        run enable
        [ "$status" -eq 0 ]
        [ "$(accepts)" = "example $TAG" ]
        [[ "$output" == *"is a Viewer"* ]]
    done
}

@test "a new token keeps the sign-in, and another name or team drops the tag" {
    sso_on
    : > "$CALLS"
    run enable
    [ "$status" -eq 0 ]
    [ "$(accepts)" = "example $TAG" ]
    # Grafana is as it was, so nothing restarts it.
    if grep -q ' up .* grafana$' "$CALLS"; then false; fi
    # One that fails drops nothing: the name before comes back with its tag.
    sed -i 's/^CLOUDFLARE_TUNNEL_HOST=.*/CLOUDFLARE_TUNNEL_HOST=other.example.com/' "$SMOKING_PI_ENV_FILE"
    UP_FAILS=1 run enable
    [ "$status" -eq 5 ]
    [ "$(setting CLOUDFLARE_ACCESS_AUD)" = "$TAG" ]
    run enable
    [ "$status" -eq 0 ]
    [[ "$output" == *"belongs to the name or the team before"* ]]
    [ -z "$(setting CLOUDFLARE_ACCESS_AUD)" ]
    [ -z "$(accepts)" ]
}

@test "a Grafana that does not start with the sign-in gets back what it had" {
    enable
    "$CLI" up
    GRAFANA_FAILS=sso run "$CLI" tunnel sso "$TAG"
    [ "$status" -eq 5 ]
    [[ "$output" == *"The audience tag is what it was before: none."*"its own login, after Access's"* ]]
    [ -z "$(setting CLOUDFLARE_ACCESS_AUD)" ]
    [ -z "$(accepts)" ]
}

@test "a tag change that fails brings Grafana back, or says that it is down" {
    local new
    new="$(printf 'f%.0s' $(seq 64))"
    sso_on
    # Only the new tag's container cannot be made.
    GRAFANA_FAILS="$new" run "$CLI" tunnel sso "$new"
    [ "$status" -eq 5 ]
    [ "$(setting CLOUDFLARE_ACCESS_AUD)" = "$TAG" ]
    [ "$(accepts)" = "example $TAG" ]
    [ ! -e "$GRAFANA.stopped" ]
    [[ "$output" == *"is a Viewer (team example, audience tag $TAG)"* && "$output" != *"WARNING: each"* ]]
    # None can.
    GRAFANA_FAILS=sso run "$CLI" tunnel sso "$new"
    [ "$status" -eq 5 ]
    [ "$(setting CLOUDFLARE_ACCESS_AUD)" = "$TAG" ]
    [ ! -e "$GRAFANA" ]
    [[ "$output" == *"Grafana has NO CONTAINER here. Start it: smoking-pi up"* && "$output" != *"is a Viewer"* ]]
    "$CLI" up
    [ "$(accepts)" = "example $TAG" ]
}

@test "check says when Grafana is not as the settings say, and sso on its own does too" {
    sso_on
    run "$CLI" tunnel check
    [ "$status" -eq 0 ]
    [[ "$output" == *"is a Viewer"* ]]
    # Recreated without the command: with its own login, another team's tokens,
    # another role, or one setting more.
    local made other
    made="$(cat "$GRAFANA")"
    for other in d s/example/somebody-else/ "s/'Viewer'/'Admin'/" '$aGF_AUTH_JWT_EMAIL_CLAIM=email'; do
        sed "$other" <<< "$made" > "$GRAFANA"
        run "$CLI" tunnel check
        [ "$status" -eq 3 ]
        [[ "$output" == *"does NOT have the JWT settings"* ]]
        run "$CLI" tunnel sso
        [ "$status" -eq 3 ]
    done
    "$CLI" up
    run "$CLI" tunnel sso
    [ "$status" -eq 0 ]
    PS_FAILS=1 run "$CLI" tunnel sso
    [ "$status" -eq 3 ]
    [[ "$output" == *"Docker did not answer"* ]]
    # A tag or a team that somebody wrote by hand never reaches Grafana.
    sed -i 's/^CLOUDFLARE_ACCESS_AUD=.*/CLOUDFLARE_ACCESS_AUD=x"]}/' "$SMOKING_PI_ENV_FILE"
    "$CLI" up
    [ -z "$(accepts)" ]
    run "$CLI" tunnel check
    [ "$status" -eq 3 ]
    [[ "$output" == *"the audience tag in "*" is not one. Set the tag again: smoking-pi tunnel sso TAG"* ]]
    sed -i "s/^CLOUDFLARE_ACCESS_AUD=.*/CLOUDFLARE_ACCESS_AUD=$TAG/; s/^CLOUDFLARE_ACCESS_TEAM=.*/CLOUDFLARE_ACCESS_TEAM=\"example\"/" "$SMOKING_PI_ENV_FILE"
    run "$CLI" tunnel sso
    [ "$status" -eq 3 ]
    [[ "$output" == *"the team in "*" is not one. Set the team again: smoking-pi tunnel enable HOST --team TEAM"* ]]
    # And that advice repairs it.
    "$CLI" tunnel enable grafana.example.com --team example <<< "$TOKEN"
    "$CLI" tunnel sso "$TAG"
    [ "$(accepts)" = "example $TAG" ]
    # Another name than this host's says nothing of this host's Grafana.
    sed -i 's/^CLOUDFLARE_TUNNEL_HOST=.*/CLOUDFLARE_TUNNEL_HOST=other.example.com/' "$SMOKING_PI_ENV_FILE"
    run "$CLI" tunnel check grafana.example.com --team example
    [ "$status" -eq 0 ]
    [[ "$output" != *"sign-in"* ]]
}

# --- a Grafana that takes tokens never outlives the settings ---

@test "a restore that stops anywhere leaves no Grafana that takes tokens" {
    local how
    for how in "the connector stays" "no tarball matches" "answered no"; do
        echo "$how"
        sso_on
        : > "$CALLS"
        rm -rf b; mkdir -p b/volumes
        printf 'edition=pro\nproject=pro\nonline=0\n' > b/manifest
        cp "$SMOKING_PI_ENV_FILE" b/env
        tar czf b/volumes/influxdb-data.tgz -T /dev/null
        case "$how" in
            "the connector stays") RM_FAILS=1 run "$CLI" restore b --force ;;
            "no tarball matches")
                mv b/volumes/influxdb-data.tgz b/volumes/other.tgz
                run "$CLI" restore b --force ;;
            "answered no") run "$CLI" restore b --force <<< no ;;
        esac
        [ "$status" -eq 1 ]
        [ "$(setting COMPOSE_PROFILES)" = influxdb,mcp ]
        # Not made from the backup's settings over the volumes that are here.
        [ ! -e "$GRAFANA" ]
        [[ "$output" == *"Grafana's container is removed until the stack starts"* ]]
        if grep -qE '^docker compose .* (down|up .*grafana)$' "$CALLS"; then false; fi
        # The next start makes it, with its own login.
        "$CLI" up
        [ -e "$GRAFANA" ]
        [ -z "$(accepts)" ]
    done
    # A backup from before the tunnel, with the connector gone already.
    sso_on
    rm "$CONNECTOR"
    printf 'COMPOSE_PROFILES=influxdb\n' > b/env
    run "$CLI" restore b --force <<< no
    [ "$status" -eq 1 ]
    [ ! -e "$GRAFANA" ]
    # Without a start, none is made either.
    sso_on
    tar czf b/volumes/influxdb-data.tgz -T /dev/null
    : > "$CALLS"
    "$CLI" restore b --force --yes --no-start
    [ ! -e "$GRAFANA" ]
    if grep -q '^docker compose .* up ' "$CALLS"; then false; fi
}

@test "a stopped Grafana that takes tokens is made again, and not started, when the sign-in goes off" {
    local off start
    for off in "disable" "sso off"; do
        for start in "restart" "restart grafana" "up influxdb"; do
            echo "$off, $start"
            sso_on
            touch "$GRAFANA.stopped"
            # shellcheck disable=SC2086
            run "$CLI" tunnel $off
            # (`sso` says that Grafana does not run.)
            if [ "$off" = disable ]; then [ "$status" -eq 0 ]; else [ "$status" -eq 3 ]; fi
            [ -e "$GRAFANA.stopped" ]
            [ -z "$(accepts)" ]
            # shellcheck disable=SC2086
            "$CLI" $start
            [ -z "$(accepts)" ]
        done
    done
    # One that got past the settings, as an earlier release could leave it.
    for start in "restart" "restart grafana" "up influxdb"; do
        echo "$start"
        sso_on
        cp "$GRAFANA" made
        "$CLI" tunnel disable
        cp made "$GRAFANA"; touch "$GRAFANA.stopped"
        # shellcheck disable=SC2086
        "$CLI" $start
        [ -z "$(accepts)" ]
    done
    # `disable` with nothing to turn off puts it right too.
    cp made "$GRAFANA"
    run "$CLI" tunnel disable
    [ "$status" -eq 0 ]
    [ -z "$(accepts)" ]
}

@test "a connector that cannot be removed does not keep Grafana's sign-in" {
    sso_on
    RM_FAILS=1 run "$CLI" tunnel disable
    [ "$status" -eq 1 ]
    [ -e "$CONNECTOR" ]
    [ -z "$(accepts)" ]
    # Again, with the profile off already and a Grafana that still takes tokens.
    sso_on
    cp "$GRAFANA" made
    RM_FAILS=1 run "$CLI" tunnel disable
    cp made "$GRAFANA"
    RM_FAILS=1 run "$CLI" tunnel disable
    [ "$status" -eq 1 ]
    [ -z "$(accepts)" ]
}

@test "a profile list written without applying it still changes Grafana's sign-in" {
    sso_on
    run "$CLI" config set COMPOSE_PROFILES influxdb --no-apply
    [ "$status" -eq 0 ]
    [ -z "$(accepts)" ]
}

@test "a Grafana that Docker does not make again is down, and up makes it" {
    sso_on
    GRAFANA_FAILS=own run "$CLI" tunnel disable
    # (The tunnel is off, as asked.)
    [ "$status" -eq 0 ]
    [[ "$output" == *"WARNING: Docker did not make Grafana again"*"smoking-pi up"*"The tunnel to Grafana is off."* ]]
    [ ! -e "$GRAFANA" ]
    "$CLI" up
    [ -e "$GRAFANA" ]
    [ -z "$(accepts)" ]
    # On a role that has no Grafana, nothing makes one.
    sso_on
    echo SMOKING_PI_ROLE=probe >> "$SMOKING_PI_ENV_FILE"
    : > "$CALLS"
    "$CLI" config set COMPOSE_PROFILES influxdb,fleet --no-apply
    [ ! -e "$GRAFANA" ]
    if grep -q '^docker compose .* up .* grafana$' "$CALLS"; then false; fi
}

@test "the sign-in does not go off while Docker keeps the container, and the settings stay" {
    local how what before other
    other="$(printf 'f%.0s' $(seq 64))"
    sso_on
    before="$(cat "$SMOKING_PI_ENV_FILE")"
    mkdir -p b/volumes
    printf 'edition=pro\nproject=pro\nonline=0\n' > b/manifest
    printf 'COMPOSE_PROFILES=influxdb\n' > b/env
    tar czf b/volumes/influxdb-data.tgz -T /dev/null
    for how in GRAFANA_STAYS=1 GRAFANA_STAYS=running INSPECT_FAILS=1 PS_FAILS=1; do
        for what in "tunnel sso off" "tunnel sso $other" "config set COMPOSE_PROFILES influxdb" "restore b --force --yes"; do
            echo "$how, $what"
            : > "$CALLS"
            # shellcheck disable=SC2086
            run env "$how" "$CLI" $what
            case "$what" in "tunnel sso"*) [ "$status" -eq 5 ] ;; *) [ "$status" -eq 1 ] ;; esac
            [ "$(grep -c WARNING: <<< "$output")" -eq 1 ]
            [ "$(cat "$SMOKING_PI_ENV_FILE")" = "$before" ]
            [[ "$output" != *"It is stopped."* && "$output" != *"signs people in changes"* ]]
            case "$how" in
                GRAFANA_STAYS*) [[ "$output" == *"Restarting Grafana, as it was"*"The settings are unchanged, and Grafana still takes Access's sign-in."* ]] ;;
            esac
            # It runs as before.
            [ "$(accepts)" = "example $TAG" ]
            [ ! -e "$GRAFANA.stopped" ]
            if grep -q '^docker compose .* down' "$CALLS"; then false; fi
        done
    done
    # `disable` removes the connector, which publishes, before that.
    GRAFANA_STAYS=1 run "$CLI" tunnel disable
    [ "$status" -eq 1 ]
    [[ "$output" == *"did not remove Grafana's container"*"The connector was removed, but its profile is STILL ON"* ]]
    [ ! -e "$CONNECTOR" ]
    [ "$(accepts)" = "example $TAG" ]
    "$CLI" tunnel disable
    [ -z "$(accepts)" ]
}

# The tunnel off, and a stopped Grafana that takes tokens all the same, as an env
# file edited by hand leaves it. `held` runs a command while Docker does not remove it.
stale_grafana() {
    [ -e made ] || { sso_on; cp "$GRAFANA" made; "$CLI" tunnel disable; }
    cp made "$GRAFANA"; touch "$GRAFANA.stopped"; : > "$CALLS"
}
held() {
    stale_grafana
    GRAFANA_STAYS=1 run "$CLI" "$@"
    [ -e "$GRAFANA.stopped" ]
    [ -n "$(accepts)" ]
    # Said once.
    [ "$(grep -c "WARNING: Docker did not remove Grafana's container" <<< "$output")" -eq 1 ]
}

@test "up and restart leave out a Grafana that Docker does not remove, and fail only when it was named" {
    local command how
    for command in up restart; do
        echo "$command"
        held "$command"
        [ "$status" -eq 0 ]
        grep -q "^docker compose .* $command .*influxdb postgres smokeping\$" "$CALLS"
        # Asked for by name, it fails, and what else is named starts.
        held "$command" grafana
        [ "$status" -eq 1 ]
        if grep -q "^docker compose .* $command " "$CALLS"; then false; fi
        held "$command" grafana influxdb
        [ "$status" -eq 1 ]
        grep -q "^docker compose .* $command .*influxdb\$" "$CALLS"
        held "$command" influxdb
        [ "$status" -eq 0 ]
        grep -q "^docker compose .* $command .*influxdb\$" "$CALLS"
        # One that Docker says nothing of may take tokens, on a host that has a tag.
        for how in PS_FAILS INSPECT_FAILS; do
            stale_grafana
            run env "$how=1" "$CLI" "$command"
            [ "$status" -eq 0 ]
            [[ "$output" == *"WARNING: Docker did not say"* ]]
            [ -e "$GRAFANA.stopped" ]
        done
    done
    # Setting a key that Grafana reads names it too.
    held config set GF_SNAPSHOTS_ENABLED true
    [ "$status" -eq 1 ]
    # One that runs is stopped, or said to run.
    stale_grafana; rm "$GRAFANA.stopped"
    GRAFANA_STAYS=1 run "$CLI" up
    [ "$status" -eq 0 ]
    [[ "$output" == *"It is stopped."* ]]
    [ -e "$GRAFANA.stopped" ]
    rm "$GRAFANA.stopped"
    GRAFANA_STAYS=running run "$CLI" up
    [ "$status" -eq 0 ]
    [[ "$output" == *"It may STILL RUN."* ]]
    "$CLI" up
    [ -z "$(accepts)" ]
}

@test "up, disable, upgrade, restart and the watchdog go on after a Grafana that is held back" {
    mkdir -p avahi
    held up
    [ "$status" -eq 0 ]
    grep -q '^docker rm pro-mcp-server-1$' "$CALLS"
    [ -e avahi/smoking-pi.service ]
    local name
    for name in mcp alerts; do
        "$CLI" config set COMPOSE_PROFILES influxdb,mcp,alerts --no-apply
        held disable "$name"
        [ "$status" -eq 0 ]
        grep -q '^docker rm pro-mcp-server-1$' "$CALLS"
    done
    rm avahi/smoking-pi.service
    # (It waits for a Grafana that answers.)
    printf '#!/bin/sh\n' > bin/sleep; chmod +x bin/sleep
    held upgrade --skip-doctor
    rm bin/sleep
    [ "$status" -eq 0 ]
    grep -q '^docker rm pro-mcp-server-1$' "$CALLS"
    [ -e avahi/smoking-pi.service ]
    # The check of InfluxDB's token.
    held restart
    [ "$status" -eq 0 ]
    grep -q '^docker compose .* exec -T influxdb influx ping$' "$CALLS"
    # The watchdog's step for a SmokePing that is stopped, as it calls it.
    held restart smokeping
    [ "$status" -eq 0 ]
    grep -q '^docker compose .* restart smokeping$' "$CALLS"
}

@test "a backup and a removed connector are said, whatever is wrong with Grafana" {
    export VOLUMES=1
    sso_on
    PS_FAILS=1 run "$CLI" backup b
    [ "$status" -eq 0 ]
    [[ "$output" == *"Done: "* && "$output" != *"The stack is DOWN"* ]]
    # check, with a name that lost its login; and `up` on another machine. The tunnel
    # goes off all the same, with a Grafana that is stopped.
    sso_on
    edge grafana
    GRAFANA_STAYS=1 run "$CLI" tunnel check
    [ "$status" -eq 1 ]
    [[ "$output" == *"This host's connector was STOPPED"* ]]
    if profiles_have_tunnel; then false; fi
    [ -e "$GRAFANA.stopped" ]
    sso_on
    other_machine
    GRAFANA_STAYS=1 run "$CLI" up
    [ "$status" -eq 0 ]
    [[ "$output" == *"The tunnel to Grafana is turned off"* ]]
    [ ! -e "$CONNECTOR" ]
    [ -e "$GRAFANA.stopped" ]
}

@test "enable ends off, and starts nothing else, with a Grafana that Docker does not remove" {
    stale_grafana
    # (With other tokens than the settings', so not right after `enable` either.)
    sed -i s/example/somebody-else/ "$GRAFANA"
    GRAFANA_STAYS=1 run enable
    # The profile would describe the sign-in, so it cannot go on.
    [ "$status" -eq 5 ]
    [ ! -e "$CONNECTOR" ]
    if profiles_have_tunnel; then false; fi
    if grep '^docker compose .* up ' "$CALLS" | grep -v ' \(cloudflared\|grafana\)$'; then false; fi
}

@test "enable for another name changes nothing when Docker keeps the old Grafana" {
    sso_on
    sed -i 's/^CLOUDFLARE_TUNNEL_HOST=.*/CLOUDFLARE_TUNNEL_HOST=other.example.com/' "$SMOKING_PI_ENV_FILE"
    local before
    before="$(cat "$SMOKING_PI_ENV_FILE")"
    GRAFANA_STAYS=1 run enable
    [ "$status" -eq 5 ]
    [ "$(cat "$SMOKING_PI_ENV_FILE")" = "$before" ]
    [ -e "$CONNECTOR" ]
    [ "$(accepts)" = "example $TAG" ]
}

@test "nothing is written while another command has the stack, so Ctrl-C there changes nothing" {
    sso_on
    local before
    before="$(cat "$SMOKING_PI_ENV_FILE")"
    ( exec 9<"$SMOKING_PI_HOME/editions/pro"; "$(command -v flock)" 9; touch locked; exec sleep 5 ) 3>&- &
    local other=$!
    while [ ! -e locked ]; do sleep 0.05; done
    run "$REAL_TIMEOUT" -s INT 2 "$CLI" config set COMPOSE_PROFILES influxdb,mcp --no-apply
    [ "$status" -eq 124 ]
    [[ "$output" == *"waiting for it to finish"* ]]
    [ "$(cat "$SMOKING_PI_ENV_FILE")" = "$before" ]
    [ "$(accepts)" = "example $TAG" ]
    wait "$other"
}

@test "a setting that another command writes while Grafana stops is kept" {
    local command
    for command in "tunnel sso off" "tunnel disable" "config set COMPOSE_PROFILES influxdb --no-apply"; do
        echo "$command"
        sso_on
        rm -f go "$GRAFANA.stopped"
        # shellcheck disable=SC2086
        STOP_WAITS="$PWD/go" "$CLI" $command 3>&- &
        STOPPING=$!
        for _ in $(seq 200); do [ ! -e "$GRAFANA.stopped" ] || break; sleep 0.05; done
        [ -e "$GRAFANA.stopped" ]
        "$CLI" config set PUBLIC_BASE_HOST 192.0.2.77 --no-apply
        touch go
        wait "$STOPPING"
        STOPPING=""
        [ "$(setting PUBLIC_BASE_HOST)" = 192.0.2.77 ]
        [ -z "$(accepts)" ]
        "$CLI" config unset PUBLIC_BASE_HOST --no-apply
    done
}

@test "a host becomes a light probe also when Docker keeps its Grafana, which is said" {
    sso_on
    "$CLI" config set COMPOSE_PROFILES influxdb,mcp,fleet,tunnel --no-apply
    GRAFANA_STAYS=1 run "$CLI" role probe
    [ "$status" -eq 0 ]
    [[ "$output" == *"WARNING: Docker did not remove Grafana's container"*"It is stopped."*"This host is a light probe"* ]]
    [ "$(setting SMOKING_PI_ROLE)" = probe ]
    [ "$(setting COMPOSE_PROFILES)" = influxdb,fleet ]
    [ -e "$GRAFANA.stopped" ]
}

@test "Ctrl-C at any point of turning the sign-in off leaves no Grafana that the settings do not describe" {
    local at when command
    for at in ps inspect stop rm mv up; do
        for when in before after; do
            echo "sso off: $at $when"
            sso_on
            interrupted "$at $when" tunnel sso off
            # And the next `up` puts right what is missing.
            "$CLI" up
            [ -e "$GRAFANA" ]
            [ ! -e "$GRAFANA.stopped" ]
            described
        done
    done
    mkdir -p b/volumes
    printf 'edition=pro\nproject=pro\nonline=0\n' > b/manifest
    printf 'COMPOSE_PROFILES=influxdb,tunnel\n' > b/env
    tar czf b/volumes/influxdb-data.tgz -T /dev/null
    for command in "tunnel disable" "config set COMPOSE_PROFILES influxdb,mcp --no-apply" "restore b --force --yes" "tunnel sso $(printf 'f%.0s' $(seq 64))"; do
        for at in "ps before" "stop after" "rm after" "mv after" "up before"; do
            echo "$command: $at"
            # (A restore makes no Grafana of its own.)
            case "$command, $at" in restore*"up before") continue ;; esac
            sso_on
            # shellcheck disable=SC2086
            interrupted "$at" $command
        done
    done
}

@test "a second Ctrl-C, during the cleanup of enable, leaves none either" {
    local at
    for at in ps inspect stop rm mv up; do
        echo "$at"
        sso_on
        rm -f signaled
        # The first is a kill once the connector is up.
        # shellcheck disable=SC2016
        SIGNAL=TERM SIGNAL_AT="$at before" run setsid -w bash -c 'echo $$ > "$BATS_TEST_TMPDIR/pid"; exec "$0" tunnel enable' "$CLI" <<< "$TOKEN"
        [ "$status" -ne 0 ]
        [ -e signaled ]
        described
    done
}

@test "an enable that is interrupted while Grafana is made again leaves it with its own login" {
    local when from
    for from in "sign-in kept, tunnel off" "another name"; do
        for when in before after; do
            echo "$from, $when"
            sso_on
            case "$from" in
                # Grafana is made again last, when the profile goes on.
                "sign-in kept"*) "$CLI" tunnel disable ;;
                # And here first, when the tag goes.
                *) sed -i 's/^CLOUDFLARE_TUNNEL_HOST=.*/CLOUDFLARE_TUNNEL_HOST=other.example.com/' "$SMOKING_PI_ENV_FILE" ;;
            esac
            rm -f signaled
            GRAFANA_SIGNAL="$when" run bash -c 'echo $$ > "$BATS_TEST_TMPDIR/pid"; exec "$0" tunnel enable grafana.example.com --team example' "$CLI" <<< "$TOKEN"
            [ "$status" -eq 143 ]
            [ -e signaled ]
            [ ! -e "$CONNECTOR" ]
            if profiles_have_tunnel; then false; fi
            [ -e "$GRAFANA" ]
            [ ! -e "$GRAFANA.stopped" ]
            [ -z "$(accepts)" ]
            [ "$(setting CLOUDFLARE_ACCESS_AUD)" = "$TAG" ]
        done
    done
}

@test "an enable that nothing could catch is turned off at the next start" {
    sso_on
    SIGNAL=KILL run bash -c 'echo $$ > "$BATS_TEST_TMPDIR/pid"; exec "$0" tunnel enable' "$CLI" <<< "$TOKEN"
    [ "$status" -eq 137 ]
    [ "$(cat "$CONNECTOR")" = no ]
    run "$CLI" tunnel
    [[ "$output" == *"did not finish, so the next start turns the tunnel off"* ]]
    "$CLI" up
    [ ! -e "$CONNECTOR" ]
    [ -z "$(accepts)" ]
}

@test "how Grafana signs people in is said of a container that is there and runs" {
    sso_on
    touch "$GRAFANA.stopped"
    run "$CLI" tunnel sso
    [ "$status" -eq 3 ]
    [[ "$output" == *"DOES NOT RUN"* && "$output" != *"is a Viewer"* ]]
    # One that Docker starts again and again does not either.
    rm "$GRAFANA.stopped"
    local state
    for state in restarting paused; do
        STATE="$state" run "$CLI" tunnel check
        [ "$status" -eq 3 ]
        [[ "$output" == *"DOES NOT RUN (its container is $state)"* && "$output" != *"is a Viewer"* ]]
        STATE="$state" run "$CLI" tunnel sso "$TAG"
        [ "$status" -eq 3 ]
    done
    touch "$GRAFANA.stopped"
    rm "$GRAFANA" "$GRAFANA.stopped"
    run "$CLI" tunnel sso
    [ "$status" -eq 3 ]
    [[ "$output" == *"NO CONTAINER"* && "$output" != *"is a Viewer"* ]]
    run "$CLI" tunnel
    [[ "$output" == *"NO CONTAINER"* ]]
}

@test "a host that never had the tunnel is asked nothing about it when its profiles change" {
    : > "$CALLS"
    PS_FAILS=1 run "$CLI" config set COMPOSE_PROFILES influxdb --no-apply
    [ "$status" -eq 0 ]
    [[ "$output" != *"signs people in"* ]]
    if grep -q '^docker ' "$CALLS"; then false; fi
    # And nothing makes a Grafana that is not there.
    "$CLI" up influxdb
    [ ! -e "$GRAFANA" ]
    # The one that has just stopped having it is.
    sso_on
    "$CLI" config set COMPOSE_PROFILES influxdb,tunnel --no-apply || true
    PS_FAILS=1 run "$CLI" config set COMPOSE_PROFILES influxdb --no-apply
    [[ "$output" == *"Docker did not say how Grafana signs people in"* ]]
}

@test "a variable of the shell does not come before the tunnel's settings" {
    sso_on
    : > "$DOCKER_ENV"
    CLOUDFLARE_ACCESS_AUD=x CLOUDFLARE_ACCESS_TEAM=other CLOUDFLARE_TUNNEL_TOKEN=y run "$CLI" up
    [ "$status" -eq 0 ]
    [ "$(accepts)" = "example $TAG" ]
    # (Only Compose reads them; the others are asked for containers.)
    CLOUDFLARE_ACCESS_AUD=x "$CLI" logs
    if tail -n +"$(grep -n '^COMPOSE_PROFILES=' "$DOCKER_ENV" | tail -1 | cut -d: -f1)" "$DOCKER_ENV" | grep -q '^CLOUDFLARE_'; then false; fi
}
