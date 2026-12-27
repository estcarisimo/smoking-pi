#!/usr/bin/env bats
# The smoking-pi command against a stubbed docker: what it runs, in what
# order, with which files -- never the real daemon. The stub records every
# invocation in $DOCKER_LOG and answers the few queries the command makes
# (`compose config --format json`, `--services`, `ps`). Run from the repo:
#   bats cli/tests/cli.bats
# CI runs it; the real-daemon proof is the deploy on the reference Pi.
#
# "This never happens" is written `if cmd; then false; fi`, never `! cmd`:
# errexit ignores a pipeline negated with `!`, so `! grep -q x log` fails a
# test only when it is the test's last line, and anywhere else proves
# nothing. The log exists from setup on, so a grep for what must be absent
# answers "not there" (1), never "no such file" (2).

setup() {
    REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
    CLI="$REPO/cli/smoking-pi"
    export DOCKER_LOG="$BATS_TEST_TMPDIR/docker.log"
    : > "$DOCKER_LOG"
    export STUB_HOME="$BATS_TEST_TMPDIR/home"
    # A minimal tree: the command only needs the edition directories, the
    # scripts it calls, and CITATION.cff for `version`.
    mkdir -p "$STUB_HOME/editions/pro" "$STUB_HOME/editions/basic" "$STUB_HOME/shared/modules/doctor"
    cp "$REPO/editions/pro/docker-compose.yml" "$REPO/editions/pro/docker-compose.clickhouse.yml" \
       "$REPO/editions/pro/docker-compose.fleet-lead.yml" "$REPO/editions/pro/docker-compose.role-lead.yml" \
       "$REPO/editions/pro/docker-compose.role-probe.yml" \
       "$REPO/editions/pro/docker-compose.role-probe-no-store.yml" \
       "$REPO/editions/pro/docker-compose.packaged.yml" \
       "$REPO/editions/pro/docker-compose.listen.yml" "$STUB_HOME/editions/pro/"
    printf '#!/bin/sh\necho SETUP "$@" >> "%s"\necho SETUP_INSTALL=$SMOKING_PI_INSTALL >> "%s"\nenv >> "%s.env"\nprintf "COMPOSE_PROFILES=%%s\\n" "${2:-influxdb}" > "$SMOKING_PI_ENV_FILE"\n' "$DOCKER_LOG" "$DOCKER_LOG" "$DOCKER_LOG" > "$STUB_HOME/editions/pro/setup.sh"
    mkdir -p "$STUB_HOME/shared/scripts"
    printf '#!/bin/sh\necho PASSWORDS "$@" >> "%s"\necho PASSWORDS_CWD "$(pwd)" >> "%s"\n' "$DOCKER_LOG" "$DOCKER_LOG" > "$STUB_HOME/shared/scripts/show-passwords.sh"
    cp "$STUB_HOME/editions/pro/setup.sh" "$STUB_HOME/editions/basic/"
    chmod +x "$STUB_HOME/editions/"*/*.sh "$STUB_HOME/shared/scripts/show-passwords.sh"
    printf 'version: 9.9.9\n' > "$STUB_HOME/CITATION.cff"
    export SMOKING_PI_HOME="$STUB_HOME"
    export SMOKING_PI_ENV_FILE="$BATS_TEST_TMPDIR/env"
    printf 'COMPOSE_PROFILES=influxdb,mcp\nPOSTGRES_USER=smokeping\n' > "$SMOKING_PI_ENV_FILE"
    unset SMOKING_PI_PACKAGED SMOKING_PI_VERSION SMOKING_PI_CONFIG_DIR SMOKING_PI_OUTPUT_DIR SMOKING_PI_EDITION
    # The host's /etc as the command sees it: never the real one.
    export SMOKING_PI_HOST_ETC="$BATS_TEST_TMPDIR/etc"
    mkdir -p "$SMOKING_PI_HOST_ETC"
    ln -s /usr/share/zoneinfo/Etc/UTC "$SMOKING_PI_HOST_ETC/localtime"

    # The stub. Anything not answered here is only logged.
    mkdir -p "$BATS_TEST_TMPDIR/bin"
    cat > "$BATS_TEST_TMPDIR/bin/docker" <<'STUB'
#!/bin/sh
echo "docker $*" >> "$DOCKER_LOG"
# Every call's environment too: a secret must reach no command's argv or env.
env >> "$DOCKER_LOG.env"
case "$*" in
    # `compose up` fails its first STUB_UP_FAILS times (unset = never).
    *" up -d"*)
        # (STUB_UP_FAIL_MATCH: every `up -d` whose arguments hold it fails.)
        if [ -n "${STUB_UP_FAIL_MATCH:-}" ]; then
            case "$*" in *"$STUB_UP_FAIL_MATCH"*) exit 1 ;; esac
        fi
        if [ -n "${STUB_UP_FAILS:-}" ]; then
            n=$(cat "$DOCKER_LOG.up" 2>/dev/null || echo 0)
            echo $((n + 1)) > "$DOCKER_LOG.up"
            [ "$n" -ge "$STUB_UP_FAILS" ] || exit 1
        fi ;;
    # The project's containers as "name state" (STUB_STATES, \n-separated).
    *"--format {{.Names}} {{.State}}"*) printf '%b' "${STUB_STATES:-}" ;;
    *"config --format json"*)
        # Three shapes: a default-named volume (pro_postgres-data), one
        # declared with a fixed name and mounted by an active service
        # (smokeping-config -> smokeping-pro-config, the Basic/Standard
        # pattern), and one with a fixed name mounted by NO active
        # service (clickhouse-data), which must never be touched.
        # A light probe's overlay leaves Grafana out, unless its kept
        # services are asked for (ROLE_KEPT: COMPOSE_PROFILES names them).
        graf=1
        case "$*" in
            *role-probe.yml*) case ",$COMPOSE_PROFILES," in *,role-probe-excluded,*) ;; *) graf=0 ;; esac ;;
        esac
        if [ "$graf" = 1 ]; then
            echo '{"name":"pro","services":{"postgres":{"volumes":[{"type":"volume","source":"postgres-data"}]},"grafana":{"volumes":[{"type":"volume","source":"grafana-data"},{"type":"bind","source":"/etc/localtime"}]},"smokeping":{"volumes":[{"type":"volume","source":"smokeping-config"}]},"web-admin":{"volumes":null}},"volumes":{"postgres-data":{},"grafana-data":{},"smokeping-config":{"name":"smokeping-pro-config"},"clickhouse-data":{"name":"smokeping-pro-clickhouse-data"}}}'
        else
            echo '{"name":"pro","services":{"postgres":{"volumes":[{"type":"volume","source":"postgres-data"}]},"smokeping":{"volumes":[{"type":"volume","source":"smokeping-config"}]},"web-admin":{"volumes":null}},"volumes":{"postgres-data":{},"smokeping-config":{"name":"smokeping-pro-config"},"clickhouse-data":{"name":"smokeping-pro-clickhouse-data"}}}'
        fi ;;
    *"config --services"*"role-probe.yml"*|*"role-probe.yml"*"config --services"*) printf 'postgres\nsmokeping\nweb-admin\nalerter\n' ;;
    *"config --services"*) printf '%b' "${STUB_SERVICES:-postgres\ngrafana\nsmokeping\n}" ;;
    # The project's containers, "service name" per line (STUB_CONTAINERS,
    # \n-separated; unset = none).
    *"ps -a --filter label=com.docker.compose.project=pro "*) printf '%b' "${STUB_CONTAINERS:-}" ;;
    # Every container id of the project (STUB_ALL_IDS), and per container
    # "service|running|port bindings|networks|error" (STUB_INSPECT).
    *"ps -aq --filter label=com.docker.compose.project=pro"*) printf '%b' "${STUB_ALL_IDS:-}" ;;
    *"inspect --format {{index .Config.Labels"*) printf '%b' "${STUB_INSPECT:-}" ;;
    *"ps --status running --services"*) printf '%b' "${STUB_RUNNING:-postgres\n}" ;;
    # The mdns service's status (STUB_MDNS; unset = not running).
    *"exec -T mdns python status.py --json"*) [ -n "${STUB_MDNS:-}" ] || exit 1; printf '%b' "$STUB_MDNS" ;;
    # The fleet agent's status (STUB_FLEET_AGENT; unset = not running).
    *"exec -T fleet-agent python -m fleet.status"*) [ -n "${STUB_FLEET_AGENT:-}" ] || exit 1; printf '%b' "$STUB_FLEET_AGENT" ;;
    # Whether the agent runs (STUB_FLEET_AGENT_ID; unset = no), and its
    # queue wait before a leave: stdout STUB_FLEET_DRAIN, exit
    # STUB_FLEET_DRAIN_RC (unset = 0), a progress line on stderr.
    *"ps -q --status running fleet-agent"*) printf '%b' "${STUB_FLEET_AGENT_ID:-}" ;;
    # A line into the spool through the agent (a role switch's mark):
    # STUB_SPOOL_MARK=1 takes it (the line is kept in $DOCKER_LOG.spool);
    # unset, the write fails.
    *"exec -T fleet-agent python -c"*)
        [ -n "${STUB_SPOOL_MARK:-}" ] || exit 1
        # The line is the last argument (POSIX: this stub runs under dash on CI).
        for last; do :; done
        printf '%s\n' "$last" >> "$DOCKER_LOG.spool" ;;
    # The spool's dead letters (STUB_DEAD_LIST / STUB_DEAD_REQUEUE; exit
    # STUB_DEAD_RC, unset = 0).
    *"exec -T fleet-agent python -m fleet.deadletters list"*) printf '%s\n' "${STUB_DEAD_LIST:-}"; exit "${STUB_DEAD_RC:-0}" ;;
    *"exec -T fleet-agent python -m fleet.deadletters requeue"*) printf '%s\n' "${STUB_DEAD_REQUEUE:-}"; exit "${STUB_DEAD_RC:-0}" ;;
    *"exec -T fleet-agent python -m fleet.drain"*)
        echo "  1.0 MiB still to send" >&2
        printf '%s\n' "${STUB_FLEET_DRAIN:-}"
        exit "${STUB_FLEET_DRAIN_RC:-0}" ;;
    # `fleet join` / `fleet leave` in a one-off agent container: stdin kept
    # in $DOCKER_LOG.fleet-stdin, the result STUB_FLEET_RESULT, the exit
    # status STUB_FLEET_RC (unset = 0).
    *"run --rm --no-deps -T fleet-agent python -m fleet."*)
        cat >> "$DOCKER_LOG.fleet-stdin"
        # Ctrl-C as a terminal sends it: to the whole foreground group.
        # Through python3, not the shell's kill: this stub runs under /bin/sh,
        # dash on Ubuntu, whose kill takes no "--" before a negative pid.
        if [ -n "${STUB_FLEET_INT:-}" ]; then
            python3 -c 'import os, signal; os.killpg(os.getpgid(0), signal.SIGINT)'; sleep 1
        fi
        # STUB_FLEET_RESULTS: one result per run, "|"-separated, each
        # "RC JSON" (the last one repeats); else STUB_FLEET_RESULT/_RC.
        if [ -n "${STUB_FLEET_RESULTS:-}" ]; then
            n=$(cat "$DOCKER_LOG.runs" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$DOCKER_LOG.runs"
            r=$(printf '%s' "$STUB_FLEET_RESULTS" | awk -v n="$n" -F'|' '{print (n <= NF ? $n : $NF)}')
            printf '%s\n' "${r#* }"; exit "${r%% *}"
        fi
        printf '%s\n' "${STUB_FLEET_RESULT:-}"
        exit "${STUB_FLEET_RC:-0}" ;;
    # The fleet agent's volume: there when STUB_FLEET_VOLUME is set, or
    # once a one-off agent container ran (it creates it); whether it holds
    # an enrollment (STUB_FLEET_ENROLLED; unset = no).
    *"volume ls -q "*"com.docker.compose.volume=fleet-agent-state"*)
        if [ -n "${STUB_FLEET_VOLUME:-}" ] || [ -f "$DOCKER_LOG.fleet-stdin" ]; then
            echo pro_fleet-agent-state
        fi ;;
    # (STUB_FLEET_ENROLLED_FAIL: that container does not run.)
    *"fleet-agent python -c"*)
        [ -z "${STUB_FLEET_ENROLLED_FAIL:-}" ] || exit 1
        [ -n "${STUB_FLEET_ENROLLED:-}" ] && echo enrolled || echo no ;;
    # The fleet lead: its status (STUB_FLEET_LEAD; unset = not running),
    # whether it runs (STUB_FLEET_LEAD_ID; unset = no), and its admin
    # command: stdout STUB_FLEET_ADMIN_OUT, stderr STUB_FLEET_ADMIN_ERR,
    # exit STUB_FLEET_ADMIN_RC; the root-key commands' stdin is kept.
    *"exec -T fleet-lead python -m fleet.status"*) [ -n "${STUB_FLEET_LEAD:-}" ] || exit 1; printf '%b' "$STUB_FLEET_LEAD" ;;
    *"ps -q --status running fleet-lead"*) printf '%b' "${STUB_FLEET_LEAD_ID:-}" ;;
    # Stopping it: exit STUB_LEAD_STOP_RC (unset = 0).
    *"stop fleet-lead"*) exit "${STUB_LEAD_STOP_RC:-0}" ;;
    # `fleet lead join` in a one-off lead container: stdin kept in
    # $DOCKER_LOG.lead-stdin, the result STUB_LEAD_JOIN, the exit status
    # STUB_LEAD_JOIN_RC (unset = 0). The lead's volume: there when
    # STUB_LEAD_VOLUME is set.
    # `fleet lead promote` in a one-off lead container: STUB_PROMOTE, exit
    # STUB_PROMOTE_RC (unset = 0).
    # The lead's own InfluxDB credential, minted in a one-off lead container
    # (fleet/credential.py): stdin kept in $DOCKER_LOG.cred-stdin; ensure
    # answers STUB_CRED_ENSURE and exits STUB_CRED_ENSURE_RC (unset = 0);
    # settle and remove answer counts and exit STUB_CRED_SETTLE_RC /
    # STUB_CRED_REMOVE_RC. Whether InfluxDB runs: STUB_INFLUX_ID.
    *"fleet-lead python -m fleet.credential"*)
        cat >> "$DOCKER_LOG.cred-stdin"; echo >> "$DOCKER_LOG.cred-stdin"
        case "$*" in
            *"credential ensure"*) printf '%s\n' "${STUB_CRED_ENSURE:-}"; exit "${STUB_CRED_ENSURE_RC:-0}" ;;
            *"credential settle"*)
                settled='{"retired": 0, "adopted": 0, "evicted": 0, "orphans": 0}'
                printf '%s\n' "${STUB_CRED_SETTLE:-$settled}"; exit "${STUB_CRED_SETTLE_RC:-0}" ;;
            *"credential remove"*) printf '{"removed": 1}\n'; exit "${STUB_CRED_REMOVE_RC:-0}" ;;
        esac ;;
    *"ps -q --status running influxdb"*) printf '%b' "${STUB_INFLUX_ID:-}" ;;
    *"fleet-lead python -m fleet.copyhistory"*)
        printf '%s\n' "${STUB_COPY_HISTORY:-}"
        exit "${STUB_COPY_HISTORY_RC:-0}" ;;
    *"fleet-lead python -m fleet.promote"*)
        printf '%s\n' "${STUB_PROMOTE:-}"
        exit "${STUB_PROMOTE_RC:-0}" ;;
    *"fleet-lead python -m fleet.standby join"*)
        cat >> "$DOCKER_LOG.lead-stdin"
        printf '%s\n' "${STUB_LEAD_JOIN:-}"
        exit "${STUB_LEAD_JOIN_RC:-0}" ;;
    # A lead join whose command went away still waits in its one-off
    # container (STUB_JOIN_LEFT; unset = none), until `docker wait` returns.
    "ps --no-trunc "*"com.docker.compose.oneoff=True"*)
        echo "0123456789ab0000 \"python -m fleet.admin lead-self\""
        if [ -n "${STUB_JOIN_LEFT:-}" ] && [ ! -f "$DOCKER_LOG.join-ended" ]; then
            echo "feedfacecafe1111 \"python -m fleet.standby join --name Server\""
        fi ;;
    "logs feedfacecafe1111") echo "Waiting for approval. On the active lead, run:" >&2; echo "  sudo smoking-pi fleet lead approve Server" >&2 ;;
    "wait feedfacecafe1111") touch "$DOCKER_LOG.join-ended"; echo 0 ;;
    # Every volume of the project (STUB_PROJECT_VOLUMES; unset = none).
    "volume ls -q --filter label=com.docker.compose.project=pro") printf '%b' "${STUB_PROJECT_VOLUMES:-}" ;;
    *"volume ls -q "*"com.docker.compose.volume=fleet-lead-state"*)
        if [ -n "${STUB_LEAD_VOLUME:-}" ] || [ -f "$DOCKER_LOG.lead-stdin" ]; then
            echo pro_fleet-lead-state
        fi ;;
    *"python -m fleet.admin"*)
        # A lead's own state and its join string, when a test sets them
        # (STUB_FLEET_LEAD_SELF from the STUB_FLEET_LEAD_SELF_FROM-th
        # lead-self call on, 1 when unset; STUB_FLEET_TOKEN), each call
        # counted in $DOCKER_LOG.lead-self / .token; else as any admin call.
        # (STUB_FLEET_REVOKE_RC, when set: a revoke's exit status, no output.)
        case "$*" in
            *"fleet.admin lead-self"*)
                n=$(cat "$DOCKER_LOG.lead-self" 2>/dev/null || echo 0); n=$((n + 1))
                echo "$n" > "$DOCKER_LOG.lead-self"
                if [ -n "${STUB_FLEET_LEAD_SELF:-}" ] && [ "$n" -ge "${STUB_FLEET_LEAD_SELF_FROM:-1}" ]; then
                    printf '%s\n' "$STUB_FLEET_LEAD_SELF"; exit 0
                fi ;;
            *"fleet.admin token"*)
                n=$(cat "$DOCKER_LOG.token" 2>/dev/null || echo 0); echo $((n + 1)) > "$DOCKER_LOG.token"
                [ -z "${STUB_FLEET_TOKEN:-}" ] || { printf '%s\n' "$STUB_FLEET_TOKEN"; exit 0; } ;;
            # What a planned promote would leave behind (STUB_PROMOTE_PLAN;
            # unset = a lead image older than the command).
            *"fleet.admin promote-plan"*)
                [ -n "${STUB_PROMOTE_PLAN:-}" ] || { echo "invalid choice: 'promote-plan'" >&2; exit 2; }
                printf '%s\n' "$STUB_PROMOTE_PLAN"; exit 0 ;;
            *"fleet.admin revoke"*) [ -z "${STUB_FLEET_REVOKE_RC:-}" ] || exit "$STUB_FLEET_REVOKE_RC" ;;
        esac
        case "$*" in *-root-key*) cat >> "$DOCKER_LOG.stdin" ;; esac
        printf '%b' "${STUB_FLEET_ADMIN_OUT:-}"; printf '%b' "${STUB_FLEET_ADMIN_ERR:-}" >&2
        # An --apply call alone can fail: STUB_FLEET_ADMIN_APPLY_RC; a
        # --confirm call alone: STUB_FLEET_ADMIN_CONFIRM_RC.
        case "$*" in *" --apply"*) exit "${STUB_FLEET_ADMIN_APPLY_RC:-${STUB_FLEET_ADMIN_RC:-0}}" ;; esac
        case "$*" in *" --confirm "*) exit "${STUB_FLEET_ADMIN_CONFIRM_RC:-${STUB_FLEET_ADMIN_RC:-0}}" ;; esac
        exit "${STUB_FLEET_ADMIN_RC:-0}" ;;
    *"exec -T postgres pg_dumpall"*) echo "-- dump" ;;
    # The SmokePing data volume: there (this host has measured) when
    # STUB_MEASURED is set, its creation time; else no such volume.
    # A no-store probe's spool volume (STUB_SPOOL_VOLUME; unset = none).
    *"volume inspect pro_spool"*) [ -n "${STUB_SPOOL_VOLUME:-}" ] || { echo "Error response from daemon: get pro_spool: no such volume" >&2; exit 1; } ;;
    *"volume inspect -f {{.CreatedAt}} pro_smokeping-data"*) [ -n "${STUB_MEASURED:-}" ] || exit 1; echo "$STUB_MEASURED" ;;
    # Quick tunnels: labeled ones as "page name" (STUB_TUNNELS), every
    # container name (STUB_NAMES), and a log with two hostnames, the
    # current one last.
    *"ps -a --filter label=io.smoking-pi.quick-tunnel "*) printf '%b' "${STUB_TUNNELS:-}" ;;
    "ps -a --format {{.Names}} {{.Image}}") printf '%b' "${STUB_NAMES:-}" ;;
    # upgrade's image cleanup: what any container references (STUB_USED) and
    # the registry's images as "repo:tag id size" (STUB_IMAGES).
    "ps -a --format {{.Image}}") printf '%b' "${STUB_USED:-}" ;;
    # (STUB_RETIRED_IMAGES: a retired service's, as "repo:tag id".)
    *"image ls --filter reference="*"/ai-insights "*) printf '%b' "${STUB_RETIRED_IMAGES:-}" ;;
    *"image ls --filter reference="*) printf '%b' "${STUB_IMAGES:-}" ;;
    # cloudflared logs its own API endpoint too (on a failed request).
    "logs "*tunnel-*) printf 'INF https://old-one.trycloudflare.com\nINF https://%s-now.trycloudflare.com\nERR POST https://api.trycloudflare.com/tunnel\n' "${2##*-}" ;;
    *"system df -v"*) printf 'VOLUME NAME LINKS SIZE\npro_postgres-data 1 48MB\npro_grafana-data 1 240MB\n' ;;
    # The InfluxDB container the watchdog records its events in
    # (STUB_INFLUX_ID; unset = none), and what it writes there.
    *"label=com.docker.compose.service=influxdb"*) printf '%b' "${STUB_INFLUX_ID:-}" ;;
    "exec -i "*) cat >> "$DOCKER_LOG.stdin" ;;
    *"tar czf /to/"*)
        # backup's tar: create the file where the host bind of /to says,
        # so the command's own choice of directory is what gets checked.
        host=$(echo "$*" | sed -n 's/.* -v \([^ ]*\):\/to .*/\1/p')
        out=$(echo "$*" | sed -n 's/.*tar czf \/to\/\([^ ]*\).*/\1/p')
        touch "$host/$out" ;;
esac
exit 0
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin/docker"
    # `url` (and the end of `install`) asks the routing table where this
    # host is and whether HTTP answers there. Stubbed so no test depends on
    # the machine's network, and `install`'s --wait never really sleeps.
    # STUB_V4: the default route's source ("" = no v4 route); STUB_HTTP:
    # the status curl reports (000 = nothing listening); STUB_WHO: `who -m`.
    export STUB_V4=192.0.2.10 STUB_HTTP=302 STUB_WHO=""
    unset SSH_CONNECTION SSH_CLIENT
    cat > "$BATS_TEST_TMPDIR/bin/ip" <<'STUB'
#!/bin/sh
case "$*" in
    "-4 route get 1.1.1.1") [ -z "$STUB_V4" ] || echo "1.1.1.1 via 192.0.2.1 dev wlan0 src $STUB_V4 uid 1000" ;;
    "route get "*[a-z]*) echo "Error: any valid prefix is expected rather than \"$3\"." >&2; exit 1 ;;
    "route get "*) echo "$3 dev eth0 src 198.51.100.7 uid 0" ;;
    # The host's IPv4 addresses (STUB_ADDRS, space-separated; unset = the
    # default route's source and loopback). STUB_ADDR_LATE: an address that
    # appears only from the STUB_ADDR_AFTER-th listing on (a tailnet
    # address at boot), counted in $DOCKER_LOG.addr.
    "-4 -o addr show")
        n=$(cat "$DOCKER_LOG.addr" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$DOCKER_LOG.addr"
        i=1
        for a in 127.0.0.1 ${STUB_ADDRS-$STUB_V4}; do
            echo "$i: if$i    inet $a/24 brd + scope global if$i"; i=$((i + 1))
        done
        if [ -n "${STUB_ADDR_LATE:-}" ] && [ "$n" -ge "${STUB_ADDR_AFTER:-1}" ]; then
            echo "9: tailscale0    inet $STUB_ADDR_LATE/32 scope global tailscale0"
        fi ;;
esac
STUB
    printf '#!/bin/sh
echo "curl $*" >> "$DOCKER_LOG"
printf %%s "$STUB_HTTP"
' > "$BATS_TEST_TMPDIR/bin/curl"
    printf '#!/bin/sh
[ -z "$STUB_WHO" ] || echo "pi       pts/0        2026-09-22 10:00 ($STUB_WHO)"
' > "$BATS_TEST_TMPDIR/bin/who"
    printf '#!/bin/sh
exit 1
' > "$BATS_TEST_TMPDIR/bin/systemctl"
    printf '#!/bin/sh
echo "sleep $*" >> "$DOCKER_LOG"
' > "$BATS_TEST_TMPDIR/bin/sleep"
    chmod +x "$BATS_TEST_TMPDIR/bin/"*
    export PATH="$BATS_TEST_TMPDIR/bin:$PATH"
}

compose_calls() { grep '^docker compose' "$DOCKER_LOG"; }

fail_docker_on() {
    # Make the stub exit 1 for any invocation whose arguments contain $1.
    sed -i "s|^case \"\$\*\" in|case \"\$*\" in\n    *\"$1\"*) exit 1 ;;|" "$BATS_TEST_TMPDIR/bin/docker"
}

absent_volume() {
    # `docker volume inspect $1` answers as Docker does for a volume that
    # does not exist (as opposed to fail_docker_on: Docker not answering).
    sed -i "s|^case \"\$\*\" in|case \"\$*\" in\n    *\"volume inspect $1\"*) echo 'Error response from daemon: get $1: no such volume' >\&2; exit 1 ;;|" "$BATS_TEST_TMPDIR/bin/docker"
}

@test "help prints usage, exits 0, and no stray command runs (an unquoted heredoc once ran 'dev')" {
    run "$CLI" help
    [ "$status" -eq 0 ]
    [[ "$output" == *"Usage: smoking-pi <command>"* ]]
    [[ "$output" != *"not found"* ]]
}

@test "installed outside a checkout, home defaults to /opt/smoking-pi; inside one, to the checkout" {
    # The package's layout (packaging/deb/build.sh): cli/ as
    # /usr/lib/smoking-pi, /usr/bin/smoking-pi a relative link to its entry.
    mkdir -p "$BATS_TEST_TMPDIR/usr/bin" "$BATS_TEST_TMPDIR/usr/lib/smoking-pi"
    cp -r "$REPO/cli/smoking-pi" "$REPO/cli/lib" "$BATS_TEST_TMPDIR/usr/lib/smoking-pi/"
    ln -s ../lib/smoking-pi/smoking-pi "$BATS_TEST_TMPDIR/usr/bin/smoking-pi"
    unset SMOKING_PI_HOME
    run "$BATS_TEST_TMPDIR/usr/bin/smoking-pi" paths
    [ "$status" -eq 0 ]
    [[ "$output" == *"home:     /opt/smoking-pi"* ]]
    run "$CLI" paths
    [ "$status" -eq 0 ]
    [[ "$output" == *"home:     $REPO"* ]]
}

@test "unknown command exits 2" {
    run "$CLI" frobnicate
    [ "$status" -eq 2 ]
}

@test "up passes the env file, the recorded profiles, and no overlays by default" {
    run "$CLI" up
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "$output" == *"--env-file $SMOKING_PI_ENV_FILE -f docker-compose.yml up -d"* ]]
    [[ "$output" != *"clickhouse"* ]]
    [[ "$output" != *"packaged"* ]]
}

@test "the clickhouse profile adds its overlay; packaged mode adds its override last" {
    printf 'COMPOSE_PROFILES=clickhouse\n' > "$SMOKING_PI_ENV_FILE"
    SMOKING_PI_PACKAGED=1 run "$CLI" up
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "$output" == *"-f docker-compose.yml -f docker-compose.clickhouse.yml -f docker-compose.packaged.yml up -d"* ]]
}

@test "only the fleet-lead profile adds the Fleet views overlay, before packaged mode's override" {
    # A node (fleet) and a standalone install: no overlay, Grafana untouched.
    printf 'COMPOSE_PROFILES=influxdb,fleet\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" up
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "$output" != *"fleet-lead.yml"* ]]
    : > "$DOCKER_LOG"
    printf 'COMPOSE_PROFILES=influxdb,fleet,fleet-lead\n' > "$SMOKING_PI_ENV_FILE"
    SMOKING_PI_PACKAGED=1 run "$CLI" up
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "$output" == *"-f docker-compose.yml -f docker-compose.fleet-lead.yml -f docker-compose.packaged.yml up -d"* ]]
    # A ClickHouse lead has no store and no Fleet folder: Grafana is left alone.
    : > "$DOCKER_LOG"
    printf 'COMPOSE_PROFILES=clickhouse,fleet,fleet-lead\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" up
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "$output" == *"-f docker-compose.clickhouse.yml"* ]]
    [[ "$output" != *"fleet-lead.yml"* ]]
}

@test "paths reports development mode and the never-published dev image tag" {
    run "$CLI" paths
    [ "$status" -eq 0 ]
    [[ "$output" == *"mode:     development"* ]]
    [[ "$output" == *"<service>:dev (dev: built from home, never pulled)"* ]]
}

@test "paths reports packaged mode and the pinned version" {
    SMOKING_PI_PACKAGED=1 SMOKING_PI_VERSION=2.12.0 run "$CLI" paths
    [ "$status" -eq 0 ]
    [[ "$output" == *"mode:     packaged"* ]]
    [[ "$output" == *"ghcr.io/estcarisimo/smoking-pi/<service>:2.12.0"* ]]
}

@test "packaged mode without a pin runs the installed tree's version, so a new package pulls its own release" {
    SMOKING_PI_PACKAGED=1 run "$CLI" paths
    [[ "$output" == *"/<service>:9.9.9"* ]]
    SMOKING_PI_PACKAGED=1 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "$output" == *" pull"* ]]
    [[ "$output" != *" build"* ]]
    # A clone (not packaged) still builds: dev is never published.
    run "$CLI" paths
    [[ "$output" == *"/<service>:dev"* ]]
}

@test "version comes from CITATION.cff" {
    run "$CLI" version
    [ "$output" = "9.9.9" ]
}

@test "a candidate's VERSION file wins over CITATION.cff, so it pulls the candidate's images" {
    # build.sh writes it for X.Y.Z~rc.N; CITATION.cff already says X.Y.Z,
    # whose images do not exist until the release.
    printf '9.9.9-rc.2\n' > "$STUB_HOME/VERSION"
    run "$CLI" version
    [ "$output" = "9.9.9-rc.2" ]
    SMOKING_PI_PACKAGED=1 run "$CLI" paths
    [[ "$output" == *"/<service>:9.9.9-rc.2"* ]]
    rm "$STUB_HOME/VERSION"
}

@test "install refuses to run over an existing env file (setup.sh would rotate the secrets)" {
    run "$CLI" install --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"already installed"* ]]
    if grep -q SETUP "$DOCKER_LOG"; then false; fi
}

@test "install's refusal names purge --config, not docker volume ls and a hand-deleted env file" {
    run "$CLI" install --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"smoking-pi purge --config"* ]]
    [[ "$output" != *"docker volume ls"* ]]
}

@test "install validates edition, database and profiles before doing anything" {
    rm -f "$SMOKING_PI_ENV_FILE"
    run "$CLI" install --yes --edition nope
    [ "$status" -eq 2 ]
    run "$CLI" install --yes --database mysql
    [ "$status" -eq 2 ]
    run "$CLI" install --yes --profiles mcp,bogus
    [ "$status" -eq 2 ]
    [[ "$output" == *"unknown profile: bogus"* ]]
    [ ! -s "$DOCKER_LOG" ]
    run "$CLI" install --yes --edition basic --profiles mcp
    [ "$status" -eq 0 ]
    [[ "$output" == *"--profiles applies to the pro edition only"* ]]
    if grep -q ' up -d' "$DOCKER_LOG"; then false; fi
}

@test "packaged install records the edition beside the env file; the conffile is never edited" {
    rm -f "$SMOKING_PI_ENV_FILE"
    export SMOKING_PI_DEFAULTS="$BATS_TEST_TMPDIR/defaults"
    printf '#SMOKING_PI_EDITION=pro\nSMOKING_PI_PACKAGED=1\n' > "$SMOKING_PI_DEFAULTS"
    run "$CLI" install --yes --edition basic
    [ "$status" -eq 0 ]
    [ "$(cat "$BATS_TEST_TMPDIR/edition")" = basic ]
    [ "$(cat "$SMOKING_PI_DEFAULTS")" = $'#SMOKING_PI_EDITION=pro\nSMOKING_PI_PACKAGED=1' ]
    # The next command, with nothing in the environment, is Basic's.
    unset SMOKING_PI_EDITION
    run "$CLI" paths
    [[ "$output" == *"edition:  basic"* ]]
    # The environment (or the conffile) still overrides the record.
    SMOKING_PI_EDITION=pro run "$CLI" paths
    [[ "$output" == *"edition:  pro"* ]]
    # A clone records nothing: its env file lives beside its edition.
    rm -f "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/edition"
    printf '\n' > "$SMOKING_PI_DEFAULTS"
    run "$CLI" install --yes --edition basic
    [ "$status" -eq 0 ]
    [ ! -e "$BATS_TEST_TMPDIR/edition" ]
}

@test "install --profiles appends the optional profiles to what setup.sh recorded and starts them" {
    rm -f "$SMOKING_PI_ENV_FILE"
    run "$CLI" install --yes --database influxdb --profiles mcp,alerts
    [ "$status" -eq 0 ]
    grep -q 'SETUP --database influxdb --env-file' "$DOCKER_LOG"
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp,alerts' "$SMOKING_PI_ENV_FILE"
    # --yes asks nothing: what the alerter still needs is named, by command.
    [[ "$output" == *"Still to do:"* ]]
    [[ "$output" == *"alerts: smoking-pi alerts"* ]]
    run compose_calls
    [[ "$output" == *" up -d"* ]]
}

@test "upgrade from a clone rebuilds with fresh base images, then recreates what changed" {
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    run bash -c 'grep "^docker compose" "$DOCKER_LOG" | grep -E " (build|up) "'
    [[ "${lines[0]}" == *" build --pull" ]]
    [[ "${lines[1]}" == *" up -d --remove-orphans" ]]
}

# Every release replaces dns-observer, and a single `up` starts nothing
# before it has stopped everything it replaces: on the reference Pi the
# house had no DNS for 30 s, waiting on containers killed at Docker's 10 s.
@test "upgrade recreates the DNS observer alone before the rest, so the house's DNS waits on its own restart only" {
    STUB_SERVICES='postgres\nsmokeping\ndns-observer\n' SMOKING_PI_VERSION=2.12.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"the house's DNS pauses while it restarts"* ]]
    run bash -c 'grep "^docker compose" "$DOCKER_LOG" | grep -E " (pull|up)( |$)"'
    [[ "${lines[0]}" == *" pull" ]]
    [[ "${lines[1]}" == *" up -d --no-deps dns-observer" ]]
    [[ "${lines[2]}" == *" up -d --remove-orphans" ]]
}

@test "upgrade without the DNS observer recreates everything in one up" {
    SMOKING_PI_VERSION=2.12.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "$output" != *"--no-deps dns-observer"* ]]
}

@test "upgrade with a pinned version pulls the release instead of building" {
    SMOKING_PI_VERSION=2.12.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "${lines[0]}" == *" pull" ]]
    [[ "$output" != *"build"* ]]
}

# A retired dashboard's file is gone from the image, but Grafana keeps the
# dashboard (disableDeletion) and only unprovisions it; upgrade deletes it
# by uid, with the admin credentials on curl's stdin.
@test "upgrade deletes the retired dashboards from Grafana and keeps the password off the command line" {
    printf 'GF_SECURITY_ADMIN_PASSWORD=s3cret\n' >> "$SMOKING_PI_ENV_FILE"
    # 400 (still provisioned) once for the first uid, then 200; 404 for the rest.
    printf '#!/bin/sh\necho "CURL $*" >> "%s"\ncfg=$(cat | tr "\\n" " "); echo "CURLCFG $cfg" >> "%s"\ncase "$cfg" in *smokeping-lat-pct-v28*) if [ -f "%s.once" ]; then echo 200; else : > "%s.once"; echo 400; fi ;; *) echo 404 ;; esac\n' \
        "$DOCKER_LOG" "$DOCKER_LOG" "$DOCKER_LOG" "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/curl"
    printf '#!/bin/sh\n' > "$BATS_TEST_TMPDIR/bin/sleep"; chmod +x "$BATS_TEST_TMPDIR/bin/sleep" "$BATS_TEST_TMPDIR/bin/curl"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"Removed 1 retired dashboard(s)"* ]]
    [ "$(grep -c '^CURLCFG .*api/dashboards/uid/smokeping-lat-pct-v28.*request = "DELETE"' "$DOCKER_LOG")" -eq 2 ]
    grep -q '^CURLCFG .*api/dashboards/uid/smokeping-dns-resolvers-clickhouse-v1' "$DOCKER_LOG"
    grep -q '^CURLCFG .*user = "admin:s3cret"' "$DOCKER_LOG"
    ! grep '^CURL ' "$DOCKER_LOG" | grep -q s3cret
}

# Nothing listening: curl prints 000 and exits non-zero. The retry must see
# 000, not "000000", and give up after its minute without failing upgrade.
@test "upgrade retries a Grafana that is not listening yet, then gives up and still succeeds" {
    printf 'GF_SECURITY_ADMIN_PASSWORD=s3cret\n' >> "$SMOKING_PI_ENV_FILE"
    printf '#!/bin/sh\necho "CURL $*" >> "%s"\ncat > /dev/null\nprintf 000\nexit 7\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/curl"
    printf '#!/bin/sh\necho "SLEEP $*" >> "%s"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/sleep"
    chmod +x "$BATS_TEST_TMPDIR/bin/sleep" "$BATS_TEST_TMPDIR/bin/curl"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"Could not remove retired dashboard(s)"*"smokeping-lat-pct-v28(000)"* ]]
    # 11 waits for the dashboards (a shared budget of 12 tries), then 5 for
    # the folder listing before that too is left for the next upgrade.
    [ "$(grep -c '^SLEEP 5$' "$DOCKER_LOG")" -eq 16 ]
}

# Provisioning moves dashboards to the new folders and leaves the old ones
# behind, empty. upgrade deletes those -- and only those: a retired name
# holding anything (here "SmokePing", the ClickHouse tree's parent) stays,
# and a folder with a name nobody retired is never looked at.
@test "upgrade deletes the empty folders of retired dashboards and keeps every other folder" {
    printf 'GF_SECURITY_ADMIN_PASSWORD=s3cret\n' >> "$SMOKING_PI_ENV_FILE"
    cat > "$BATS_TEST_TMPDIR/bin/curl" <<'STUB'
#!/bin/sh
echo "CURL $*" >> "$DOCKER_LOG"
cfg=$(cat | tr "\n" " "); echo "CURLCFG $cfg" >> "$DOCKER_LOG"
case "$cfg" in
    *"/api/dashboards/uid/"*) printf 404 ;;
    *"/api/folders\" request = \"GET\""*) printf '%s\n200' '[{"uid":"f-home","title":"home"},{"uid":"f-sp","title":"SmokePing"},{"uid":"f-mine","title":"My own"},{"uid":"f-ip","title":"Individual Pings"}]' ;;
    *"/api/search?folderUIDs=f-sp&"*) printf '%s\n200' '[{"uid":"x","type":"dash-db"}]' ;;
    *"/api/search?folderUIDs="*) printf '%s\n200' '[]' ;;
    *"/api/folders/"*'request = "DELETE"'*) printf '{"message":"deleted"}\n200' ;;
    *) printf 500 ;;
esac
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin/curl"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"Removed 2 empty folder(s)"* ]]
    grep -q '^CURLCFG .*api/folders/f-home".*request = "DELETE"' "$DOCKER_LOG"
    grep -q '^CURLCFG .*api/folders/f-ip".*request = "DELETE"' "$DOCKER_LOG"
    ! grep -q 'api/folders/f-sp"' "$DOCKER_LOG"
    ! grep -q 'f-mine' "$DOCKER_LOG"
    ! grep '^CURL ' "$DOCKER_LOG" | grep -q s3cret
}

@test "upgrade without a Grafana password asks Grafana nothing" {
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    ! grep -q 'api/dashboards' "$DOCKER_LOG"
}

# Every upgrade pulled a new set of images and kept every old one: 513
# images, 92 GB, filled the reference Pi's card on the v2.38.2 upgrade.
REG=ghcr.io/estcarisimo/smoking-pi
STUB_RELEASE_IMAGES="$REG/alerter:2.12.0 aaa111 300MB\n$REG/alerter:2.11.0 bbb222 300MB\n$REG/grafana:2.11.0 ccc333 1.15GB\n$REG/grafana:2.10.0 ddd444 1.1GB\n$REG/config-manager:<none> eee555 250MB\n"

@test "upgrade removes the images of other releases one by one, after up, and says how many and how much" {
    export STUB_IMAGES="$STUB_RELEASE_IMAGES" STUB_USED="$REG/alerter:2.12.0\n$REG/grafana:2.10.0\ncloudflare/cloudflared:latest\n"
    SMOKING_PI_VERSION=2.12.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    grep -qx "docker image rm $REG/alerter:2.11.0" "$DOCKER_LOG"
    grep -qx "docker image rm $REG/grafana:2.11.0" "$DOCKER_LOG"
    grep -qx "docker image rm eee555" "$DOCKER_LOG"
    # The release just brought up, the image a container still uses, and
    # anything outside the registry: never.
    if grep -q "image rm $REG/alerter:2.12.0" "$DOCKER_LOG"; then false; fi
    if grep -q "image rm $REG/grafana:2.10.0" "$DOCKER_LOG"; then false; fi
    if grep -q "image prune" "$DOCKER_LOG"; then false; fi
    if grep -q "cloudflared" "$DOCKER_LOG"; then false; fi
    [[ "$output" == *"Removed 3 image(s) of other releases, up to 1.7 GB"* ]]
    # Only the registry's images are even listed.
    grep -qx "docker image ls --filter reference=$REG/\* --format {{.Repository}}:{{.Tag}} {{.ID}} {{.Size}}" "$DOCKER_LOG"
    # After the stack is up and still up ten seconds later, never before: a
    # failed up, or a release that crashes on its first request, keeps the
    # fallback.
    up=$(grep -n " up -d --remove-orphans" "$DOCKER_LOG" | cut -d: -f1 | head -1)
    settle=$(grep -n "^sleep 10" "$DOCKER_LOG" | cut -d: -f1 | head -1)
    rm=$(grep -n "image rm" "$DOCKER_LOG" | cut -d: -f1 | head -1)
    [ "$up" -lt "$settle" ] && [ "$settle" -lt "$rm" ]
}

@test "upgrade from a clone keeps the :dev images it just built and removes the release tags" {
    export STUB_IMAGES="$REG/alerter:dev fff666 300MB\n$REG/alerter:2.12.0 aaa111 300MB\n" STUB_USED="$REG/alerter:dev\n"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    grep -qx "docker image rm $REG/alerter:2.12.0" "$DOCKER_LOG"
    if grep -q "image rm $REG/alerter:dev" "$DOCKER_LOG"; then false; fi
}

@test "upgrade with nothing to remove says so and removes nothing" {
    export STUB_IMAGES="$REG/alerter:2.12.0 aaa111 300MB\n"
    SMOKING_PI_VERSION=2.12.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    if grep -q "image rm" "$DOCKER_LOG"; then false; fi
    [[ "$output" == *"No images of other releases to remove."* ]]
}

@test "upgrade keeps every image while a container of the project is not running" {
    export STUB_IMAGES="$STUB_RELEASE_IMAGES" STUB_STATES="pro-postgres-1 running\npro-influxdb-1 restarting\n"
    SMOKING_PI_VERSION=2.12.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    if grep -q "image rm" "$DOCKER_LOG"; then false; fi
    [[ "$output" == *"Keeping the images of the previous release: pro-influxdb-1 is restarting"* ]]
}

@test "upgrade: an image docker refuses to remove is named, and upgrade still succeeds" {
    export STUB_IMAGES="$STUB_RELEASE_IMAGES"
    fail_docker_on "image rm $REG/grafana:2.11.0"
    SMOKING_PI_VERSION=2.12.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"Could not remove image(s): $REG/grafana:2.11.0"* ]]
    [[ "$output" == *"Removed 3 image(s) of other releases"* ]]
}

# The upgrade's window in InfluxDB (measurement `upgrade`): a start point
# before the first container changes, an end point once InfluxDB takes
# writes again, also when the upgrade fails. Never a reason to stop it.
INFLUX_C="infx1 ghcr.io/estcarisimo/smoking-pi/influxdb:2.38.2"

influx_exec_plan() {
    # The stub's `docker exec -i` answers in turn from $1 ("ok fail fail"),
    # then ok: InfluxDB refusing writes while it is recreated.
    printf '%s\n' $1 > "$DOCKER_LOG.plan"
    sed -i 's|^    "exec -i "\*) cat >> "\$DOCKER_LOG.stdin" ;;|    "exec -i "*) cat >> "$DOCKER_LOG.stdin"; n=$(cat "$DOCKER_LOG.n" 2>/dev/null \|\| echo 0); echo $((n + 1)) > "$DOCKER_LOG.n"; [ "$(sed -n "$((n + 1))p" "$DOCKER_LOG.plan")" != fail ] \|\| { echo FAILED >> "$DOCKER_LOG.stdin"; exit 1; } ;;|' "$BATS_TEST_TMPDIR/bin/docker"
    grep -q 'DOCKER_LOG.plan' "$BATS_TEST_TMPDIR/bin/docker"
}

@test "upgrade records its window in InfluxDB: start before up, end after, with both versions, and no token in argv" {
    printf 'INFLUX_TOKEN=t0ken-s3cret\n' >> "$SMOKING_PI_ENV_FILE"
    export STUB_INFLUX_ID="$INFLUX_C"
    SMOKING_PI_VERSION=2.39.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [ "$(grep -c . "$DOCKER_LOG.stdin")" -eq 2 ]
    grep -Eqx 'upgrade,phase=start,from_version=2\.38\.2,to_version=2\.39\.0 value=1 [0-9]{19}' "$DOCKER_LOG.stdin"
    grep -Eqx 'upgrade,phase=end,from_version=2\.38\.2,to_version=2\.39\.0,result=ok value=1 [0-9]{19}' "$DOCKER_LOG.stdin"
    # start, then up, then end.
    start=$(grep -n '^docker exec -i infx1 ' "$DOCKER_LOG" | head -1 | cut -d: -f1)
    up=$(grep -n ' up -d --remove-orphans' "$DOCKER_LOG" | cut -d: -f1)
    end=$(grep -n '^docker exec -i infx1 ' "$DOCKER_LOG" | sed -n 2p | cut -d: -f1)
    [ "$start" -lt "$up" ] && [ "$up" -lt "$end" ]
    # The container's own CLI reads its own token; this side never has it.
    grep -q 'influx write .*-t "\$DOCKER_INFLUXDB_INIT_ADMIN_TOKEN"' "$DOCKER_LOG"
    if grep -q t0ken-s3cret "$DOCKER_LOG"; then false; fi
    [[ "$output" != *"not recorded"* ]]
}

@test "upgrade from a clone records dev as the version it goes to" {
    export STUB_INFLUX_ID="infx1 ghcr.io/estcarisimo/smoking-pi/influxdb:dev"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    grep -Eq '^upgrade,phase=start,from_version=dev,to_version=dev value=1 ' "$DOCKER_LOG.stdin"
}

@test "upgrade: InfluxDB not running, one line, no end point, no waiting, and the upgrade goes on" {
    SMOKING_PI_VERSION=2.39.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [ "$(grep -c "upgrade's start point" <<< "$output")" -eq 1 ]
    if grep -q '^docker exec -i' "$DOCKER_LOG"; then false; fi
    if grep -q '^sleep 3' "$DOCKER_LOG"; then false; fi
    grep -q ' up -d --remove-orphans' "$DOCKER_LOG"
}

@test "upgrade: InfluxDB refusing writes while it restarts, the end point waits for it" {
    export STUB_INFLUX_ID="$INFLUX_C"
    influx_exec_plan "ok fail fail fail"
    SMOKING_PI_VERSION=2.39.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [ "$(grep -c '^sleep 3$' "$DOCKER_LOG")" -eq 3 ]
    grep -Eq '^upgrade,phase=end,.*,result=ok value=1 ' "$DOCKER_LOG.stdin"
    [[ "$output" != *"end point"* ]]
    # Stamped once, when the stack was back: every retry sends the same line.
    [ "$(grep '^upgrade,phase=end' "$DOCKER_LOG.stdin" | sort -u | wc -l)" -eq 1 ]
}

@test "upgrade: InfluxDB never taking the end point gives up after a minute and still succeeds" {
    export STUB_INFLUX_ID="$INFLUX_C"
    influx_exec_plan "ok $(printf 'fail %.0s' $(seq 30))"
    SMOKING_PI_VERSION=2.39.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [ "$(grep -c '^upgrade,phase=end' "$DOCKER_LOG.stdin")" -eq 20 ]
    [ "$(grep -c '^sleep 3$' "$DOCKER_LOG")" -eq 19 ]
    [ "$(grep -c "upgrade's end point" <<< "$output")" -eq 1 ]
}

@test "a failed upgrade still closes its window, with result=failed, and still fails" {
    export STUB_INFLUX_ID="$INFLUX_C" STUB_UP_FAILS=1 STUB_STATES='pro-influxdb-1 running\n'
    SMOKING_PI_VERSION=2.39.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -ne 0 ]
    grep -q '^upgrade,phase=start,' "$DOCKER_LOG.stdin"
    [ "$(grep -c '^upgrade,phase=end,from_version=2.38.2,to_version=2.39.0,result=failed value=1 ' "$DOCKER_LOG.stdin")" -eq 1 ]
    if grep -q 'result=ok' "$DOCKER_LOG.stdin"; then false; fi
}

@test "a failure after the stack is back (the doctor) keeps result=ok and writes no second end" {
    export STUB_INFLUX_ID="$INFLUX_C"
    # A doctor that finds a problem: run_doctor takes the module's venv python.
    mkdir -p "$STUB_HOME/shared/modules/doctor/.venv/bin"
    printf '#!/bin/sh\n[ "$1" = -c ] && exit 0\nexit 1\n' > "$STUB_HOME/shared/modules/doctor/.venv/bin/python"
    chmod +x "$STUB_HOME/shared/modules/doctor/.venv/bin/python"
    SMOKING_PI_VERSION=2.39.0 run "$CLI" upgrade
    [ "$status" -ne 0 ]
    [ "$(grep -c '^upgrade,phase=end' "$DOCKER_LOG.stdin")" -eq 1 ]
    grep -q '^upgrade,phase=end,.*,result=ok ' "$DOCKER_LOG.stdin"
}

@test "an upgrade stopped with SIGTERM during up closes its window with result=failed" {
    export STUB_INFLUX_ID="$INFLUX_C"
    # `up` takes two real seconds, long enough to be signaled in the middle.
    sed -i 's|^    \*" up -d"\*)$|    *" up -d"*) /bin/sleep 2 ;;\n    *" up -d-never"*)|' "$BATS_TEST_TMPDIR/bin/docker"
    SMOKING_PI_VERSION=2.39.0 "$CLI" upgrade --skip-doctor > "$BATS_TEST_TMPDIR/out" 2>&1 &
    pid=$!
    for _ in $(seq 50); do grep -q ' up -d' "$DOCKER_LOG" && break; /bin/sleep 0.1; done
    kill -TERM "$pid"
    st=0; wait "$pid" || st=$?
    [ "$st" -eq 143 ]
    grep -q '^upgrade,phase=start,' "$DOCKER_LOG.stdin"
    [ "$(grep -c '^upgrade,phase=end,.*,result=failed value=1 ' "$DOCKER_LOG.stdin")" -eq 1 ]
}

@test "a pull that fails touched no container and records no window" {
    export STUB_INFLUX_ID="$INFLUX_C"
    fail_docker_on " pull"
    SMOKING_PI_VERSION=2.39.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -ne 0 ]
    if grep -q '^docker exec -i' "$DOCKER_LOG"; then false; fi
}

@test "upgrade without InfluxDB (ClickHouse, Basic) records nothing and says nothing about it" {
    export STUB_INFLUX_ID="$INFLUX_C"
    printf 'COMPOSE_PROFILES=clickhouse,mcp\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" != *"point"* ]]
    printf 'COMPOSE_PROFILES=\n' > "$SMOKING_PI_ENV_FILE"
    SMOKING_PI_EDITION=basic run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" != *"point"* ]]
    if grep -q '^docker exec -i' "$DOCKER_LOG"; then false; fi
}

@test "upgrade refuses without an env file" {
    rm -f "$SMOKING_PI_ENV_FILE"
    run "$CLI" upgrade
    [ "$status" -eq 1 ]
    [[ "$output" == *"nothing installed to upgrade"* ]]
}

# An installed OpenClaw skill is the release's answering guide; upgrade
# keeps it current. HOME is the test's own, so ~/.openclaw is never the
# developer's.
stub_installed_skill() {
    export HOME="$BATS_TEST_TMPDIR/user"
    mkdir -p "$STUB_HOME/examples/openclaw/smokeping-monitoring" "$HOME/.openclaw/skills/smokeping-monitoring"
    echo "new guide" > "$STUB_HOME/examples/openclaw/smokeping-monitoring/SKILL.md"
    echo "${1:-old guide}" > "$HOME/.openclaw/skills/smokeping-monitoring/SKILL.md"
}

@test "upgrade refreshes a stale OpenClaw skill and reloads the gateway, and leaves a current or absent one alone" {
    stub_openclaw
    stub_installed_skill
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    grep -qx 'SKILL --reload' "$DOCKER_LOG"
    [[ "$output" == *"differs from this release's"* ]]
    [[ "$output" == *"Refreshed it and reloaded the gateway."* ]]
    # A copy tuned in place was replaced too: the output says where it went.
    [[ "$output" == *"$HOME/.openclaw/skills/smokeping-monitoring/SKILL.md.bak"* ]]
    [[ "$output" == *"Start a NEW chat session"* ]]
    # Already current: no reload, no message -- a gateway restart on every
    # upgrade would cut whatever chat was going on, for nothing.
    stub_installed_skill "new guide"
    : > "$DOCKER_LOG"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    if grep -q '^SKILL' "$DOCKER_LOG"; then false; fi
    [[ "$output" != *"skill"* ]]
    # Never installed: upgrade does not install one.
    rm -r "$HOME/.openclaw"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    if grep -q '^SKILL' "$DOCKER_LOG"; then false; fi
    [ ! -e "$HOME/.openclaw" ]
}

@test "upgrade: a skill that cannot be refreshed is named with the command that fixes it, and upgrade still succeeds" {
    stub_openclaw
    stub_installed_skill
    printf '#!/bin/sh\necho "cp: cannot create SKILL.md: Permission denied"\nexit 1\n' \
        > "$STUB_HOME/shared/scripts/install-openclaw-skill.sh"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"WARNING: it could not be refreshed"* ]]
    # Why, in the installer's words, and the likely cause.
    [[ "$output" == *"| cp: cannot create SKILL.md: Permission denied"* ]]
    [[ "$output" == *"owns $HOME/.openclaw/skills/smokeping-monitoring"* ]]
    stub_openclaw
    [[ "$output" == *"  smoking-pi openclaw"* ]]
    [[ "$output" != *"Refreshed it"* ]]
    # A package needs sudo for it, and says so.
    SMOKING_PI_PACKAGED=1 STUB_SKILL_RC=1 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"  sudo smoking-pi openclaw"* ]]
    # No gateway answering is not "reloaded".
    STUB_SKILL_RC=3 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"No gateway answered"* ]]
    [[ "$output" != *"reloaded the gateway"* ]]
    # Restarted but not answering yet is not "nothing reloaded" (#449): the
    # restart happened, and the installer's wait is quoted.
    printf '#!/bin/sh\necho "SKILL $*" >> "%s"\necho "! The gateway was restarted but did not answer within 45 s"\nexit 4\n' "$DOCKER_LOG" \
        > "$STUB_HOME/shared/scripts/install-openclaw-skill.sh"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"Refreshed it and restarted the gateway; its status probe did not answer"* ]]
    [[ "$output" == *"within 45 s, so it is still starting"* ]]
    [[ "$output" != *"nothing reloaded"* ]]
    [[ "$output" != *"No gateway answered"* ]]
}

@test "upgrade: no openclaw command found, the skill is still refreshed and the reload is left to the person" {
    stub_openclaw
    stub_installed_skill
    rm -f "$BATS_TEST_TMPDIR/bin/openclaw"
    export PATH="$BATS_TEST_TMPDIR/bin:/usr/bin:/bin"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    grep -qx 'SKILL --reload' "$DOCKER_LOG"
    [[ "$output" == *"No openclaw command here"* ]]
    [[ "$output" != *"reloaded the gateway"* ]]
}

@test "upgrade under sudo: the skill compared and refreshed is the sudo user's, whatever OPENCLAW_SKILLS_DIR says" {
    stub_openclaw
    rm -f "$BATS_TEST_TMPDIR/bin/openclaw"
    export PATH="$BATS_TEST_TMPDIR/bin:/usr/bin:/bin"
    local home="$BATS_TEST_TMPDIR/alice"
    stub_nvm_openclaw "$home" v24.18.0
    mkdir -p "$STUB_HOME/examples/openclaw/smokeping-monitoring" "$home/.openclaw/skills/smokeping-monitoring"
    echo "new guide" > "$STUB_HOME/examples/openclaw/smokeping-monitoring/SKILL.md"
    echo "old guide" > "$home/.openclaw/skills/smokeping-monitoring/SKILL.md"
    # root's own skills directory, current: were it the one compared, the
    # stale skill alice's gateway reads would never be refreshed.
    export OPENCLAW_SKILLS_DIR="$BATS_TEST_TMPDIR/rootskills"
    mkdir -p "$OPENCLAW_SKILLS_DIR/smokeping-monitoring"
    cp "$STUB_HOME/examples/openclaw/smokeping-monitoring/SKILL.md" "$OPENCLAW_SKILLS_DIR/smokeping-monitoring/"
    export SUDO_USER=alice HOME="$BATS_TEST_TMPDIR/root"
    printf '#!/bin/sh\n[ "$1" = -u ] && [ -n "$2" ] && { echo 1000; exit 0; }\n[ "$1" = -u ] && { echo 0; exit 0; }\necho root\n' \
        > "$BATS_TEST_TMPDIR/bin/id"
    printf '#!/bin/sh\necho "alice:x:1000:1000::%s:/bin/bash"\n' "$home" > "$BATS_TEST_TMPDIR/bin/getent"
    printf '#!/bin/sh\necho "SUDO $*" >> "%s"\nshift 3\nexec "$@"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/sudo"
    chmod +x "$BATS_TEST_TMPDIR/bin/id" "$BATS_TEST_TMPDIR/bin/getent" "$BATS_TEST_TMPDIR/bin/sudo"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"$home/.openclaw/skills/smokeping-monitoring/SKILL.md differs"* ]]
    grep -q "SUDO -u alice -H env PATH=$home/.nvm/versions/node/v24.18.0/bin:.*install-openclaw-skill.sh --reload" "$DOCKER_LOG"
    grep -qx 'SKILL --reload' "$DOCKER_LOG"
}

@test "upgrade with the real installer: the stale skill is replaced, the old one kept as .bak" {
    stub_installed_skill
    skill_script_setup
    unset OPENCLAW_SKILLS_DIR
    cp "$REPO/shared/scripts/install-openclaw-skill.sh" "$STUB_HOME/shared/scripts/"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    cmp -s "$STUB_HOME/examples/openclaw/smokeping-monitoring/SKILL.md" "$HOME/.openclaw/skills/smokeping-monitoring/SKILL.md"
    grep -qx 'old guide' "$HOME/.openclaw/skills/smokeping-monitoring/SKILL.md.bak"
    grep -q 'openclaw mcp reload' "$DOCKER_LOG"
    [[ "$output" == *"Refreshed it and reloaded the gateway."* ]]
}

@test "backup dumps postgres, stops the stack, tars the volumes the active services mount by key, restarts" {
    run "$CLI" backup "$BATS_TEST_TMPDIR/bk"
    [ "$status" -eq 0 ]
    [ -f "$BATS_TEST_TMPDIR/bk/postgres.sql" ]
    [ -f "$BATS_TEST_TMPDIR/bk/env" ]
    grep -qx 'edition=pro' "$BATS_TEST_TMPDIR/bk/manifest"
    # Tarballs are named by the Compose key; the manifest records the
    # Docker name each came from -- including a fixed `name:`.
    [ -f "$BATS_TEST_TMPDIR/bk/volumes/postgres-data.tgz" ]
    [ -f "$BATS_TEST_TMPDIR/bk/volumes/smokeping-config.tgz" ]
    grep -qx 'volume=postgres-data=pro_postgres-data' "$BATS_TEST_TMPDIR/bk/manifest"
    grep -qx 'volume=smokeping-config=smokeping-pro-config' "$BATS_TEST_TMPDIR/bk/manifest"
    # Order: dump (running), down, tars, up.
    run grep -n -E 'pg_dumpall| down$|tar czf| up -d$' "$DOCKER_LOG"
    [[ "${lines[0]}" == *pg_dumpall* ]]
    [[ "${lines[1]}" == *" down" ]]
    [[ "${lines[2]}" == *"pro_postgres-data:/from:ro"* ]]
    [[ "${lines[3]}" == *"pro_grafana-data:/from:ro"* ]]
    [[ "${lines[4]}" == *"smokeping-pro-config:/from:ro"* ]]
    [[ "${lines[5]}" == *" up -d" ]]
    # The ClickHouse volume is declared in the config but mounted by no
    # active service: not copied (it cost ten minutes of downtime once).
    if grep -q 'clickhouse' "$DOCKER_LOG"; then false; fi
    [ "$(stat -c %a "$BATS_TEST_TMPDIR/bk")" = 700 ]
}

@test "backup: no other user of the host can read it while it runs, nor after it failed" {
    umask 022
    fail_docker_on 'tar czf'
    mkdir -m 755 "$BATS_TEST_TMPDIR/there"
    for dir in made/for/it there; do
        run "$CLI" backup "$BATS_TEST_TMPDIR/$dir"
        [ "$status" -ne 0 ]
        [ -f "$BATS_TEST_TMPDIR/$dir/postgres.sql" ]
        [ "$(stat -c %a "$BATS_TEST_TMPDIR/$dir")" = 700 ] || { stat -c '%a %n' "$BATS_TEST_TMPDIR/$dir"; false; }
    done
    [ "$(stat -c %a "$BATS_TEST_TMPDIR/made")" = 755 ]
}

@test "backup: a stack that does not start again is said, and the backup is whole" {
    export SMOKING_PI_CONFIG_DIR="$BATS_TEST_TMPDIR/cfg"
    mkdir "$SMOKING_PI_CONFIG_DIR"; echo x > "$SMOKING_PI_CONFIG_DIR/targets.yaml"
    fail_docker_on ' up -d'
    run "$CLI" backup "$BATS_TEST_TMPDIR/bk"
    [ "$status" -eq 1 ]
    [[ "$output" == *"The stack is DOWN"*" up"*"The backup is complete"* ]]
    [ -f "$BATS_TEST_TMPDIR/bk/env" ]
    [ -f "$BATS_TEST_TMPDIR/bk/config/targets.yaml" ]
    # Cut among the volumes, with a stack that does not start either.
    fail_docker_on 'tar czf'
    run "$CLI" backup "$BATS_TEST_TMPDIR/cut"
    [ "$status" -ne 0 ]
    [[ "$output" == *"The stack is DOWN"* && "$output" != *"complete"* ]]
    [ -f "$BATS_TEST_TMPDIR/cut/env" ]
    [ -f "$BATS_TEST_TMPDIR/cut/config/targets.yaml" ]
}

@test "a backup that was cut is refused before anything changes; a whole one, and one of an older release, are restored" {
    local before case
    before="$(cat "$SMOKING_PI_ENV_FILE")"
    # Real tarballs, which the stub does not write.
    sed -i 's|touch "$host/$out" ;;|tar czf "$host/$out" -T /dev/null ;;|' "$BATS_TEST_TMPDIR/bin/docker"
    run "$CLI" backup "$BATS_TEST_TMPDIR/bk"
    [ "$status" -eq 0 ]
    [ "$(tail -1 "$BATS_TEST_TMPDIR/bk/manifest")" = complete=1 ]
    [ -z "$(find "$BATS_TEST_TMPDIR/bk" -name '*.part')" ]
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --force --yes
    [ "$status" -eq 0 ]
    # A release before the mark, whole.
    sed -i '/^format=/d; /^complete=/d' "$BATS_TEST_TMPDIR/bk/manifest"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --force --yes
    [ "$status" -eq 0 ]
    refused() {
        : > "$DOCKER_LOG"
        run "$CLI" restore "$BATS_TEST_TMPDIR/$1" --yes $2
        [ "$status" -eq 1 ]
        [[ "$output" == *"nothing was changed: "*$3* ]]
        [ ! -s "$DOCKER_LOG" ]
    }
    # With a tarball that ends early.
    head -c 20 "$BATS_TEST_TMPDIR/bk/volumes/postgres-data.tgz" > "$BATS_TEST_TMPDIR/short"
    mv "$BATS_TEST_TMPDIR/short" "$BATS_TEST_TMPDIR/bk/volumes/postgres-data.tgz"
    refused bk --force "postgres-data.tgz is damaged or cut"
    [ "$(cat "$SMOKING_PI_ENV_FILE")" = "$before" ]
    # One that this user cannot read is not a damaged one. (Root reads all.)
    if [ "$(id -u)" != 0 ]; then
        chmod 000 "$BATS_TEST_TMPDIR/bk/volumes/postgres-data.tgz"
        refused bk --force "this user cannot read "*"postgres-data.tgz. Run this again with sudo"
        [[ "$output" != *damaged* ]]
        chmod 600 "$BATS_TEST_TMPDIR/bk/volumes/postgres-data.tgz"
    fi
    # The edition is refused before the tarballs are read, which it says.
    [[ "$output" == *"Checking the backup's tarballs"* ]]
    sed -i 's/^edition=.*/edition=basic/' "$BATS_TEST_TMPDIR/bk/manifest"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --force --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"backup is of the basic edition"* && "$output" != *"tarball"* ]]
    # Cut at the second volume, then on a host with no env file.
    fail_docker_on 'pro_grafana-data:/from'
    run "$CLI" backup "$BATS_TEST_TMPDIR/cut"
    [ "$status" -ne 0 ]
    [ "$(ls "$BATS_TEST_TMPDIR/cut/volumes")" = postgres-data.tgz ]
    refused cut --force "not whole"
    rm "$SMOKING_PI_ENV_FILE"
    refused cut "" "not whole"
    [ ! -e "$SMOKING_PI_ENV_FILE" ]
}

@test "backup --online never stops the stack and says so in the manifest" {
    run "$CLI" backup "$BATS_TEST_TMPDIR/bk" --online
    [ "$status" -eq 0 ]
    if grep -q ' down$' "$DOCKER_LOG"; then false; fi
    if grep -q ' up -d$' "$DOCKER_LOG"; then false; fi
    grep -qx 'online=1' "$BATS_TEST_TMPDIR/bk/manifest"
}

@test "restore refuses a backup of another edition and a directory without a manifest" {
    mkdir -p "$BATS_TEST_TMPDIR/bk"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk"
    [ "$status" -eq 2 ]
    printf 'edition=basic\nproject=basic\n' > "$BATS_TEST_TMPDIR/bk/manifest"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk"
    [ "$status" -eq 1 ]
    [[ "$output" == *"backup is of the basic edition"* ]]
}

@test "restore onto a fresh packaged card takes the backup's edition and records it; an installed one still refuses" {
    mkdir -p "$BATS_TEST_TMPDIR/bk/volumes"
    printf 'edition=basic\nproject=basic\nonline=0\n' > "$BATS_TEST_TMPDIR/bk/manifest"
    printf 'COMPOSE_PROFILES=\nFROM=backup\n' > "$BATS_TEST_TMPDIR/bk/env"
    tarball "$BATS_TEST_TMPDIR/bk/volumes/smokeping-config.tgz"
    export SMOKING_PI_PACKAGED=1
    # Installed Pro (an env file, no recorded edition): a Basic backup is refused.
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --yes --no-start
    [ "$status" -eq 1 ]
    [[ "$output" == *"backup is of the basic edition, this is pro"* ]]
    [ ! -f "$BATS_TEST_TMPDIR/edition" ]
    # A fresh card: no env file, no edition recorded.
    rm "$SMOKING_PI_ENV_FILE"
    # A damaged tarball leaves none recorded either.
    mv "$BATS_TEST_TMPDIR/bk/volumes/smokeping-config.tgz" "$BATS_TEST_TMPDIR/whole"
    echo x > "$BATS_TEST_TMPDIR/bk/volumes/smokeping-config.tgz"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --yes --no-start
    [ "$status" -eq 1 ]
    [ ! -e "$BATS_TEST_TMPDIR/edition" ]
    mv "$BATS_TEST_TMPDIR/whole" "$BATS_TEST_TMPDIR/bk/volumes/smokeping-config.tgz"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --yes --no-start
    [ "$status" -eq 0 ]
    [[ "$output" == *"restoring as the backup's, basic"* ]]
    [ "$(cat "$BATS_TEST_TMPDIR/edition")" = basic ]
    grep -q FROM=backup "$SMOKING_PI_ENV_FILE"
    # A manifest without an edition adopts nothing and writes nothing.
    rm "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/edition"
    sed -i '/^edition=/d' "$BATS_TEST_TMPDIR/bk/manifest"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --yes --no-start
    [ "$status" -eq 1 ]
    [ ! -f "$BATS_TEST_TMPDIR/edition" ]
    printf 'edition=basic\n' >> "$BATS_TEST_TMPDIR/bk/manifest"
    # A recorded edition is a choice: it is never overwritten.
    rm -f "$SMOKING_PI_ENV_FILE"; echo pro > "$BATS_TEST_TMPDIR/edition"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --yes --no-start
    [ "$status" -eq 1 ]
    [ "$(cat "$BATS_TEST_TMPDIR/edition")" = pro ]
}

tarball() {
    local f
    for f in "$@"; do tar czf "$f" -T /dev/null; done
}

make_backup_dir() {
    # A backup taken under another project name, with a fixed-name volume
    # and a key this stack does not mount (clickhouse-data).
    mkdir -p "$BATS_TEST_TMPDIR/bk/volumes"
    printf 'edition=pro\nproject=other\nonline=%s\nvolume=postgres-data=other_postgres-data\nvolume=smokeping-config=smokeping-other-config\n' "${1:-0}" > "$BATS_TEST_TMPDIR/bk/manifest"
    printf 'COMPOSE_PROFILES=influxdb\nFROM=backup\n' > "$BATS_TEST_TMPDIR/bk/env"
    tarball "$BATS_TEST_TMPDIR/bk/volumes/postgres-data.tgz" "$BATS_TEST_TMPDIR/bk/volumes/smokeping-config.tgz" "$BATS_TEST_TMPDIR/bk/volumes/clickhouse-data.tgz"
}

@test "restore resolves each key to the name THIS stack mounts (fixed name too), skips keys it does not mount, and asks first" {
    make_backup_dir
    run bash -c "echo nope | '$CLI' restore '$BATS_TEST_TMPDIR/bk'"
    [ "$status" -eq 1 ]
    [[ "$output" == *"pro_postgres-data  <- volumes/postgres-data.tgz"* ]]
    [[ "$output" == *"smokeping-pro-config  <- volumes/smokeping-config.tgz"* ]]
    [[ "$output" == *"Skipped (no active service mounts them here): clickhouse-data"* ]]
    [[ "$output" == *"aborted."* ]]
    if grep -q ' down$' "$DOCKER_LOG"; then false; fi
    if grep -q 'volume create' "$DOCKER_LOG"; then false; fi
    run bash -c "echo pro | '$CLI' restore '$BATS_TEST_TMPDIR/bk'"
    [ "$status" -eq 0 ]
    [[ "$output" == *"keeping the existing"* ]]
    if grep -q FROM=backup "$SMOKING_PI_ENV_FILE"; then false; fi
    grep -q 'volume create --label com.docker.compose.project=pro --label com.docker.compose.volume=postgres-data pro_postgres-data' "$DOCKER_LOG"
    grep -q 'volume create --label com.docker.compose.project=pro --label com.docker.compose.volume=smokeping-config smokeping-pro-config' "$DOCKER_LOG"
    if grep -q 'clickhouse' "$DOCKER_LOG"; then false; fi
    # Empty first, extract second, each its own run; the tarball is the
    # key's, the target the resolved name's.
    grep -q -- '-v smokeping-pro-config:/to alpine:3.20 sh -c find /to -mindepth 1 -delete' "$DOCKER_LOG"
    grep -q -- "-v smokeping-pro-config:/to -v $BATS_TEST_TMPDIR/bk/volumes/smokeping-config.tgz:/from.tgz:ro alpine:3.20 tar xzf /from.tgz -C /to" "$DOCKER_LOG"
    run grep -n -E ' down$| up -d$' "$DOCKER_LOG"
    [[ "${lines[0]}" == *" down" ]]
    [[ "${lines[1]}" == *" up -d" ]]
}

@test "restore --force --no-start --yes overwrites the env file, warns about an --online backup, leaves the stack stopped" {
    make_backup_dir 1
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --force --no-start --yes
    [ "$status" -eq 0 ]
    grep -q FROM=backup "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"WARNING: this backup was taken --online"* ]]
    [[ "$output" == *"the stack is stopped"* ]]
    if grep -q ' up -d$' "$DOCKER_LOG"; then false; fi
}

@test "restore of a backup from before a retirement drops the retired profile from the env file" {
    make_backup_dir
    sed -i 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=influxdb,ai,alerts/' "$BATS_TEST_TMPDIR/bk/env"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --force --no-start --yes
    [ "$status" -eq 0 ]
    grep -qx 'COMPOSE_PROFILES=influxdb,alerts' "$SMOKING_PI_ENV_FILE"
    grep -q FROM=backup "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Removed retired profile(s)"* ]]
}

@test "restore says to connect OpenClaw again only when it brought back another MCP token" {
    make_backup_dir
    printf 'COMPOSE_PROFILES=influxdb,mcp\nMCP_API_TOKEN=frombackup\n' > "$BATS_TEST_TMPDIR/bk/env"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --force --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"connect it again: smoking-pi openclaw"* ]]
    # The same token again: nothing a gateway holds changed.
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --force --yes
    [ "$status" -eq 0 ]
    [[ "$output" != *"openclaw"* ]]
    # An env file kept (no --force): its token did not change either.
    printf 'COMPOSE_PROFILES=influxdb,mcp\nMCP_API_TOKEN=local\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"keeping the existing"* ]]
    [[ "$output" != *"openclaw"* ]]
    # No mcp profile: no gateway to tell.
    make_backup_dir
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --force --yes
    [ "$status" -eq 0 ]
    [[ "$output" != *"openclaw"* ]]
}

@test "restore reports a volume that failed to extract, goes on with the rest, leaves the stack stopped, exits 1" {
    make_backup_dir
    fail_docker_on 'smokeping-config.tgz:/from.tgz:ro'
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"smokeping-pro-config: emptied but the tarball did not extract"* ]]
    [[ "$output" == *"volume pro_postgres-data restored"* ]]
    [[ "$output" == *"restore INCOMPLETE; the stack is stopped. Failed: smokeping-pro-config"* ]]
    if grep -q ' up -d$' "$DOCKER_LOG"; then false; fi
}

@test "a packaged restore that failed enables no unit" {
    make_backup_dir
    export SMOKING_PI_PACKAGED=1
    printf '#!/bin/sh\necho "systemctl $*" >> "%s"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/systemctl"
    fail_docker_on 'smokeping-config.tgz:/from.tgz:ro'
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --yes --force
    [ "$status" -eq 1 ]
    if grep -q '^systemctl' "$DOCKER_LOG"; then false; fi
}

@test "purge asks for the project name and aborts on anything else" {
    run bash -c "echo nope | '$CLI' purge"
    [ "$status" -eq 1 ]
    [[ "$output" == *"aborted."* ]]
    if grep -q 'volume rm' "$DOCKER_LOG"; then false; fi
    [ -f "$SMOKING_PI_ENV_FILE" ]
}

@test "purge with the project name typed removes the active volumes (fixed names too) and keeps the env file" {
    run bash -c "echo pro | '$CLI' purge"
    [ "$status" -eq 0 ]
    grep -q 'volume rm pro_postgres-data pro_grafana-data smokeping-pro-config' "$DOCKER_LOG"
    if grep -q 'clickhouse' "$DOCKER_LOG"; then false; fi
    [ -f "$SMOKING_PI_ENV_FILE" ]
}

@test "purge --config --yes also removes the env file and recreates empty config/output dirs, even if a volume rm fails" {
    export SMOKING_PI_CONFIG_DIR="$BATS_TEST_TMPDIR/cfg" SMOKING_PI_OUTPUT_DIR="$BATS_TEST_TMPDIR/out"
    mkdir -p "$SMOKING_PI_CONFIG_DIR" && touch "$SMOKING_PI_CONFIG_DIR/targets.yaml"
    fail_docker_on 'volume rm'
    run "$CLI" purge --config --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"some volumes could not be removed"* ]]
    [ ! -f "$SMOKING_PI_ENV_FILE" ]
    [ -d "$SMOKING_PI_CONFIG_DIR" ]
    [ ! -e "$SMOKING_PI_CONFIG_DIR/targets.yaml" ]
    [ -d "$SMOKING_PI_OUTPUT_DIR" ]
}

@test "packaged purge --config leaves no empty config or output directory behind" {
    export SMOKING_PI_PACKAGED=1
    export SMOKING_PI_CONFIG_DIR="$BATS_TEST_TMPDIR/cfg" SMOKING_PI_OUTPUT_DIR="$BATS_TEST_TMPDIR/out"
    mkdir -p "$SMOKING_PI_CONFIG_DIR" "$SMOKING_PI_OUTPUT_DIR"
    run "$CLI" purge --config --yes
    [ "$status" -eq 0 ]
    [ ! -e "$SMOKING_PI_CONFIG_DIR" ]
    [ ! -e "$SMOKING_PI_OUTPUT_DIR" ]
}

@test "packaged purge --config stops and disables the unit first, and removes the edition record" {
    export SMOKING_PI_DEFAULTS="$BATS_TEST_TMPDIR/defaults"
    printf 'SMOKING_PI_PACKAGED=1\n' > "$SMOKING_PI_DEFAULTS"
    printf 'pro\n' > "$BATS_TEST_TMPDIR/edition"
    printf '#!/bin/sh\necho "systemctl $*" >> "%s"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/systemctl"
    run "$CLI" purge --config --yes
    [ "$status" -eq 0 ]
    [ ! -e "$BATS_TEST_TMPDIR/edition" ]
    # Before the env file goes: the unit's ExecStop (`down`) reads it.
    first_down=$(grep -n 'compose .* down' "$DOCKER_LOG" | head -1 | cut -d: -f1)
    disabled=$(grep -n '^systemctl disable --now smoking-pi$' "$DOCKER_LOG" | cut -d: -f1)
    [ -n "$disabled" ] && [ -n "$first_down" ] && [ "$disabled" -lt "$first_down" ]
}

@test "purge without --config leaves the unit and the edition record alone" {
    export SMOKING_PI_DEFAULTS="$BATS_TEST_TMPDIR/defaults"
    printf 'SMOKING_PI_PACKAGED=1\n' > "$SMOKING_PI_DEFAULTS"
    printf 'pro\n' > "$BATS_TEST_TMPDIR/edition"
    printf '#!/bin/sh\necho "systemctl $*" >> "%s"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/systemctl"
    run "$CLI" purge --yes
    [ "$status" -eq 0 ]
    [ -e "$BATS_TEST_TMPDIR/edition" ]
    if grep -q '^systemctl disable' "$DOCKER_LOG"; then false; fi
}

@test "doctor runs without writing bytecode (under sudo it would be root's, inside /opt)" {
    printf '#!/bin/sh\necho "PY dontwrite=$PYTHONDONTWRITEBYTECODE $*" >> "%s"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/python3"
    chmod +x "$BATS_TEST_TMPDIR/bin/python3"
    run "$CLI" doctor
    [ "$status" -eq 0 ]
    grep -q '^PY dontwrite=1 -m doctor' "$DOCKER_LOG"
}

@test "passwords forwards its flags, so --show-secrets reaches the script" {
    run "$CLI" passwords --show-secrets --force
    [ "$status" -eq 0 ]
    grep -qx 'PASSWORDS --show-secrets --force' "$DOCKER_LOG"
    # From the edition's directory: the script reads docker-compose.yml there.
    grep -qx "PASSWORDS_CWD $STUB_HOME/editions/pro" "$DOCKER_LOG"
}

# An install transcript is pasted into issues and photographed. It ends on
# the hidden view, and says in one line where the values are.
@test "install ends short: no passwords banner, and points at --show-secrets without passing it" {
    rm -f "$SMOKING_PI_ENV_FILE"
    run "$CLI" install --edition pro --yes
    [ "$status" -eq 0 ]
    # The banner is `passwords`' job; at the end of an install it buried
    # the address under a hundred lines.
    if grep -q PASSWORDS "$DOCKER_LOG"; then false; fi
    [[ "$output" == *"smoking-pi passwords --show-secrets"* ]]
    [[ "$output" == *"doctor --live"* ]]
    [[ "$output" != *"Still to do"* ]]
    # setup.sh is told it runs under install, and skips its own ending.
    grep -q 'SETUP_INSTALL=1' "$DOCKER_LOG"
}

@test "install warns once when the uplink holds a public address, never behind NAT or CGNAT" {
    rm -f "$SMOKING_PI_ENV_FILE"
    export STUB_V4=203.0.113.7
    run "$CLI" install --edition pro --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"public address 203.0.113.7"* ]]
    [[ "$output" == *"3000"*"8080"*"8086"* ]]
    [[ "$output" == *"DOCKER-USER"* ]]
    [ "$(grep -c 'public address' <<<"$output")" -eq 1 ]
    for a in 192.168.1.10 10.1.2.3 172.20.0.5 100.100.1.1 198.18.0.9 192.0.0.8 \
             0.1.2.3 224.0.0.251 240.1.1.1 ""; do
        rm -f "$SMOKING_PI_ENV_FILE"
        export STUB_V4="$a"
        run "$CLI" install --edition pro --yes
        [ "$status" -eq 0 ]
        [[ "$output" != *"public address"* ]]
    done
}

@test "install's public-address warning never fails it: ip failing or missing" {
    # Advisory: under set -euo pipefail a failing `ip` once ended a Pro
    # install with exit 1 right after "Installed:", skipping the rest.
    rm -f "$SMOKING_PI_ENV_FILE"
    printf '#!/bin/sh\nexit 2\n' > "$BATS_TEST_TMPDIR/bin/ip"
    chmod +x "$BATS_TEST_TMPDIR/bin/ip"
    run "$CLI" install --edition pro --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"Installed:"* ]] && [[ "$output" != *"public address"* ]]
    rm -f "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/bin/ip"
    # No `ip` anywhere on PATH (the stub dir first; the system's hidden).
    mkdir -p "$BATS_TEST_TMPDIR/noip"
    for tool in $(ls "$BATS_TEST_TMPDIR/bin"); do ln -sf "$BATS_TEST_TMPDIR/bin/$tool" "$BATS_TEST_TMPDIR/noip/$tool"; done
    for tool in bash sh sed head grep cat awk mkdir rm cp mv chmod ln date tr cut sort uniq tee wc env printf dirname basename readlink id hostname sleep touch stat mktemp find xargs python3 tail od install; do
        p="$(command -v "$tool" 2>/dev/null)" && [ -n "$p" ] && [ ! -e "$BATS_TEST_TMPDIR/noip/$tool" ] && ln -sf "$p" "$BATS_TEST_TMPDIR/noip/$tool"
    done
    PATH="$BATS_TEST_TMPDIR/noip" run "$CLI" install --edition pro --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"Installed:"* ]] && [[ "$output" != *"public address"* ]]
}

# whiptail as a person would answer it: the menus by their text, the
# answer on stderr (install reads it through 3>&1 1>&2 2>&3).
stub_whiptail() {
    cat > "$BATS_TEST_TMPDIR/bin/whiptail" <<'STUB'
#!/bin/sh
echo "whiptail $*" >> "$DOCKER_LOG"
case "$*" in
    *"Which edition?"*) echo "${STUB_EDITION:-pro}" >&2 ;;
    *"Time-series backend?"*) echo influxdb >&2 ;;
    *"Optional services"*) printf '%s' "${STUB_PICKS:-}" >&2 ;;
    *"part of a fleet?"*) printf '%s' "${STUB_FLEET:-}" >&2 ;;
    *"chat assistant"*) echo "${STUB_ASSISTANT:-later}" >&2 ;;
esac
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin/whiptail"
}

@test "install menus: Pro is preselected, and the services chosen are set up or listed, never 'edit the env file'" {
    rm -f "$SMOKING_PI_ENV_FILE"
    stub_whiptail
    STUB_PICKS='"alerts"' run "$CLI" install
    [ "$status" -eq 0 ]
    grep -q 'whiptail .*--default-item pro --menu Which edition?' "$DOCKER_LOG"
    grep -qx 'COMPOSE_PROFILES=influxdb,alerts' "$SMOKING_PI_ENV_FILE"
    # No terminal here (bats pipes stdin), so nothing is asked: listed.
    [[ "$output" == *"alerts: smoking-pi alerts"* ]]
    [[ "$output" != *"in $SMOKING_PI_ENV_FILE"* ]]
    [[ "$output" != *"NOTIFY_MODE"* ]]
}

@test "install asks about an assistant only when mcp was picked, in the words of connect" {
    rm -f "$SMOKING_PI_ENV_FILE"
    stub_whiptail
    STUB_PICKS='"alerts"' run "$CLI" install
    [ "$status" -eq 0 ]
    if grep -q 'Connect a chat assistant' "$DOCKER_LOG"; then false; fi
    [[ "$output" != *"assistant:"* ]]
    [[ "$output" != *"smoking-pi openclaw"* ]]

    rm -f "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    STUB_PICKS='"mcp"' run "$CLI" install
    [ "$status" -eq 0 ]
    grep -q 'Connect a chat assistant' "$DOCKER_LOG"
    grep -q 'Claude, ChatGPT, Grok' "$DOCKER_LOG"
    # "Not now" is listed with the rest, by the command that does it.
    [[ "$output" == *"Still to do:"*"assistant: smoking-pi connect openclaw (OpenClaw on this Pi), or smoking-pi connect NAME"* ]]
    [[ "$output" != *"'smoking-pi openclaw'"* ]]
}

@test "install, OpenClaw here: connect openclaw runs; done, it is not left to do; failed, it is, and install still finishes" {
    rm -f "$SMOKING_PI_ENV_FILE"
    stub_whiptail
    # The command's own modules, with cmd_openclaw replaced: what install
    # does with its answer is the subject here, not OpenClaw's setup.
    printf 'cmd_openclaw() { echo "OPENCLAW $*" >> "$DOCKER_LOG"; return ${STUB_OPENCLAW_RC:-0}; }\n' >> "$BATS_TEST_TMPDIR/openclaw-stub.sh"
    cp -r "$REPO/cli" "$BATS_TEST_TMPDIR/cli"
    cat "$BATS_TEST_TMPDIR/openclaw-stub.sh" >> "$BATS_TEST_TMPDIR/cli/lib/openclaw.sh"
    STUB_PICKS='"mcp"' STUB_ASSISTANT=here run "$BATS_TEST_TMPDIR/cli/smoking-pi" install
    [ "$status" -eq 0 ]
    grep -qx 'OPENCLAW ' "$DOCKER_LOG"
    [[ "$output" != *"assistant:"* ]]
    rm -f "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    STUB_OPENCLAW_RC=1 STUB_PICKS='"mcp"' STUB_ASSISTANT=here run "$BATS_TEST_TMPDIR/cli/smoking-pi" install
    [ "$status" -eq 0 ]
    [[ "$output" == *"Still to do:"*"assistant: smoking-pi connect openclaw"* ]]
    [[ "$output" == *"Installed: the pro edition"* ]]
}

@test "install, an assistant on the Internet: the tunnel and connect NAME, and both left to do" {
    rm -f "$SMOKING_PI_ENV_FILE"
    stub_whiptail
    STUB_PICKS='"mcp"' STUB_ASSISTANT=remote run "$CLI" install
    [ "$status" -eq 0 ]
    [[ "$output" == *"smoking-pi connect --tailscale"* ]]
    [[ "$output" == *"smoking-pi connect NAME"* ]]
    [[ "$output" == *"Still to do:"*"assistant: smoking-pi connect --tailscale, then smoking-pi connect NAME"* ]]
}

@test "install --yes with mcp lists the assistant under Still to do; without mcp, nothing about one" {
    rm -f "$SMOKING_PI_ENV_FILE"
    run "$CLI" install --yes --database influxdb --profiles mcp
    [ "$status" -eq 0 ]
    [[ "$output" == *"Still to do:"*"assistant: smoking-pi connect openclaw"* ]]
    rm -f "$SMOKING_PI_ENV_FILE"
    run "$CLI" install --yes --database influxdb
    [ "$status" -eq 0 ]
    [[ "$output" != *"assistant"* ]]
}

# The follow-ups ask only on a terminal, which bats never gives: script(1)
# runs install on a pty, fed the answers a person would type.
install_on_a_tty() {
    command -v script >/dev/null || skip "no script(1) for a pty"
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    # A prompt nobody answers waits forever on a pty (script(1) passes end
    # of input once): a regression then fails here instead of hanging CI.
    printf '%b' "$1" | SHELL=/bin/bash timeout 60 script -qec "$CLI install" /dev/null | tr -d '\r'
}

@test "install on a terminal asks the alerts follow-up once" {
    rm -f "$SMOKING_PI_ENV_FILE"
    stub_whiptail
    export STUB_PICKS='"alerts"'
    run install_on_a_tty '4\n'
    [[ "$output" == *"Where should alerts go?"* ]]
    # Answered, so not left to do.
    [[ "$output" != *"alerts: smoking-pi alerts"* ]]
    grep -qx 'NOTIFY_MODE=off' "$SMOKING_PI_ENV_FILE"
    # One question, not a heading and then the question.
    [ "$(printf '%s' "$output" | grep -c 'alerts go')" -eq 1 ]
}

@test "install refuses the retired ai profile and names the ones there are" {
    rm -f "$SMOKING_PI_ENV_FILE"
    run "$CLI" install --edition pro --profiles ai --yes
    [ "$status" -eq 2 ]
    [[ "$output" == *"unknown profile: ai (mcp, alerts, dns)"* ]]
}

@test "install with the dns profile starts the observer and says what to set on the router" {
    dns_setup
    rm -f "$SMOKING_PI_ENV_FILE"
    STUB_DNS_RUNNING=1 run "$CLI" install --yes --database influxdb --profiles dns
    [ "$status" -eq 0 ]
    [[ "$output" == *"primary:   192.0.2.10"* ]]
    [[ "$output" == *"DNS observer: set the router's DNS as shown above, then smoking-pi dns test"* ]]
}

@test "packaged install enables the unit and starts it without waiting (it would wait for our lock)" {
    rm -f "$SMOKING_PI_ENV_FILE"
    export SMOKING_PI_DEFAULTS="$BATS_TEST_TMPDIR/defaults"
    printf 'SMOKING_PI_PACKAGED=1\n' > "$SMOKING_PI_DEFAULTS"
    printf '#!/bin/sh\necho "systemctl $*" >> "%s"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/systemctl"
    run "$CLI" install --yes --edition pro
    [ "$status" -eq 0 ]
    grep -qx 'systemctl enable smoking-pi' "$DOCKER_LOG"
    grep -qx 'systemctl start --no-block smoking-pi' "$DOCKER_LOG"
    if grep -q 'systemctl enable --now' "$DOCKER_LOG"; then false; fi
    [[ "$output" == *"Starts at boot"* ]]
    # A package install's env file is root's: the advice says sudo.
    [[ "$output" == *"sudo smoking-pi passwords --show-secrets"* ]]
    [[ "$output" == *"sudo smoking-pi doctor --live"* ]]
}

@test "restore on a packaged install enables the unit; --no-start enables it without starting it" {
    make_backup_dir
    export SMOKING_PI_PACKAGED=1
    printf '#!/bin/sh\necho "systemctl $*" >> "%s"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/systemctl"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --yes --force --no-start
    [ "$status" -eq 0 ]
    grep -qx 'systemctl enable smoking-pi' "$DOCKER_LOG"
    if grep -q 'systemctl start' "$DOCKER_LOG"; then false; fi
    [[ "$output" == *"Starts at boot"* ]]
    : > "$DOCKER_LOG"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --yes --force
    [ "$status" -eq 0 ]
    grep -qx 'systemctl enable smoking-pi' "$DOCKER_LOG"
    grep -qx 'systemctl start --no-block smoking-pi' "$DOCKER_LOG"
}

@test "restore from a clone touches no unit" {
    unset SMOKING_PI_PACKAGED
    make_backup_dir
    printf '#!/bin/sh\necho "systemctl $*" >> "%s"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/systemctl"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --yes --force --no-start
    [ "$status" -eq 0 ]
    if grep -q 'systemctl enable' "$DOCKER_LOG"; then false; fi
}

@test "install from a clone touches no unit" {
    rm -f "$SMOKING_PI_ENV_FILE"
    printf '#!/bin/sh\necho "systemctl $*" >> "%s"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/systemctl"
    run "$CLI" install --yes --edition pro
    [ "$status" -eq 0 ]
    if grep -q 'systemctl enable' "$DOCKER_LOG"; then false; fi
}

# The URL an install ends on. It used to be http://localhost:8080 -- which,
# to someone who installed over SSH from a laptop, is the laptop.
@test "url, at the machine: the default route's address, both Pro URLs, the usernames" {
    run "$CLI" url
    [ "$status" -eq 0 ]
    [[ "$output" == *"Web admin  http://192.0.2.10:8080/   (user admin)"* ]]
    [[ "$output" == *"Grafana    http://192.0.2.10:3000/   (user admin)"* ]]
    [[ "$output" == *"any computer on the same network"* ]]
    [[ "$output" != *localhost* ]]
    # Asked the address it prints, not loopback: proves the bind is reachable.
    grep -q '^curl .*http://192.0.2.10:8080/' "$DOCKER_LOG"
}

@test "url names the .local name the mdns service holds, not the hostname's" {
    STUB_MDNS='{\n "name": "smoking-pi-2.local",\n "state": "announced"\n}\n' run "$CLI" url
    [ "$status" -eq 0 ]
    [[ "$output" == *"Also, from most computers on this network: http://smoking-pi-2.local:8080/"* ]]
}

@test "an answer found before its writer is done is not lost" {
    # $more is over what a pipe and one read of it hold, so a reader that
    # leaves at the match always fails its writer. Under pipefail that was
    # the answer.
    early() {
        run bash -c 'set -euo pipefail
            for f in core reach openclaw cloud; do . "$1/cli/lib/$f.sh"; done
            more="$(printf "%01000000d" 0)"
            eval "$2"' _ "$REPO" "$1"
        [ "$status" -eq 0 ]
    }
    early 'compose() { printf "{\n \"name\": \"smoking-pi.local\",\n \"state\": \"announced\",\n \"updated\": $more\n}\n"; }
        mdns_name'
    [ "$output" = smoking-pi.local ]
    early 'listen_address() { echo 192.0.2.10; }
        ip() { echo "2: eth0    inet 192.0.2.10/24 scope global eth0"; echo "3: $more"; }
        listen_on_lan'
    early 'ssh() { return 1; }
        ssh-add() { echo "ssh-ed25519 KEY me"; echo "ssh-rsa $more me"; }
        cloud_key_usable "ssh-ed25519 KEY me"'
    early 'OC_JOBS="$(printf "heartbeat\tid-1\ton\n%s" "$more")"
        id="$(openclaw_job_field heartbeat 2)"; echo "$id"'
    [ "$output" = id-1 ]
    early 'OPENCLAW_BIN=openclaw; env_get() { :; }; cli_name() { echo smoking-pi; }
        openclaw_jobs() { printf "heartbeat\tid-1\ton\t0 * * * *\n%s" "$more"; }
        openclaw_automations_report'
    [[ "$output" == *"Smoking Pi heartbeat: on, '0 * * * *'"* ]]
    early 'OPENCLAW_BIN=openclaw; env_get() { :; }; as_openclaw_user() { return 1; }
        OC_JOBS="$(printf "heartbeat\tid-1\ton")"
        openclaw_jobs() { printf "heartbeat\tid-1\ton\nweekly\t%s\ton\n" "$more"; }
        ! openclaw_rm_job heartbeat "Smoking Pi heartbeat" "off"'
    [[ "$output" == *"WARNING: 'Smoking Pi heartbeat' (id-1) could not be removed"* ]]
}

@test "url prints no .local name while mdns is still probing or not running" {
    STUB_MDNS='{\n "name": "smoking-pi.local",\n "state": "probing"\n}\n' run "$CLI" url
    [ "$status" -eq 0 ]
    [[ "$output" != *"smoking-pi.local"* ]]
    run "$CLI" url
    [ "$status" -eq 0 ]
    [[ "$output" != *".local"* ]]
}

@test "url offers a .local name only when the ports listen on the LAN" {
    # Avahi runs here, and the mdns service holds a name (MDNS_INTERFACES can
    # keep it on the LAN): both lead to the LAN address.
    printf '#!/bin/sh\nexit 0\n' > "$BATS_TEST_TMPDIR/bin/systemctl"
    chmod +x "$BATS_TEST_TMPDIR/bin/systemctl"
    held='{\n "name": "smoking-pi.local",\n "state": "announced"\n}\n'
    run "$CLI" url
    [[ "$output" == *"Also, from most computers on this network: http://$(hostname -s).local:8080/"* ]]
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    echo SMOKING_PI_LISTEN_ADDRESS=100.64.0.7 >> "$SMOKING_PI_ENV_FILE"
    export STUB_ADDR_LATE=100.64.0.7
    for role in all lead; do
        echo "SMOKING_PI_ROLE=$role" >> "$SMOKING_PI_ENV_FILE"
        for STUB_MDNS in "" "$held"; do
            STUB_MDNS="$STUB_MDNS" run "$CLI" url
            [ "$status" -eq 0 ]
            [[ "$output" == *"http://100.64.0.7:"* ]] && [[ "$output" != *".local"* ]]
        done
    done
    # One LAN address chosen: the name still leads there.
    cp "$BATS_TEST_TMPDIR/before" "$SMOKING_PI_ENV_FILE"
    echo SMOKING_PI_LISTEN_ADDRESS=192.0.2.10 >> "$SMOKING_PI_ENV_FILE"
    STUB_MDNS="$held" run "$CLI" url
    [[ "$output" == *"http://smoking-pi.local:8080/"* ]]
    # The same interfaces the responder leaves out.
    for prefix in $(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import net; print(*net.VIRTUAL_PREFIXES)' "$REPO/shared/modules/mdns"); do
        grep -A12 '^listen_on_lan()' "$REPO/cli/lib/core.sh" | grep -qF "|$prefix*" || { echo "$prefix"; false; }
    done
}

@test "url over SSH: the address the client connected to, named as theirs, with a tunnel fallback" {
    SSH_CONNECTION="203.0.113.5 50000 192.0.2.44 22" run "$CLI" url
    [ "$status" -eq 0 ]
    [[ "$output" == *"http://192.0.2.44:8080/"* ]]
    [[ "$output" == *"connected from (203.0.113.5)"* ]]
    [[ "$output" == *"ssh -L 8080:localhost:8080 "*"@192.0.2.44"* ]]
}

@test "url under sudo, where SSH_CONNECTION is gone: the source address toward the who -m client" {
    STUB_WHO=203.0.113.5 run "$CLI" url
    [ "$status" -eq 0 ]
    [[ "$output" == *"http://198.51.100.7:8080/"* ]]
    [[ "$output" == *"connected from (203.0.113.5)"* ]]
    # A resolved hostname in utmp (UseDNS): not routable by name, so the
    # default route's address -- never localhost.
    STUB_WHO=laptop.lan run "$CLI" url
    [[ "$output" == *"http://192.0.2.10:8080/"* ]]
    # A desktop session reports its display, not a host: not an SSH client.
    STUB_WHO=:0 run "$CLI" url
    [[ "$output" == *"http://192.0.2.10:8080/"* ]]
    [[ "$output" != *"connected from"* ]]
}

# Pro publishes the web admin as 0.0.0.0:8080, v4 only: a v6 URL there got
# no answer on the reference Pi.
@test "url over SSH on IPv6 prints the v4 address; bracketed v6 only when there is no v4 route" {
    SSH_CONNECTION="2001:db8::5 50000 2001:db8::44 22" run "$CLI" url
    [[ "$output" == *"http://192.0.2.10:8080/"* ]]
    STUB_V4="" SSH_CONNECTION="2001:db8::5 50000 2001:db8::44 22" run "$CLI" url
    [[ "$output" == *"http://[2001:db8::44]:8080/"* ]]
    # ssh wants the bare address after the @.
    [[ "$output" == *"@2001:db8::44 "* ]]
}

@test "url exits 1 and says where to look when nothing answers; --wait retries first" {
    STUB_HTTP=000 run "$CLI" url --wait 9
    [ "$status" -eq 1 ]
    [[ "$output" == *"Nothing answers at http://192.0.2.10:8080/"* ]]
    [[ "$output" == *"smoking-pi logs"* ]]
    [ "$(grep -c '^sleep 3' "$DOCKER_LOG")" -eq 3 ]
    run "$CLI" url --wait
    [ "$status" -eq 2 ]
    [[ "$output" == *"usage: smoking-pi url"* ]]
    run "$CLI" url --wait soon
    [ "$status" -eq 2 ]
}

@test "url on Basic: SmokePing on the env file's port, :80 left out, no login and no passwords line" {
    printf 'SMOKEPING_PORT=80\n' > "$SMOKING_PI_ENV_FILE"
    SMOKING_PI_EDITION=basic run "$CLI" url
    [ "$status" -eq 0 ]
    [[ "$output" == *"SmokePing  http://192.0.2.10/   (no login)"* ]]
    [[ "$output" != *Grafana* ]]
    [[ "$output" != *"passwords"* ]]
}

@test "install ends on the URL, and a page still starting is not a failed install" {
    rm -f "$SMOKING_PI_ENV_FILE"
    STUB_HTTP=000 run "$CLI" install --edition pro --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"Open Smoking Pi:"* ]]
    [[ "${lines[-1]}" == *"smoking-pi logs"* ]]
    # It waited before giving up: 120 s in steps of 3.
    [ "$(grep -c '^sleep 3' "$DOCKER_LOG")" -eq 40 ]
}

# --- openclaw ------------------------------------------------------------
# The connector must never leave the stack worse than it found it, and must
# never claim a connection it has not seen evidence of.

# A stubbed gateway plus a stubbed skill installer: the real one writes into
# ~/.openclaw, which a test must not touch.
stub_openclaw() {
    # A hooks patch is a file: logged as one PATCH line, as the gateway reads it.
    # The automations list is $BATS_TEST_TMPDIR/automations.json (none: an
    # empty one); a gate script handed over is logged as one GATE line.
    printf '#!/bin/sh\necho "openclaw $*" >> "%s"\n[ "$1 $2 $3" = "config patch --file" ] && { printf "PATCH "; cat "$4"; } >> "%s"\nexit %s\n' "$DOCKER_LOG" "$DOCKER_LOG" "${1:-0}" \
        > "$BATS_TEST_TMPDIR/bin/openclaw.base"
    cat > "$BATS_TEST_TMPDIR/bin/openclaw" <<'STUB'
#!/bin/sh
case "$1 $2" in
    "automations list")
        echo "openclaw $*" >> "$DOCKER_LOG"
        [ -z "${STUB_LIST_FAILS:-}" ] || exit 1
        cat "$BATS_TEST_TMPDIR/automations.json" 2>/dev/null || echo '{"jobs":[]}'
        exit 0 ;;
    "automations add"|"automations edit")
        # One line, the prompt's newlines flattened, so one grep sees it all.
        printf 'openclaw %s\n' "$*" | tr '\n' ' ' >> "$DOCKER_LOG"; echo >> "$DOCKER_LOG"
        prev=""
        for a in "$@"; do
            [ "$prev" = "--trigger-script" ] && { printf "GATE "; tr '\n' ' ' < "$a"; echo; } >> "$DOCKER_LOG"
            prev="$a"
        done
        [ -z "${STUB_ADD_FAILS:-}" ] || { echo "rejected: bad cron for telegram:4242" >&2; exit 1; }
        # A job added is in the next list, as the gateway would have it.
        [ "$2" != add ] || python3 - "$BATS_TEST_TMPDIR/automations.json" "$@" <<'PY'
import json, sys
f, a = sys.argv[1], sys.argv[2:]
try:
    d = json.load(open(f))
except (OSError, ValueError):
    d = {"jobs": []}
get = lambda k: a[a.index(k) + 1] if k in a else None
d["jobs"].append({"id": "job-%d" % (len(d["jobs"]) + 1), "name": get("--name"),
                  "description": get("--description"), "enabled": True,
                  "schedule": {"kind": "cron", "expr": get("--cron"), "tz": get("--tz")},
                  "delivery": {"mode": "announce", "to": get("--to")}, "state": {}})
json.dump(d, open(f, "w"))
PY
        echo '{"id":"new-job"}'
        exit 0 ;;
esac
exec "$(dirname "$0")/openclaw.base" "$@"
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin/openclaw.base"
    export BATS_TEST_TMPDIR
    # Records argv AND the config curl reads on stdin, so a test can tell
    # "the credential is not on the command line" from "the credential
    # never arrived" -- which look identical if you only assert an absence.
    # The config curl reads on stdin is multi-line; flatten it to one log
    # line so a test can assert on it.
    printf '#!/bin/sh\necho "CURL $*" >> "%s"\nif [ "$1" = "-K" ]; then cfg=$(cat | tr "\\n" " "); echo "CURLCFG $cfg" >> "%s"; case "$cfg" in *hooks/agent*) echo "${STUB_HOOK_CODE:-400}" ;; *Authorization*) echo 200 ;; *) echo 401 ;; esac; else echo 401; fi\n' \
        "$DOCKER_LOG" "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/curl"
    mkdir -p "$STUB_HOME/shared/scripts"
    printf '#!/bin/sh\necho "SKILL $*" >> "%s"\nexit "${STUB_SKILL_RC:-0}"\n' "$DOCKER_LOG" \
        > "$STUB_HOME/shared/scripts/install-openclaw-skill.sh"
    chmod +x "$BATS_TEST_TMPDIR/bin/openclaw" "$BATS_TEST_TMPDIR/bin/curl" \
             "$STUB_HOME/shared/scripts/install-openclaw-skill.sh"
}

@test "openclaw without a gateway explains both cases and changes nothing" {
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    # A PATH with no openclaw on it at all. Deleting the stub is not enough:
    # the developer's own machine may have the real one installed, and then
    # this test would take the opposite branch and pass only on CI.
    # Same for HOME: the command also looks under ~/.nvm and ~/.local/bin.
    rm -f "$BATS_TEST_TMPDIR/bin/openclaw"
    export PATH="$BATS_TEST_TMPDIR/bin:/usr/bin:/bin"
    export HOME="$BATS_TEST_TMPDIR/nobody"
    run "$CLI" openclaw
    # Not an error: the stack measures without an assistant.
    [ "$status" -eq 0 ]
    [[ "$output" == *"ANOTHER machine"* ]]
    [[ "$output" == *"remote-openclaw.md"* ]]
    [[ "$output" == *"nothing is broken"* ]]
    # No token, no profile change: it did not half-configure anything.
    if grep -q 'MCP_API_TOKEN' "$SMOKING_PI_ENV_FILE"; then false; fi
    grep -qx 'COMPOSE_PROFILES=influxdb' "$SMOKING_PI_ENV_FILE"
}

@test "openclaw generates the token, records the mcp profile and registers" {
    printf 'COMPOSE_PROFILES=influxdb\nPOSTGRES_USER=smokeping\n' > "$SMOKING_PI_ENV_FILE"
    chmod 600 "$SMOKING_PI_ENV_FILE"
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    grep -q '^MCP_API_TOKEN=[0-9a-f]\{64\}$' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp' "$SMOKING_PI_ENV_FILE"
    # Everything else in the file survived the rewrite, and so did the mode.
    grep -qx 'POSTGRES_USER=smokeping' "$SMOKING_PI_ENV_FILE"
    [ "$(stat -c '%a' "$SMOKING_PI_ENV_FILE")" = 600 ]
    grep -q 'openclaw mcp set smokeping' "$DOCKER_LOG"
    # Timeouts under the keys OpenClaw accepts: 2026.8 refuses the whole
    # registration over the retired connectTimeout/timeout.
    grep -q '"connectionTimeoutMs": 5000' "$DOCKER_LOG"
    grep -q '"requestTimeoutMs": 30000' "$DOCKER_LOG"
    if grep -qE '"(connectTimeout|timeout)"' "$DOCKER_LOG"; then false; fi
    grep -q 'SKILL --reload' "$DOCKER_LOG"
}

@test "openclaw step 5: a gateway that is not running is said, not 'reloaded'" {
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    stub_openclaw
    STUB_SKILL_RC=3 run "$CLI" openclaw
    [ "$status" -eq 0 ]
    [[ "$output" == *"Installed the skill, but the gateway did not answer"* ]]
    [[ "$output" != *"reloaded the gateway"* ]]
    STUB_SKILL_RC=1 run "$CLI" openclaw
    [[ "$output" == *"WARNING: the skill did not install"* ]]
    STUB_SKILL_RC=0 run "$CLI" openclaw
    [[ "$output" == *"Installed the skill and reloaded the gateway."* ]]
    STUB_SKILL_RC=4 run "$CLI" openclaw
    [[ "$output" == *"Installed the skill and restarted the gateway; it did not answer its"* ]]
    [[ "$output" == *"within the time it waited, so it is still starting"* ]]
    [[ "$output" != *"nothing reloaded"* ]]
}

# The real skill installer, against a stubbed openclaw and systemctl and a
# skills directory in the test's own tree.
skill_script_setup() {
    export OPENCLAW_SKILLS_DIR="$BATS_TEST_TMPDIR/skills"
    cat > "$BATS_TEST_TMPDIR/bin/openclaw" <<'STUB'
#!/bin/sh
echo "openclaw $*" >> "$DOCKER_LOG"
case "$*" in
    "gateway status --help") echo "  --require-rpc  Exit non-zero when the RPC probe fails" ;;
    "gateway status --require-rpc"*) exit "${STUB_GATEWAY_RC:-0}" ;;
esac
exit 0
STUB
    printf '#!/bin/sh\necho "systemctl $*" >> "%s"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/systemctl"
    printf '#!/bin/sh\n' > "$BATS_TEST_TMPDIR/bin/sleep"
    chmod +x "$BATS_TEST_TMPDIR/bin/openclaw" "$BATS_TEST_TMPDIR/bin/systemctl" "$BATS_TEST_TMPDIR/bin/sleep"
}

@test "install-openclaw-skill --reload: exits 3 when no gateway answers, 0 when one does" {
    skill_script_setup
    STUB_GATEWAY_RC=1 run "$REPO/shared/scripts/install-openclaw-skill.sh" --reload
    [ "$status" -eq 3 ]
    [ -f "$OPENCLAW_SKILLS_DIR/smokeping-monitoring/SKILL.md" ]
    [[ "$output" == *"The gateway did not answer"* ]]
    [ "$(grep -c 'gateway status --require-rpc' "$DOCKER_LOG")" = 3 ]
    STUB_GATEWAY_RC=0 run "$REPO/shared/scripts/install-openclaw-skill.sh" --reload
    [ "$status" -eq 0 ]
    [[ "$output" != *"did not answer"* ]]
    # Without --reload it never asks.
    : > "$DOCKER_LOG"
    STUB_GATEWAY_RC=1 run "$REPO/shared/scripts/install-openclaw-skill.sh"
    [ "$status" -eq 0 ]
    if grep -q 'require-rpc' "$DOCKER_LOG"; then false; fi
}

@test "install-openclaw-skill --reload: a gateway it restarted that does not answer yet is 'starting' (4), not 'none' (3) (#449)" {
    skill_script_setup
    # A user unit exists and restarts fine; the gateway is slow to answer.
    printf '#!/bin/sh\necho "systemctl $*" >> "%s"\ncase "$*" in *list-unit-files*) echo "openclaw-gateway.service enabled" ;; esac\n' "$DOCKER_LOG" \
        > "$BATS_TEST_TMPDIR/bin/systemctl"
    STUB_GATEWAY_RC=1 run "$REPO/shared/scripts/install-openclaw-skill.sh" --reload
    [ "$status" -eq 4 ]
    grep -q 'systemctl --user restart openclaw-gateway' "$DOCKER_LOG"
    [[ "$output" == *"Gateway restarted"* ]]
    [[ "$output" =~ "was restarted but did not answer within "[0-9]+" s" ]]
    [[ "$output" != *"The gateway did not answer"* ]]
    # Twice the patience after a restart: six probes, not three.
    [ "$(grep -c 'gateway status --require-rpc' "$DOCKER_LOG")" = 6 ]
    # A restart that fails is not "restarted": no gateway answered (3).
    : > "$DOCKER_LOG"
    printf '#!/bin/sh\necho "systemctl $*" >> "%s"\ncase "$*" in *list-unit-files*) echo "openclaw-gateway.service enabled" ;; *restart*) exit 1 ;; esac\n' "$DOCKER_LOG" \
        > "$BATS_TEST_TMPDIR/bin/systemctl"
    STUB_GATEWAY_RC=1 run "$REPO/shared/scripts/install-openclaw-skill.sh" --reload
    [ "$status" -eq 3 ]
    [[ "$output" == *"Gateway restart failed"* ]]
    [[ "$output" == *"The gateway did not answer"* ]]
    [ "$(grep -c 'gateway status --require-rpc' "$DOCKER_LOG")" = 3 ]
}

@test "install-openclaw-skill --reload: an openclaw without --require-rpc is not called stopped" {
    skill_script_setup
    printf '#!/bin/sh\necho "openclaw $*" >> "%s"\nexit 0\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/openclaw"
    run "$REPO/shared/scripts/install-openclaw-skill.sh" --reload
    [ "$status" -eq 0 ]
    if grep -q 'require-rpc' "$DOCKER_LOG"; then false; fi
}

@test "openclaw registers through config set when the gateway refuses mcp set (2026.11)" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\n' > "$SMOKING_PI_ENV_FILE"
    stub_openclaw
    printf '#!/bin/sh\necho "openclaw $*" >> "%s"\ncase "$*" in "mcp set"*) echo "requires exclusive offline state ownership" >&2; exit 1 ;; esac\n' "$DOCKER_LOG" \
        > "$BATS_TEST_TMPDIR/bin/openclaw"
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    grep -q 'openclaw config set mcp.servers.smokeping' "$DOCKER_LOG"
    grep -q -- '--strict-json' "$DOCKER_LOG"
    [[ "$output" == *"4/5  Registered as 'smokeping'"* ]]
    [[ "$output" != *"offline state ownership"* ]]
}

@test "openclaw keeps an existing token and does not duplicate the mcp profile" {
    printf 'COMPOSE_PROFILES=influxdb,mcp\nMCP_API_TOKEN=keepme\n' > "$SMOKING_PI_ENV_FILE"
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    grep -qx 'MCP_API_TOKEN=keepme' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"already set"* ]]
}

# nvm puts openclaw under ~/.nvm, off any PATH a script or sudo sees.
# An nvm openclaw that logs which version ran, for the two tests below.
stub_nvm_openclaw() {
    local d="$1/.nvm/versions/node/$2/bin"
    mkdir -p "$d"
    printf '#!/bin/sh\necho "nvm-%s openclaw $*" >> "%s"\n[ "$1 $2 $3" = "config patch --file" ] && { printf "PATCH "; cat "$4"; } >> "%s"\nexit 0\n' "$2" "$DOCKER_LOG" "$DOCKER_LOG" > "$d/openclaw"
    chmod +x "$d/openclaw"
}

@test "openclaw finds nvm's default version when PATH has none" {
    stub_openclaw
    rm -f "$BATS_TEST_TMPDIR/bin/openclaw"
    export PATH="$BATS_TEST_TMPDIR/bin:/usr/bin:/bin"
    export HOME="$BATS_TEST_TMPDIR/user"
    stub_nvm_openclaw "$HOME" v22.22.0
    stub_nvm_openclaw "$HOME" v24.2.0
    stub_nvm_openclaw "$HOME" v24.18.0
    stub_nvm_openclaw "$HOME" v25.9.0
    mkdir -p "$HOME/.nvm/alias"
    printf '24\n' > "$HOME/.nvm/alias/default"
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    # The newest 24, not the newest overall: 24 is what nvm runs.
    grep -q 'nvm-v24.18.0 openclaw mcp set smokeping' "$DOCKER_LOG"
    if grep -q 'nvm-v25' "$DOCKER_LOG"; then false; fi
}

@test "openclaw reads nvm's default alias as a version, not a prefix" {
    stub_openclaw
    rm -f "$BATS_TEST_TMPDIR/bin/openclaw"
    export PATH="$BATS_TEST_TMPDIR/bin:/usr/bin:/bin"
    export HOME="$BATS_TEST_TMPDIR/user"
    stub_nvm_openclaw "$HOME" v2.0.0
    stub_nvm_openclaw "$HOME" v24.18.0
    mkdir -p "$HOME/.nvm/alias"
    printf '2\n' > "$HOME/.nvm/alias/default"
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    # `2` is v2.*, which v24 is not.
    grep -q 'nvm-v2.0.0 openclaw mcp set smokeping' "$DOCKER_LOG"
    printf 'v24.18.0\n' > "$HOME/.nvm/alias/default"
    : > "$DOCKER_LOG"
    run "$CLI" openclaw
    grep -q 'nvm-v24.18.0 openclaw mcp set smokeping' "$DOCKER_LOG"
}

# A packaged install needs sudo to read /etc/smoking-pi/env. OpenClaw is
# still the user's: run as root, `mcp set` writes /root/.openclaw, which
# no gateway reads, and sudo's secure_path hides nvm's openclaw anyway.
@test "openclaw under sudo registers as the user who ran sudo" {
    stub_openclaw
    rm -f "$BATS_TEST_TMPDIR/bin/openclaw"
    export PATH="$BATS_TEST_TMPDIR/bin:/usr/bin:/bin"
    local home="$BATS_TEST_TMPDIR/alice"
    stub_nvm_openclaw "$home" v24.18.0
    export SUDO_USER=alice HOME="$BATS_TEST_TMPDIR/root"
    # root, and alice is uid 1000 with that home.
    printf '#!/bin/sh\n[ "$1" = -u ] && [ -n "$2" ] && { echo 1000; exit 0; }\n[ "$1" = -u ] && { echo 0; exit 0; }\necho root\n' \
        > "$BATS_TEST_TMPDIR/bin/id"
    printf '#!/bin/sh\necho "alice:x:1000:1000::%s:/bin/bash"\n' "$home" > "$BATS_TEST_TMPDIR/bin/getent"
    # sudo logs its whole command line, as the real one does to the
    # journal, then runs the command. chown has no alice to give files to.
    printf '#!/bin/sh\necho "SUDO $*" >> "%s"\nshift 3\nexec "$@"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/sudo"
    printf '#!/bin/sh\necho "CHOWN $*" >> "%s"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/chown"
    chmod +x "$BATS_TEST_TMPDIR/bin/id" "$BATS_TEST_TMPDIR/bin/getent" \
             "$BATS_TEST_TMPDIR/bin/sudo" "$BATS_TEST_TMPDIR/bin/chown"
    printf 'COMPOSE_PROFILES=influxdb,mcp\nMCP_API_TOKEN=s3cr3ttoken\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    [[ "$output" == *"as alice"* ]]
    # alice's nvm bin first on PATH, and her session bus for systemctl --user.
    grep -q "SUDO -u alice -H env PATH=$home/.nvm/versions/node/v24.18.0/bin:" "$DOCKER_LOG"
    grep -q 'XDG_RUNTIME_DIR=/run/user/1000 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus' "$DOCKER_LOG"
    # The token reached openclaw, but never sudo's (logged) command line;
    # the file that carried it was alice's and is gone.
    # The JSON spans lines, so count: openclaw's own log line holds it once;
    # through sudo's argv it would show up twice.
    grep -q 'nvm-v24.18.0 openclaw mcp set smokeping' "$DOCKER_LOG"
    [ "$(grep -c '"Authorization": "Bearer s3cr3ttoken"' "$DOCKER_LOG")" -eq 1 ]
    grep -q '^CHOWN alice ' "$DOCKER_LOG"
    [ ! -e "$(sed -n 's/^CHOWN alice //p' "$DOCKER_LOG")" ]
    grep -q 'nvm-v24.18.0 openclaw mcp set smokeping' "$DOCKER_LOG"
    # The skill goes into alice's ~/.openclaw too, not root's.
    [ "$(grep -cE 'SUDO -u alice -H.*(mcp set|install-openclaw-skill)' "$DOCKER_LOG")" -eq 2 ]
    grep -q 'SKILL --reload' "$DOCKER_LOG"
    # The hooks too, with the token never on sudo's command line either.
    token="$(sed -n 's/^OPENCLAW_HOOKS_TOKEN=//p' "$SMOKING_PI_ENV_FILE")"
    [ -n "$token" ]
    grep -q 'SUDO -u alice -H.*config patch --file' "$DOCKER_LOG"
    grep -q "^PATCH .*\"token\": \"$token\"" "$DOCKER_LOG"
    if grep -q "openclaw .*$token" "$DOCKER_LOG"; then false; fi
    if grep -q "^SUDO .*$token" "$DOCKER_LOG"; then false; fi
}

# The trap the whole verification exists for: the agent answers fluently
# from its own shell while the MCP server is never called.
@test "openclaw --check fails when the server logged no tool call" {
    stub_openclaw
    run "$CLI" openclaw --check
    [ "$status" -eq 1 ]
    [[ "$output" == *"NOT connected"* ]]
    [[ "$output" == *"its own shell"* ]]
}

@test "openclaw --check, agent failed: says what OpenClaw said, not 'reload the tools'" {
    stub_openclaw
    # The staging Pi's case: the gateway was not running.
    printf '#!/bin/sh\necho "openclaw $*" >> "%s"\necho "gateway agent requires credentials before opening a websocket" >&2\nexit 1\n' \
        "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/openclaw"
    run "$CLI" openclaw --check
    [ "$status" -eq 1 ]
    [[ "$output" == *"did not answer (openclaw exited 1)"* ]]
    [[ "$output" == *"| gateway agent requires credentials"* ]]
    [[ "$output" == *"openclaw gateway status"* ]]
    [[ "$output" != *"cached tool set"* ]]
}

@test "openclaw --check: a tool call in the server's log is Connected, even if the agent then failed" {
    stub_openclaw 1
    cat > "$BATS_TEST_TMPDIR/bin/docker" <<'STUB'
#!/bin/sh
echo "docker $*" >> "$DOCKER_LOG"
case "$*" in
    *"logs mcp-server"*) echo "tool=system_status args=- -> ok" ;;
esac
exit 0
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin/docker"
    run "$CLI" openclaw --check
    [ "$status" -eq 0 ]
    [[ "$output" == *"Connected"* ]]
    [[ "$output" != *"did not answer"* ]]
}

@test "openclaw --check, agent answered from its shell: the advice names the command that installs the skill" {
    stub_openclaw
    run "$CLI" openclaw --check
    [ "$status" -eq 1 ]
    [[ "$output" == *"missing or stale"*"smoking-pi openclaw   (installs the current one)"* ]]
    [[ "$output" != *"install-openclaw-skill.sh"* ]]
}

@test "openclaw --check passes only on a tool= line from the server" {
    stub_openclaw
    cat > "$BATS_TEST_TMPDIR/bin/docker" <<'STUB'
#!/bin/sh
echo "docker $*" >> "$DOCKER_LOG"
case "$*" in
    *"logs mcp-server"*) echo "tool=get_latency_stats args=hours=6 -> 19 stats in 40ms" ;;
esac
exit 0
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin/docker"
    run "$CLI" openclaw --check
    [ "$status" -eq 0 ]
    [[ "$output" == *"Connected"* ]]
    [[ "$output" == *"tool=get_latency_stats"* ]]
}

@test "openclaw refuses on an edition that has no MCP server" {
    export SMOKING_PI_EDITION=basic
    run "$CLI" openclaw
    [ "$status" -eq 1 ]
    [[ "$output" == *"Pro service"* ]]
    [[ "$output" == *"without OpenClaw"* ]]
}

# --yes is the scripted path: it must not prompt, and must still say the
# assistant exists when its MCP server was chosen (without one there is
# nothing to connect to).
@test "install --yes names the connect command instead of prompting" {
    rm -f "$SMOKING_PI_ENV_FILE"
    stub_whiptail
    run "$CLI" install --edition pro --profiles mcp --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"smoking-pi connect openclaw"* ]]
    if grep -q whiptail "$DOCKER_LOG"; then false; fi
}

# PR #96's lesson, restated: a credential on a command line is readable by
# every account on the host, and a test that only checks it is ABSENT
# passes just as happily when the credential never arrived at all.
@test "openclaw keeps the MCP token off curl's command line and still sends it" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=tok123deadbeef\n' > "$SMOKING_PI_ENV_FILE"
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    # Not in argv...
    if grep -q '^CURL .*tok123deadbeef' "$DOCKER_LOG"; then false; fi
    # ...and curl was driven from stdin, with the header actually present.
    grep -q '^CURL -K -' "$DOCKER_LOG"
    grep -q 'CURLCFG .*Authorization: Bearer tok123deadbeef' "$DOCKER_LOG"
}

# --- Alerts through the agent (OPENCLAW_PUSH) -------------------------------

openclaw_json() {
    mkdir -p "$HOME/.openclaw"
    printf '%s' "$1" > "$HOME/.openclaw/openclaw.json"
}

@test "openclaw sets up the hooks, keeps the token out of its output and recreates the alerter" {
    printf 'COMPOSE_PROFILES=alerts,mcp\nNOTIFY_MODE=openclaw\nMCP_API_TOKEN=abc\n' > "$SMOKING_PI_ENV_FILE"
    openclaw_json '{}'
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    grep -q '^OPENCLAW_HOOKS_TOKEN=[0-9a-f]\{64\}$' "$SMOKING_PI_ENV_FILE"
    grep -qx 'OPENCLAW_PUSH=agent' "$SMOKING_PI_ENV_FILE"
    token="$(sed -n 's/^OPENCLAW_HOOKS_TOKEN=//p' "$SMOKING_PI_ENV_FILE")"
    [[ "$output" != *"$token"* ]]
    # One patch, the token in its file and in no command line.
    [ "$(grep -c '^openclaw config patch --file' "$DOCKER_LOG")" -eq 1 ]
    if grep -q "^openclaw .*$token" "$DOCKER_LOG"; then false; fi
    grep -q "^PATCH .*\"token\": \"$token\"" "$DOCKER_LOG"
    grep -q '^PATCH .*"enabled": true' "$DOCKER_LOG"
    grep -q '^PATCH .*"allowRequestSessionKey": true' "$DOCKER_LOG"
    # Only the one conversation may be named by a caller, and only one agent.
    grep -q '^PATCH .*"allowedSessionKeyPrefixes": \["hook:", "agent:main:main"\]' "$DOCKER_LOG"
    grep -q '^PATCH .*"allowedAgentIds": \["main"\]' "$DOCKER_LOG"
    # hooks hot-reload: no restart of its own, and the patch comes before
    # the skill's reload, whose one restart is all both need.
    if grep -q 'openclaw gateway restart' "$DOCKER_LOG"; then false; fi
    [ "$(grep -n 'config patch' "$DOCKER_LOG" | cut -d: -f1)" -lt "$(grep -n 'SKILL --reload' "$DOCKER_LOG" | cut -d: -f1)" ]
    grep -q 'up -d --no-deps alerter' "$DOCKER_LOG"
    [[ "$output" == *"Alert push: agent (hooks accepted)"* ]]
}

@test "openclaw: hooks saved but not taken by a busy gateway are kept and the gateway restarted" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\n' > "$SMOKING_PI_ENV_FILE"
    openclaw_json '{}'
    stub_openclaw
    printf '#!/bin/sh\necho "openclaw $*" >> "%s"\ncase "$*" in "config patch"*) echo "config.patch persisted but was not applied to the active Gateway (failed) | UNAVAILABLE" >&2; exit 1 ;; esac\n' "$DOCKER_LOG" \
        > "$BATS_TEST_TMPDIR/bin/openclaw"
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    grep -q '^OPENCLAW_HOOKS_TOKEN=.' "$SMOKING_PI_ENV_FILE"
    grep -qx 'OPENCLAW_PUSH=agent' "$SMOKING_PI_ENV_FILE"
    [ "$(grep -c 'openclaw gateway restart' "$DOCKER_LOG")" -eq 1 ]
}

@test "openclaw restarts the gateway for the hooks only when OpenClaw says so" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\n' > "$SMOKING_PI_ENV_FILE"
    openclaw_json '{}'
    stub_openclaw
    printf '#!/bin/sh\necho "openclaw $*" >> "%s"\ncase "$*" in "config patch"*) echo "Restart the gateway to apply." ;; esac\n' "$DOCKER_LOG" \
        > "$BATS_TEST_TMPDIR/bin/openclaw"
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    [ "$(grep -c 'openclaw gateway restart' "$DOCKER_LOG")" -eq 1 ]
}

@test "openclaw keeps the token and the gateway running when the hooks are already set up" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\n' > "$SMOKING_PI_ENV_FILE"
    openclaw_json '{"hooks":{"enabled":true,"token":"existing-hooks-token","allowRequestSessionKey":true,"allowedSessionKeyPrefixes":["hook:","agent:main:main"]}}'
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    grep -qx 'OPENCLAW_HOOKS_TOKEN=existing-hooks-token' "$SMOKING_PI_ENV_FILE"
    if grep -q 'config patch' "$DOCKER_LOG"; then false; fi
    if grep -q 'openclaw gateway restart' "$DOCKER_LOG"; then false; fi
    [[ "$output" == *"'smoking-pi alerts --openclaw' turns it on"* ]]
}

@test "openclaw reuses a token already in openclaw.json and adds to a person's own lists" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\n' > "$SMOKING_PI_ENV_FILE"
    openclaw_json '{"hooks":{"enabled":true,"token":"mine","allowedAgentIds":["reader"],"allowedSessionKeyPrefixes":["hook:gmail:"]}}'
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    grep -qx 'OPENCLAW_HOOKS_TOKEN=mine' "$SMOKING_PI_ENV_FILE"
    grep -q '^PATCH .*"allowedSessionKeyPrefixes": \["hook:gmail:", "hook:", "agent:main:main"\]' "$DOCKER_LOG"
    grep -q '^PATCH .*"allowedAgentIds": \["reader", "main"\]' "$DOCKER_LOG"
}

@test "openclaw does not narrow hooks a person left open to every agent" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\n' > "$SMOKING_PI_ENV_FILE"
    openclaw_json '{"hooks":{"enabled":true,"token":"mine"}}'
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    grep -q '^PATCH ' "$DOCKER_LOG"
    if grep -q 'allowedAgentIds' "$DOCKER_LOG"; then false; fi
}

@test "openclaw keeps hooks that were open to every session key open to their own" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\n' > "$SMOKING_PI_ENV_FILE"
    openclaw_json '{"hooks":{"enabled":true,"token":"mine"}}'
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    grep -q '^PATCH .*"allowedSessionKeyPrefixes": \["hook:", "agent:main:main"\]' "$DOCKER_LOG"
}

@test "openclaw never writes a prefix list the gateway refuses to start with" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\n' > "$SMOKING_PI_ENV_FILE"
    # What staging had after the first version of this: the gateway would not start.
    openclaw_json '{"hooks":{"enabled":true,"token":"t","allowRequestSessionKey":true,"allowedSessionKeyPrefixes":["agent:main:main"]}}'
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    grep -q '^PATCH .*"allowedSessionKeyPrefixes": \["agent:main:main", "hook:"\]' "$DOCKER_LOG"
    # With a default key of its own, that key is what must be admitted.
    : > "$DOCKER_LOG"
    openclaw_json '{"hooks":{"enabled":true,"token":"t","defaultSessionKey":"ops:inbox","allowedSessionKeyPrefixes":["ops:"]}}'
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    grep -q '^PATCH .*"allowedSessionKeyPrefixes": \["ops:", "agent:main:main"\]' "$DOCKER_LOG"
}

@test "openclaw does not override an agent list that denies every agent" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\n' > "$SMOKING_PI_ENV_FILE"
    openclaw_json '{"hooks":{"enabled":true,"token":"mine","allowedAgentIds":[]}}'
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    grep -q '^PATCH ' "$DOCKER_LOG"
    if grep -q 'allowedAgentIds' "$DOCKER_LOG"; then false; fi
}

@test "openclaw does not write over a hooks token that is a reference" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\n' > "$SMOKING_PI_ENV_FILE"
    for ref in '"${HOOKS_TOKEN}"' '{"source":"env","id":"HOOKS_TOKEN"}'; do
        : > "$DOCKER_LOG"
        openclaw_json '{"hooks":{"enabled":true,"token":'"$ref"'}}'
        stub_openclaw
        run "$CLI" openclaw
        [ "$status" -eq 0 ]
        [[ "$output" == *"is a reference to a secret"* ]]
        if grep -q 'config patch' "$DOCKER_LOG"; then false; fi
        if grep -q '^OPENCLAW_HOOKS_TOKEN=' "$SMOKING_PI_ENV_FILE"; then false; fi
    done
    # With its value given by hand, the rest is set up around it.
    printf 'OPENCLAW_HOOKS_TOKEN=by-hand\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" openclaw --push agent
    [ "$status" -eq 0 ]
    grep -qx 'OPENCLAW_HOOKS_TOKEN=by-hand' "$SMOKING_PI_ENV_FILE"
    grep -q '^PATCH .*"enabled": true' "$DOCKER_LOG"
    if grep -q '"token"' "$DOCKER_LOG"; then false; fi
}

@test "openclaw does not take a config it cannot read for one with no hooks" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\n' > "$SMOKING_PI_ENV_FILE"
    openclaw_json '{ // JSON5
  hooks: {enabled: true, token: "mine"}, }'
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    [[ "$output" == *"as plain JSON"* ]]
    if grep -q 'config patch' "$DOCKER_LOG"; then false; fi
    if grep -q '^OPENCLAW_HOOKS_TOKEN=' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "openclaw leaves a relay chosen with --push message alone" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\nOPENCLAW_PUSH=message\n' > "$SMOKING_PI_ENV_FILE"
    openclaw_json '{}'
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    grep -qx 'OPENCLAW_PUSH=message' "$SMOKING_PI_ENV_FILE"
    if grep -q 'config patch' "$DOCKER_LOG"; then false; fi
    [[ "$output" == *"Alert push: message relay (your choice"* ]]
}

@test "openclaw warns when direct messages are not in the main session" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\n' > "$SMOKING_PI_ENV_FILE"
    openclaw_json '{"session":{"dmScope":"per-channel-peer"}}'
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    [[ "$output" == *"session.dmScope is per-channel-peer"* ]]
    [[ "$output" == *"smoking-pi config set OPENCLAW_SESSION"* ]]
}

@test "openclaw allows the session key that was asked for" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\nOPENCLAW_SESSION=agent:main:telegram:direct:1\n' > "$SMOKING_PI_ENV_FILE"
    openclaw_json '{"session":{"dmScope":"per-channel-peer"}}'
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    grep -q '^PATCH .*"allowedSessionKeyPrefixes": \["hook:", "agent:main:telegram:direct:1"\]' "$DOCKER_LOG"
    [[ "$output" != *"session.dmScope is"* ]]
}

@test "openclaw: hooks that cannot be set leave alerts on the relay, and the connection stands" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=abc\n' > "$SMOKING_PI_ENV_FILE"
    openclaw_json '{}'
    stub_openclaw
    printf '#!/bin/sh\necho "openclaw $*" >> "%s"\ncase "$*" in "config patch"*) echo "schema refused" >&2; exit 1 ;; esac\n' "$DOCKER_LOG" \
        > "$BATS_TEST_TMPDIR/bin/openclaw"
    run "$CLI" openclaw
    [ "$status" -eq 0 ]
    if grep -q '^OPENCLAW_PUSH=' "$SMOKING_PI_ENV_FILE"; then false; fi
    if grep -q '^OPENCLAW_HOOKS_TOKEN=' "$SMOKING_PI_ENV_FILE"; then false; fi
    [[ "$output" == *"alerts stay on the message relay"* ]]
    [[ "$output" == *"| schema refused"* ]]
    [[ "$output" == *"Alert push: message relay"* ]]
    if grep -q 'openclaw gateway restart' "$DOCKER_LOG"; then false; fi
}

@test "openclaw --push agent switches without pairing again" {
    printf 'COMPOSE_PROFILES=alerts,mcp\nNOTIFY_MODE=openclaw\nMCP_API_TOKEN=abc\nOPENCLAW_PUSH=message\n' > "$SMOKING_PI_ENV_FILE"
    openclaw_json '{}'
    stub_openclaw
    run "$CLI" openclaw --push agent
    [ "$status" -eq 0 ]
    grep -qx 'OPENCLAW_PUSH=agent' "$SMOKING_PI_ENV_FILE"
    if grep -q 'openclaw mcp set' "$DOCKER_LOG"; then false; fi
    if grep -q 'SKILL' "$DOCKER_LOG"; then false; fi
    grep -q 'up -d --no-deps alerter' "$DOCKER_LOG"
    [[ "$output" == *"Alert push: agent (hooks accepted)"* ]]
}

@test "openclaw --push message switches back and leaves the gateway alone" {
    printf 'COMPOSE_PROFILES=alerts,mcp\nNOTIFY_MODE=openclaw\nOPENCLAW_PUSH=agent\nOPENCLAW_HOOKS_TOKEN=t\n' > "$SMOKING_PI_ENV_FILE"
    stub_openclaw
    run "$CLI" openclaw --push message
    [ "$status" -eq 0 ]
    grep -qx 'OPENCLAW_PUSH=message' "$SMOKING_PI_ENV_FILE"
    # Only a look at the automations, of which there are none to follow.
    if grep '^openclaw ' "$DOCKER_LOG" | grep -qv '^openclaw automations list'; then false; fi
    grep -q 'up -d --no-deps alerter' "$DOCKER_LOG"
    [[ "$output" == *"Alert push: message relay (hooks: not asked for, OPENCLAW_PUSH=message)"* ]]
}

@test "openclaw --push takes agent or message" {
    printf 'COMPOSE_PROFILES=mcp\n' > "$SMOKING_PI_ENV_FILE"
    stub_openclaw
    run "$CLI" openclaw --push sideways
    [ "$status" -eq 2 ]
    run "$CLI" openclaw --push
    [ "$status" -eq 2 ]
}

@test "openclaw --push agent with no openclaw here changes nothing" {
    printf 'COMPOSE_PROFILES=alerts,mcp\nOPENCLAW_PUSH=message\n' > "$SMOKING_PI_ENV_FILE"
    PATH="$BATS_TEST_TMPDIR/bin:/usr/bin:/bin" HOME="$BATS_TEST_TMPDIR/empty" run "$CLI" openclaw --push agent
    [ "$status" -eq 1 ]
    grep -qx 'OPENCLAW_PUSH=message' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"No 'openclaw' command"* ]]
}

@test "openclaw --check says which way alerts go, in every state of the hooks" {
    printf 'COMPOSE_PROFILES=mcp\nOPENCLAW_PUSH=agent\nOPENCLAW_HOOKS_TOKEN=secret-hook\n' > "$SMOKING_PI_ENV_FILE"
    stub_openclaw
    run "$CLI" openclaw --check
    [[ "$output" == *"Alert push: agent (hooks accepted)"* ]]
    # Sent on stdin to curl, never in argv, and never shown.
    if grep -q '^CURL .*secret-hook' "$DOCKER_LOG"; then false; fi
    grep -q 'CURLCFG .*hooks/agent.*Authorization: Bearer secret-hook' "$DOCKER_LOG"
    [[ "$output" != *"secret-hook"* ]]
    STUB_HOOK_CODE=404 run "$CLI" openclaw --check
    [[ "$output" == *"Alert push: message relay (hooks: not enabled on the gateway, 404)"* ]]
    STUB_HOOK_CODE=401 run "$CLI" openclaw --check
    [[ "$output" == *"Alert push: message relay (hooks: the token was rejected, 401)"* ]]
    OPENCLAW_PROBE_SLEEP=0 STUB_HOOK_CODE=000 run "$CLI" openclaw --check
    [[ "$output" == *"Alert push: message relay (hooks: the gateway did not answer)"* ]]
    printf 'COMPOSE_PROFILES=mcp\nOPENCLAW_PUSH=agent\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" openclaw --check
    [[ "$output" == *"Alert push: message relay (hooks: no OPENCLAW_HOOKS_TOKEN)"* ]]
    printf 'COMPOSE_PROFILES=mcp\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" openclaw --check
    [[ "$output" == *"Alert push: message relay (hooks: not asked for, OPENCLAW_PUSH=message)"* ]]
}

@test "openclaw --check keeps its verdict, whichever way alerts go" {
    printf 'COMPOSE_PROFILES=mcp\n' > "$SMOKING_PI_ENV_FILE"
    stub_openclaw
    run "$CLI" openclaw --check
    [ "$status" -eq 1 ]
    [[ "$output" == *"NOT connected"* ]]
}

# --- openclaw automations ---------------------------------------------------
# The heartbeat and the weekly as OpenClaw automations. The stubbed gateway
# keeps its list in $BATS_TEST_TMPDIR/automations.json.

oc_env() {
    printf 'COMPOSE_PROFILES=influxdb,alerts,mcp\nNOTIFY_MODE=openclaw\nOPENCLAW_TO=telegram:4242\nDIGEST_TZ=America/Chicago\n%b' "${1:-}" > "$SMOKING_PI_ENV_FILE"
}

# A job in the gateway's list: name, id, description, to, enabled, extra state.
oc_job() {
    python3 - "$BATS_TEST_TMPDIR/automations.json" "$@" <<'PY'
import json, sys
f, name, jid, desc, to, enabled, state = sys.argv[1:8]
try:
    d = json.load(open(f))
except (OSError, ValueError):
    d = {"jobs": []}
job = {"id": jid, "name": name, "description": desc, "enabled": enabled == "on",
       "schedule": {"kind": "cron", "expr": "0 7-22 * * *", "tz": "America/Chicago"},
       "delivery": {"mode": "announce", "to": to}, "state": json.loads(state or "{}")}
if name == "heartbeat-main":
    job.update(declarationKey="heartbeat:main", payload={"kind": "heartbeat"},
               schedule={"kind": "every", "everyMs": 1800000})
d["jobs"].append(job)
json.dump(d, open(f, "w"))
PY
}

@test "openclaw automations: the heartbeat, hourly by day in DIGEST_TZ, to the alerts' chat" {
    oc_env
    stub_openclaw
    run "$CLI" openclaw automations
    [ "$status" -eq 0 ]
    grep -q '^openclaw automations add --name Smoking Pi heartbeat ' "$DOCKER_LOG"
    # Every whole hour from 07:00 to 22:00 Chicago time: never at night.
    grep -q -- '--cron 0 7-22 \* \* \* ' "$DOCKER_LOG"
    grep -q -- '--tz America/Chicago' "$DOCKER_LOG"
    grep -q -- '--session isolated --agent main ' "$DOCKER_LOG"
    grep -q -- '--tools smokeping__get_updates_since,smokeping__get_notification_history --light-context --announce --channel telegram --to telegram:4242' "$DOCKER_LOG"
    grep -q -- '--message You are the Smoking Pi heartbeat' "$DOCKER_LOG"
    grep -q 'reply exactly NO_REPLY' "$DOCKER_LOG"
    # The gate: the night in minutes, the first window, the tool, the daily cap.
    grep -q '^GATE .*const TZ = "America/Chicago"; const NIGHT = \[1380, 420\]; const FIRST = "1h";' "$DOCKER_LOG"
    grep -q '^GATE .*MCP.smokeping.getUpdatesSince' "$DOCKER_LOG"
    grep -q '^GATE .*s.spoke_on === day' "$DOCKER_LOG"
    # What the cap holds keeps the cursor, so the next day's look covers it.
    grep -q '^GATE .*held: "spoke today"' "$DOCKER_LOG"
    grep -q '^GATE .*return { fire: false, state: { cursor: s.cursor, spoke_on: s.spoke_on' "$DOCKER_LOG"
    # The relay keeps the weekly: no automation for it.
    if grep -q 'add --name Smoking Pi weekly' "$DOCKER_LOG"; then false; fi
    [[ "$output" == *"Smoking Pi heartbeat: created (every 1h, at 7-22)."* ]]
    [[ "$output" == *"the alerter sends the weekly"* || "$output" == *"the weekly is off"* ]]
    [[ "$output" != *"4242"* ]]
}

@test "openclaw automations: a job that already matches is left alone, its saved state kept" {
    oc_env
    stub_openclaw
    run "$CLI" openclaw automations
    [ "$status" -eq 0 ]
    : > "$DOCKER_LOG"
    run "$CLI" openclaw automations
    [ "$status" -eq 0 ]
    [[ "$output" == *"Smoking Pi heartbeat: up to date (every 1h"* ]]
    if grep -qE '^openclaw automations (add|edit)' "$DOCKER_LOG"; then false; fi
}

@test "openclaw automations --interval 3h: an existing heartbeat is edited, and keeps it on the next run" {
    oc_env 'QUIET_FROM=22:00\nQUIET_UNTIL=06:30\n'
    stub_openclaw
    oc_job "Smoking Pi heartbeat" hb-1 "old" telegram:4242 on '{}'
    run "$CLI" openclaw automations --interval 3h
    [ "$status" -eq 0 ]
    # The quiet hours are the night: the first whole hour after 06:30 is 07.
    grep -q '^openclaw automations edit hb-1 .*--cron 0 7,10,13,16,19 \* \* \* .*--enable' "$DOCKER_LOG"
    grep -q '^GATE .*const NIGHT = \[1320, 390\]; const FIRST = "3h";' "$DOCKER_LOG"
    grep -q -- '--message .*between 22:00 and 06:30 (America/Chicago)' "$DOCKER_LOG"
    [[ "$output" == *"Smoking Pi heartbeat: updated (every 3h, at 7,10,13,16,19)"* ]]
    # The interval is the job's: a later plain run keeps 3h.
    python3 - "$BATS_TEST_TMPDIR/automations.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
d["jobs"][0]["description"] = "Managed by smoking-pi openclaw automations (every 3h, at 7,10,13,16,19; spec x)"
json.dump(d, open(sys.argv[1], "w"))
PY
    : > "$DOCKER_LOG"
    run "$CLI" openclaw automations
    grep -q '^openclaw automations edit hb-1 .*--cron 0 7,10,13,16,19 ' "$DOCKER_LOG"
}

@test "openclaw automations --interval takes 1h, 3h or 6h, and not with --disable" {
    oc_env
    stub_openclaw
    run "$CLI" openclaw automations --interval 2h
    [ "$status" -eq 2 ]
    run "$CLI" openclaw automations --interval
    [ "$status" -eq 2 ]
    run "$CLI" openclaw automations --disable --interval 3h
    [ "$status" -eq 2 ]
    run "$CLI" openclaw automations --interval 6h
    [ "$status" -eq 0 ]
    grep -q -- '--cron 0 7,13,19 \* \* \* ' "$DOCKER_LOG"
}

@test "openclaw automations: with the agent push and the weekly on, the weekly is the agent's" {
    oc_env 'OPENCLAW_PUSH=agent\nWEEKLY_ENABLED=true\nWEEKLY_DAY=mon\nWEEKLY_AT=08:00\n'
    stub_openclaw
    run "$CLI" openclaw automations
    [ "$status" -eq 0 ]
    grep -q '^openclaw automations add --name Smoking Pi weekly .*--cron 0 8,9,10 \* \* 1 .*--message You are the Smoking Pi weekly.*--tools smokeping__get_weekly_summary --light-context --announce --channel telegram --to telegram:4242 --tz America/Chicago' "$DOCKER_LOG"
    grep -q '^GATE .*MCP.smokeping.getWeeklySummary({ week: "last" })' "$DOCKER_LOG"
    grep -q '^GATE .*!w.has_material' "$DOCKER_LOG"
    [[ "$output" == *"Smoking Pi weekly: created (mon at 08:00)"* ]]
    # The alerter is told, and recreated to read it.
    grep -qx 'OPENCLAW_WEEKLY=agent' "$SMOKING_PI_ENV_FILE"
    grep -q 'up -d --no-deps alerter' "$DOCKER_LOG"
    [[ "$output" == *"the alerter no longer sends it"* ]]
    # Off: none, and one already there is removed.
    oc_env 'OPENCLAW_PUSH=agent\nWEEKLY_ENABLED=false\nOPENCLAW_WEEKLY=agent\n'
    : > "$DOCKER_LOG"
    run "$CLI" openclaw automations
    grep -q '^openclaw automations rm job-2' "$DOCKER_LOG"
    [[ "$output" == *"Smoking Pi weekly: removed"* ]]
    grep -qx 'OPENCLAW_WEEKLY=alerter' "$SMOKING_PI_ENV_FILE"
}

@test "openclaw automations: a weekly on through the retired daily digest's settings is the agent's too (#450)" {
    # An install upgraded with DIGEST_ENABLED=true and no WEEKLY_* key: the
    # alerter reads it as the weekly, Mondays at DIGEST_AT; so must this.
    oc_env 'OPENCLAW_PUSH=agent\nDIGEST_ENABLED=true\nDIGEST_AT=08:30\n'
    stub_openclaw
    run "$CLI" openclaw automations
    [ "$status" -eq 0 ]
    grep -q '^openclaw automations add --name Smoking Pi weekly .*--cron 30 8,9,10 \* \* 1 ' "$DOCKER_LOG"
    [[ "$output" == *"Smoking Pi weekly: created (mon at 08:30)"* ]]
    [[ "$output" != *"the weekly is off"* ]]
    grep -qx 'OPENCLAW_WEEKLY=agent' "$SMOKING_PI_ENV_FILE"
    # --check agrees, and says why a missing weekly is not missing.
    rm -f "$BATS_TEST_TMPDIR/automations.json"
    oc_env 'OPENCLAW_PUSH=agent\nOPENCLAW_HOOKS_TOKEN=t\nDIGEST_ENABLED=true\n'
    run "$CLI" openclaw --check
    [[ "$output" == *"Smoking Pi weekly: missing (smoking-pi openclaw automations)"* ]]
    oc_env 'OPENCLAW_PUSH=agent\nOPENCLAW_HOOKS_TOKEN=t\nDIGEST_ENABLED=false\n'
    run "$CLI" openclaw --check
    [[ "$output" == *"Smoking Pi weekly: none, the weekly is off (smoking-pi alerts --weekly mon 08:00)"* ]]
    oc_env 'OPENCLAW_HOOKS_TOKEN=t\nWEEKLY_ENABLED=true\n'
    run "$CLI" openclaw --check
    [[ "$output" == *"Smoking Pi weekly: none; the alerter sends the weekly (OPENCLAW_PUSH is not agent)"* ]]
    # WEEKLY_ENABLED, once set, wins over the digest's settings.
    oc_env 'OPENCLAW_PUSH=agent\nWEEKLY_ENABLED=false\nDIGEST_ENABLED=true\n'
    run "$CLI" openclaw automations
    [ "$status" -eq 0 ]
    [[ "$output" == *"the weekly is off"* ]]
}

@test "openclaw automations: a weekly that cannot be made leaves it with the alerter" {
    oc_env 'OPENCLAW_PUSH=agent\nWEEKLY_ENABLED=true\nOPENCLAW_WEEKLY=agent\n'
    stub_openclaw
    STUB_ADD_FAILS=1 run "$CLI" openclaw automations
    [ "$status" -eq 1 ]
    grep -qx 'OPENCLAW_WEEKLY=alerter' "$SMOKING_PI_ENV_FILE"
}

@test "openclaw automations: no DIGEST_TZ or TZ is UTC, as the alerter's; a night with no day is refused" {
    printf 'COMPOSE_PROFILES=influxdb,alerts,mcp\nOPENCLAW_TO=telegram:4242\n' > "$SMOKING_PI_ENV_FILE"
    stub_openclaw
    run "$CLI" openclaw automations
    [ "$status" -eq 0 ]
    grep -q -- '--tz UTC' "$DOCKER_LOG"
    grep -q '^GATE .*const TZ = "UTC";' "$DOCKER_LOG"
    printf 'COMPOSE_PROFILES=influxdb,alerts,mcp\nOPENCLAW_TO=telegram:4242\nQUIET_FROM=00:00\nQUIET_UNTIL=23:59\n' > "$SMOKING_PI_ENV_FILE"
    rm -f "$BATS_TEST_TMPDIR/automations.json"
    : > "$DOCKER_LOG"
    run "$CLI" openclaw automations
    [ "$status" -eq 1 ]
    [[ "$output" == *"leave no whole hour"* ]]
    if grep -q 'automations add' "$DOCKER_LOG"; then false; fi
}

@test "openclaw --push follows: message hands the weekly back to the alerter, agent takes it" {
    oc_env 'OPENCLAW_PUSH=agent\nOPENCLAW_HOOKS_TOKEN=t\nWEEKLY_ENABLED=true\nOPENCLAW_WEEKLY=agent\n'
    stub_openclaw
    oc_job "Smoking Pi heartbeat" hb-1 "x" telegram:4242 on '{}'
    oc_job "Smoking Pi weekly" wk-1 "x" telegram:4242 on '{}'
    run "$CLI" openclaw --push message
    [ "$status" -eq 0 ]
    grep -q '^openclaw automations rm wk-1' "$DOCKER_LOG"
    grep -qx 'OPENCLAW_WEEKLY=alerter' "$SMOKING_PI_ENV_FILE"
    if grep -q 'config patch' "$DOCKER_LOG"; then false; fi
    # No automation set up: --push creates none.
    rm "$BATS_TEST_TMPDIR/automations.json"
    : > "$DOCKER_LOG"
    run "$CLI" openclaw --push message
    if grep -qE '^openclaw automations (add|edit|rm)' "$DOCKER_LOG"; then false; fi
}

@test "alerts --weekly and --quiet move the automations with the schedule; none set up, none created" {
    oc_env 'OPENCLAW_PUSH=agent\nWEEKLY_ENABLED=false\nOPENCLAW_WEEKLY=agent\n'
    stub_openclaw
    run "$CLI" alerts --weekly tue 09:30
    [ "$status" -eq 0 ]
    if grep -qE '^openclaw automations (add|edit|rm)' "$DOCKER_LOG"; then false; fi
    oc_job "Smoking Pi heartbeat" hb-1 "x" telegram:4242 on '{}'
    : > "$DOCKER_LOG"
    run "$CLI" alerts --weekly tue 09:30
    [ "$status" -eq 0 ]
    grep -q '^openclaw automations add --name Smoking Pi weekly .*--cron 30 9,10,11 \* \* 2 ' "$DOCKER_LOG"
    : > "$DOCKER_LOG"
    run "$CLI" alerts --quiet 22:00-08:00
    [ "$status" -eq 0 ]
    grep -q '^openclaw automations edit hb-1 .*--cron 0 8-21 \* \* \* ' "$DOCKER_LOG"
}

@test "openclaw automations --disable removes both and gives the weekly back to the alerter" {
    oc_env 'OPENCLAW_PUSH=agent\nOPENCLAW_WEEKLY=agent\n'
    stub_openclaw
    oc_job "Smoking Pi heartbeat" hb-1 "x" telegram:4242 on '{}'
    oc_job "Smoking Pi weekly" wk-1 "x" telegram:4242 on '{}'
    oc_job "heartbeat-main" builtin-1 "" "" on '{}'
    run "$CLI" openclaw automations --disable
    [ "$status" -eq 0 ]
    grep -q '^openclaw automations rm hb-1' "$DOCKER_LOG"
    grep -q '^openclaw automations rm wk-1' "$DOCKER_LOG"
    # OpenClaw's own heartbeat is not this command's to remove.
    if grep -q 'rm builtin-1' "$DOCKER_LOG"; then false; fi
    grep -qx 'OPENCLAW_WEEKLY=alerter' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"The alerter sends the weekly again."* ]]
}

@test "openclaw automations --disable-builtin-heartbeat sets OpenClaw's cadence to 0m, only on request" {
    oc_env
    stub_openclaw
    oc_job "heartbeat-main" builtin-1 "" "" on '{}'
    run "$CLI" openclaw automations
    [ "$status" -eq 0 ]
    [[ "$output" == *"OpenClaw's own 'Heartbeat (main)' still runs a model turn every 30m"* ]]
    if grep -q 'heartbeat.every' "$DOCKER_LOG"; then false; fi
    run "$CLI" openclaw automations --disable-builtin-heartbeat
    [ "$status" -eq 0 ]
    grep -q '^openclaw config set agents.defaults.heartbeat.every 0m' "$DOCKER_LOG"
    if grep -q 'automations rm builtin-1' "$DOCKER_LOG"; then false; fi
}

@test "openclaw automations: no chat, no list, or a refusal: nothing half-done, no chat id shown" {
    printf 'COMPOSE_PROFILES=alerts,mcp\n' > "$SMOKING_PI_ENV_FILE"
    stub_openclaw
    run "$CLI" openclaw automations
    [ "$status" -eq 1 ]
    [[ "$output" == *"OPENCLAW_TO (the chat they post to) is not set"* ]]
    if grep -q 'automations add' "$DOCKER_LOG"; then false; fi
    oc_env
    STUB_LIST_FAILS=1 run "$CLI" openclaw automations
    [ "$status" -eq 1 ]
    [[ "$output" == *"'openclaw automations list' did not answer"* ]]
    if grep -q 'automations add' "$DOCKER_LOG"; then false; fi
    STUB_ADD_FAILS=1 run "$CLI" openclaw automations
    [ "$status" -eq 1 ]
    [[ "$output" == *"'Smoking Pi heartbeat' could not be created"*"rejected: bad cron for <chat>"* ]]
    [[ "$output" != *"4242"* ]]
}

@test "openclaw automations: none without openclaw, and none on an edition without the MCP server" {
    oc_env
    PATH="$BATS_TEST_TMPDIR/bin:/usr/bin:/bin" HOME="$BATS_TEST_TMPDIR/empty" run "$CLI" openclaw automations
    [ "$status" -eq 1 ]
    [[ "$output" == *"No 'openclaw' command"* ]]
}

@test "openclaw --check reports both automations, their delivery and the last check, never the chat" {
    oc_env 'OPENCLAW_PUSH=agent\nOPENCLAW_HOOKS_TOKEN=t\n'
    stub_openclaw
    run "$CLI" openclaw --check
    [[ "$output" == *"Smoking Pi heartbeat: missing (smoking-pi openclaw automations)"* ]]
    oc_job "Smoking Pi heartbeat" hb-1 "x" telegram:4242 on \
        '{"lastRunAtMs": 1794000000000, "lastRunStatus": "ok", "lastDeliveryStatus": "delivered", "lastTriggerEvalAtMs": 1794003600000, "triggerState": {"cursor": "c", "last": {"at": "2026-11-07T10:00-06:00", "verdict": "nothing_new", "reasons": []}}}'
    oc_job "Smoking Pi weekly" wk-1 "x" telegram:999 on '{}'
    oc_job "heartbeat-main" builtin-1 "" "" on '{}'
    run "$CLI" openclaw --check
    [[ "$output" == *"Smoking Pi heartbeat: on, '0 7-22 * * *' (America/Chicago), to the alerts' chat (OPENCLAW_TO)"* ]]
    [[ "$output" == *"last run: "*", ok, delivery delivered"* ]]
    [[ "$output" == *"last check: "*", nothing_new at 2026-11-07T10:00-06:00"* ]]
    [[ "$output" == *"Smoking Pi weekly: on, '0 7-22 * * *' (America/Chicago), to ANOTHER chat than OPENCLAW_TO"* ]]
    [[ "$output" == *"last run: none yet"* ]]
    [[ "$output" == *"OpenClaw's own Heartbeat (main): on, every 30m"* ]]
    [[ "$output" != *"4242"* && "$output" != *"999"* ]]
}

@test "disable mcp and purge remove the automations: their checks call the MCP server" {
    oc_env
    stub_openclaw
    oc_job "Smoking Pi heartbeat" hb-1 "x" telegram:4242 on '{}'
    run "$CLI" disable mcp
    [ "$status" -eq 0 ]
    grep -q '^openclaw automations rm hb-1' "$DOCKER_LOG"
    : > "$DOCKER_LOG"
    run "$CLI" purge --yes
    [ "$status" -eq 0 ]
    grep -q '^openclaw automations rm hb-1' "$DOCKER_LOG"
    # Nothing of ours there: purge says nothing about OpenClaw.
    rm "$BATS_TEST_TMPDIR/automations.json"
    run "$CLI" purge --yes
    [[ "$output" != *"OpenClaw"* ]]
}

@test "openclaw automations: the docs quote both prompts verbatim" {
    # docs/openclaw-integration.md shows the prompts as the defaults write
    # them (1h, 23:00-07:00, America/Chicago); a change to one is a change
    # to the other.
    doc="$REPO/docs/openclaw-integration.md"
    got="$(bash -c 'source "$1"; openclaw_heartbeat_prompt 1h 23:00 07:00 America/Chicago' _ "$REPO/cli/lib/openclaw.sh")"
    want="$(sed -n '/<!-- heartbeat-prompt -->/,/<!-- \/heartbeat-prompt -->/p' "$doc" | sed '1,2d;$d' | sed '$d')"
    [ "$got" = "$want" ]
    got="$(bash -c 'source "$1"; openclaw_weekly_prompt' _ "$REPO/cli/lib/openclaw.sh")"
    want="$(sed -n '/<!-- weekly-prompt -->/,/<!-- \/weekly-prompt -->/p' "$doc" | sed '1,2d;$d' | sed '$d')"
    [ "$got" = "$want" ]
}

# The token is interpolated into the JSON handed to `openclaw mcp set`. A
# generated one is hex; a hand-written one is whatever someone typed.
@test "openclaw refuses a token that would break the registration JSON" {
    printf 'COMPOSE_PROFILES=mcp\nMCP_API_TOKEN=has"quote\n' > "$SMOKING_PI_ENV_FILE"
    stub_openclaw
    run "$CLI" openclaw
    [ "$status" -eq 1 ]
    [[ "$output" == *"cannot be"* ]]
    # It refused before touching the gateway.
    if grep -q 'openclaw mcp set' "$DOCKER_LOG"; then false; fi
}

# --- config: env-file settings by name ---------------------------------------

config_setup() {
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    printf 'COMPOSE_PROFILES=influxdb,mcp\nPOSTGRES_PASSWORD=pg-secret\nOPENCLAW_GATEWAY_TOKEN=gw-secret\nWIFI_INTERFACE=\n' > "$SMOKING_PI_ENV_FILE"
}

@test "config list shows declared keys, hides secrets, marks unset ones" {
    config_setup
    run "$CLI" config list
    [ "$status" -eq 0 ]
    [[ "$output" == *"OPENCLAW_GATEWAY_TOKEN"*"(set, hidden)"* ]]
    [[ "$output" == *"WIFI_INTERFACE"*"(unset: the default applies)"* ]]
    [[ "$output" != *"gw-secret"* ]]
    [[ "$output" != *"pg-secret"* ]]
}

@test "config list groups keys by the template's sections, and a word narrows it" {
    config_setup
    run "$CLI" config list
    [ "$status" -eq 0 ]
    [[ "$output" == *$'Alerts: weekly summary\n  WEEKLY_ENABLED'* ]]
    run "$CLI" config list weekly
    [ "$status" -eq 0 ]
    [[ "$output" == *"WEEKLY_AT"* ]]
    [[ "$output" != *"POSTGRES_PASSWORD"* ]]
    run "$CLI" config list nosuchsection
    [ "$status" -eq 2 ]
    [[ "$output" == *"Alerts: delivery"* ]]
}

@test "config describe: section, description, type and bounds, default, what reads it; a secret stays hidden" {
    config_setup
    run "$CLI" config describe CPE_PROBE_RATE
    [ "$status" -eq 0 ]
    [[ "$output" == *"CPE_PROBE_RATE  (CPE and microcuts)"* ]]
    [[ "$output" == *"int, at least 1, at most 1000"* ]]
    [[ "$output" == *"Default:   5"* ]]
    [[ "$output" == *"Read by:   smokeping"* ]]
    run "$CLI" config describe POSTGRES_PASSWORD
    [[ "$output" == *"(set, hidden"* ]]
    [[ "$output" != *"pg-secret"* ]]
    [[ "$output" == *"Fixed at install"* ]]
    run "$CLI" config describe NOT_A_KEY
    [ "$status" -eq 2 ]
}

@test "config set refuses a value of the wrong type before writing anything" {
    config_setup
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.before"
    local bad
    for bad in "CPE_PROBE_RATE 0" "CPE_PROBE_RATE fast" "WEEKLY_AT 25:00" "WEEKLY_DAY someday" "NOTIFY_MODE email" \
               "ALERT_CHARTS maybe" "DNS_WIZARD_COVERAGE 1.5" "OPENCLAW_URL localhost:18789" \
               "INFERENCE_SINCE 2026-13-01" "SMOKEPING_PORT 70000" \
               "DNS_WIZARD_COVERAGE 0" "DNS_WIZARD_INTERVAL 30" "TZ zone.tab" \
               "MCP_PUBLIC_URL http://192.168.1.10:8000/mcp" "MCP_PUBLIC_URL https://pi.example.ts.net/mcp"; do
        # shellcheck disable=SC2086  # KEY VALUE
        run "$CLI" config set $bad
        [ "$status" -eq 2 ] || { echo "accepted: $bad"; return 1; }
    done
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.before"
    if compose_calls | grep -q ' up '; then false; fi
}

@test "config set takes a value its type allows, and anything for an untyped key" {
    config_setup
    run "$CLI" config set WEEKLY_AT 7:05 --no-apply
    [ "$status" -eq 0 ]
    run "$CLI" config set DNS_EXPORT_NAMES 1 --no-apply
    [ "$status" -eq 0 ]
    run "$CLI" config set WIFI_WEAK_DBM -70.5 --no-apply
    [ "$status" -eq 0 ]
    run "$CLI" config set WIFI_INTERFACE 'wlan0 or whatever' --no-apply
    [ "$status" -eq 0 ]
    run "$CLI" config set DNS_WIZARD_INTERVAL 0 --no-apply
    [ "$status" -eq 0 ]
    run "$CLI" config set DNS_WIZARD_COVERAGE .8 --no-apply
    [ "$status" -eq 0 ]
    run "$CLI" config set MCP_PUBLIC_URL https://pi.example.ts.net --no-apply
    [ "$status" -eq 0 ]
    # A choice or a true/false is taken in any case and written lowercase.
    run "$CLI" config set NOTIFY_MODE Telegram --no-apply
    [ "$status" -eq 0 ]
    grep -qx 'NOTIFY_MODE=telegram' "$SMOKING_PI_ENV_FILE"
    # An empty value is not how to clear one.
    run "$CLI" config set CPE_PROBE_RATE ""
    [ "$status" -eq 2 ]
    [[ "$output" == *"config unset CPE_PROBE_RATE"* ]]
    grep -qx 'WEEKLY_AT=7:05' "$SMOKING_PI_ENV_FILE"
    grep -qx 'WIFI_WEAK_DBM=-70.5' "$SMOKING_PI_ENV_FILE"
}

@test "config: the incident feed is opt-in and only recreates the MCP server" {
    config_setup
    export STUB_SERVICES='alerter\nmcp-server\n'
    run "$CLI" config set MCP_INCIDENT_FEED maybe
    [ "$status" -eq 2 ]
    run "$CLI" config set MCP_INCIDENT_FEED true
    [ "$status" -eq 0 ]
    grep -qx 'MCP_INCIDENT_FEED=true' "$SMOKING_PI_ENV_FILE"
    grep -q 'up -d mcp-server$' "$DOCKER_LOG"
    run "$CLI" config unset MCP_INCIDENT_FEED
    [ "$status" -eq 0 ]
    if grep -q '^MCP_INCIDENT_FEED=true' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "config set writes the key and recreates only the enabled services that read it" {
    config_setup
    run "$CLI" config set WIFI_INTERFACE wlan0
    [ "$status" -eq 0 ]
    grep -qx 'WIFI_INTERFACE=wlan0' "$SMOKING_PI_ENV_FILE"
    grep -q 'up -d smokeping$' "$DOCKER_LOG"
    # The other secrets are untouched.
    grep -qx 'POSTGRES_PASSWORD=pg-secret' "$SMOKING_PI_ENV_FILE"
}

@test "config set never starts a service whose profile is off" {
    config_setup
    run "$CLI" config set NOTIFY_MODE openclaw
    [ "$status" -eq 0 ]
    grep -qx 'NOTIFY_MODE=openclaw' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"alerter"*"which no enabled profile runs"* ]]
    if grep -q ' up -d' "$DOCKER_LOG"; then false; fi
}

@test "config set refuses a secret on the command line and writes nothing" {
    config_setup
    run "$CLI" config set ANTHROPIC_API_KEY sk-on-argv
    [ "$status" -eq 2 ]
    [[ "$output" == *"not taken from the command line"* ]]
    if grep -q 'sk-on-argv' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "config set reads a secret from stdin, stores it, and never prints or passes it" {
    config_setup
    run bash -c "printf %s 'sk-from-stdin' | '$CLI' config set ANTHROPIC_API_KEY --no-apply"
    [ "$status" -eq 0 ]
    grep -qx 'ANTHROPIC_API_KEY=sk-from-stdin' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"set (hidden)"* ]]
    [[ "$output" != *"sk-from-stdin"* ]]
    if grep -q 'sk-from-stdin' "$DOCKER_LOG"; then false; fi
}

@test "config set refuses what install generated: the data volumes hold it" {
    config_setup
    run bash -c "printf %s new | '$CLI' config set POSTGRES_PASSWORD"
    [ "$status" -eq 2 ]
    [[ "$output" == *"generated or fixed at install"* ]]
    grep -qx 'POSTGRES_PASSWORD=pg-secret' "$SMOKING_PI_ENV_FILE"
    run bash -c "printf %s new | '$CLI' config set MCP_API_TOKEN"
    [ "$status" -eq 2 ]
    [[ "$output" == *"smoking-pi openclaw"* ]]
}

@test "config refuses a key the template does not declare, and suggests the near one" {
    config_setup
    run "$CLI" config set NOTIFY_MOD openclaw
    [ "$status" -eq 2 ]
    [[ "$output" == *"Did you mean NOTIFY_MODE?"* ]]
    if grep -q 'NOTIFY_MOD=' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "config set COMPOSE_PROFILES applies to the whole stack" {
    config_setup
    run "$CLI" config set COMPOSE_PROFILES influxdb,mcp,alerts
    [ "$status" -eq 0 ]
    grep -q 'up -d --remove-orphans' "$DOCKER_LOG"
}

@test "config get hides a secret unless --show-secrets; unset clears; the same value is a no-op" {
    config_setup
    run "$CLI" config get OPENCLAW_GATEWAY_TOKEN
    [[ "$output" == *"(set, hidden"* ]]
    [[ "$output" != *"gw-secret"* ]]
    run "$CLI" config get OPENCLAW_GATEWAY_TOKEN --show-secrets
    [ "$output" = "gw-secret" ]
    run "$CLI" config get WIFI_INTERFACE
    [ "$output" = "(unset: the default applies)" ]
    run "$CLI" config unset OPENCLAW_GATEWAY_TOKEN --no-apply
    [ "$status" -eq 0 ]
    grep -qx 'OPENCLAW_GATEWAY_TOKEN=' "$SMOKING_PI_ENV_FILE"
    : > "$DOCKER_LOG"
    run "$CLI" config set WIFI_INTERFACE ""
    [[ "$output" == *"already that; nothing changed"* ]]
    [ ! -s "$DOCKER_LOG" ]
}

@test "config keeps a value with \$ literal: single-quoted in the file, raw when read back" {
    config_setup
    run bash -c "printf %s 'pbkdf2:sha256:260000\$salt\$hash' | '$CLI' config set WEB_ADMIN_PASSWORD_HASH --no-apply"
    [ "$status" -eq 0 ]
    grep -qx "WEB_ADMIN_PASSWORD_HASH='pbkdf2:sha256:260000\$salt\$hash'" "$SMOKING_PI_ENV_FILE"
    run "$CLI" config get WEB_ADMIN_PASSWORD_HASH --show-secrets
    [ "$output" = 'pbkdf2:sha256:260000$salt$hash' ]
    # Plain values are written as they always were.
    run "$CLI" config set WIFI_INTERFACE wlan0 --no-apply
    grep -qx 'WIFI_INTERFACE=wlan0' "$SMOKING_PI_ENV_FILE"
}

@test "config refuses a value with a single quote, two values, and an empty secret on stdin" {
    config_setup
    run "$CLI" config set WEEKLY_AT "it's" --no-apply
    [ "$status" -eq 2 ]
    run "$CLI" config set WIFI_INTERFACE wlan0 wlan1
    [ "$status" -eq 2 ]
    run bash -c "printf '' | '$CLI' config set ANTHROPIC_API_KEY"
    [ "$status" -eq 2 ]
    [[ "$output" == *"nothing read"* ]]
}

@test "config treats a webhook URL as a secret and a port as an ordinary setting" {
    config_setup
    run "$CLI" config set ALERT_WEBHOOK_URL https://hooks.example/T0/abc --no-apply
    [ "$status" -eq 2 ]
    [[ "$output" == *"not taken from the command line"* ]]
    run "$CLI" config set CLICKHOUSE_HTTP_PORT 8124 --no-apply
    [ "$status" -eq 0 ]
}

# --- links: where alert and assistant links point --------------------------------

links_setup() {
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    printf 'COMPOSE_PROFILES=influxdb,mcp\nPUBLIC_BASE_HOST=\nTUNNEL_BASE_HOST=\n' > "$SMOKING_PI_ENV_FILE"
}

@test "links with no option shows where links point, and changes nothing" {
    links_setup
    run "$CLI" links
    [ "$status" -eq 0 ]
    [[ "$output" == *"at home:       none (smoking-pi links --lan auto)"* ]]
    [[ "$output" == *"from anywhere: none"* ]]
    if grep -q ' up -d' "$DOCKER_LOG"; then false; fi
}

@test "links --lan auto takes the default route's source address, not the SSH one" {
    links_setup
    export SSH_CONNECTION="100.64.0.9 50000 100.101.102.103 22"
    run "$CLI" links --lan auto
    [ "$status" -eq 0 ]
    grep -qx 'PUBLIC_BASE_HOST=192.0.2.10' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"http://192.0.2.10:3000/ (Grafana)"* ]]
    # alerter and mcp-server read it; the stub's enabled services have neither.
    [[ "$output" == *"which no enabled profile runs"* ]]
}

@test "links --lan auto and mdns, with the ports on the tailnet address only" {
    links_setup
    echo SMOKING_PI_LISTEN_ADDRESS=100.64.0.7 >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" links --lan auto
    [ "$status" -eq 0 ]
    grep -qx 'PUBLIC_BASE_HOST=100.64.0.7' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"http://100.64.0.7:3000/ (Grafana)"* ]]
    [[ "$output" == *"the phone that reads the alerts must reach it"* ]]
    # The .local name leads to the address of the local network.
    STUB_MDNS='{\n "name": "smoking-pi.local",\n "state": "announced"\n}\n' run "$CLI" links --lan mdns
    [ "$status" -eq 1 ]
    [[ "$output" == *"Nothing was changed."* ]]
    grep -qx 'PUBLIC_BASE_HOST=100.64.0.7' "$SMOKING_PI_ENV_FILE"
}

@test "links --lan mdns stores the name the mdns service holds, not MDNS_NAME" {
    links_setup
    STUB_MDNS='{\n "name": "smoking-pi-2.local",\n "state": "announced"\n}\n' run "$CLI" links --lan mdns
    [ "$status" -eq 0 ]
    grep -qx 'PUBLIC_BASE_HOST=smoking-pi-2.local' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"http://smoking-pi-2.local:3000/ (Grafana)"* ]]
    [[ "$output" == *"Only a device that resolves .local names"* ]]
}

@test "links --lan mdns refuses while mdns holds no name, and changes nothing" {
    links_setup
    STUB_MDNS='{\n "name": "smoking-pi.local",\n "state": "probing"\n}\n' run "$CLI" links --lan mdns
    [ "$status" -eq 1 ]
    [[ "$output" == *"holds no name"* ]]
    grep -qx 'PUBLIC_BASE_HOST=' "$SMOKING_PI_ENV_FILE"
}

@test "links --lan mdns refuses while mdns is not running; links still shows, without a warning" {
    links_setup
    run "$CLI" links --lan mdns
    [ "$status" -eq 1 ]
    [[ "$output" == *"holds no name"* ]]
    sed -i 's/^PUBLIC_BASE_HOST=.*/PUBLIC_BASE_HOST=smoking-pi.local/' "$SMOKING_PI_ENV_FILE"
    run "$CLI" links
    [ "$status" -eq 0 ]
    [[ "$output" == *"at home:       http://smoking-pi.local:3000/"* ]]
    [[ "$output" != *"Warning"* ]]
}

@test "links warns when the stored .local name is not the one mdns holds" {
    links_setup
    sed -i 's/^PUBLIC_BASE_HOST=.*/PUBLIC_BASE_HOST=smoking-pi.local/' "$SMOKING_PI_ENV_FILE"
    STUB_MDNS='{\n "name": "smoking-pi-2.local",\n "state": "announced"\n}\n' run "$CLI" links
    [ "$status" -eq 0 ]
    [[ "$output" == *"now holds smoking-pi-2.local"* ]]
    STUB_MDNS='{\n "name": "smoking-pi.local",\n "state": "announced"\n}\n' run "$CLI" links
    [[ "$output" != *"Warning"* ]]
}

@test "links --tunnel refuses a bare host: it would become a dead http link" {
    links_setup
    run "$CLI" links --tunnel smokingpi.example.com
    [ "$status" -eq 2 ]
    [[ "$output" == *"Include the scheme"* ]]
    grep -qx 'TUNNEL_BASE_HOST=' "$SMOKING_PI_ENV_FILE"
    run "$CLI" links --tunnel https://smokingpi.example.com/
    [ "$status" -eq 0 ]
    grep -qx 'TUNNEL_BASE_HOST=https://smokingpi.example.com' "$SMOKING_PI_ENV_FILE"
}

@test "links --lan refuses loopback and URLs; --off clears both" {
    links_setup
    run "$CLI" links --lan 127.0.0.1
    [ "$status" -eq 2 ]
    run "$CLI" links --lan ftp://x
    [ "$status" -eq 2 ]
    printf 'PUBLIC_BASE_HOST=10.0.0.2\nTUNNEL_BASE_HOST=https://t.example\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" links --off
    [ "$status" -eq 0 ]
    grep -qx 'PUBLIC_BASE_HOST=' "$SMOKING_PI_ENV_FILE"
    grep -qx 'TUNNEL_BASE_HOST=' "$SMOKING_PI_ENV_FILE"
}

@test "links on an edition without the MCP server says so" {
    links_setup
    export SMOKING_PI_EDITION=basic
    cp "$REPO/editions/basic/docker-compose.yml" "$STUB_HOME/editions/basic/"
    run "$CLI" links --lan auto
    [ "$status" -eq 1 ]
    [[ "$output" == *"Pro services"* ]]
}


@test "links refuses a forgotten value, a link-local IPv6 literal and a path; takes a LAN proxy's https://host" {
    links_setup
    run "$CLI" links --lan --off
    [ "$status" -eq 2 ]
    grep -qx 'PUBLIC_BASE_HOST=' "$SMOKING_PI_ENV_FILE"
    run "$CLI" links --tunnel --off
    [ "$status" -eq 2 ]
    run "$CLI" links --lan fe80::1
    [ "$status" -eq 2 ]
    [[ "$output" == *"link-local"* ]]
    grep -qx 'PUBLIC_BASE_HOST=' "$SMOKING_PI_ENV_FILE"
    run "$CLI" links --lan https://pi.lan/grafana
    [ "$status" -eq 2 ]
    run "$CLI" links --lan https://pi.lan
    [ "$status" -eq 0 ]
    grep -qx 'PUBLIC_BASE_HOST=https://pi.lan' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"at home:       https://pi.lan"* ]]
    run "$CLI" links --lan http://localhost
    [ "$status" -eq 2 ]
}

# --- alerts: where they go ------------------------------------------------------

alerts_setup() {
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    printf 'COMPOSE_PROFILES=influxdb,mcp\nNOTIFY_MODE=off\nOPENCLAW_GATEWAY_TOKEN=gw-secret\n' > "$SMOKING_PI_ENV_FILE"
    # In front of the suite's stub: the alerter's preflight line and the
    # test send. Everything else falls through to it.
    mkdir -p "$BATS_TEST_TMPDIR/bin2"
    cat > "$BATS_TEST_TMPDIR/bin2/docker" <<STUB
#!/bin/sh
case "\$*" in
    *"logs alerter"*) echo "docker \$*" >> "\$DOCKER_LOG"; echo "alerter-1 | 2026-09-24 12:00:00 \${STUB_LEVEL:-INFO} alerter.notifier: \${STUB_PREFLIGHT}"; exit 0 ;;
    *"exec -T alerter python main.py --test"*) echo "docker \$*" >> "\$DOCKER_LOG"; exit \${STUB_TEST_EXIT:-0} ;;
esac
exec "$BATS_TEST_TMPDIR/bin/docker" "\$@"
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin2/docker"
    export PATH="$BATS_TEST_TMPDIR/bin2:$PATH"
    export STUB_PREFLIGHT="Delivery preflight: http://127.0.0.1:18789/tools/invoke reachable, 'message' tool permitted (HTTP 200)"
}

@test "alerts --openclaw sets the mode, recipient and channel, turns on the profile, prints the preflight" {
    alerts_setup
    run "$CLI" alerts --openclaw --to telegram:123 --yes
    [ "$status" -eq 0 ]
    grep -qx 'NOTIFY_MODE=openclaw' "$SMOKING_PI_ENV_FILE"
    grep -qx 'OPENCLAW_TO=telegram:123' "$SMOKING_PI_ENV_FILE"
    grep -qx 'OPENCLAW_CHANNEL=telegram' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp,alerts' "$SMOKING_PI_ENV_FILE"
    grep -q 'up -d alerter' "$DOCKER_LOG"
    [[ "$output" == *"'message' tool permitted"* ]]
    # Only what the new container logged: --since the moment before the recreate.
    grep -Eq 'logs alerter --since 20[0-9-]+T[0-9:]+Z' "$DOCKER_LOG"
    # No test message unless asked.
    if grep -q 'main.py --test' "$DOCKER_LOG"; then false; fi
    # The token is never printed.
    [[ "$output" != *"gw-secret"* ]]
}

@test "alerts --telegram reads the token from stdin, never prints it, and sets the chat" {
    alerts_setup
    export STUB_PREFLIGHT="Delivery preflight: Telegram bot @pi_bot can write to chat 4242"
    tok="123456:AAAbbbCCCdddEEEfffGGGhhhIIIjjjKKKlll"
    run sh -c "printf '%s\n' '$tok' | '$CLI' alerts --telegram --to 4242 --yes"
    [ "$status" -eq 0 ]
    grep -qx "TELEGRAM_BOT_TOKEN=$tok" "$SMOKING_PI_ENV_FILE"
    grep -qx 'TELEGRAM_CHAT_ID=4242' "$SMOKING_PI_ENV_FILE"
    grep -qx 'NOTIFY_MODE=telegram' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp,alerts' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"@pi_bot can write to chat 4242"* ]]
    [[ "$output" != *"$tok"* ]]
    if grep -q "$tok" "$DOCKER_LOG"; then false; fi
    # Set once, the token is not asked for again.
    run "$CLI" alerts --telegram --to -100123 --yes </dev/null
    [ "$status" -eq 0 ]
    grep -qx 'TELEGRAM_CHAT_ID=-100123' "$SMOKING_PI_ENV_FILE"
}

@test "alerts --telegram refuses what is not a token or a chat, before writing the mode" {
    alerts_setup
    run sh -c "printf 'not-a-token\n' | '$CLI' alerts --telegram --to 4242 --yes"
    [ "$status" -eq 2 ]
    if grep -q 'TELEGRAM_BOT_TOKEN=not' "$SMOKING_PI_ENV_FILE"; then false; fi
    grep -qx 'NOTIFY_MODE=off' "$SMOKING_PI_ENV_FILE"
    printf 'TELEGRAM_BOT_TOKEN=123456:AAAbbbCCCdddEEEfffGGGhhhIIIjjjKKKlll\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" alerts --telegram --to 'x;y' --yes
    [ "$status" -eq 2 ]
    grep -qx 'NOTIFY_MODE=off' "$SMOKING_PI_ENV_FILE"
    # No chat and no terminal: it says how, and does not wait for a message.
    run "$CLI" alerts --telegram --yes </dev/null
    [ "$status" -eq 2 ]
    [[ "$output" == *"--to CHAT_ID"* ]]
    if grep -q 'find-chat' "$DOCKER_LOG"; then false; fi
}

@test "alerts --telegram on a terminal finds the chat in the alerter image and asks before using it" {
    command -v script >/dev/null || skip "no script(1) for a pty"
    alerts_setup
    export STUB_PREFLIGHT="Delivery preflight: Telegram bot @pi_bot can write to chat 4242"
    printf 'TELEGRAM_BOT_TOKEN=123456:AAAbbbCCCdddEEEfffGGGhhhIIIjjjKKKlll\n' >> "$SMOKING_PI_ENV_FILE"
    mkdir -p "$BATS_TEST_TMPDIR/bin3"
    cat > "$BATS_TEST_TMPDIR/bin3/docker" <<STUB
#!/bin/sh
case "\$*" in
    *"run --rm --no-deps -T alerter python telegram.py find-chat"*)
        echo "docker \$*" >> "\$DOCKER_LOG"
        echo " alerter Pulling 12345"; echo "The message came from: Ana (chat 4242)." >&2; echo 4242; exit 0 ;;
esac
exec "$BATS_TEST_TMPDIR/bin2/docker" "\$@"
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin3/docker"
    export PATH="$BATS_TEST_TMPDIR/bin3:$PATH"
    # A bot something else already reads: no reading, it says how to give the chat.
    run sh -c "printf 'Yes\n' | SHELL=/bin/bash timeout 60 script -qec '$CLI alerts --telegram' /dev/null"
    [ "$status" -eq 2 ]
    [[ "$output" == *"--to CHAT_ID"* ]]
    # `! grep` mid-test cannot fail a bats test (errexit ignores `!`).
    if grep -q 'find-chat' "$DOCKER_LOG"; then false; fi
    grep -qx 'NOTIFY_MODE=off' "$SMOKING_PI_ENV_FILE"
    # Declined: nothing changes.
    run sh -c "printf 'n\nn\n' | SHELL=/bin/bash timeout 60 script -qec '$CLI alerts --telegram' /dev/null"
    grep -q 'find-chat 120' "$DOCKER_LOG"
    grep -qx 'NOTIFY_MODE=off' "$SMOKING_PI_ENV_FILE"
    if grep -q 'TELEGRAM_CHAT_ID=4242' "$SMOKING_PI_ENV_FILE"; then false; fi
    # Accepted: the number, not Compose's line before it.
    run sh -c "printf 'n\ny\nn\n' | SHELL=/bin/bash timeout 60 script -qec '$CLI alerts --telegram' /dev/null"
    [[ "$output" == *"The message came from: Ana"* ]]
    grep -qx 'TELEGRAM_CHAT_ID=4242' "$SMOKING_PI_ENV_FILE"
    grep -qx 'NOTIFY_MODE=telegram' "$SMOKING_PI_ENV_FILE"
}

@test "alerts refuses a bare chat id: OpenClaw does not deliver to one" {
    alerts_setup
    run "$CLI" alerts --openclaw --to 123456 --yes
    [ "$status" -eq 2 ]
    grep -qx 'NOTIFY_MODE=off' "$SMOKING_PI_ENV_FILE"
}

@test "alerts takes the gateway token from the user's openclaw.json" {
    alerts_setup
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    mkdir -p "$BATS_TEST_TMPDIR/u/.openclaw"
    printf '{"gateway": {"auth": {"token": "from-json"}}}' > "$BATS_TEST_TMPDIR/u/.openclaw/openclaw.json"
    run env -u SUDO_USER USER=nobody-here HOME="$BATS_TEST_TMPDIR/u" "$CLI" alerts --openclaw --to telegram:1 --yes
    [ "$status" -eq 0 ]
    grep -qx 'OPENCLAW_GATEWAY_TOKEN=from-json' "$SMOKING_PI_ENV_FILE"
    [[ "$output" != *"from-json"* ]]
}

@test "alerts --openclaw without a terminal refuses to ask about the openclaw.json token, naming --yes (#448)" {
    alerts_setup
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    mkdir -p "$BATS_TEST_TMPDIR/u/.openclaw"
    printf '{"gateway": {"auth": {"token": "from-json"}}}' > "$BATS_TEST_TMPDIR/u/.openclaw/openclaw.json"
    # No tty and no --yes: it used to block on the y/N read until killed.
    run env -u SUDO_USER USER=nobody-here HOME="$BATS_TEST_TMPDIR/u" \
        timeout 20 "$CLI" alerts --openclaw --to telegram:1 </dev/null
    [ "$status" -eq 2 ]
    [[ "$output" == *"No terminal to ask"*"--yes takes it"* ]]
    if grep -q 'OPENCLAW_GATEWAY_TOKEN' "$SMOKING_PI_ENV_FILE"; then false; fi
    if grep -q 'NOTIFY_MODE=openclaw' "$SMOKING_PI_ENV_FILE"; then false; fi
    # --yes answers it (the test above), and so does a token already set.
    run env -u SUDO_USER USER=nobody-here HOME="$BATS_TEST_TMPDIR/u" \
        timeout 20 "$CLI" alerts --openclaw --to telegram:1 --yes </dev/null
    [ "$status" -eq 0 ]
    grep -qx 'OPENCLAW_GATEWAY_TOKEN=from-json' "$SMOKING_PI_ENV_FILE"
    # No token anywhere and no tty: the same refusal as before, with the command.
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    rm "$BATS_TEST_TMPDIR/u/.openclaw/openclaw.json"
    run env -u SUDO_USER USER=nobody-here HOME="$BATS_TEST_TMPDIR/u" \
        timeout 20 "$CLI" alerts --openclaw --to telegram:1 </dev/null
    [ "$status" -eq 1 ]
    [[ "$output" == *"config set OPENCLAW_GATEWAY_TOKEN"* ]]
}

@test "alerts says delivery is not working when the preflight is not green" {
    alerts_setup
    export STUB_PREFLIGHT="Delivery preflight: http://127.0.0.1:18789/tools/invoke rejected the Gateway token (401)."
    export STUB_LEVEL=ERROR
    run "$CLI" alerts --openclaw --to telegram:1 --test --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"rejected the Gateway token"* ]]
    # "reachable, but the tool is not permitted" is red too, despite the word.
    export STUB_PREFLIGHT="Delivery preflight: http://127.0.0.1:18789/tools/invoke is reachable, but the 'message' tool is not permitted"
    run "$CLI" alerts --openclaw --to telegram:1 --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"not working yet"* ]]
    if grep -q 'main.py --test' "$DOCKER_LOG"; then false; fi
}

@test "alerts --test sends one through the alerter and reports a failed send" {
    alerts_setup
    run "$CLI" alerts --openclaw --to telegram:1 --test --yes
    [ "$status" -eq 0 ]
    grep -q 'exec -T alerter python main.py --test' "$DOCKER_LOG"
    [[ "$output" == *"Test message sent"* ]]
    export STUB_TEST_EXIT=1
    run "$CLI" alerts --openclaw --to telegram:1 --test --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"NOT delivered"* ]]
}

@test "alerts --webhook reads the URL from stdin, never argv, never prints it; --off waits for nothing" {
    alerts_setup
    run bash -c "printf %s ftp://x | '$CLI' alerts --webhook --yes"
    [ "$status" -eq 2 ]
    run bash -c "printf %s 'https://hooks.example/T0/s3cret' | '$CLI' alerts --webhook --yes"
    [ "$status" -eq 0 ]
    grep -qx 'ALERT_WEBHOOK_URL=https://hooks.example/T0/s3cret' "$SMOKING_PI_ENV_FILE"
    grep -qx 'NOTIFY_MODE=webhook' "$SMOKING_PI_ENV_FILE"
    [[ "$output" != *"s3cret"* ]]
    if grep -q 's3cret' "$DOCKER_LOG"; then false; fi
    : > "$DOCKER_LOG"
    run "$CLI" alerts --off --yes
    [ "$status" -eq 0 ]
    grep -qx 'NOTIFY_MODE=off' "$SMOKING_PI_ENV_FILE"
    if grep -q 'logs alerter' "$DOCKER_LOG"; then false; fi
}

@test "alerts on an edition without the alerter says so and changes nothing" {
    alerts_setup
    export SMOKING_PI_EDITION=basic
    cp "$REPO/editions/basic/docker-compose.yml" "$STUB_HOME/editions/basic/"
    run "$CLI" alerts --off --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"Pro service"* ]]
    grep -qx 'NOTIFY_MODE=off' "$SMOKING_PI_ENV_FILE"
}

@test "links --lan takes a global IPv6 literal, stores it bracketed, and says the web admin is IPv4-only" {
    links_setup
    cp "$REPO/editions/pro/docker-compose.yml" "$STUB_HOME/editions/pro/"
    run "$CLI" links --lan 2001:DB8::5
    [ "$status" -eq 0 ]
    # Brackets are outside env_quote's safe set, so the value is quoted;
    # Compose and env_get both strip the quotes.
    grep -qxF "PUBLIC_BASE_HOST='[2001:db8::5]'" "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"http://[2001:db8::5]:3000/ (Grafana)"* ]]
    [[ "$output" == *"web admin listens on IPv4 only"* ]]
    run "$CLI" links --lan '[2001:db8::5]:9999'
    [ "$status" -eq 0 ]
    grep -qxF "PUBLIC_BASE_HOST='[2001:db8::5]:9999'" "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"at home:       http://[2001:db8::5]:9999/"* ]]
    for bad in '::' '::1' '[fe80::1]' 'fd00::1%eth0' '[2001:db8::5' '[2001:db8::5]:x' '2001:zz::1' '2001:::1'; do
        run "$CLI" links --lan "$bad"
        [ "$status" -eq 2 ]
    done
    grep -qxF "PUBLIC_BASE_HOST='[2001:db8::5]:9999'" "$SMOKING_PI_ENV_FILE"
}

@test "links shows a host that names its port once, not with :3000 appended" {
    links_setup
    printf 'PUBLIC_BASE_HOST=pi.local:9999\nTUNNEL_BASE_HOST=\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" links
    [ "$status" -eq 0 ]
    [[ "$output" == *"at home:       http://pi.local:9999/"* ]]
    printf 'PUBLIC_BASE_HOST=2001:db8::5\nTUNNEL_BASE_HOST=\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" links
    [[ "$output" == *"at home:       http://[2001:db8::5]:3000/ (Grafana)"* ]]
}

# --- alerts --deadman --------------------------------------------------------------

@test "alerts --deadman reads the ping URL from stdin, never argv, and turns off" {
    alerts_setup
    local url="https://hc-ping.example/0b4c-secret-uuid"
    run sh -c "printf '%s\n' '$url' | '$CLI' alerts --deadman"
    [ "$status" -eq 0 ]
    grep -qx "ALERT_DEADMAN_URL=$url" "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"healthchecks.io"* ]]
    # A credential: never on a command line, never printed back.
    if grep -q 'secret-uuid' "$DOCKER_LOG"; then false; fi
    [[ "$output" != *"secret-uuid"* ]]
    # Delivery is untouched.
    grep -qx 'NOTIFY_MODE=off' "$SMOKING_PI_ENV_FILE"
    run "$CLI" alerts --deadman off
    [ "$status" -eq 0 ]
    if grep -q 'secret-uuid' "$SMOKING_PI_ENV_FILE"; then false; fi
    [[ "$output" == *"Dead man's switch off"* ]]
}

@test "alerts --deadman refuses what is not a ping URL, and goes alone" {
    alerts_setup
    for bad in "" "hc-ping.example/uuid" "https://hc-ping.example" "https://a b/c" "ftp://x/y"; do
        run sh -c "printf '%s\n' '$bad' | '$CLI' alerts --deadman"
        [ "$status" -eq 2 ]
    done
    run sh -c "printf 'https://x/y\n' | '$CLI' alerts --deadman --openclaw"
    [ "$status" -eq 2 ]
    run sh -c "printf 'https://x/y\n' | '$CLI' alerts --deadman --quiet off"
    [ "$status" -eq 2 ]
    # Anything Compose or the env file would read as something else.
    for bad in 'https://x/$HOME' 'https://x/a\b' 'https://x/a"b'; do
        printf '%s\n' "$bad" > "$BATS_TEST_TMPDIR/url"
        run sh -c "'$CLI' alerts --deadman < '$BATS_TEST_TMPDIR/url'"
        [ "$status" -eq 2 ]
    done
    if grep -q '^ALERT_DEADMAN_URL=.' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "alerts --deadman trims what a paste brings, and says so about plain http" {
    alerts_setup
    run sh -c "printf '  https://hc-ping.example/u \r\n' | '$CLI' alerts --deadman"
    [ "$status" -eq 0 ]
    grep -qx 'ALERT_DEADMAN_URL=https://hc-ping.example/u' "$SMOKING_PI_ENV_FILE"
    [[ "$output" != *"in the clear"* ]]
    run sh -c "printf 'http://hc.lan/u\n' | '$CLI' alerts --deadman"
    [ "$status" -eq 0 ]
    [[ "$output" == *"travels in the clear"* ]]
}

@test "alerts --deadman with the alerter running shows its first check-in, by host" {
    alerts_setup
    # The alerter is running, and its log has the check-in line.
    sed -i 's|^case "\$\*" in|case "$*" in\n    *"ps --status running --services"*) echo alerter; exit 0 ;;|' "$BATS_TEST_TMPDIR/bin2/docker"
    run sh -c "printf 'https://hc-ping.example/u\n' | STUB_PREFLIGHT=\"Dead man's switch: checked in with hc-ping.example (ok)\" '$CLI' alerts --deadman"
    [ "$status" -eq 0 ]
    [[ "$output" == *"checked in with hc-ping.example (ok)"* ]]
    [[ "$output" == *"pause the check once"* ]]
}

# --- alerts history ---------------------------------------------------------------

alerts_history_setup() {
    alerts_setup
    # The alerter is running, and its notifications.py prints two entries.
    sed -i 's|^case "\$\*" in|case "$*" in\n    *"ps --status running --services"*) echo alerter; exit 0 ;;\n    *"exec -T alerter python notifications.py show"*) echo "docker $*" >> "$DOCKER_LOG"; printf "2026-10-30 07:00 CDT  alert          sent         Google lost 30%%\\n2026-10-30 08:00 CDT  digest         failed       Daily digest\\n"; exit 0 ;;|' "$BATS_TEST_TMPDIR/bin2/docker"
}

@test "alerts history reads the ledger through the alerter, one line per entry" {
    alerts_history_setup
    run "$CLI" alerts history
    [ "$status" -eq 0 ]
    grep -q 'exec -T alerter python notifications.py show --days 7$' "$DOCKER_LOG"
    [ "$(printf '%s\n' "$output" | grep -c 'CDT')" -eq 2 ]
    [[ "$output" == *"alert          sent         Google lost 30%"* ]]
    # Read-only: nothing written, nothing recreated.
    grep -qx 'NOTIFY_MODE=off' "$SMOKING_PI_ENV_FILE"
    if grep -q ' up -d' "$DOCKER_LOG"; then false; fi
}

@test "alerts history passes --days, --kind and --json on" {
    alerts_history_setup
    run "$CLI" alerts history --days 30 --kind weekly --json
    [ "$status" -eq 0 ]
    grep -q 'notifications.py show --days 30 --kind weekly --json' "$DOCKER_LOG"
}

@test "alerts history takes --kind pattern, the recurring windows' messages" {
    alerts_history_setup
    run "$CLI" alerts history --kind pattern
    [ "$status" -eq 0 ]
    grep -q 'notifications.py show --days 7 --kind pattern' "$DOCKER_LOG"
}

@test "alerts history refuses a window past the ledger or an unknown kind, before docker" {
    alerts_history_setup
    for bad in 0 31 x 1.5; do
        run "$CLI" alerts history --days "$bad"
        [ "$status" -eq 2 ]
    done
    run "$CLI" alerts history --kind nonsense
    [ "$status" -eq 2 ]
    [[ "$output" == *"--kind takes"* ]]
    run "$CLI" alerts history --sideways
    [ "$status" -eq 2 ]
    if grep -q 'notifications.py' "$DOCKER_LOG"; then false; fi
}

@test "alerts history with the alerter stopped says how to start it" {
    alerts_setup
    run "$CLI" alerts history
    [ "$status" -eq 1 ]
    [[ "$output" == *"The alerter is not running"* ]]
    if grep -q 'notifications.py' "$DOCKER_LOG"; then false; fi
}

# --- alerts --weekly ---------------------------------------------------------------

@test "alerts --weekly alone sets the day, time and zone, touches nothing about delivery, and says it is not sent while off" {
    alerts_setup
    run "$CLI" alerts --weekly Monday 7:45 --digest-tz Europe/London
    [ "$status" -eq 0 ]
    grep -qx 'WEEKLY_ENABLED=true' "$SMOKING_PI_ENV_FILE"
    grep -qx 'WEEKLY_DAY=mon' "$SMOKING_PI_ENV_FILE"
    grep -qx 'WEEKLY_AT=07:45' "$SMOKING_PI_ENV_FILE"
    grep -qx 'DIGEST_TZ=Europe/London' "$SMOKING_PI_ENV_FILE"
    grep -qx 'NOTIFY_MODE=off' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Mondays at 07:45 Europe/London"* ]]
    [[ "$output" == *"sends nothing"* ]]
    [[ "$output" == *"logged, not sent"* ]]
    # The alerts profile is not in the stub's enabled services: nothing started.
    if grep -q ' up -d' "$DOCKER_LOG"; then false; fi
    run "$CLI" config validate
    [[ "$output" != *"WEEKLY_"* ]]
}

@test "alerts --weekly refuses a day, time or zone it cannot read, before writing anything" {
    alerts_setup
    local bad
    for bad in "someday 08:00" "mon 24:00" "mon 12:60" "mon noon" "08:00 mon" "mon"; do
        # shellcheck disable=SC2086  # DAY HH:MM
        run "$CLI" alerts --weekly $bad
        [ "$status" -eq 2 ] || { echo "accepted: $bad"; return 1; }
    done
    run "$CLI" alerts --weekly mon 08:00 --digest-tz Mars/Olympus
    [ "$status" -eq 2 ]
    run "$CLI" alerts --weekly mon 08:00 --digest-tz ../../etc/hostname
    [ "$status" -eq 2 ]
    run "$CLI" alerts --weekly --openclaw
    [ "$status" -eq 2 ]
    run "$CLI" alerts --weekly off
    [ "$status" -eq 2 ]
    [[ "$output" == *"--no-weekly"* ]]
    run "$CLI" alerts --weekly mon 08:00 status
    [ "$status" -eq 2 ]
    [[ "$output" == *"goes alone"* ]]
    if grep -q '^WEEKLY_\|^DIGEST_' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "alerts --digest is retired and says what replaces it; --digest-tz alone still sets the zone" {
    alerts_setup
    run "$CLI" alerts --digest 08:30
    [ "$status" -eq 2 ]
    [[ "$output" == *"retired"*"--weekly mon 08:00"* ]]
    if grep -q '^DIGEST_\|^WEEKLY_' "$SMOKING_PI_ENV_FILE"; then false; fi
    run "$CLI" alerts --digest-tz America/Chicago
    [ "$status" -eq 0 ]
    grep -qx 'DIGEST_TZ=America/Chicago' "$SMOKING_PI_ENV_FILE"
    if grep -q '^WEEKLY_' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "alerts --no-weekly turns it off; with a mode, both are set in one go" {
    alerts_setup
    run "$CLI" alerts --no-weekly
    [ "$status" -eq 0 ]
    grep -qx 'WEEKLY_ENABLED=false' "$SMOKING_PI_ENV_FILE"
    run "$CLI" alerts --openclaw --to telegram:1 --weekly fri 17:30 --yes
    [ "$status" -eq 0 ]
    grep -qx 'NOTIFY_MODE=openclaw' "$SMOKING_PI_ENV_FILE"
    grep -qx 'WEEKLY_ENABLED=true' "$SMOKING_PI_ENV_FILE"
    grep -qx 'WEEKLY_DAY=fri' "$SMOKING_PI_ENV_FILE"
    grep -qx 'WEEKLY_AT=17:30' "$SMOKING_PI_ENV_FILE"
    [[ "$output" != *"logged, not sent"* ]]
}

@test "alerts status shows the delivery, the weekly, quiet hours and the dead man without the secret" {
    alerts_setup
    printf 'DIGEST_TZ=America/Chicago\nQUIET_FROM=23:00\nQUIET_UNTIL=07:00\nALERT_DEADMAN_URL=https://hc-ping.example/s3cret\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" alerts status
    [ "$status" -eq 0 ]
    [[ "$output" == *"Delivery:     off"* ]]
    [[ "$output" == *"Weekly:       off"* ]]
    [[ "$output" == *"Quiet hours:  23:00 to 07:00 America/Chicago"* ]]
    [[ "$output" == *"Dead man:     on"* ]]
    [[ "$output" != *"s3cret"* ]]
    run "$CLI" alerts --weekly mon 08:00
    run "$CLI" alerts --status
    [[ "$output" == *"Weekly:       Mondays at 08:00 America/Chicago, only when the week is news"* ]]
}

@test "alerts status reads an upgraded daily digest as the weekly, as the alerter does" {
    alerts_setup
    printf 'DIGEST_ENABLED=true\nDIGEST_AT=08:30\nDIGEST_TZ=America/Chicago\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" alerts status
    [ "$status" -eq 0 ]
    [[ "$output" == *"Weekly:       Mondays at 08:30 America/Chicago"*"retired daily digest"* ]]
    # Once --weekly has run, its settings win.
    run "$CLI" alerts --weekly tue 07:00
    run "$CLI" alerts status
    [[ "$output" == *"Weekly:       Tuesdays at 07:00 America/Chicago, only when the week is news"* ]]
    [[ "$output" != *"retired"* ]]
}

# --- alerts --quiet ----------------------------------------------------------------

@test "alerts --quiet alone sets the hours in the digest's zone and touches nothing about delivery" {
    alerts_setup
    printf 'DIGEST_TZ=America/Chicago\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" alerts --quiet 23:00-7:00
    [ "$status" -eq 0 ]
    grep -qx 'QUIET_FROM=23:00' "$SMOKING_PI_ENV_FILE"
    grep -qx 'QUIET_UNTIL=07:00' "$SMOKING_PI_ENV_FILE"
    grep -qx 'NOTIFY_MODE=off' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"23:00 to 07:00 America/Chicago"* ]]
    [[ "$output" == *"nothing sounds, the Internet down included"* ]]
    [[ "$output" == *"alerted then"* ]]
    run "$CLI" alerts --quiet off
    [ "$status" -eq 0 ]
    if grep -qE '^QUIET_(FROM|UNTIL)=.+' "$SMOKING_PI_ENV_FILE"; then false; fi
    [[ "$output" == *"Quiet hours off"* ]]
}

@test "alerts --quiet refuses what the alerter could not read, before writing anything" {
    alerts_setup
    for bad in 23:00 23:00-23:00 24:00-07:00 23:00-7 night 23:00-07:00-08:00; do
        run "$CLI" alerts --quiet "$bad"
        [ "$status" -eq 2 ]
    done
    run "$CLI" alerts --quiet --openclaw
    [ "$status" -eq 2 ]
    if grep -q '^QUIET_' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "alerts --quiet with --weekly or a delivery mode sets everything in one go" {
    alerts_setup
    run "$CLI" alerts --weekly mon 08:00 --quiet 23:00-07:00
    [ "$status" -eq 0 ]
    grep -qx 'WEEKLY_AT=08:00' "$SMOKING_PI_ENV_FILE"
    grep -qx 'QUIET_FROM=23:00' "$SMOKING_PI_ENV_FILE"
    run "$CLI" alerts --openclaw --to telegram:1 --quiet 22:30-06:30 --yes
    [ "$status" -eq 0 ]
    grep -qx 'NOTIFY_MODE=openclaw' "$SMOKING_PI_ENV_FILE"
    grep -qx 'QUIET_FROM=22:30' "$SMOKING_PI_ENV_FILE"
    grep -qx 'QUIET_UNTIL=06:30' "$SMOKING_PI_ENV_FILE"
    # The zone may come with quiet hours: it is theirs too.
    run "$CLI" alerts --quiet 23:00-07:00 --digest-tz Europe/London
    [ "$status" -eq 0 ]
    grep -qx 'DIGEST_TZ=Europe/London' "$SMOKING_PI_ENV_FILE"
    # Empty is a valid value of a time setting: quiet hours off.
    run "$CLI" alerts --quiet off
    run "$CLI" config validate
    [[ "$output" != *"QUIET_"* ]]
}

@test "alerts --weekly takes 7:45 as 07:45; with --off both are said once each" {
    alerts_setup
    run "$CLI" alerts --off --weekly sun 7:45 --yes
    [ "$status" -eq 0 ]
    grep -qx 'NOTIFY_MODE=off' "$SMOKING_PI_ENV_FILE"
    grep -qx 'WEEKLY_AT=07:45' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"logged, not delivered"* ]]
    [[ "$output" == *"logged, not sent"* ]]
}

@test "upgrade drops a retired profile from COMPOSE_PROFILES before Compose reads it, and keeps the others" {
    sed -i 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=influxdb,ai,mcp/' "$SMOKING_PI_ENV_FILE"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Removed retired profile(s) from COMPOSE_PROFILES: now 'influxdb,mcp'."* ]]
    run "$CLI" upgrade --skip-doctor
    [[ "$output" != *"retired profile"* ]]
}

@test "upgrade removes a retired service's image whatever its tag, and only that" {
    # The tag the upgrade keeps counts too (on a clone that is :dev), the
    # one remove_old_images never touches.
    export STUB_RETIRED_IMAGES="$REG/ai-insights:2.12.0 aaa111\n$REG/ai-insights:<none> bbb222\n"
    SMOKING_PI_VERSION=2.12.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    grep -qx "docker image rm $REG/ai-insights:2.12.0" "$DOCKER_LOG"
    grep -qx "docker image rm bbb222" "$DOCKER_LOG"
    grep -q "image ls --filter reference=$REG/ai-insights " "$DOCKER_LOG"
    [[ "$output" == *"Removed image(s) of retired services:"* ]]
}

@test "upgrade reports a retired image docker refuses to remove, and does not fail" {
    export STUB_RETIRED_IMAGES="$REG/ai-insights:old aaa111\n"
    fail_docker_on "image rm $REG/ai-insights:old"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"Could not remove retired image(s): $REG/ai-insights:old"* ]]
}

@test "upgrade stops and removes the containers of a service whose profile is off, after the up, and keeps the rest" {
    # The rc.3 acceptance: a service whose profile is off is defined, so not
    # an orphan to --remove-orphans, and kept running on its old image.
    export STUB_CONTAINERS='postgres pro-postgres-1\nai-insights pro-ai-insights-1\ngrafana pro-grafana-1\nalerter pro-alerter-1\n'
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"Removing containers of services no enabled profile runs: pro-ai-insights-1 pro-alerter-1"* ]]
    grep -q 'ps -a --filter label=com.docker.compose.project=pro ' "$DOCKER_LOG"
    grep -qx 'docker stop pro-ai-insights-1 pro-alerter-1' "$DOCKER_LOG"
    grep -qx 'docker rm pro-ai-insights-1 pro-alerter-1' "$DOCKER_LOG"
    # Never a volume, never an enabled service's container.
    if grep -q 'rm -v\|volume rm\|pro-postgres-1\|pro-grafana-1' "$DOCKER_LOG"; then false; fi
    # The up comes first; stop, then rm.
    up=$(grep -n 'up -d --remove-orphans' "$DOCKER_LOG" | cut -d: -f1)
    stop=$(grep -n '^docker stop' "$DOCKER_LOG" | cut -d: -f1)
    rm=$(grep -n '^docker rm' "$DOCKER_LOG" | cut -d: -f1)
    [ "$up" -lt "$stop" ] && [ "$stop" -lt "$rm" ]
}

@test "upgrade with every container enabled stops nothing and says nothing about it" {
    export STUB_CONTAINERS='postgres pro-postgres-1\nsmokeping pro-smokeping-1\n'
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" != *"Removing containers"* ]]
    if grep -q '^docker stop\|^docker rm' "$DOCKER_LOG"; then false; fi
}

@test "when Compose cannot list the enabled services, nothing is removed: an empty list is not 'all disabled'" {
    export STUB_CONTAINERS='postgres pro-postgres-1\n'
    fail_docker_on "config --services"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"containers of disabled profiles were not checked"* ]]
    if grep -q '^docker stop\|^docker rm' "$DOCKER_LOG"; then false; fi
}

@test "when docker cannot list the project's containers, nothing is removed and it says so" {
    export STUB_CONTAINERS='ai-insights pro-ai-insights-1\n'
    fail_docker_on "ps -a --filter"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"docker could not list the pro containers"* ]]
    if grep -q '^docker stop\|^docker rm' "$DOCKER_LOG"; then false; fi
}

@test "up also removes a disabled profile's container" {
    export STUB_CONTAINERS='smokeping pro-smokeping-1\nai-insights pro-ai-insights-1\n'
    run "$CLI" up
    [ "$status" -eq 0 ]
    grep -qx 'docker rm pro-ai-insights-1' "$DOCKER_LOG"
    if grep -q 'pro-smokeping-1$' <(grep '^docker \(stop\|rm\)' "$DOCKER_LOG"); then false; fi
}

@test "config set COMPOSE_PROFILES turning a profile off removes its container" {
    config_setup
    export STUB_CONTAINERS='postgres pro-postgres-1\nalerter pro-alerter-1\n'
    run "$CLI" config set COMPOSE_PROFILES influxdb
    [ "$status" -eq 0 ]
    grep -qx 'docker rm pro-alerter-1' "$DOCKER_LOG"
}

# A clone on a release tag runs that release's images. The stub tree made
# into a git repository, tagged as the test says.
stub_git() {
    git -C "$STUB_HOME" init -q
    git -C "$STUB_HOME" -c user.name=t -c user.email=t@example.invalid add -A
    git -C "$STUB_HOME" -c user.name=t -c user.email=t@example.invalid commit -qm stub
    local t; for t in "$@"; do git -C "$STUB_HOME" tag "$t"; done
}

@test "a clone on a release tag runs its images: the final release beats its candidates" {
    stub_git v9.9.9-rc.3 v9.9.9 not-a-release
    run "$CLI" paths
    [[ "$output" == *"<service>:9.9.9 (the checkout is on v9.9.9)"* ]]
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"Pulling the 9.9.9 images (the checkout is on v9.9.9)"* ]]
    run compose_calls
    [[ "${lines[0]}" == *" pull" ]]
    [[ "$output" != *"build"* ]]
}

@test "a clone on a candidate tag only runs the candidate's images" {
    stub_git v9.9.9-rc.2 v9.9.9-rc.10
    run "$CLI" paths
    [[ "$output" == *"<service>:9.9.9-rc.10 "* ]]
}

@test "a clone off any tag builds :dev, as before" {
    stub_git
    run "$CLI" paths
    [[ "$output" == *"<service>:dev (dev: built from home"* ]]
    run "$CLI" upgrade --skip-doctor
    run compose_calls
    [[ "${lines[0]}" == *" build --pull" ]]
}

@test "SMOKING_PI_VERSION=dev builds even on a tag; any other value is a pin that wins" {
    stub_git v9.9.9
    SMOKING_PI_VERSION=dev run "$CLI" upgrade --skip-doctor
    run compose_calls
    [[ "${lines[0]}" == *" build --pull" ]]
    SMOKING_PI_VERSION=1.0.0 run "$CLI" paths
    [[ "$output" == *"<service>:1.0.0"* ]]
    [[ "$output" != *"checkout is on"* ]]
}

@test "a tag with no published images: upgrade stops and names the way to build" {
    stub_git v9.9.9
    fail_docker_on " pull"
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 1 ]
    [[ "$output" == *"SMOKING_PI_VERSION=dev smoking-pi upgrade"* ]]
    run compose_calls
    [[ "$output" != *"up -d"* ]]
}

@test "packaged mode ignores git: the installed tree's version, as before" {
    stub_git v1.2.3
    SMOKING_PI_PACKAGED=1 run "$CLI" paths
    [[ "$output" == *"<service>:9.9.9"* ]]
}

# `smoking-pi` alone, and `link`: the command by name from any directory.
# A clone of the stub tree: the command copied into it and run from there,
# so its home is the tree it sits in, as in a real checkout.
stub_clone() {
    mkdir -p "$STUB_HOME/.git" "$STUB_HOME/cli" "$STUB_HOME/packaging"
    cp -r "$REPO/cli/smoking-pi" "$REPO/cli/lib" "$STUB_HOME/cli/"
    # The forwarding file the old links point at.
    cp "$REPO/packaging/smoking-pi" "$STUB_HOME/packaging/smoking-pi"
    unset SMOKING_PI_HOME
    # No sudo that could reach a real /usr/local/bin.
    printf '#!/bin/sh\nexit 1\n' > "$BATS_TEST_TMPDIR/bin/sudo"; chmod +x "$BATS_TEST_TMPDIR/bin/sudo"
    export SMOKING_PI_BIN_DIRS="$BATS_TEST_TMPDIR/sysbin $BATS_TEST_TMPDIR/userbin"
    mkdir -p "$BATS_TEST_TMPDIR/sysbin"
}

@test "no command: version, edition, how many services run, where to open it, the common commands" {
    run "$CLI"
    [ "$status" -eq 0 ]
    [[ "$output" == *"smoking-pi 9.9.9"* ]]
    [[ "$output" == *"Edition:  pro, 1 of 3 services running"* ]]
    [[ "$output" == *"Open:     http://192.0.2.10:8080/"* ]]
    [[ "$output" == *"smoking-pi passwords"* ]]
    [[ "$output" == *"smoking-pi --help"* ]]
    # Short: not the reference.
    [[ "$output" != *"Usage: smoking-pi <command>"* ]]
}

@test "no command, nothing installed: says so and names install" {
    rm "$SMOKING_PI_ENV_FILE"
    run "$CLI"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Not installed on this machine yet"* ]]
    [[ "$output" == *"smoking-pi install"* ]]
}

@test "no command, Docker not answering: says so rather than 0 of N running" {
    fail_docker_on "ps --status running"
    run "$CLI"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Docker did not answer"* ]]
    [[ "$output" != *"services running"* ]]
}

@test "--help is still the full reference" {
    run "$CLI" --help
    [ "$status" -eq 0 ]
    [[ "$output" == *"Usage: smoking-pi <command>"* ]]
    [[ "$output" == *"  link "* ]]
}

@test "link from a clone: the first writable directory gets a symlink to the checkout's command" {
    stub_clone
    run "$STUB_HOME/cli/smoking-pi" link
    [ "$status" -eq 0 ]
    [[ "$output" == *"smoking-pi is now a command: $BATS_TEST_TMPDIR/sysbin/smoking-pi"* ]]
    [ "$(readlink "$BATS_TEST_TMPDIR/sysbin/smoking-pi")" = "$STUB_HOME/cli/smoking-pi" ]
    # Not on this shell's PATH: it says what to do.
    [[ "$output" == *"open a new terminal"* ]]
    # And the link works from anywhere, finding its home through it.
    cd "$BATS_TEST_TMPDIR"
    run "$BATS_TEST_TMPDIR/sysbin/smoking-pi" paths
    [[ "$output" == *"home:     $STUB_HOME"* ]]
}

@test "link without root and without a passwordless sudo falls back to the user's directory" {
    stub_clone
    chmod 555 "$BATS_TEST_TMPDIR/sysbin"
    [ -w "$BATS_TEST_TMPDIR/sysbin" ] && skip "running as root: every directory is writable"
    run "$STUB_HOME/cli/smoking-pi" link
    [ "$status" -eq 0 ]
    [ ! -e "$BATS_TEST_TMPDIR/sysbin/smoking-pi" ]
    [ "$(readlink "$BATS_TEST_TMPDIR/userbin/smoking-pi")" = "$STUB_HOME/cli/smoking-pi" ]
}

@test "link when already on the PATH: nothing to do; --quiet says nothing" {
    stub_clone
    ln -s "$STUB_HOME/cli/smoking-pi" "$BATS_TEST_TMPDIR/sysbin/smoking-pi"
    export PATH="$BATS_TEST_TMPDIR/sysbin:$PATH"
    run "$STUB_HOME/cli/smoking-pi" link
    [[ "$output" == *"already"* ]]
    run "$STUB_HOME/cli/smoking-pi" link --quiet
    [ -z "$output" ]
}

@test "link never shadows a package's smoking-pi, and never replaces a real file" {
    stub_clone
    mkdir -p "$BATS_TEST_TMPDIR/usr/bin"
    printf '#!/bin/sh\n' > "$BATS_TEST_TMPDIR/usr/bin/smoking-pi"; chmod +x "$BATS_TEST_TMPDIR/usr/bin/smoking-pi"
    export PATH="$BATS_TEST_TMPDIR/usr/bin:$PATH"
    run "$STUB_HOME/cli/smoking-pi" link
    [ "$status" -eq 0 ]
    [[ "$output" == *"Not linking"* ]]
    [ ! -e "$BATS_TEST_TMPDIR/sysbin/smoking-pi" ]
}

@test "link repoints a link another checkout left, and says so" {
    stub_clone
    ln -s /elsewhere/packaging/smoking-pi "$BATS_TEST_TMPDIR/sysbin/smoking-pi"
    export PATH="$BATS_TEST_TMPDIR/sysbin:$PATH"
    run "$STUB_HOME/cli/smoking-pi" link
    [ "$status" -eq 0 ]
    [ "$(readlink "$BATS_TEST_TMPDIR/sysbin/smoking-pi")" = "$STUB_HOME/cli/smoking-pi" ]
}

@test "link repoints this checkout's link from before the move to cli/, and the old one still runs meanwhile" {
    stub_clone
    ln -s "$STUB_HOME/packaging/smoking-pi" "$BATS_TEST_TMPDIR/sysbin/smoking-pi"
    export PATH="$BATS_TEST_TMPDIR/sysbin:$PATH"
    # Through the old link: the forwarding file runs the command in cli/.
    cd "$BATS_TEST_TMPDIR"
    run smoking-pi paths
    [ "$status" -eq 0 ]
    [[ "$output" == *"home:     $STUB_HOME"* ]]
    run smoking-pi link
    [ "$status" -eq 0 ]
    [ "$(readlink "$BATS_TEST_TMPDIR/sysbin/smoking-pi")" = "$STUB_HOME/cli/smoking-pi" ]
}

@test "link leaves the package's /usr/bin link alone (it points into /usr/lib, not a checkout)" {
    stub_clone
    mkdir -p "$BATS_TEST_TMPDIR/usr/bin" "$BATS_TEST_TMPDIR/usr/lib/smoking-pi"
    cp -r "$REPO/cli/smoking-pi" "$REPO/cli/lib" "$BATS_TEST_TMPDIR/usr/lib/smoking-pi/"
    ln -s ../lib/smoking-pi/smoking-pi "$BATS_TEST_TMPDIR/usr/bin/smoking-pi"
    export PATH="$BATS_TEST_TMPDIR/usr/bin:$PATH"
    run "$STUB_HOME/cli/smoking-pi" link
    [ "$status" -eq 0 ]
    [[ "$output" == *"Not linking"* ]]
    [ ! -e "$BATS_TEST_TMPDIR/sysbin/smoking-pi" ]
}

@test "every module in cli/lib is loaded, and the entry loads nothing that is not there" {
    local listed on_disk
    listed="$(sed -n 's/^for _module in \(.*\); do$/\1/p' "$CLI" | tr ' ' '\n' | sort)"
    on_disk="$(cd "$REPO/cli/lib" && ls -- *.sh | sed 's/\.sh$//' | sort)"
    [ -n "$listed" ]
    [ "$listed" = "$on_disk" ] || { echo "loaded: $listed"; echo "on disk: $on_disk"; return 1; }
}

@test "link outside a clone (the package's tree) does nothing" {
    mkdir -p "$STUB_HOME/cli" && cp -r "$REPO/cli/smoking-pi" "$REPO/cli/lib" "$STUB_HOME/cli/"
    export SMOKING_PI_BIN_DIRS="$BATS_TEST_TMPDIR/sysbin"; mkdir -p "$BATS_TEST_TMPDIR/sysbin"
    run "$CLI" link
    [ "$status" -eq 0 ]
    [[ "$output" == *"not a clone"* ]]
    [ ! -e "$BATS_TEST_TMPDIR/sysbin/smoking-pi" ]
}

@test "no command from a clone that is not on the PATH: the tip names link" {
    stub_clone
    run "$STUB_HOME/cli/smoking-pi"
    [[ "$output" == *"cli/smoking-pi link"* ]]
}

@test "install from a clone links the command, so the names it prints work in every directory" {
    stub_clone
    rm "$SMOKING_PI_ENV_FILE"
    run "$STUB_HOME/cli/smoking-pi" install --edition pro --database influxdb --yes
    [ "$status" -eq 0 ]
    [ "$(readlink "$BATS_TEST_TMPDIR/sysbin/smoking-pi")" = "$STUB_HOME/cli/smoking-pi" ]
    [[ "$output" == *"smoking-pi is now a command"* ]]
}

@test "every edition's setup.sh links the command (the path the README gives a clone)" {
    for ed in basic standard pro; do
        grep -q 'cli/smoking-pi" link --quiet' "$REPO/editions/$ed/setup.sh" \
            || { echo "editions/$ed/setup.sh does not run smoking-pi link"; return 1; }
    done
}

@test "restart of the whole Pro stack checks the InfluxDB token after; of one service, does not" {
    printf '#!/bin/sh\necho SYNC "$SMOKING_PI_ENV_FILE" >> "%s"\n' "$DOCKER_LOG" > "$STUB_HOME/editions/pro/sync-influx-token.sh"
    chmod +x "$STUB_HOME/editions/pro/sync-influx-token.sh"
    run "$CLI" restart grafana
    [ "$status" -eq 0 ]
    if grep -q '^SYNC' "$DOCKER_LOG"; then false; fi
    run "$CLI" restart
    [ "$status" -eq 0 ]
    [ "$(grep -n 'compose.* restart$' "$DOCKER_LOG" | cut -d: -f1)" -lt "$(grep -n '^SYNC' "$DOCKER_LOG" | cut -d: -f1)" ]
    grep -qx "SYNC $SMOKING_PI_ENV_FILE" "$DOCKER_LOG"
    # Waited for influxd to answer first: asked too early, the script
    # finds no usable token and cries wolf.
    grep -q 'exec -T influxdb influx ping' "$DOCKER_LOG"
    # On ClickHouse there is no InfluxDB token to check.
    : > "$DOCKER_LOG"
    printf 'COMPOSE_PROFILES=clickhouse\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" restart
    if grep -q '^SYNC' "$DOCKER_LOG"; then false; fi
}

@test "restart: a corrected InfluxDB token is applied through this host's compose files, a role's overlays included" {
    # The script only says the env file changed (exit 3); the command
    # recreates what reads the token, with `up`, never `restart grafana`
    # on the bare compose file.
    printf '#!/bin/sh\necho SYNC "$@" >> "%s"\nexit 3\n' "$DOCKER_LOG" > "$STUB_HOME/editions/pro/sync-influx-token.sh"
    chmod +x "$STUB_HOME/editions/pro/sync-influx-token.sh"
    run "$CLI" restart
    [ "$status" -eq 0 ]
    grep -qx 'SYNC --no-restart' "$DOCKER_LOG"
    [[ "$output" == *"recreating the services that read it"* ]]
    run compose_calls
    [[ "$output" == *"-f docker-compose.yml up -d"* ]]
    [[ "$output" != *"restart grafana"* ]]
    # A dedicated lead: the same, with its overlay (Grafana is one of its services).
    : > "$DOCKER_LOG"
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" restart
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "$output" == *"-f docker-compose.yml -f docker-compose.role-lead.yml -f docker-compose.fleet-lead.yml up -d"* ]]
    [[ "$output" != *"restart grafana"* ]]    # A light probe: its overlay leaves Grafana out of that `up`.
    : > "$DOCKER_LOG"
    printf 'COMPOSE_PROFILES=influxdb,fleet\nSMOKING_PI_ROLE=probe\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" restart
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "$output" == *"-f docker-compose.yml -f docker-compose.role-probe.yml up -d"* ]]
    [[ "$output" != *"grafana"* ]]
}

@test "sync-influx-token.sh: a replaced token restarts only a Grafana the project has; --no-restart starts nothing" {
    # The real script, against a docker of its own: InfluxDB refuses the
    # env file's token and accepts the one `auth list` shows.
    cp "$REPO/editions/pro/sync-influx-token.sh" "$STUB_HOME/editions/pro/"
    mkdir -p "$BATS_TEST_TMPDIR/tokbin"
    cat > "$BATS_TEST_TMPDIR/tokbin/docker" <<'STUB'
#!/bin/sh
echo "docker $*" >> "$DOCKER_LOG"
case "$*" in
    *"ps -q --status running influxdb"*) echo influx1 ;;
    *"ps -a -q grafana"*) printf '%b' "${STUB_GRAFANA_ID:-}" ;;
    *"org list --token GOODTOKEN"*) exit 0 ;;
    *"org list"*) exit 1 ;;
    *"auth list"*) echo "0a1b admin's Token GOODTOKEN admin" ;;
esac
exit 0
STUB
    chmod +x "$BATS_TEST_TMPDIR/tokbin/docker"
    printf 'INFLUX_TOKEN=OLDTOKEN\nCOMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    PATH="$BATS_TEST_TMPDIR/tokbin:$PATH" run "$STUB_HOME/editions/pro/sync-influx-token.sh" --no-restart
    [ "$status" -eq 3 ]
    grep -qx 'INFLUX_TOKEN=GOODTOKEN' "$SMOKING_PI_ENV_FILE"
    if grep -q 'restart\|up -d' "$DOCKER_LOG"; then false; fi
    # setup.sh's call: no Grafana container in this project, nothing restarted.
    : > "$DOCKER_LOG"
    printf 'INFLUX_TOKEN=OLDTOKEN\nCOMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    PATH="$BATS_TEST_TMPDIR/tokbin:$PATH" run "$STUB_HOME/editions/pro/sync-influx-token.sh"
    [ "$status" -eq 0 ]
    [[ "$output" == *"no Grafana on this host"* ]]
    if grep -q 'restart\|up -d' "$DOCKER_LOG"; then false; fi
    # ...and with one, that container by its id.
    : > "$DOCKER_LOG"
    printf 'INFLUX_TOKEN=OLDTOKEN\n' > "$SMOKING_PI_ENV_FILE"
    STUB_GRAFANA_ID=graf1 PATH="$BATS_TEST_TMPDIR/tokbin:$PATH" run "$STUB_HOME/editions/pro/sync-influx-token.sh"
    [ "$status" -eq 0 ]
    grep -qx 'docker restart graf1' "$DOCKER_LOG"
    if grep -q 'compose.* restart\|up -d' "$DOCKER_LOG"; then false; fi
    # A token InfluxDB accepts: nothing to do, whichever way it is called.
    printf 'INFLUX_TOKEN=GOODTOKEN\n' > "$SMOKING_PI_ENV_FILE"
    PATH="$BATS_TEST_TMPDIR/tokbin:$PATH" run "$STUB_HOME/editions/pro/sync-influx-token.sh" --no-restart
    [ "$status" -eq 0 ]
}

@test "sync-influx-token.sh: sets up InfluxDB with an admin password that starts with a dash" {
    cp "$REPO/editions/pro/sync-influx-token.sh" "$STUB_HOME/editions/pro/"
    mkdir -p "$BATS_TEST_TMPDIR/tokbin"
    # As the real influx: `--password -x` fails, and no token works before the setup.
    cat > "$BATS_TEST_TMPDIR/tokbin/docker" <<'STUB'
#!/bin/sh
case "$*" in
    *"ps -q --status running influxdb"*) echo influx1 ;;
    *"org list"*) [ -e "$BATS_TEST_TMPDIR/is-set-up" ] ;;
    *"influx setup"*"--password=-dash "*) touch "$BATS_TEST_TMPDIR/is-set-up" ;;
    *"influx setup"*) exit 1 ;;
esac
STUB
    chmod +x "$BATS_TEST_TMPDIR/tokbin/docker"
    printf 'INFLUX_TOKEN=TOKEN\nDOCKER_INFLUXDB_INIT_PASSWORD=-dash\n' > "$SMOKING_PI_ENV_FILE"
    PATH="$BATS_TEST_TMPDIR/tokbin:$PATH" run "$STUB_HOME/editions/pro/sync-influx-token.sh"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Created the .env token in InfluxDB"* ]]
}

@test "restart: a failing token check or an InfluxDB that never answers warns, and the restart still succeeds" {
    printf '#!/bin/sh\necho SYNC >> "%s"\nexit 1\n' "$DOCKER_LOG" > "$STUB_HOME/editions/pro/sync-influx-token.sh"
    chmod +x "$STUB_HOME/editions/pro/sync-influx-token.sh"
    run "$CLI" restart
    [ "$status" -eq 0 ]
    [[ "$output" == *"token check failed"* ]]
    : > "$DOCKER_LOG"
    fail_docker_on "influx ping"
    run "$CLI" restart
    [ "$status" -eq 0 ]
    [[ "$output" == *"did not answer within 90 s"* ]]
    if grep -q '^SYNC' "$DOCKER_LOG"; then false; fi
}

# --- enable / disable: the optional services --------------------------------------

@test "enable alone lists the edition's optional services, on or off" {
    run "$CLI" enable
    [ "$status" -eq 0 ]
    [[ "$output" == *"mcp        on "* ]]
    [[ "$output" == *"alerts     off "* ]]
    [[ "$output" == *"inference  off "* ]]
    [[ "$output" == *"pathmeter  off "* ]]
    if compose_calls | grep -q ' up '; then false; fi
}

@test "enable pathmeter says when the first paths come and where their cost shows" {
    run "$CLI" enable pathmeter
    [ "$status" -eq 0 ]
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp,pathmeter' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"smoking-pi budget"* ]]
}

@test "enable records the profile once and applies the whole stack" {
    run "$CLI" enable alerts pathmeter
    [ "$status" -eq 0 ]
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp,alerts,pathmeter' "$SMOKING_PI_ENV_FILE"
    compose_calls | grep -q 'up -d --remove-orphans'
    # Where alerts go is its own command; the profile alone sends nothing.
    [[ "$output" == *"smoking-pi alerts --telegram"* ]]
}

@test "enable refuses the retired ai service" {
    run "$CLI" enable ai
    [ "$status" -eq 2 ]
    [[ "$output" == *"unknown service: ai"* ]]
}

@test "disable removes only that profile; nothing to do changes nothing" {
    run "$CLI" disable mcp
    [ "$status" -eq 0 ]
    grep -qx 'COMPOSE_PROFILES=influxdb' "$SMOKING_PI_ENV_FILE"
    : > "$DOCKER_LOG"
    run "$CLI" disable mcp
    [ "$status" -eq 0 ]
    [[ "$output" == *"Nothing to change"* ]]
    if compose_calls | grep -q ' up '; then false; fi
}

@test "enable refuses the backend, an unknown name, and a service the edition lacks, changing nothing" {
    run "$CLI" enable clickhouse
    [ "$status" -eq 2 ]
    [[ "$output" == *"fixed at install"* ]]
    run "$CLI" enable alerts nonsense
    [ "$status" -eq 2 ]
    [[ "$output" == *"unknown service: nonsense"* ]]
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp' "$SMOKING_PI_ENV_FILE"
    mkdir -p "$STUB_HOME/editions/standard"
    cp "$REPO/editions/standard/docker-compose.yml" "$STUB_HOME/editions/standard/"
    SMOKING_PI_EDITION=standard run "$CLI" enable mcp
    [ "$status" -eq 2 ]
    [[ "$output" == *"not part of the standard edition"* ]]
    if compose_calls | grep -q ' up '; then false; fi
}

@test "enable refuses a profile list with no backend: applying it would stop the database" {
    printf 'COMPOSE_PROFILES=mcp\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" enable alerts
    [ "$status" -eq 1 ]
    [[ "$output" == *"config set COMPOSE_PROFILES influxdb,mcp"* ]]
    grep -qx 'COMPOSE_PROFILES=mcp' "$SMOKING_PI_ENV_FILE"
    if compose_calls | grep -q ' up '; then false; fi
}

@test "enable dns hands over to dns enable (the port check and the router steps)" {
    run "$CLI" enable dns alerts
    [ "$status" -eq 2 ]
    [[ "$output" == *"on its own"* ]]
}

# --- tunnel: Cloudflare quick tunnels --------------------------------------------

@test "tunnel start publishes nothing without a confirmation" {
    run "$CLI" tunnel start </dev/null
    [ "$status" -eq 2 ]
    [[ "$output" == *"--yes"* ]]
    if grep -q '^docker run' "$DOCKER_LOG"; then false; fi
}

@test "tunnel start --yes: one labeled, pinned cloudflared per page on the right network, current URLs" {
    run "$CLI" tunnel start --yes
    [ "$status" -eq 0 ]
    [ "$(grep -c '^docker run' "$DOCKER_LOG")" -eq 3 ]
    grep -q '^docker run -d --name pro-tunnel-grafana --label io.smoking-pi.quick-tunnel=grafana --network pro_default .*cloudflare/cloudflared:2026\.5\.0 tunnel --no-autoupdate --url http://grafana:3000' "$DOCKER_LOG"
    grep -q '^docker run -d --name pro-tunnel-smokeping .*--network bridge --add-host=host.docker.internal:host-gateway ' "$DOCKER_LOG"
    if grep -q 'cloudflared:latest' "$DOCKER_LOG"; then false; fi
    [[ "$output" == *"grafana    https://grafana-now.trycloudflare.com"* ]]
    [[ "$output" != *"old-one"* ]]
    [[ "$output" != *"api.trycloudflare"* ]]
}

@test "tunnel start after a partial failure starts only the missing pages" {
    export STUB_TUNNELS='grafana pro-tunnel-grafana\nwebadmin pro-tunnel-webadmin\n'
    run "$CLI" tunnel start --yes
    [ "$status" -eq 0 ]
    [ "$(grep -c '^docker run' "$DOCKER_LOG")" -eq 1 ]
    grep -q '^docker run -d --name pro-tunnel-smokeping ' "$DOCKER_LOG"
    [[ "$output" == *"grafana    https://grafana-now.trycloudflare.com (already running)"* ]]
}

@test "tunnel start with tunnels already up only shows them" {
    export STUB_TUNNELS='grafana pro-tunnel-grafana\nwebadmin pro-tunnel-webadmin\nsmokeping pro-tunnel-smokeping\n'
    run "$CLI" tunnel start --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"already running"* ]]
    if grep -q '^docker run' "$DOCKER_LOG"; then false; fi
}

@test "tunnel stop removes labeled tunnels and the old script's tunnel-* ones, nothing else" {
    export STUB_TUNNELS='grafana pro-tunnel-grafana\n'
    # The old script's (cloudflared, named tunnel-<page>) go too; a container
    # that only shares such a name, or only the word, stays.
    export STUB_NAMES='pro-grafana-1 grafana/grafana:13\ntunnel-webadmin cloudflare/cloudflared:latest\ntunnel-grafana nginx:1\nmy-tunnel-thing cloudflare/cloudflared:latest\n'
    run "$CLI" tunnel stop
    [ "$status" -eq 0 ]
    grep -qx 'docker rm -f pro-tunnel-grafana tunnel-webadmin' "$DOCKER_LOG"
}

@test "tunnel with none running says how to start them" {
    run "$CLI" tunnel
    [ "$status" -eq 0 ]
    [[ "$output" == *"No quick tunnels"* ]]
}

# --- dns: the DNS observer --------------------------------------------------------

dns_setup() {
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    printf 'COMPOSE_PROFILES=influxdb,mcp\n' > "$SMOKING_PI_ENV_FILE"
    chmod 600 "$SMOKING_PI_ENV_FILE"
    # In front of the suite's stub: whether the observer runs (STUB_DNS_RUNNING)
    # and its status script. Everything else falls through to it.
    mkdir -p "$BATS_TEST_TMPDIR/bin3"
    cat > "$BATS_TEST_TMPDIR/bin3/docker" <<STUB
#!/bin/sh
case "\$*" in
    *"ps -q --status running dns-observer"*) echo "docker \$*" >> "\$DOCKER_LOG"; [ -z "\${STUB_DNS_RUNNING:-}" ] || echo abc123; exit 0 ;;
    *"exec -T dns-observer python status.py"*) echo "docker \$*" >> "\$DOCKER_LOG"; echo '{"server": {"answering": true}}'; echo "state:          observing"; exit 0 ;;
    *"ps -q --status running config-manager"*) echo "docker \$*" >> "\$DOCKER_LOG"; [ -z "\${STUB_CM_RUNNING:-}" ] || echo cm123; exit 0 ;;
    *"exec -T config-manager python wizard_adopt.py"*) echo "docker \$*" >> "\$DOCKER_LOG"; echo "Would add 230 targets for 46 services"; exit 0 ;;
    *"exec -T dns-observer python connection_test.py"*) echo "docker \$*" >> "\$DOCKER_LOG"; echo "FAIL  router forwards to the Pi: 0/10"; exit "\${STUB_DNS_TEST_RC:-0}" ;;
    # The conf volume through a one-off observer container: the kept copy
    # is AdGuardHome.yaml.schema-\$STUB_DNS_COPY (unset = none), the live
    # file at schema \$STUB_DNS_CUR (35); the restore exits STUB_DNS_CP_RC,
    # stopping the observer STUB_DNS_STOP_RC (unset = 0).
    *"run --rm --no-deps -T --entrypoint sh dns-observer -c test -s "*)
        echo "docker \$*" >> "\$DOCKER_LOG"
        case "\$*" in *".schema-\${STUB_DNS_COPY:-none} && "*) echo "\${STUB_DNS_CUR-35}"; exit 0 ;; *) exit 1 ;; esac ;;
    *"run --rm --no-deps -T --entrypoint sh dns-observer -c set -e"*)
        echo "docker \$*" >> "\$DOCKER_LOG"; exit "\${STUB_DNS_CP_RC:-0}" ;;
    *"run --rm --no-deps -T --entrypoint sh dns-observer -c cd "*)
        echo "docker \$*" >> "\$DOCKER_LOG"; echo "schema_version: 35"
        [ -z "\${STUB_DNS_COPY:-}" ] && echo "no kept copies" || echo "-rw------- 1 root root 3903 AdGuardHome.yaml.schema-\$STUB_DNS_COPY"; exit 0 ;;
    *"stop dns-observer"*) echo "docker \$*" >> "\$DOCKER_LOG"; exit "\${STUB_DNS_STOP_RC:-0}" ;;
esac
exec "$BATS_TEST_TMPDIR/bin/docker" "\$@"
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin3/docker"
    # Nothing on port 53 unless STUB_PORT53 says what.
    printf '#!/bin/sh\n[ -z "$STUB_PORT53" ] || echo "$STUB_PORT53"\n' > "$BATS_TEST_TMPDIR/bin3/ss"
    chmod +x "$BATS_TEST_TMPDIR/bin3/ss"
    export PATH="$BATS_TEST_TMPDIR/bin3:$PATH" STUB_PORT53=""
}

@test "dns enable generates the password, adds the profile, starts it, says what to set on the router" {
    dns_setup
    run "$CLI" dns enable
    [ "$status" -eq 0 ]
    grep -Eq '^DNS_ADMIN_PASSWORD=[0-9a-f]{48}$' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp,dns' "$SMOKING_PI_ENV_FILE"
    grep -q 'up -d dns-observer' "$DOCKER_LOG"
    [[ "$output" == *"primary:   192.0.2.10"* ]]
    [[ "$output" == *"secondary: 1.1.1.1"* ]]
    # The password is never printed, and the file keeps its mode.
    pw="$(sed -n 's/^DNS_ADMIN_PASSWORD=//p' "$SMOKING_PI_ENV_FILE")"
    [[ "$output" != *"$pw"* ]]
    [ "$(stat -c %a "$SMOKING_PI_ENV_FILE")" = 600 ]
}

@test "dns enable keeps an existing password and adds the profile once" {
    dns_setup
    printf 'COMPOSE_PROFILES=influxdb,dns\nDNS_ADMIN_PASSWORD=keepme\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" dns enable
    [ "$status" -eq 0 ]
    grep -qx 'DNS_ADMIN_PASSWORD=keepme' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,dns' "$SMOKING_PI_ENV_FILE"
}

@test "dns enable refuses when something else holds port 53, and changes nothing" {
    dns_setup
    export STUB_PORT53='UNCONN 0 0 0.0.0.0:53 0.0.0.0:* users:(("dnsmasq",pid=1,fd=4))'
    run "$CLI" dns enable
    [ "$status" -eq 1 ]
    [[ "$output" == *"dnsmasq"* ]]
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp' "$SMOKING_PI_ENV_FILE"
    if grep -q 'up -d dns-observer' "$DOCKER_LOG"; then false; fi
}

@test "dns disable asks first (the router may still point here), --yes removes the profile" {
    dns_setup
    printf 'COMPOSE_PROFILES=influxdb,dns,mcp\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" dns disable < /dev/null
    [ "$status" -eq 2 ]
    grep -qx 'COMPOSE_PROFILES=influxdb,dns,mcp' "$SMOKING_PI_ENV_FILE"
    run "$CLI" dns disable --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"point it back"* ]]
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp' "$SMOKING_PI_ENV_FILE"
}

@test "dns config-restore lists the kept copies, through the observer's own image and volume" {
    dns_setup
    export STUB_DNS_COPY=34
    run "$CLI" dns config-restore
    [ "$status" -eq 0 ]
    [[ "$output" == *"schema_version: 35"* ]]
    [[ "$output" == *"AdGuardHome.yaml.schema-34"* ]]
    grep -q 'compose.* run --rm --no-deps -T --entrypoint sh dns-observer -c cd /opt/adguardhome/conf' "$DOCKER_LOG"
    if grep -q 'alpine\|volume ls' "$DOCKER_LOG"; then false; fi
}

@test "dns config-restore N asks first, keeps the live file, restores through a tmp file, and says DNS is down" {
    dns_setup
    export STUB_DNS_COPY=34
    run "$CLI" dns config-restore 34 < /dev/null
    [ "$status" -eq 2 ]
    if grep -q 'stop dns-observer\|-c set -e' "$DOCKER_LOG"; then false; fi
    run "$CLI" dns config-restore 34 --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"DNS is DOWN now"* ]]
    [[ "$output" == *"do not reboot"* ]]
    [[ "$output" == *"smoking-pi dns config-restore 35 --yes && smoking-pi up"* ]]
    grep -q 'stop dns-observer' "$DOCKER_LOG"
    # the live (schema-35) file is kept, then the copy goes in by tmp + rename
    grep -q 'cp -p AdGuardHome.yaml keep.tmp; sync; mv keep.tmp AdGuardHome.yaml.schema-35' "$DOCKER_LOG"
    grep -q 'cp -p AdGuardHome.yaml.schema-34 restore.tmp; sync; mv restore.tmp AdGuardHome.yaml' "$DOCKER_LOG"
    [ "$(grep -n 'stop dns-observer' "$DOCKER_LOG" | cut -d: -f1)" -lt "$(grep -n -- '-c set -e' "$DOCKER_LOG" | cut -d: -f1)" ]
    if grep -q 'up -d dns-observer\|start dns-observer\|restart dns-observer' "$DOCKER_LOG"; then false; fi
}

@test "dns config-restore: a stop that fails copies nothing; a copy that fails says DNS is down and how to start it" {
    dns_setup
    export STUB_DNS_COPY=34 STUB_DNS_STOP_RC=1
    run "$CLI" dns config-restore 34 --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"nothing restored"* ]]
    if grep -q -- '-c set -e' "$DOCKER_LOG"; then false; fi
    export STUB_DNS_STOP_RC=0 STUB_DNS_CP_RC=1
    run "$CLI" dns config-restore 34 --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"DNS is DOWN"* ]]
    [[ "$output" == *"smoking-pi up"* ]]
    [[ "$output" != *"Restored schema"* ]]
}

@test "dns config-restore refuses a missing or empty copy, the live schema, several numbers, and non-numbers" {
    dns_setup
    export STUB_DNS_COPY=34
    run "$CLI" dns config-restore 29 --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"No AdGuardHome.yaml.schema-29 (or it is empty)"* ]]
    grep -q -- '-c test -s /opt/adguardhome/conf/AdGuardHome.yaml.schema-29 && ' "$DOCKER_LOG"
    STUB_DNS_CUR=34 run "$CLI" dns config-restore 34 --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"already at schema 34"* ]]
    STUB_DNS_CUR= run "$CLI" dns config-restore 34 --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"declares no schema_version"* ]]
    run "$CLI" dns config-restore 34 35 --yes
    [ "$status" -eq 2 ]
    run "$CLI" dns config-restore '34;rm' --yes
    [ "$status" -eq 2 ]
    if grep -q 'stop dns-observer\|-c set -e' "$DOCKER_LOG"; then false; fi
    run "$CLI" dns config-restore --help
    [ "$status" -eq 0 ]
    [[ "$output" == *"config-restore [N] [--yes]"* ]]
}

@test "dns status: the observer's own verdict when running, 'down' and why when not" {
    dns_setup
    run "$CLI" dns status
    [ "$status" -eq 1 ]
    [[ "$output" == *"down"* ]]
    [[ "$output" == *"smoking-pi dns enable"* ]]
    printf 'COMPOSE_PROFILES=influxdb,dns\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" dns status
    [[ "$output" == *"smoking-pi up"* ]]
    export STUB_DNS_RUNNING=1
    run "$CLI" dns status
    [ "$status" -eq 0 ]
    [[ "$output" == *"observing"* ]]
}

@test "dns test: runs the path check in the observer, passes its exit code and options, notes a DHCP lease" {
    dns_setup
    # The Pi's address, and whether it is a lease: the host's `ip`, stubbed.
    cat > "$BATS_TEST_TMPDIR/bin3/ip" <<'STUB'
#!/bin/sh
case "$*" in
    *"route get"*) echo "1.1.1.1 via 192.168.1.1 dev wlan0 src 192.168.1.10 uid 1000" ;;
    *"addr show"*) echo "3: wlan0    inet 192.168.1.10/24 brd 192.168.1.255 scope global dynamic noprefixroute wlan0" ;;
esac
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin3/ip"
    run "$CLI" dns test
    [ "$status" -eq 1 ]
    [[ "$output" == *"not running"* ]]
    [[ "$output" == *"smoking-pi dns enable"* ]]
    if grep -q 'connection_test.py' "$DOCKER_LOG"; then false; fi
    export STUB_DNS_RUNNING=1
    run "$CLI" dns test --via 192.168.1.1
    [ "$status" -eq 0 ]
    grep -q 'exec -T dns-observer python connection_test.py --via 192.168.1.1' "$DOCKER_LOG"
    [[ "$output" == *"note: 192.168.1.10 comes from DHCP"* ]]
    export STUB_DNS_TEST_RC=1
    run "$CLI" dns test --json
    [ "$status" -eq 1 ]
    [[ "$output" != *"note:"* ]]
}

@test "dns adopt: runs in config-manager, passes --dry-run, refuses other options and a stopped API" {
    dns_setup
    run "$CLI" dns adopt
    [ "$status" -eq 1 ]
    [[ "$output" == *"config-manager is not running"* ]]
    export STUB_CM_RUNNING=1
    run "$CLI" dns adopt --dry-run
    [ "$status" -eq 0 ]
    grep -q 'exec -T config-manager python wizard_adopt.py --dry-run' "$DOCKER_LOG"
    [[ "$output" == *"46 services"* ]]
    run "$CLI" dns adopt --retire-only --dry-run
    [ "$status" -eq 0 ]
    grep -q 'exec -T config-manager python wizard_adopt.py --retire-only --dry-run' "$DOCKER_LOG"
    run "$CLI" dns adopt --force
    [ "$status" -eq 0 ]
    grep -q 'exec -T config-manager python wizard_adopt.py --force' "$DOCKER_LOG"
    run "$CLI" dns adopt --yes
    [ "$status" -eq 2 ]
    [[ "$output" == *"unknown option --yes"* ]]
}

@test "install accepts the dns profile" {
    rm -f "$SMOKING_PI_ENV_FILE"
    run "$CLI" install --yes --database influxdb --profiles dns
    [[ "$output" != *"unknown profile"* ]]
}

@test "dns enable says so, and prints no router advice, when the observer never answers" {
    dns_setup
    cat > "$BATS_TEST_TMPDIR/bin3/sleep" <<'STUB'
#!/bin/sh
exit 0
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin3/sleep"
    sed -i 's/echo .{"server": {"answering": true}}.;/echo "{}";/' "$BATS_TEST_TMPDIR/bin3/docker"
    run "$CLI" dns enable
    [ "$status" -eq 1 ]
    [[ "$output" == *"did not start answering"* ]]
    [[ "$output" != *"primary:"* ]]
}

@test "packaged, a failed pull names the network, not a build from /opt" {
    fail_docker_on " pull"
    SMOKING_PI_VERSION=2.12.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 1 ]
    [[ "$output" == *"check the network"* ]]
    [[ "$output" != *"SMOKING_PI_VERSION=dev"* ]]
}

# Two Compose runs on one project race each other's recreates: the v2.13.2
# and v2.13.7 upgrades on the reference Pi failed with "Conflict. The
# container name "/<id>_pro-influxdb-1" is already in use" while a second
# session's upgrade / config set was running. A reproduction with two
# concurrent `up`s on Compose v2.38.2 left both replaced services running
# under their temporary names.

hold_lock() {
    # Another command holding the stack lock: flock -o keeps it in flock's
    # own process, not the sleep's.
    flock -o "$STUB_HOME/editions/pro" /bin/sleep 60 3>&- &
    LOCK_PID=$!
    until ! flock -n "$STUB_HOME/editions/pro" true; do :; done 2>/dev/null
}

release_lock() {
    # The sleep ending ends flock, which releases the lock.
    pkill -P "$LOCK_PID" sleep
    wait "$LOCK_PID" || true
}

@test "a command that changes containers waits for another one to finish" {
    hold_lock
    "$CLI" up > "$BATS_TEST_TMPDIR/out" 2>&1 3>&- &
    pid=$!
    for _ in $(seq 100); do
        grep -q "waiting for it to finish" "$BATS_TEST_TMPDIR/out" && break
        /bin/sleep 0.1
    done
    grep -q "Another smoking-pi command is changing this stack" "$BATS_TEST_TMPDIR/out"
    if grep -q ' up -d' "$DOCKER_LOG"; then false; fi
    release_lock
    wait "$pid"
    grep -q ' up -d' "$DOCKER_LOG"
}

@test "a command that only reads does not wait for the lock" {
    hold_lock
    run timeout 10 "$CLI" status
    release_lock
    [ "$status" -eq 0 ]
    [[ "$output" != *"waiting"* ]]
    grep -q ' ps$' "$DOCKER_LOG"
}

@test "the lock is not passed on to docker compose" {
    # A child holding fd 9 open past the command would hold the lock too.
    printf '#!/bin/sh\necho "fd9 $([ -e /proc/self/fd/9 ] && echo open || echo closed)" >> "$DOCKER_LOG"\nexit 0\n' > "$BATS_TEST_TMPDIR/bin/docker"
    run "$CLI" up
    grep -q 'fd9 closed' "$DOCKER_LOG"
    if grep -q 'fd9 open' "$DOCKER_LOG"; then false; fi
}

@test "after up, a container left under Compose's temporary name gets its name back" {
    export STUB_STATES='b2a14da7a0ee_pro-influxdb-1 running\npro-postgres-1 running\n'
    run "$CLI" up
    [ "$status" -eq 0 ]
    grep -qx 'docker rename b2a14da7a0ee_pro-influxdb-1 pro-influxdb-1' "$DOCKER_LOG"
    [[ "$output" == *"Renamed b2a14da7a0ee_pro-influxdb-1 to pro-influxdb-1"* ]]
    if grep -q '^docker rm\|pro-postgres-1' <(grep '^docker \(rm\|rename\)' "$DOCKER_LOG"); then false; fi
}

@test "a temporary copy that never started, beside the named container, is removed" {
    export STUB_STATES='53642260c024_pro-dns-observer-1 created\npro-dns-observer-1 running\n'
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    grep -qx 'docker rm 53642260c024_pro-dns-observer-1' "$DOCKER_LOG"
    if grep -q '^docker rename\|^docker rm pro-dns-observer-1' "$DOCKER_LOG"; then false; fi
}

@test "two running copies are left for a person, with a warning" {
    export STUB_STATES='53642260c024_pro-dns-observer-1 running\npro-dns-observer-1 running\n'
    run "$CLI" up
    [ "$status" -eq 0 ]
    [[ "$output" == *"both exist"* ]]
    if grep -q '^docker \(rm\|rename\)' "$DOCKER_LOG"; then false; fi
}

@test "upgrade: up failing mid-recreate is retried once, after the leftovers are repaired" {
    export STUB_UP_FAILS=1
    export STUB_STATES='b2a14da7a0ee_pro-influxdb-1 created\npro-influxdb-1 running\n'
    run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    [[ "$output" == *"another Compose run was changing this stack"* ]]
    [ "$(grep -c ' up -d --remove-orphans' "$DOCKER_LOG")" -eq 2 ]
    # The repair comes between the two attempts.
    first_rm=$(grep -n '^docker rm b2a14da7a0ee_pro-influxdb-1' "$DOCKER_LOG" | head -1 | cut -d: -f1)
    second_up=$(grep -n ' up -d --remove-orphans' "$DOCKER_LOG" | sed -n 2p | cut -d: -f1)
    [ "$first_rm" -lt "$second_up" ]
}

@test "up failing with no container mid-recreate is not retried, and upgrade fails" {
    export STUB_UP_FAILS=1
    export STUB_STATES='pro-influxdb-1 running\n'
    run "$CLI" upgrade --skip-doctor
    [ "$status" -ne 0 ]
    [ "$(grep -c ' up -d --remove-orphans' "$DOCKER_LOG")" -eq 1 ]
    [[ "$output" != *"trying once more"* ]]
}

@test "a retry that fails again fails the upgrade" {
    export STUB_UP_FAILS=2
    export STUB_STATES='b2a14da7a0ee_pro-influxdb-1 created\npro-influxdb-1 running\n'
    run "$CLI" upgrade --skip-doctor
    [ "$status" -ne 0 ]
    [ "$(grep -c ' up -d --remove-orphans' "$DOCKER_LOG")" -eq 2 ]
}

# --- LAN discovery (DNS-SD) ----------------------------------------------
# Avahi announces whatever sits in its services directory; the record must
# say where the page is and nothing a stranger on the network should read.

@test "up announces the stack to Avahi: edition, version, page port, no secrets" {
    mkdir -p "$BATS_TEST_TMPDIR/avahi"
    export SMOKING_PI_AVAHI_FILE="$BATS_TEST_TMPDIR/avahi/smoking-pi.service"
    printf 'COMPOSE_PROFILES=influxdb\nPOSTGRES_PASSWORD=s3cr3t\nMCP_API_TOKEN=t0k3n\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" up
    [ "$status" -eq 0 ]
    f="$SMOKING_PI_AVAHI_FILE"
    grep -q '<type>_smoking-pi._tcp</type>' "$f"
    grep -q '<type>_http._tcp</type>' "$f"
    grep -q '<port>8080</port>' "$f"
    grep -q '<txt-record>edition=pro</txt-record>' "$f"
    grep -q '<txt-record>version=9.9.9</txt-record>' "$f"
    grep -q '<txt-record>grafana=3000</txt-record>' "$f"
    if grep -q -e s3cr3t -e t0k3n "$f"; then false; fi
    [ "$(stat -c '%a' "$f")" = 644 ]
    # Unchanged content is not rewritten (Avahi reloads on every write).
    touch -d '2001-01-01' "$f"
    run "$CLI" up
    [ "$(stat -c '%Y' "$f")" = "$(date -d '2001-01-01' +%s)" ]
    # down withdraws it: nothing answers there any more.
    run "$CLI" down
    [ ! -e "$f" ]
}

@test "without Avahi's directory, up announces nothing and still succeeds" {
    export SMOKING_PI_AVAHI_FILE="$BATS_TEST_TMPDIR/no-avahi/smoking-pi.service"
    run "$CLI" up
    [ "$status" -eq 0 ]
    [ ! -e "$BATS_TEST_TMPDIR/no-avahi" ]
}

@test "Basic announces SmokePing's own port and no Grafana" {
    mkdir -p "$BATS_TEST_TMPDIR/avahi"
    export SMOKING_PI_AVAHI_FILE="$BATS_TEST_TMPDIR/avahi/smoking-pi.service" SMOKING_PI_EDITION=basic
    printf 'SMOKEPING_PORT=80\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" up
    grep -q '<port>80</port>' "$SMOKING_PI_AVAHI_FILE"
    grep -q 'edition=basic' "$SMOKING_PI_AVAHI_FILE"
    if grep -q grafana "$SMOKING_PI_AVAHI_FILE"; then false; fi
}

@test "discover lists each node once, its IPv4 answer, name unescaped" {
    cat > "$BATS_TEST_TMPDIR/bin/avahi-browse" <<'STUB'
#!/bin/sh
cat <<'OUT'
+;wlan0;IPv6;Smoking\032Pi\032on\032smokingpi;_smoking-pi._tcp;local
=;wlan0;IPv6;Smoking\032Pi\032on\032smokingpi;_smoking-pi._tcp;local;smokingpi.local;fd00::27;8080;"grafana=3000" "path=/" "version=2.14.1" "edition=pro"
=;wlan0;IPv4;Smoking\032Pi\032on\032smokingpi;_smoking-pi._tcp;local;smokingpi.local;192.0.2.27;8080;"grafana=3000" "path=/" "version=2.14.1" "edition=pro"
=;eth0;IPv4;Smoking\032Pi\032on\032lab;_smoking-pi._tcp;local;lab.local;192.0.2.56;80;"path=/" "version=2.13.8" "edition=basic"
=;eth0;IPv4;Smoking\032Pi\032on\032smokingpi;_smoking-pi._tcp;local;smokingpi.local;192.0.2.99;8080;"grafana=3000" "path=/" "version=2.14.1" "edition=pro"
OUT
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin/avahi-browse"
    run "$CLI" discover
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | grep -c '^Smoking Pi on smokingpi$')" -eq 1 ]
    [[ "$output" == *"http://smokingpi.local:8080/   (192.0.2.27, pro 2.14.1)"* ]]
    [[ "$output" != *"fd00::27"* ]]
    # The same host again on another interface: the first IPv4 answer stays.
    [[ "$output" != *"192.0.2.99"* ]]
    # Port 80 needs no port in the URL.
    [[ "$output" == *"http://lab.local/   (192.0.2.56, basic 2.13.8)"* ]]
}

@test "discover says why when nothing answers, and what to install without avahi-browse" {
    printf '#!/bin/sh\nexit 0\n' > "$BATS_TEST_TMPDIR/bin/avahi-browse"
    chmod +x "$BATS_TEST_TMPDIR/bin/avahi-browse"
    run "$CLI" discover
    [ "$status" -eq 1 ]
    [[ "$output" == *"No Smoking Pi announces itself"* ]]
    rm "$BATS_TEST_TMPDIR/bin/avahi-browse"
    export PATH="$BATS_TEST_TMPDIR/bin:/usr/bin:/bin"
    command -v avahi-browse >/dev/null && skip "avahi-browse is installed on this machine"
    run "$CLI" discover
    [ "$status" -eq 2 ]
    [[ "$output" == *"apt install avahi-utils"* ]]
}

@test "discover says so when avahi-browse cannot reach the daemon, instead of exiting silently" {
    printf '#!/bin/sh\necho "Failed to create client object: Daemon not running" >&2\nexit 1\n' \
        > "$BATS_TEST_TMPDIR/bin/avahi-browse"
    chmod +x "$BATS_TEST_TMPDIR/bin/avahi-browse"
    run "$CLI" discover
    [ "$status" -eq 1 ]
    [[ "$output" == *"is avahi-daemon running here?"* ]]
}

@test "SMOKING_PI_ANNOUNCE=0 keeps the stack off the network and withdraws a record already there" {
    mkdir -p "$BATS_TEST_TMPDIR/avahi"
    export SMOKING_PI_AVAHI_FILE="$BATS_TEST_TMPDIR/avahi/smoking-pi.service"
    run "$CLI" up
    [ -e "$SMOKING_PI_AVAHI_FILE" ]
    SMOKING_PI_ANNOUNCE=0 run "$CLI" up
    [ "$status" -eq 0 ]
    [ ! -e "$SMOKING_PI_AVAHI_FILE" ]
}

# A packaged install keeps the env file in /etc/smoking-pi, root's and 0750.
# Without sudo the command could not read it and answered as if nothing
# were installed: "Not installed ... smoking-pi install", every key "unset",
# the DNS observer "not running". Both shapes of locked: a file this user
# cannot read, and a directory it cannot enter (where -e is false too).
lock_env() {
    [ "$(id -u)" != 0 ] || skip "root reads everything"
    case "$1" in
        file) chmod 000 "$SMOKING_PI_ENV_FILE" ;;
        dir)
            mkdir -p "$BATS_TEST_TMPDIR/etc"
            mv "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/etc/env"
            export SMOKING_PI_ENV_FILE="$BATS_TEST_TMPDIR/etc/env"
            chmod 000 "$BATS_TEST_TMPDIR/etc" ;;
    esac
}

unlock_env() { chmod 700 "$BATS_TEST_TMPDIR/etc" 2>/dev/null || true; }

# A failed assertion before unlock_env would leave a 000 directory that
# bats cannot remove.
teardown() { chmod -R u+rwx "$BATS_TEST_TMPDIR" 2>/dev/null || true; }

@test "an env file this user cannot read: config, passwords, dns and status say sudo, never 'unset'" {
    for shape in file dir; do
        : > "$DOCKER_LOG"
        lock_env "$shape"
        for cmd in "config list" "config get POSTGRES_USER" passwords "dns status" links status up; do
            run $CLI $cmd
            [ "$status" -eq 1 ]
            [[ "$output" == *"only root can"* ]]
            [[ "$output" == *"sudo smoking-pi $cmd"* ]]
            [[ "$output" != *"unset"* ]]
        done
        # Nothing reached docker: no command ran on a guess.
        if grep -q '^docker ' "$DOCKER_LOG"; then false; fi
        unlock_env
        chmod 600 "$SMOKING_PI_ENV_FILE"
    done
}

@test "an env file this user cannot read: the bare command says installed, not 'install it'" {
    for shape in file dir; do
        lock_env "$shape"
        run "$CLI"
        unlock_env
        [ "$status" -eq 0 ]
        [[ "$output" == *"The package is installed"* ]]
        [[ "$output" == *"sudo smoking-pi"* ]]
        # It cannot tell whether install ran, so it names install too.
        [[ "$output" == *"Not set up yet? sudo smoking-pi install"* ]]
        [[ "$output" != *"Not installed"* ]]
    done
}

@test "an env file this user cannot read: version and help still answer" {
    lock_env dir
    run "$CLI" version
    [ "$status" -eq 0 ]
    [ "$output" = 9.9.9 ]
    run "$CLI" --help
    unlock_env
    [ "$status" -eq 0 ]
}

@test "COMMAND --help is its entry in the reference, without sudo and without the env file" {
    lock_env dir
    for cmd in backup restore purge install upgrade url config dns connect enable restart; do
        run "$CLI" $cmd --help
        [ "$status" -eq 0 ]
        case "$cmd" in
            restart) [[ "$output" == "  up | down | restart | status | logs"* ]] ;;
            enable) [[ "$output" == "  enable | disable "* ]] ;;
            *) [[ "$output" == "  $cmd "* ]] ;;
        esac
        [[ "$output" != *"only root"* ]]
        [[ "$output" != *"unknown option"* ]]
        # One command's entries, not the whole reference.
        [[ "$output" != *"Environment:"* ]]
    done
    run "$CLI" restore -h
    [ "$status" -eq 0 ]
    [[ "$output" == *"restore DIR"* ]]
    unlock_env
    [ ! -s "$DOCKER_LOG" ]
}

@test "COMMAND --help: connect shows both its entries; a subcommand word is not a command" {
    run "$CLI" connect --help
    [ "$(printf '%s\n' "$output" | grep -c '^  connect')" -eq 2 ]
    run "$CLI" describe --help
    [ "$status" -eq 2 ]
    [[ "$output" == *"unknown command: describe"* ]]
    run "$CLI" test --help
    [ "$status" -eq 2 ]
}

# --- budget: what the configured measurements cost -----------------------------

budget_setup() {
    mkdir -p "$BATS_TEST_TMPDIR/bin4"
    cat > "$BATS_TEST_TMPDIR/bin4/docker" <<STUB
#!/bin/sh
case "\$*" in
    *"ps -q --status running config-manager"*) echo "docker \$*" >> "\$DOCKER_LOG"; [ -z "\${STUB_CM_RUNNING:-}" ] || echo cm123; exit 0 ;;
    *"exec -T config-manager python budget.py"*) echo "docker \$*" >> "\$DOCKER_LOG"; echo "21 targets: 1620 samples/h of 20000 (8.1%)"; exit 0 ;;
esac
exec "$BATS_TEST_TMPDIR/bin/docker" "\$@"
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin4/docker"
    export PATH="$BATS_TEST_TMPDIR/bin4:$PATH"
}

@test "budget: runs in config-manager, passes --json, refuses other options and a stopped API" {
    budget_setup
    run "$CLI" budget
    [ "$status" -eq 1 ]
    [[ "$output" == *"config-manager is not running"* ]]
    # Not run: `! grep` alone would not fail the test here, so assert it.
    run grep -q 'budget.py' "$DOCKER_LOG"
    [ "$status" -ne 0 ]
    export STUB_CM_RUNNING=1
    run "$CLI" budget
    [ "$status" -eq 0 ]
    grep -q 'exec -T config-manager python budget.py$' "$DOCKER_LOG"
    [[ "$output" == *"1620 samples/h"* ]]
    run "$CLI" budget --json
    [ "$status" -eq 0 ]
    grep -q 'exec -T config-manager python budget.py --json' "$DOCKER_LOG"
    run "$CLI" budget --all
    [ "$status" -eq 2 ]
    [[ "$output" == *"unknown option --all"* ]]
}

@test "budget: Basic has no config-manager, and says so instead of trying" {
    budget_setup
    cp "$REPO/editions/basic/docker-compose.yml" "$STUB_HOME/editions/basic/"
    export STUB_CM_RUNNING=1
    SMOKING_PI_EDITION=basic run "$CLI" budget
    [ "$status" -eq 1 ]
    [[ "$output" == *"the basic edition does not ship it"* ]]
    run grep -q 'budget.py' "$DOCKER_LOG"
    [ "$status" -ne 0 ]
}

# --- taxonomy: what kind of service each target is ----------------------------

taxonomy_setup() {
    mkdir -p "$BATS_TEST_TMPDIR/bin4"
    cat > "$BATS_TEST_TMPDIR/bin4/docker" <<STUB
#!/bin/sh
case "\$*" in
    *"ps -q --status running config-manager"*) echo "docker \$*" >> "\$DOCKER_LOG"; [ -z "\${STUB_CM_RUNNING:-}" ] || echo cm123; exit 0 ;;
    *"exec -T config-manager python taxonomy.py"*) echo "docker \$*" >> "\$DOCKER_LOG"; echo "Google  Google  web_search  manual  name:Google"; exit 0 ;;
esac
exec "$BATS_TEST_TMPDIR/bin/docker" "\$@"
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin4/docker"
    export PATH="$BATS_TEST_TMPDIR/bin4:$PATH"
}

@test "taxonomy: refuses a stopped API, then runs list in config-manager" {
    taxonomy_setup
    run "$CLI" taxonomy list
    [ "$status" -eq 1 ]
    [[ "$output" == *"config-manager is not running"* ]]
    run grep -q 'taxonomy.py' "$DOCKER_LOG"
    [ "$status" -ne 0 ]
    export STUB_CM_RUNNING=1
    run "$CLI" taxonomy
    [ "$status" -eq 0 ]
    grep -q 'exec -T config-manager python taxonomy.py list$' "$DOCKER_LOG"
    [[ "$output" == *"name:Google"* ]]
    run "$CLI" taxonomy list --json
    [ "$status" -eq 0 ]
    grep -q 'exec -T config-manager python taxonomy.py list --json$' "$DOCKER_LOG"
    run "$CLI" taxonomy unknown --json
    [ "$status" -eq 0 ]
    grep -q 'exec -T config-manager python taxonomy.py unknown --json$' "$DOCKER_LOG"
}

@test "taxonomy: set and reset pass their arguments through exactly" {
    taxonomy_setup
    export STUB_CM_RUNNING=1
    run "$CLI" taxonomy set Mystery Plex video,cloud_saas --note "home server"
    [ "$status" -eq 0 ]
    grep -q 'exec -T config-manager python taxonomy.py set Mystery Plex video,cloud_saas --note home server$' "$DOCKER_LOG"
    run "$CLI" taxonomy reset Mystery
    [ "$status" -eq 0 ]
    grep -q 'exec -T config-manager python taxonomy.py reset Mystery$' "$DOCKER_LOG"
    run "$CLI" taxonomy set Mystery Plex video --note=-dash
    [ "$status" -eq 0 ]
    grep -q 'exec -T config-manager python taxonomy.py set Mystery Plex video --note=-dash$' "$DOCKER_LOG"
    # list is the default, options included
    run "$CLI" taxonomy --json
    [ "$status" -eq 0 ]
    grep -q 'exec -T config-manager python taxonomy.py list --json$' "$DOCKER_LOG"
}

@test "taxonomy: an unknown option or a wrong argument count is exit 2, before docker" {
    taxonomy_setup
    export STUB_CM_RUNNING=1
    run "$CLI" taxonomy list --all
    [ "$status" -eq 2 ]
    [[ "$output" == *"unknown option --all"* ]]
    run "$CLI" taxonomy describe
    [ "$status" -eq 2 ]
    [[ "$output" == *"unknown taxonomy command describe"* ]]
    run "$CLI" taxonomy set Mystery Plex
    [ "$status" -eq 2 ]
    [[ "$output" == *"taxonomy set TARGET SERVICE"* ]]
    run "$CLI" taxonomy set Mystery Plex video --note
    [ "$status" -eq 2 ]
    [[ "$output" == *"--note needs a text"* ]]
    run "$CLI" taxonomy set Mystery Plex video --force
    [ "$status" -eq 2 ]
    run "$CLI" taxonomy reset
    [ "$status" -eq 2 ]
    run grep -q 'taxonomy.py' "$DOCKER_LOG"
    [ "$status" -ne 0 ]
}

@test "taxonomy: Basic has no config-manager, and says so instead of trying" {
    taxonomy_setup
    cp "$REPO/editions/basic/docker-compose.yml" "$STUB_HOME/editions/basic/"
    export STUB_CM_RUNNING=1
    SMOKING_PI_EDITION=basic run "$CLI" taxonomy list
    [ "$status" -eq 1 ]
    [[ "$output" == *"the basic edition does not ship it"* ]]
}

@test "taxonomy: --help is its entry in the reference" {
    run "$CLI" taxonomy --help
    [ "$status" -eq 0 ]
    [[ "$output" == *"taxonomy [list [--json] | unknown"* ]]
    [[ "$output" == *"docs/taxonomy.md"* ]]
    [[ "$output" != *"budget [--json]"* ]]
}

# --- traffic: what the Pi sent and received --------------------------------------

traffic_setup() {
    mkdir -p "$BATS_TEST_TMPDIR/bin4"
    cat > "$BATS_TEST_TMPDIR/bin4/docker" <<STUB
#!/bin/sh
case "\$*" in
    *"ps -q --status running config-manager"*) echo "docker \$*" >> "\$DOCKER_LOG"; [ -z "\${STUB_CM_RUNNING:-}" ] || echo cm123; exit 0 ;;
    *"exec -T config-manager python traffic.py"*) echo "docker \$*" >> "\$DOCKER_LOG"; echo "this month     1.35 GB"; exit 0 ;;
esac
exec "$BATS_TEST_TMPDIR/bin/docker" "\$@"
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin4/docker"
    export PATH="$BATS_TEST_TMPDIR/bin4:$PATH"
}

@test "traffic: runs in config-manager, passes --json, refuses other options and a stopped API" {
    traffic_setup
    run "$CLI" traffic
    [ "$status" -eq 1 ]
    [[ "$output" == *"config-manager is not running"* ]]
    run grep -q 'traffic.py' "$DOCKER_LOG"
    [ "$status" -ne 0 ]
    export STUB_CM_RUNNING=1
    run "$CLI" traffic
    [ "$status" -eq 0 ]
    grep -q 'exec -T config-manager python traffic.py$' "$DOCKER_LOG"
    [[ "$output" == *"this month"* ]]
    run "$CLI" traffic --json
    [ "$status" -eq 0 ]
    grep -q 'exec -T config-manager python traffic.py --json' "$DOCKER_LOG"
    run "$CLI" traffic --month
    [ "$status" -eq 2 ]
    [[ "$output" == *"unknown option --month"* ]]
}

@test "traffic: Basic and Standard have no meters, and say so instead of trying" {
    traffic_setup
    export STUB_CM_RUNNING=1
    for ed in basic standard; do
        mkdir -p "$STUB_HOME/editions/$ed"
        cp "$REPO/editions/$ed/docker-compose.yml" "$STUB_HOME/editions/$ed/"
        SMOKING_PI_EDITION=$ed run "$CLI" traffic
        [ "$status" -eq 1 ]
        [[ "$output" == *"Pro feature; the $ed edition"* ]]
    done
    run grep -q 'traffic.py' "$DOCKER_LOG"
    [ "$status" -ne 0 ]
}

# --- connect / disconnect: one way in for every assistant ---------------------

connect_setup() {
    mkdir -p "$BATS_TEST_TMPDIR/bin5"
    cat > "$BATS_TEST_TMPDIR/bin5/docker" <<STUB
#!/bin/sh
case "\$*" in
    *"ps -q --status running mcp-server"*) echo "docker \$*" >> "\$DOCKER_LOG"; [ -z "\${STUB_MCP_RUNNING:-}" ] || echo mcp123; exit 0 ;;
    *"exec -T mcp-server python connector.py"*) echo "docker \$*" >> "\$DOCKER_LOG"; echo "CONNECTOR OUT"; exit 0 ;;
esac
exec "$BATS_TEST_TMPDIR/bin/docker" "\$@"
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin5/docker"
    export PATH="$BATS_TEST_TMPDIR/bin5:$PATH"
    export SMOKING_PI_EDITION=pro
}

@test "connect: needs the MCP server running" {
    connect_setup
    run "$CLI" connect grok
    [ "$status" -eq 1 ]
    [[ "$output" == *"The MCP server is not running"* ]]
}

@test "connect NAME: off until MCP_PUBLIC_URL is set, then pairs in the container" {
    connect_setup
    export STUB_MCP_RUNNING=1
    run "$CLI" connect grok
    [ "$status" -eq 1 ]
    [[ "$output" == *"need an HTTPS address"* ]]
    # Not a terminal: no question, the one command that does it instead.
    [[ "$output" == *"connect --tailscale"* ]]
    run grep -q 'connector.py' "$DOCKER_LOG"
    [ "$status" -ne 0 ]
    printf 'MCP_PUBLIC_URL=https://mcp.example.com\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" connect grok
    [ "$status" -eq 0 ]
    grep -q 'exec -T mcp-server python connector.py pair grok$' "$DOCKER_LOG"
}

@test "connect: no name lists what is connected and the URL" {
    connect_setup
    export STUB_MCP_RUNNING=1
    printf 'MCP_PUBLIC_URL=https://mcp.example.com/\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" connect
    [ "$status" -eq 0 ]
    [[ "$output" == *"https://mcp.example.com/mcp"* ]]
    grep -q 'connector.py list$' "$DOCKER_LOG"
}

@test "connect: a name is a plain label, never a shell word or an option" {
    connect_setup
    export STUB_MCP_RUNNING=1
    printf 'MCP_PUBLIC_URL=https://mcp.example.com\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" connect 'grok;rm -rf /'
    [ "$status" -eq 2 ]
    run "$CLI" connect --all
    [ "$status" -eq 2 ]
    run grep -q 'connector.py pair' "$DOCKER_LOG"
    [ "$status" -ne 0 ]
}

@test "connect NAME --as KIND picks the assistant's steps; a bad KIND never reaches the container" {
    connect_setup
    export STUB_MCP_RUNNING=1
    printf 'MCP_PUBLIC_URL=https://mcp.example.com\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" connect laptop --as claude-code
    [ "$status" -eq 0 ]
    grep -q 'connector.py pair laptop --as claude-code$' "$DOCKER_LOG"
    run "$CLI" connect laptop --as 'x;y'
    [ "$status" -eq 2 ]
    run "$CLI" connect laptop --as
    [ "$status" -eq 2 ]
    run "$CLI" connect laptop other
    [ "$status" -eq 2 ]
    run "$CLI" connect laptop --as --check
    [ "$status" -eq 2 ]
    run "$CLI" connect --check
    [ "$status" -eq 2 ]
    run "$CLI" connect --list grok
    [ "$status" -eq 2 ]
    run "$CLI" connect grok -h
    [ "$status" -eq 0 ]
    [[ "$output" == *"--check"* ]]
    [ "$(grep -c 'connector.py pair' "$DOCKER_LOG")" -eq 1 ]
}

@test "connect NAME --check and --list ask the container, with or without a public address" {
    connect_setup
    export STUB_MCP_RUNNING=1
    run "$CLI" connect grok --check
    [ "$status" -eq 0 ]
    grep -q 'connector.py check grok$' "$DOCKER_LOG"
    run "$CLI" connect --list
    [ "$status" -eq 0 ]
    grep -q 'connector.py assistants$' "$DOCKER_LOG"
    run grep -q 'connector.py pair' "$DOCKER_LOG"
    [ "$status" -ne 0 ]
}

@test "disconnect: revokes in the container; openclaw is not a sign-in" {
    connect_setup
    export STUB_MCP_RUNNING=1
    run "$CLI" disconnect grok
    [ "$status" -eq 0 ]
    grep -q 'connector.py revoke grok$' "$DOCKER_LOG"
    run "$CLI" disconnect openclaw
    [ "$status" -eq 1 ]
    [[ "$output" == *"local MCP token"* ]]
    run "$CLI" disconnect
    [ "$status" -ne 0 ]
}

@test "connect: Basic has no MCP server, and says so" {
    connect_setup
    SMOKING_PI_EDITION=basic run "$CLI" connect grok
    [ "$status" -eq 1 ]
    [[ "$output" == *"the basic edition does not ship it"* ]]
}

# --- connect --tailscale: the tunnel, done for the owner ----------------------

tailscale_setup() {
    connect_setup
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    export STUB_MCP_RUNNING=1 TS_LOG="$BATS_TEST_TMPDIR/ts.log" TS_STATE="$BATS_TEST_TMPDIR/ts.state"
    : > "$TS_LOG"
    mkdir -p "$BATS_TEST_TMPDIR/bin6"
    # Root, as under sudo.
    printf '#!/bin/sh\n[ "$1" = -u ] && { echo 0; exit 0; }\nexec /usr/bin/id "$@"\n' > "$BATS_TEST_TMPDIR/bin6/id"
    # Tailscale: NeedsLogin until `up` has been asked twice for status, then Running.
    cat > "$BATS_TEST_TMPDIR/bin6/tailscale" <<'STUB'
#!/bin/sh
echo "tailscale $*" >> "$TS_LOG"
case "$1" in
    status)
        n=$(cat "$TS_STATE" 2>/dev/null || echo 0)
        if [ "$n" = running ] || { grep -q '^tailscale login' "$TS_LOG" && [ "$(grep -c '^tailscale status' "$TS_LOG")" -gt 4 ]; }; then
            echo '{"BackendState":"Running","Self":{"DNSName":"pi-1.tail99.ts.net."}}'
        else
            echo '{"BackendState":"NeedsLogin","AuthURL":"https://login.tailscale.com/a/abc123"}'
        fi ;;
    login) sleep 30 ;;
    debug) [ "$2" = prefs ] && echo "{\"CorpDNS\": ${STUB_CORPDNS:-false}}" ;;
esac
exit 0
STUB
    # The check from outside: the server answers as the published name.
    cat > "$BATS_TEST_TMPDIR/bin6/curl" <<'STUB'
#!/bin/sh
echo "curl $*" >> "$TS_LOG"
echo '{"issuer":"https://pi-1.tail99.ts.net"}'
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin6/"*
    export PATH="$BATS_TEST_TMPDIR/bin6:$PATH"
}

@test "connect --tailscale: needs root" {
    connect_setup
    export STUB_MCP_RUNNING=1
    run "$CLI" connect --tailscale
    [ "$status" -eq 1 ]
    [[ "$output" == *"run it with sudo"* ]]
}

@test "connect --tailscale: signs in with the link, keeps DNS, publishes, sets the real name" {
    tailscale_setup
    run "$CLI" connect --tailscale
    [ "$status" -eq 0 ]
    [[ "$output" == *"https://login.tailscale.com/a/abc123"* ]]
    [[ "$output" == *"Checked from outside: https://pi-1.tail99.ts.net"* ]]
    grep -q '^tailscale set --accept-dns=false$' "$TS_LOG"
    # `login`, never `up`: with saved settings `up` refuses unless each is repeated.
    grep -q '^tailscale login --accept-dns=false$' "$TS_LOG"
    # ...and set again once signed in: `login` resets what it is not given.
    [ "$(grep -c '^tailscale set --accept-dns=false$' "$TS_LOG")" -ge 2 ]
    [[ "$output" == *"Tailscale keeps out of this Pi's DNS"* ]]
    grep -q '^tailscale funnel --bg --yes 127.0.0.1:8090$' "$TS_LOG"
    grep -q "^MCP_PUBLIC_URL='\?https://pi-1.tail99.ts.net'\?$" "$SMOKING_PI_ENV_FILE"
    # DNS is turned off before the sign-in, never after.
    [ "$(grep -n 'accept-dns=false$' "$TS_LOG" | head -1 | cut -d: -f2)" = "tailscale set --accept-dns=false" ]
}

@test "connect --tailscale: already signed in, it does not sign in again" {
    tailscale_setup
    echo running > "$TS_STATE"
    run "$CLI" connect --tailscale
    [ "$status" -eq 0 ]
    run grep -qE '^tailscale (up|login)' "$TS_LOG"
    [ "$status" -ne 0 ]
    grep -q '^tailscale funnel --bg --yes 127.0.0.1:8090$' "$TS_LOG"
}

@test "connect --tailscale: says so when the address does not answer as this server" {
    tailscale_setup
    echo running > "$TS_STATE"
    printf '#!/bin/sh\necho "{\\"issuer\\":\\"https://someone-else.example\\"}"\n' > "$BATS_TEST_TMPDIR/bin6/curl"
    export SMOKING_PI_TS_CHECK_TRIES=1
    run "$CLI" connect --tailscale
    [ "$status" -eq 1 ]
    [[ "$output" == *"does not answer as this server yet"* ]]
}

@test "connect --tailscale: stops before publishing if Tailscale still owns the DNS" {
    tailscale_setup
    echo running > "$TS_STATE"
    export STUB_CORPDNS=true
    run "$CLI" connect --tailscale
    [ "$status" -eq 1 ]
    [[ "$output" == *"still owns this Pi's DNS"* ]]
    run grep -q '^tailscale funnel' "$TS_LOG"
    [ "$status" -ne 0 ]
    run grep -q '^MCP_PUBLIC_URL=' "$SMOKING_PI_ENV_FILE"
    [ "$status" -ne 0 ]
}

@test "connect --tailscale --off: Funnel off and the address cleared" {
    tailscale_setup
    printf 'MCP_PUBLIC_URL=https://pi-1.tail99.ts.net\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" connect --tailscale --off
    [ "$status" -eq 0 ]
    grep -q '^tailscale funnel --https=443 off$' "$TS_LOG"
    run grep -q '^MCP_PUBLIC_URL=.\+' "$SMOKING_PI_ENV_FILE"
    [ "$status" -ne 0 ]
}

@test "connect --tailscale --off: works with the MCP server down, keeps another tunnel's address" {
    tailscale_setup
    unset STUB_MCP_RUNNING
    printf 'MCP_PUBLIC_URL=https://mcp.example.com\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" connect --tailscale --off
    [ "$status" -eq 0 ]
    [[ "$output" == *"another tunnel's: left as it is"* ]]
    grep -q '^MCP_PUBLIC_URL=https://mcp.example.com$' "$SMOKING_PI_ENV_FILE"
}

@test "connect --tailscale: not installed and no terminal, it says how and stops" {
    connect_setup
    export STUB_MCP_RUNNING=1
    mkdir -p "$BATS_TEST_TMPDIR/bin7"
    printf '#!/bin/sh\n[ "$1" = -u ] && { echo 0; exit 0; }\nexec /usr/bin/id "$@"\n' > "$BATS_TEST_TMPDIR/bin7/id"
    chmod +x "$BATS_TEST_TMPDIR/bin7/id"
    PATH="$BATS_TEST_TMPDIR/bin7:$PATH" run "$CLI" connect --tailscale < /dev/null
    [ "$status" -eq 1 ]
    [[ "$output" == *"tailscale.com/install.sh"* ]]
}

# --- watchdog ---------------------------------------------------------------
# A fake sysfs (wlan0 on brcmfmac, held by brcmfmac_cyw), a stubbed ping,
# iw, modprobe and systemctl that log, root by a stubbed `id`, and the clock
# set by SMOKING_PI_WATCHDOG_NOW.

watchdog_setup() {
    local T="$BATS_TEST_TMPDIR"
    export SMOKING_PI_WATCHDOG_STATE="$T/wd" SMOKING_PI_WATCHDOG_UNIT_DIR="$T/units"
    export SMOKING_PI_WATCHDOG_SYS_NET="$T/sys/net" SMOKING_PI_WATCHDOG_SYS_MODULE="$T/sys/module"
    export SMOKING_PI_WATCHDOG_BOOT_ID="$T/boot_id" SMOKING_PI_WATCHDOG_NOW=1000000
    mkdir -p "$T/units" "$T/sys/net/wlan0/wireless" "$T/sys/net/wlan0/statistics" "$T/sys/net/eth0/statistics" \
             "$T/sys/module/brcmfmac/holders" "$T/sys/module/brcmfmac_cyw" "$T/sys/drivers/brcmfmac"
    ln -s "$T/sys/module/brcmfmac_cyw" "$T/sys/module/brcmfmac/holders/brcmfmac_cyw"
    ln -s "$T/sys/module/brcmfmac" "$T/sys/drivers/brcmfmac/module"
    mkdir -p "$T/sys/net/wlan0/device"
    ln -s "$T/sys/drivers/brcmfmac" "$T/sys/net/wlan0/device/driver"
    echo 500 > "$T/sys/net/wlan0/statistics/rx_packets"
    echo boot-a > "$T/boot_id"
    # STUB_ROUTE: the default route ("" = none); STUB_PING: ping's status
    # (router-silent: only the router stays quiet, the Internet answers).
    export STUB_ROUTE="default via 192.168.1.1 dev wlan0 proto dhcp src 192.168.1.10 metric 600" STUB_PING=0
    cat > "$T/bin/ip" <<'STUB'
#!/bin/sh
case "$*" in
    "-4 route show default") [ -z "$STUB_ROUTE" ] || echo "$STUB_ROUTE" ;;
    "neigh show to "*) echo "$4 dev $6 lladdr aa:bb:cc:00:00:01 ${STUB_NEIGH:-FAILED}" ;;
esac
STUB
    cat > "$T/bin/ping" <<'STUB'
#!/bin/sh
echo "ping $*" >> "$DOCKER_LOG"
case "$STUB_PING:$*" in
    router-silent:*192.168.1.1) exit 1 ;;
    router-silent:*) exit 0 ;;
esac
exit "$STUB_PING"
STUB
    printf '#!/bin/sh\necho "Connected to aa:bb:cc:dd:ee:ff (on wlan0)"\n' > "$T/bin/iw"
    # Loading the driver makes a new interface, counters at zero.
    printf '#!/bin/sh\necho "modprobe $*" >> "$DOCKER_LOG"\n[ "$1" = -r ] || echo 0 > "$SMOKING_PI_WATCHDOG_SYS_NET/wlan0/statistics/rx_packets"\n' > "$T/bin/modprobe"
    printf '#!/bin/sh\necho "systemctl $*" >> "$DOCKER_LOG"\n' > "$T/bin/systemctl"
    printf '#!/bin/sh\n[ "$1" = -u ] && { echo 0; exit 0; }\nexec /usr/bin/id "$@"\n' > "$T/bin/id"
    chmod +x "$T/bin/"*
    # Seen healthy on wlan0 before: the check acts only then.
    mkdir -p "$SMOKING_PI_WATCHDOG_STATE"
    printf 'wifi_dev=wlan0\nwifi_gw=192.168.1.1\n' > "$SMOKING_PI_WATCHDOG_STATE/state"
}

wd_at() {
    # The check, N minutes after the start of the test's clock.
    SMOKING_PI_WATCHDOG_NOW=$((1000000 + $1 * 60)) run "$CLI" watchdog check "${@:2}"
}

@test "watchdog check: a wired uplink is not watched (no ping, nothing recorded)" {
    watchdog_setup
    export STUB_ROUTE="default via 192.168.1.1 dev eth0" STUB_PING=1
    wd_at 0
    [ "$status" -eq 0 ]
    if grep -q '^ping' "$DOCKER_LOG"; then false; fi
    [ ! -s "$SMOKING_PI_WATCHDOG_STATE/events.log" ]
}

@test "watchdog check: a router that answers over Wi-Fi is remembered, nothing is logged" {
    watchdog_setup
    wd_at 0
    [ "$status" -eq 0 ]
    grep -q '^ping -n -q -c 3 -W 2 -I wlan0 192.168.1.1$' "$DOCKER_LOG"
    grep -qx 'wifi_dev=wlan0' "$SMOKING_PI_WATCHDOG_STATE/state"
    grep -qx 'wifi_gw=192.168.1.1' "$SMOKING_PI_WATCHDOG_STATE/state"
    # Written again, readable by everyone: `watchdog` (status) runs without sudo.
    rm "$SMOKING_PI_WATCHDOG_STATE/state"; wd_at 1
    [ "$(stat -c %a "$SMOKING_PI_WATCHDOG_STATE/state")" = 644 ]
    [ ! -s "$SMOKING_PI_WATCHDOG_STATE/events.log" ]
}

@test "watchdog check: nothing answers on Wi-Fi -> driver reload at 10 min, reboot 5 min later" {
    watchdog_setup
    export STUB_PING=1
    wd_at 0
    [[ "$output" == *"nothing answers on wlan0, neither router 192.168.1.1 nor the Internet (associated to aa:bb:cc:dd:ee:ff); watching"* ]]
    # The router, then each address beyond it.
    grep -qx 'ping -n -q -c 2 -W 2 -I wlan0 1.1.1.1' "$DOCKER_LOG"
    grep -qx 'ping -n -q -c 2 -W 2 -I wlan0 8.8.8.8' "$DOCKER_LOG"
    wd_at 9
    if grep -q '^modprobe' "$DOCKER_LOG"; then false; fi
    wd_at 10
    [[ "$output" == *"nothing answers on wlan0 for 10 min"*"0 packets received meanwhile"*"reloading the brcmfmac driver"* ]]
    # The holder goes out with it and comes back after it.
    grep -qx 'modprobe -r brcmfmac_cyw brcmfmac' "$DOCKER_LOG"
    [ "$(grep '^modprobe' "$DOCKER_LOG" | tail -2 | tr '\n' ' ')" = "modprobe brcmfmac modprobe brcmfmac_cyw " ]
    wd_at 14
    if grep -q 'systemctl reboot' "$DOCKER_LOG"; then false; fi
    echo 7 > "$SMOKING_PI_WATCHDOG_SYS_NET/wlan0/statistics/rx_packets"
    wd_at 15
    [[ "$output" == *"still nothing answers on wlan0 5 min after the driver reload (associated to aa:bb:cc:dd:ee:ff, 7 packets received since); 15 min in all; rebooting"* ]]
    grep -qx 'systemctl reboot' "$DOCKER_LOG"
    grep -qx "last_reboot=$((1000000 + 15 * 60))" "$SMOKING_PI_WATCHDOG_STATE/state"
}

@test "watchdog check: each action is recorded in InfluxDB, for the alerter to tell" {
    watchdog_setup
    export STUB_PING=1 STUB_INFLUX_ID=infx1
    wd_at 0
    wd_at 10
    grep -q '^docker exec -i infx1 sh -c influx write --org' "$DOCKER_LOG"
    # Line protocol, area from the event's prefix, the watchdog's own clock.
    grep -Eq "^watchdog_event,area=wifi message=\"wifi: nothing answers on wlan0 for 10 min.*reloading the brcmfmac driver\" $((1000000 + 10 * 60))[0-9]{9}\$" "$DOCKER_LOG.stdin"
    grep -q -- '--precision ns' "$DOCKER_LOG"
    # One line per event: the start of the episode and the reload.
    grep -c '^watchdog_event' "$DOCKER_LOG.stdin" | grep -qx 2
}

@test "watchdog check: the reboot is recorded, and a failing record costs nothing" {
    watchdog_setup
    export STUB_PING=1 STUB_INFLUX_ID=infx1
    # The database write fails: the check says so and still reboots.
    sed -i 's|^    "exec -i "\*) cat >> "\$DOCKER_LOG.stdin" ;;|    "exec -i "*) cat >> "$DOCKER_LOG.stdin"; exit 1 ;;|' "$BATS_TEST_TMPDIR/bin/docker"
    wd_at 0
    wd_at 10
    wd_at 15
    [[ "$output" == *"could not record the event in InfluxDB"* ]]
    grep -qx 'systemctl reboot' "$DOCKER_LOG"
    grep -q 'rebooting" ' "$DOCKER_LOG.stdin"
}

@test "watchdog check --dry-run records nothing in InfluxDB" {
    watchdog_setup
    export STUB_PING=1 STUB_INFLUX_ID=infx1
    wd_at 0 --dry-run
    wd_at 10 --dry-run
    if grep -q '^docker exec -i' "$DOCKER_LOG"; then false; fi
}

@test "watchdog check: no InfluxDB container, no record, the check still acts" {
    watchdog_setup
    export STUB_PING=1
    wd_at 0
    wd_at 10
    [ "$status" -eq 0 ]
    grep -qx 'modprobe -r brcmfmac_cyw brcmfmac' "$DOCKER_LOG"
    if grep -q '^docker exec -i' "$DOCKER_LOG"; then false; fi
}

@test "watchdog check: never reboots twice within 6 h, and says so once per episode" {
    watchdog_setup
    export STUB_PING=1
    printf 'last_reboot=%s\n' $((1000000 - 3600)) >> "$SMOKING_PI_WATCHDOG_STATE/state"
    wd_at 0; wd_at 10; wd_at 15
    [[ "$output" == *"not rebooting: this watchdog rebooted 75 min ago, at most once every 6 h"* ]]
    wd_at 16
    [ -z "$output" ]
    if grep -q 'systemctl reboot' "$DOCKER_LOG"; then false; fi
}

@test "watchdog check --no-reboot: reloads the driver, never reboots" {
    watchdog_setup
    export STUB_PING=1
    wd_at 0 --no-reboot; wd_at 10 --no-reboot; wd_at 15 --no-reboot
    [[ "$output" == *"not rebooting (installed with --no-reboot)"* ]]
    grep -q '^modprobe -r' "$DOCKER_LOG"
    if grep -q 'systemctl reboot' "$DOCKER_LOG"; then false; fi
}

@test "watchdog check --dry-run: says what it would do, records and does nothing" {
    watchdog_setup
    export STUB_PING=1
    # An episode 10 minutes old, in this boot.
    printf 'wifi_since=%s\nwifi_boot=boot-a\n' $((1000000 - 600)) >> "$SMOKING_PI_WATCHDOG_STATE/state"
    cp "$SMOKING_PI_WATCHDOG_STATE/state" "$BATS_TEST_TMPDIR/before"
    wd_at 0 --dry-run
    [[ "$output" == *"would reload the brcmfmac driver (dry run)"* ]]
    cmp "$BATS_TEST_TMPDIR/before" "$SMOKING_PI_WATCHDOG_STATE/state"
    [ ! -e "$SMOKING_PI_WATCHDOG_STATE/events.log" ]
    # The real timer still reloads at its next look.
    wd_at 1
    grep -q '^modprobe -r' "$DOCKER_LOG"
    : > "$DOCKER_LOG"
    wd_at 6 --dry-run
    [[ "$output" == *"would reboot (dry run)"* ]]
    if grep -q '^modprobe\|systemctl reboot' "$DOCKER_LOG"; then false; fi
    grep -q '^wifi_reload_at=' "$SMOKING_PI_WATCHDOG_STATE/state"
}

@test "watchdog check: reaching the network again ends the episode, and is logged" {
    watchdog_setup
    export STUB_PING=1
    wd_at 0; wd_at 10
    export STUB_PING=0
    wd_at 12
    [[ "$output" == *"wlan0 reaches the network again after 12 min"* ]]
    if grep -q '^wifi_since=' "$SMOKING_PI_WATCHDOG_STATE/state"; then false; fi
    export STUB_PING=1
    wd_at 13
    [[ "$output" == *"watching"* ]]
}

@test "watchdog check: after a boot the clock starts again (no reboot right after one)" {
    watchdog_setup
    export STUB_PING=1
    wd_at 0; wd_at 10
    echo boot-b > "$SMOKING_PI_WATCHDOG_BOOT_ID"
    wd_at 15
    [[ "$output" == *"watching"* ]]
    if grep -q 'systemctl reboot' "$DOCKER_LOG"; then false; fi
}

@test "watchdog check: no default route counts only on a host seen healthy on Wi-Fi" {
    watchdog_setup
    rm "$SMOKING_PI_WATCHDOG_STATE/state"
    export STUB_ROUTE="" STUB_PING=1
    wd_at 0
    [ -z "$output" ]
    if grep -q '^ping' "$DOCKER_LOG"; then false; fi
    printf 'wifi_dev=wlan0\nwifi_gw=192.168.1.1\n' > "$SMOKING_PI_WATCHDOG_STATE/state"
    wd_at 1
    [[ "$output" == *"nothing answers on wlan0, neither router 192.168.1.1"* ]]
}

@test "watchdog check: Wi-Fi that never worked here starts no episode (no reboot loop over it)" {
    watchdog_setup
    rm "$SMOKING_PI_WATCHDOG_STATE/state"
    export STUB_PING=1
    wd_at 0; wd_at 10; wd_at 15
    [ -z "$output" ]
    [ ! -s "$SMOKING_PI_WATCHDOG_STATE/events.log" ]
    if grep -q '^modprobe\|systemctl reboot' "$DOCKER_LOG"; then false; fi
}

@test "watchdog check: a router that ignores ping while the Internet answers is healthy" {
    watchdog_setup
    export STUB_PING=router-silent
    wd_at 0; wd_at 10; wd_at 15
    [ -z "$output" ]
    grep -q 'ping .* 1.1.1.1$' "$DOCKER_LOG"
    if grep -q '^wifi_since=' "$SMOKING_PI_WATCHDOG_STATE/state"; then false; fi
    if grep -q '^modprobe\|systemctl reboot' "$DOCKER_LOG"; then false; fi
}

smokeping_stub() {
    # The smokeping container: STUB_SP_STARTED (ISO time) and what
    # `s6-svstat -o up,wantedup,updownfor` answers (STUB_SP_UP, e.g.
    # "true true 1800"; "nostat" = no s6-svstat at all).
    sed -i 's|^case "\$\*" in|case "$*" in\
    *"label=com.docker.compose.service=smokeping"*) echo abc123 ;;\
    "inspect -f {{.State.StartedAt}} abc123") echo "$STUB_SP_STARTED" ;;\
    "exec abc123 s6-svstat"*) case "$STUB_SP_UP" in nostat) echo "exec: s6-svstat: not found" >\&2; exit 127 ;; unsup) echo "s6-svstat: fatal: unable to read status for /run/service/svc-smokeping: s6-supervise not running" >\&2; exit 1 ;; esac; echo "$STUB_SP_UP" ;;|' \
        "$BATS_TEST_TMPDIR/bin/docker"
    export STUB_ROUTE="default via 192.168.1.1 dev eth0"
    # The clock's zero, as Docker prints it.
    export STUB_SP_STARTED="$(date -u -d @1000000 +%Y-%m-%dT%H:%M:%S.123456789Z)"
}

@test "watchdog check: SmokePing not running 5 min after its container started -> restarted" {
    watchdog_setup; smokeping_stub
    export STUB_SP_UP="false true 400"
    wd_at 4
    if grep -q 'restart smokeping' "$DOCKER_LOG"; then false; fi
    # Down on one look is not enough (an NTP step can age a container once).
    wd_at 6
    if grep -q 'restart smokeping' "$DOCKER_LOG"; then false; fi
    wd_at 7
    [[ "$output" == *"svc-smokeping is not running 7 min after the container started; restarting it"* ]]
    grep -q '^docker compose .* restart smokeping$' "$DOCKER_LOG"
    grep -q "label=com.docker.compose.project.working_dir=$STUB_HOME/editions/pro" "$DOCKER_LOG"
}

@test "watchdog check: SmokePing running is left alone; a supervisor that never started is down" {
    watchdog_setup; smokeping_stub
    export STUB_SP_UP="true true 1800"
    wd_at 30
    if grep -q 'restart smokeping' "$DOCKER_LOG"; then false; fi
    export STUB_SP_UP=unsup
    wd_at 31; wd_at 32
    grep -q 'restart smokeping$' "$DOCKER_LOG"
}

@test "watchdog check: SmokePing restarts stop after 3 in 6 h; an unknown image is only noted" {
    watchdog_setup; smokeping_stub
    export STUB_SP_UP="false true 400"
    mkdir -p "$SMOKING_PI_WATCHDOG_STATE"
    printf 'smokeping_restarts=%s,%s,%s\n' 999000 999500 999900 > "$SMOKING_PI_WATCHDOG_STATE/state"
    wd_at 10; wd_at 11
    [[ "$output" == *"not restarting, already restarted 3 times in 6 h"* ]]
    wd_at 12
    [ -z "$output" ]
    if grep -q 'restart smokeping' "$DOCKER_LOG"; then false; fi
    # Restarts older than 6 h no longer count.
    wd_at 420; wd_at 421
    grep -q 'restart smokeping$' "$DOCKER_LOG"
    : > "$DOCKER_LOG"; rm -f "$SMOKING_PI_WATCHDOG_STATE/state"
    export STUB_SP_UP=nostat
    wd_at 10
    [[ "$output" == *"cannot read svc-smokeping's state"* ]]
    wd_at 11
    [ -z "$output" ]
    if grep -q 'restart smokeping' "$DOCKER_LOG"; then false; fi
}

@test "watchdog check: a SmokePing that keeps restarting is reported once, never restarted" {
    watchdog_setup; smokeping_stub
    # s6 restarts it every second or two: up or down, always a second ago.
    export STUB_SP_UP="true true 1"
    wd_at 10
    [ -z "$output" ]
    export STUB_SP_UP="false true 0"
    wd_at 11
    [[ "$output" == *"svc-smokeping keeps restarting 11 min after the container started"*"not restarting (smoking-pi logs smokeping)"* ]]
    wd_at 12; wd_at 13
    [ -z "$output" ]
    [ "$(grep -c 'keeps restarting' "$SMOKING_PI_WATCHDOG_STATE/events.log")" = 1 ]
    if grep -q 'restart smokeping' "$DOCKER_LOG"; then false; fi
    # A reload makes one short up time: one look is not a loop.
    rm -f "$SMOKING_PI_WATCHDOG_STATE/state"
    export STUB_SP_UP="true true 3"
    wd_at 20
    export STUB_SP_UP="true true 63"
    wd_at 21
    [ -z "$output" ]
    if grep -q 'smokeping_flap=' "$SMOKING_PI_WATCHDOG_STATE/state"; then false; fi
}

@test "watchdog check: a second loop in the same container is reported again; looks under 50 s apart are one" {
    watchdog_setup; smokeping_stub
    export STUB_SP_UP="false true 0"
    wd_at 10; wd_at 11
    [[ "$output" == *"keeps restarting"* ]]
    # Fixed: running again ends the loop.
    export STUB_SP_UP="true true 300"
    wd_at 20
    if grep -q 'smokeping_flap' "$SMOKING_PI_WATCHDOG_STATE/state"; then false; fi
    # Broken again, same container: two looks 30 s apart are not enough.
    export STUB_SP_UP="true true 1"
    SMOKING_PI_WATCHDOG_NOW=$((1000000 + 30 * 60)) run "$CLI" watchdog check
    SMOKING_PI_WATCHDOG_NOW=$((1000000 + 30 * 60 + 30)) run "$CLI" watchdog check
    [ -z "$output" ]
    wd_at 31
    [[ "$output" == *"keeps restarting 31 min"* ]]
    [ "$(grep -c 'keeps restarting' "$SMOKING_PI_WATCHDOG_STATE/events.log")" = 2 ]
}

@test "watchdog check: a malformed s6-svstat line is unknown, never a restart" {
    watchdog_setup; smokeping_stub
    export STUB_SP_UP="true true abc"
    wd_at 10
    [[ "$output" == *"cannot read svc-smokeping's state"* ]]
    wd_at 11
    if grep -q 'restart smokeping' "$DOCKER_LOG"; then false; fi
}

@test "watchdog check --dry-run: a SmokePing that keeps restarting is said at once, nothing recorded" {
    watchdog_setup; smokeping_stub
    export STUB_SP_UP="false true 0"
    wd_at 10 --dry-run
    [[ "$output" == *"keeps restarting"* ]]
    if grep -q 'smokeping_flap' "$SMOKING_PI_WATCHDOG_STATE/state"; then false; fi
    [ ! -e "$SMOKING_PI_WATCHDOG_STATE/events.log" ]
}

@test "watchdog check: SmokePing down for long while s6 wants it up is down, not a loop" {
    watchdog_setup; smokeping_stub
    export STUB_SP_UP="false true 400"
    wd_at 10; wd_at 11
    grep -q 'restart smokeping$' "$DOCKER_LOG"
    if grep -q 'keeps restarting' "$SMOKING_PI_WATCHDOG_STATE/events.log"; then false; fi
}

@test "watchdog enable writes a timer and its service; --no-reboot is in ExecStart; disable removes both" {
    watchdog_setup
    run "$CLI" watchdog enable --no-reboot
    [ "$status" -eq 0 ]
    grep -qx "ExecStart=$REPO/cli/smoking-pi watchdog check --no-reboot" "$SMOKING_PI_WATCHDOG_UNIT_DIR/smoking-pi-watchdog.service"
    grep -qx "Environment=SMOKING_PI_HOME=$STUB_HOME" "$SMOKING_PI_WATCHDOG_UNIT_DIR/smoking-pi-watchdog.service"
    grep -qx "Environment=SMOKING_PI_EDITION=pro" "$SMOKING_PI_WATCHDOG_UNIT_DIR/smoking-pi-watchdog.service"
    grep -qx 'OnUnitActiveSec=1min' "$SMOKING_PI_WATCHDOG_UNIT_DIR/smoking-pi-watchdog.timer"
    grep -qx 'systemctl enable --now smoking-pi-watchdog.timer' "$DOCKER_LOG"
    run "$CLI" watchdog disable
    [ "$status" -eq 0 ]
    [ ! -e "$SMOKING_PI_WATCHDOG_UNIT_DIR/smoking-pi-watchdog.timer" ]
    [ ! -e "$SMOKING_PI_WATCHDOG_UNIT_DIR/smoking-pi-watchdog.service" ]
    grep -q 'watchdog disabled' "$SMOKING_PI_WATCHDOG_STATE/events.log"
}

@test "watchdog enable, packaged: runs /usr/bin/smoking-pi and pins no edition" {
    watchdog_setup
    export SMOKING_PI_PACKAGED=1 SMOKING_PI_VERSION=9.9.9
    run "$CLI" watchdog enable
    [ "$status" -eq 0 ]
    grep -qx 'ExecStart=/usr/bin/smoking-pi watchdog check' "$SMOKING_PI_WATCHDOG_UNIT_DIR/smoking-pi-watchdog.service"
    if grep -q 'SMOKING_PI_EDITION' "$SMOKING_PI_WATCHDOG_UNIT_DIR/smoking-pi-watchdog.service"; then false; fi
}

@test "watchdog: enable and check need root; status does not, and says how to turn it on" {
    watchdog_setup
    rm "$BATS_TEST_TMPDIR/bin/id"
    run "$CLI" watchdog enable
    [ "$status" -eq 1 ]
    [[ "$output" == *"run it with sudo"* ]]
    run "$CLI" watchdog check
    [ "$status" -eq 1 ]
    run "$CLI" watchdog
    [ "$status" -eq 0 ]
    [[ "$output" == *"Watchdog: no"* ]]
    [[ "$output" == *"smoking-pi watchdog enable"* ]]
    run "$CLI" watchdog --help
    [ "$status" -eq 0 ]
    [[ "$output" == *"hung Wi-Fi radio"* ]]
}

@test "watchdog check: after the reload, an interface that is gone (no route) still leads to the reboot" {
    watchdog_setup
    export STUB_PING=1
    wd_at 0; wd_at 10
    grep -q '^modprobe -r' "$DOCKER_LOG"
    # The driver did not come back: no wlan0, no route.
    rm -rf "$SMOKING_PI_WATCHDOG_SYS_NET/wlan0"
    export STUB_ROUTE=""
    wd_at 15
    [[ "$output" == *"still nothing answers on wlan0"*"the interface is gone"*"rebooting"* ]]
    grep -qx 'systemctl reboot' "$DOCKER_LOG"
}

@test "watchdog check: after the reload, an interface back under another name still leads to the reboot" {
    watchdog_setup
    export STUB_PING=1
    wd_at 0; wd_at 10
    mv "$SMOKING_PI_WATCHDOG_SYS_NET/wlan0" "$SMOKING_PI_WATCHDOG_SYS_NET/wlan1"
    export STUB_ROUTE="default via 192.168.1.1 dev wlan1"
    wd_at 15
    [[ "$output" == *"still nothing answers on wlan1"*"rebooting"* ]]
    grep -qx 'systemctl reboot' "$DOCKER_LOG"
}

@test "watchdog check: a reload that fails is recorded first, so the reboot still comes" {
    watchdog_setup
    export STUB_PING=1
    printf '#!/bin/sh\necho "modprobe $*" >> "$DOCKER_LOG"\nexit 1\n' > "$BATS_TEST_TMPDIR/bin/modprobe"
    wd_at 0; wd_at 10
    [[ "$output" == *"reloading brcmfmac failed"* ]]
    wd_at 11
    [ "$(grep -c '^modprobe -r' "$DOCKER_LOG")" = 1 ]
    wd_at 15
    grep -qx 'systemctl reboot' "$DOCKER_LOG"
}

@test "watchdog check: a router that ignores ping but resolves on the link, Internet down: the radio works" {
    watchdog_setup
    export STUB_PING=1 STUB_NEIGH=REACHABLE
    wd_at 0; wd_at 10; wd_at 15
    [ -z "$output" ]
    grep -q '^ping .* 8.8.8.8$' "$DOCKER_LOG"
    if grep -q '^modprobe\|systemctl reboot' "$DOCKER_LOG"; then false; fi
}

@test "watchdog check: a damaged state file reads as nothing known, not as an old episode" {
    watchdog_setup
    export STUB_PING=1
    printf 'wifi_since=abc\nwifi_boot=boot-a\nlast_reboot=xyz\n' >> "$SMOKING_PI_WATCHDOG_STATE/state"
    wd_at 0
    [[ "$output" == *"watching"* ]]
    if grep -q '^modprobe' "$DOCKER_LOG"; then false; fi
}

@test "watchdog check: a healthy link does not rewrite the state file every minute" {
    watchdog_setup
    wd_at 0
    touch -d '2020-01-01' "$SMOKING_PI_WATCHDOG_STATE/state"
    wd_at 1
    [ "$(stat -c %Y "$SMOKING_PI_WATCHDOG_STATE/state")" = "$(date -d 2020-01-01 +%s)" ]
}

@test "watchdog check: SmokePing is not restarted while another command holds the stack" {
    command -v flock >/dev/null || skip "no flock"
    watchdog_setup; smokeping_stub
    export STUB_SP_UP="false true 400"
    wd_at 6
    exec 8<"$STUB_HOME/editions/pro"; flock 8
    wd_at 7
    flock -u 8; exec 8<&-
    if grep -q 'restart smokeping' "$DOCKER_LOG"; then false; fi
    wd_at 8
    grep -q 'restart smokeping$' "$DOCKER_LOG"
}

@test "watchdog: status after enable says yes; options only where they mean something" {
    watchdog_setup
    printf '#!/bin/sh\necho "systemctl $*" >> "$DOCKER_LOG"\n' > "$BATS_TEST_TMPDIR/bin/systemctl"
    run "$CLI" watchdog enable
    [ "$status" -eq 0 ]
    [[ "$output" == *"Watchdog: yes"* ]]
    [[ "$output" == *"reboot 5 min later (at most every 6 h)"* ]]
    grep -qx 'TimeoutStartSec=300' "$SMOKING_PI_WATCHDOG_UNIT_DIR/smoking-pi-watchdog.service"
    run "$CLI" watchdog enable --dry-run
    [ "$status" -eq 2 ]
    run "$CLI" watchdog status --no-reboot
    [ "$status" -eq 2 ]
}

@test "backup dumps postgres even when Compose fails on a pipe the reader closed (pipefail)" {
    # Compose lists postgres first and keeps writing; a reader that leaves
    # at the first match makes its next write fail. That turned has_service
    # into "no" one time in five, and backup skipped the dump in silence.
    sed -i 's|^case "\$\*" in|case "$*" in\
    *"config --services"*\|*"ps --status running --services"*) printf "postgres\\n"; command -p sleep 0.3; printf "grafana\\nsmokeping\\n" \|\| exit 255; exit 0 ;;|' \
        "$BATS_TEST_TMPDIR/bin/docker"
    run "$CLI" backup "$BATS_TEST_TMPDIR/bk"
    [ "$status" -eq 0 ]
    [ -f "$BATS_TEST_TMPDIR/bk/postgres.sql" ]
    grep -q 'pg_dumpall' "$DOCKER_LOG"
}

@test "backup's running check reads the whole list too (only 'ps --status running' fails on a closed pipe)" {
    sed -i 's|^case "\$\*" in|case "$*" in\
    *"ps --status running --services"*) printf "postgres\\n"; command -p sleep 0.3; printf "grafana\\n" \|\| exit 255; exit 0 ;;|' \
        "$BATS_TEST_TMPDIR/bin/docker"
    run "$CLI" backup "$BATS_TEST_TMPDIR/bk"
    [ "$status" -eq 0 ]
    [ -f "$BATS_TEST_TMPDIR/bk/postgres.sql" ]
}

# --- fleet: the installation's identity and place in a Fleet ------------------

FLEET_ID_RE='^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'

@test "fleet status creates the node id once, keeps it, and says what it is" {
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"Created this installation's Fleet node id"* ]]
    id="$(sed -n 's/^FLEET_NODE_ID=//p' "$SMOKING_PI_ENV_FILE")"
    [[ "$id" =~ $FLEET_ID_RE ]]
    [[ "$output" == *"node id:    $id"* ]]
    [[ "$output" == *"node name:  node-${id:0:8}"* ]]
    [[ "$output" == *"site:       default"* ]]
    [[ "$output" == *"role:       none (Fleet is off: smoking-pi enable fleet)"* ]]
    [[ "$output" == *"leads:      none set"* ]]
    [[ "$output" == *"Join a fleet: smoking-pi fleet join"* ]]
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" != *"Created"* ]]
    [ "$(grep -c '^FLEET_NODE_ID=' "$SMOKING_PI_ENV_FILE")" -eq 1 ]
    grep -qx "FLEET_NODE_ID=$id" "$SMOKING_PI_ENV_FILE"
    # Reading it starts nothing.
    if compose_calls | grep -q ' up '; then false; fi
}

@test "fleet status --json: names, role, leads and the agent's own state" {
    id=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b
    printf 'COMPOSE_PROFILES=influxdb,fleet,fleet-lead\nFLEET_NODE_ID=%s\nFLEET_NODE_NAME='"'"'Kitchen Pi'"'"'\nFLEET_SITE_NAME=Home\nFLEET_LEAD_URLS=https://a.example:8443,https://b.example\nFLEET_LEAD_MODE=dedicated\n' "$id" > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_AGENT='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001"}'
    run bash -c "'$CLI' fleet status --json 2>/dev/null"
    [ "$status" -eq 0 ]
    echo "$output" | python3 -c '
import json, sys
d = json.load(sys.stdin)
assert d["node_id"] == "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b", d
assert d["node_name"] == "Kitchen Pi" and d["site_name"] == "Home", d
assert d["role"] == "node+lead" and d["lead_mode"] == "dedicated", d
assert d["lead_urls"] == ["https://a.example:8443", "https://b.example"], d
assert d["agent"] == "enrolled" and d["enrolled"] is True, d
assert d["fleet_id"] == "0b1e2f3a-0000-4000-8000-000000000001", d
'
    compose_calls | grep -q 'exec -T fleet-agent python -m fleet.status'
}

@test "fleet status: an agent that is on but not running is not known, not 'no'" {
    printf 'COMPOSE_PROFILES=influxdb,fleet\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"role:       node (the fleet agent is on)"* ]]
    [[ "$output" == *"enrolled:   not known (the fleet agent is not running: smoking-pi up)"* ]]
    export STUB_FLEET_AGENT='{"state": "not_enrolled", "enrolled": false}'
    run "$CLI" fleet status
    [[ "$output" == *"enrolled:   no"* ]]
    [[ "$output" == *"agent:      not_enrolled"* ]]
}

@test "fleet status: a corrupt or mismatched enrollment is not 'no'" {
    printf 'COMPOSE_PROFILES=influxdb,fleet\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_AGENT='{"state": "identity_mismatch", "enrolled": false}'
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"enrolled:   not as this node"* ]]
    export STUB_FLEET_AGENT='{"state": "state_corrupt", "enrolled": false}'
    run bash -c "'$CLI' fleet status --json 2>/dev/null"
    echo "$output" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["enrolled"] is None and d["agent"] == "state_corrupt", d'
}

@test "fleet status never replaces a node id that is there, even a malformed one" {
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_NODE_ID=not-a-uuid\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet status
    [ "$status" -eq 1 ]
    [[ "$output" == *"is not a node id"* ]]
    grep -qx 'FLEET_NODE_ID=not-a-uuid' "$SMOKING_PI_ENV_FILE"
    # Matched whole: a valid id with something after it is not one.
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4bX\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet status
    [ "$status" -eq 1 ]
}

@test "fleet: Pro only, every subcommand known, help reads nothing" {
    run "$CLI" fleet promote
    [ "$status" -eq 2 ]
    [[ "$output" == *"unknown fleet command: promote (one of: status, join, leave, init, token, nodes, label, revoke, delete-data, dead-letters, ca, lead, doc-images)"* ]]
    run "$CLI" fleet
    [ "$status" -eq 0 ]
    [[ "$output" == *"fleet status [--json]"* ]]
    chmod 000 "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet --help
    [ "$status" -eq 0 ]
    [[ "$output" == *"fleet status [--json]"* ]]
    chmod 600 "$SMOKING_PI_ENV_FILE"
    cp "$REPO/editions/basic/docker-compose.yml" "$STUB_HOME/editions/basic/"
    SMOKING_PI_EDITION=basic run "$CLI" fleet status
    [ "$status" -eq 2 ]
    [[ "$output" == *"Fleet is part of the Pro edition"* ]]
    if grep -q '^FLEET_NODE_ID=' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "fleet join: the join string from stdin to the container, never an argument; leads recorded, agent on" {
    printf 'COMPOSE_PROFILES=influxdb,mcp\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    # As an argument it would show in `ps` and the shell's history: refused.
    run "$CLI" fleet join spfleet1_SECRETTOKENxyz
    [ "$status" -eq 2 ]
    [[ "$output" == *"Not as an argument"* ]]
    if grep -q 'fleet.join' "$DOCKER_LOG"; then false; fi
    export STUB_FLEET_RESULT='{"joined": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "site_id": "5e1e0000-0000-4000-8000-0000000000a1", "node_id": "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b", "lead_urls": ["https://a.example:8443", "https://b.example"], "lead_in_use": "https://a.example:8443", "not_after": "2027-02-25T12:00:00Z", "store_received": false}'
    run bash -c "printf 'spfleet1_SECRETTOKENxyz\n' | '$CLI' fleet join"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Joined fleet 0b1e2f3a-0000-4000-8000-000000000001"* ]]
    [[ "$output" == *"valid until 2027-02-25T12:00:00Z"* ]]
    # It reached the container on stdin, and nowhere else.
    grep -qx 'spfleet1_SECRETTOKENxyz' "$DOCKER_LOG.fleet-stdin"
    compose_calls | grep -q 'run --rm --no-deps -T fleet-agent python -m fleet.join'
    if grep -q SECRETTOKEN "$DOCKER_LOG" "$DOCKER_LOG.env" "$SMOKING_PI_ENV_FILE"; then false; fi
    [[ "$output" != *SECRETTOKEN* ]]
    grep -qx 'FLEET_LEAD_URLS=https://a.example:8443,https://b.example' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp,fleet' "$SMOKING_PI_ENV_FILE"
    compose_calls | grep -q 'up -d --remove-orphans'
}

@test "fleet join: a refused join changes nothing on the host" {
    printf 'COMPOSE_PROFILES=influxdb,mcp\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.before"
    export STUB_FLEET_RESULT='{"joined": false, "code": "token_invalid"}' STUB_FLEET_RC=1
    run bash -c "printf 'spfleet1_abc\n' | '$CLI' fleet join"
    [ "$status" -eq 1 ]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.before"
    if compose_calls | grep -q ' up '; then false; fi
    # Not a join string at all: the container is never started.
    : > "$DOCKER_LOG"
    run bash -c "printf 'hello\n' | '$CLI' fleet join"
    [ "$status" -eq 2 ]
    [[ "$output" == *"not a join string"* ]]
    run bash -c "'$CLI' fleet join < /dev/null"
    [ "$status" -eq 2 ]
    if grep -q 'fleet.join' "$DOCKER_LOG"; then false; fi
}

@test "fleet leave: agent stopped first, then the leave, then off; FLEET_LEAD_URLS cleared, no volume touched" {
    printf 'COMPOSE_PROFILES=influxdb,mcp,fleet\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://a.example\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_RESULT='{"left": true, "told_lead": true}'
    run "$CLI" fleet leave
    [ "$status" -eq 0 ]
    [[ "$output" == *"standalone again"* ]]
    stop_line="$(grep -n 'stop fleet-agent' "$DOCKER_LOG" | head -1 | cut -d: -f1)"
    run_line="$(grep -n 'python -m fleet.leave' "$DOCKER_LOG" | head -1 | cut -d: -f1)"
    [ -n "$stop_line" ] && [ "$stop_line" -lt "$run_line" ]
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_URLS=' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b' "$SMOKING_PI_ENV_FILE"
    if grep -Eq 'volume rm|down -v|--volumes' "$DOCKER_LOG"; then false; fi
}

@test "fleet leave: refused when no lead answers, and the agent goes back to work; --force is passed on" {
    printf 'COMPOSE_PROFILES=influxdb,fleet\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://a.example\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_RESULT='{"left": false, "told_lead": false}' STUB_FLEET_RC=1
    run "$CLI" fleet leave
    [ "$status" -eq 1 ]
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_URLS=https://a.example' "$SMOKING_PI_ENV_FILE"
    compose_calls | grep -q 'up -d fleet-agent'
    export STUB_FLEET_RESULT='{"left": true, "told_lead": false}' STUB_FLEET_RC=0
    run "$CLI" fleet leave --force
    [ "$status" -eq 0 ]
    compose_calls | grep -q 'python -m fleet.leave --force'
    # A host that is also the lead keeps its lead list.
    printf 'COMPOSE_PROFILES=influxdb,fleet,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://a.example\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet leave
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_URLS=https://a.example' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet-lead' "$SMOKING_PI_ENV_FILE"
}

@test "fleet leave: the running agent empties the queue first, bounded; what it saw is passed on" {
    printf 'COMPOSE_PROFILES=influxdb,fleet\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://a.example\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_AGENT_ID=abc STUB_FLEET_DRAIN='{"drained": true, "remaining_bytes": 0, "replication": true}'
    export STUB_FLEET_RESULT='{"left": true, "told_lead": true}'
    run "$CLI" fleet leave --wait 60
    [ "$status" -eq 0 ]
    [[ "$output" == *"still to send"* ]]
    drain_line="$(grep -n 'python -m fleet.drain --timeout 60' "$DOCKER_LOG" | head -1 | cut -d: -f1)"
    stop_line="$(grep -n 'stop fleet-agent' "$DOCKER_LOG" | head -1 | cut -d: -f1)"
    [ -n "$drain_line" ] && [ "$drain_line" -lt "$stop_line" ]
    compose_calls | grep -q 'python -m fleet.leave --drained'
    # The wait ran out: the leave is told what is left, and refuses.
    printf 'COMPOSE_PROFILES=influxdb,fleet\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://a.example\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_DRAIN='{"drained": false, "remaining_bytes": 4096, "replication": true}' STUB_FLEET_DRAIN_RC=1
    export STUB_FLEET_RESULT='{"left": false, "told_lead": false}' STUB_FLEET_RC=1
    run "$CLI" fleet leave
    [ "$status" -eq 1 ]
    [[ "$output" == *"did not empty in 900 s"* ]]
    compose_calls | grep -q 'python -m fleet.leave --remaining 4096'
    compose_calls | grep -q 'up -d fleet-agent'
    # --force does not wait.
    : > "$DOCKER_LOG"
    export STUB_FLEET_RESULT='{"left": true, "told_lead": true}' STUB_FLEET_RC=0
    run "$CLI" fleet leave --force
    [ "$status" -eq 0 ]
    if grep -q 'fleet.drain' "$DOCKER_LOG"; then false; fi
    run "$CLI" fleet leave --wait soon
    [ "$status" -eq 2 ]
}

@test "fleet status says when nothing reaches the lead, on the probe and on the lead" {
    printf 'COMPOSE_PROFILES=influxdb,fleet\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://a.example\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_AGENT='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "ok", "data": {"capable": true, "store_id": "a5e1e000-0000-4000-8000-0000000000b1", "store_url": "https://a.example/fleet/store", "bucket_name": "node-x", "applied": true, "applied_at": "2026-11-30T21:48:50Z", "local": false, "replication": {"remaining_bytes": 712105, "max_queue_bytes": 268435456, "latest_response_code": 0, "latest_error": "Post: EOF", "queue_full": false, "stalled_since": "2026-11-30T21:20:00Z", "as_of": "2026-12-01T00:20:00Z"}, "forwarder": {"saturated": 9, "last_saturated_at": "2026-12-01T00:19:00Z"}}}'
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"STALLED:    nothing has reached the lead since 2026-11-30T21:20:00Z, while 695.4 KiB wait here: the lead answers this node's reports, but the queue does not move"* ]]
    [[ "$output" == *"saturated:  9 connection(s) from this node's InfluxDB closed unanswered (too many open at once), last at 2026-12-01T00:19:00Z"* ]]
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_LEAD='{"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead": {"fleet_name": "Home", "nodes": {"active": 1}, "store": {"state": "ready", "retention_days": 0, "directory": {"state": "ok", "no_new_data": [{"node_id": "971408b3", "node_name": "Staging", "newest_point": 1796246100}]}}}}'
    run "$CLI" fleet status
    [[ "$output" == *"no data:    Staging reports in, but nothing new from it here since 2026-12-02T21:15:00Z; this lead cannot tell why"* ]]
}

@test "fleet status: the store line names the lead's address the writes go through" {
    # A lead with two addresses; the probe reaches only the second (the
    # first, the one the lead gave, is on a network this site does not
    # reach). Replication works: the line says so, never a fault.
    printf 'COMPOSE_PROFILES=influxdb,fleet\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://a.example,https://b.example\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_AGENT='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "ok", "data": {"capable": true, "store_id": "a5e1e000-0000-4000-8000-0000000000b1", "store_url": "https://a.example/fleet/store", "bucket_name": "node-x", "applied": true, "applied_at": "2026-12-05T10:00:00Z", "local": false, "forwarder": {"last_store": "https://b.example/fleet/store", "last_at": "2026-12-05T10:05:00Z", "last_accepted_at": "2026-12-05T10:05:00Z", "store_answered_at": {"https://b.example/fleet/store": "2026-12-05T10:05:00Z"}}}}'
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"store:      https://b.example/fleet/store (bucket node-x), replicating since 2026-12-05T10:00:00Z: replication works through this address of the lead. The address the lead gave, https://a.example/fleet/store, has not answered from this node since the agent started; nothing to fix if it is on a network this site does not reach"* ]]
    [[ "$output" != *"did not answer the last write"* ]]
    [[ "$output" != *"NOT REACHING"* ]]
    [[ "$output" != *"did not get through"* ]]
    # The address the lead gave answered before and stopped: told apart.
    export STUB_FLEET_AGENT='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "ok", "data": {"capable": true, "store_id": "a5e1e000-0000-4000-8000-0000000000b1", "store_url": "https://a.example/fleet/store", "bucket_name": "node-x", "applied": true, "applied_at": "2026-12-05T10:00:00Z", "local": false, "forwarder": {"last_store": "https://b.example/fleet/store", "last_at": "2026-12-05T10:05:00Z", "last_accepted_at": "2026-12-05T10:05:00Z", "store_answered_at": {"https://a.example/fleet/store": "2026-12-05T10:01:00Z", "https://b.example/fleet/store": "2026-12-05T10:05:00Z"}}}}'
    run "$CLI" fleet status
    [[ "$output" == *"replication works through this address of the lead. The address the lead gave, https://a.example/fleet/store, answered until 2026-12-05T10:01:00Z and not since; the writes take this one meanwhile"* ]]
    [[ "$output" != *"has not answered from this node"* ]]
    # The address answers, but the lead refused the last write: not "works".
    export STUB_FLEET_AGENT='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "ok", "data": {"capable": true, "store_id": "a5e1e000-0000-4000-8000-0000000000b1", "store_url": "https://a.example/fleet/store", "bucket_name": "node-x", "applied": true, "applied_at": "2026-12-05T10:00:00Z", "local": false, "forwarder": {"last_store": "https://b.example/fleet/store", "last_at": "2026-12-05T10:06:00Z", "last_lead_status": 401, "last_accepted_at": "2026-12-05T10:05:00Z", "upstream_refused": 401, "upstream_refused_at": "2026-12-05T10:06:00Z"}}}'
    run "$CLI" fleet status
    [[ "$output" == *"store:      https://b.example/fleet/store (bucket node-x), replicating since 2026-12-05T10:00:00Z: the lead answers through this address, but did not take the last write (HTTP 401). The address the lead gave"* ]]
    [[ "$output" != *"replication works"* ]]
    # One write cut: said, but no alarm.
    export STUB_FLEET_AGENT='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "ok", "data": {"capable": true, "store_id": "a5e1e000-0000-4000-8000-0000000000b1", "store_url": "https://a.example/fleet/store", "bucket_name": "node-x", "applied": true, "applied_at": "2026-12-05T10:00:00Z", "local": false, "forwarder": {"last_store": "https://b.example/fleet/store", "last_at": "2026-12-05T10:05:00Z", "last_accepted_at": "2026-12-05T10:05:00Z", "unreachable": 1, "unreachable_streak": 1, "last_unreachable_at": "2026-12-05T10:06:00Z"}}}'
    run "$CLI" fleet status
    [[ "$output" == *"; the last write did not get through (at 2026-12-05T10:06:00Z), InfluxDB sends it again"* ]]
    [[ "$output" != *"NOT REACHING"* ]]
    # Several writes in a row reached no address: a problem, and what the
    # probe does about it.
    export STUB_FLEET_AGENT='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "ok", "data": {"capable": true, "store_id": "a5e1e000-0000-4000-8000-0000000000b1", "store_url": "https://a.example/fleet/store", "bucket_name": "node-x", "applied": true, "applied_at": "2026-12-05T10:00:00Z", "local": false, "forwarder": {"last_store": "https://b.example/fleet/store", "last_at": "2026-12-05T10:05:00Z", "last_accepted_at": "2026-12-05T10:05:00Z", "unreachable": 3, "unreachable_streak": 3, "last_unreachable_at": "2026-12-05T10:20:00Z"}}}'
    run "$CLI" fleet status
    [[ "$output" == *"store:      https://a.example/fleet/store (bucket node-x), set up since 2026-12-05T10:00:00Z; NOT REACHING THE LEAD: the last 3 writes got through to none of its addresses (no connection, or cut on the way; last at 2026-12-05T10:20:00Z); the measurements stay queued on this node and InfluxDB keeps retrying (last through https://b.example/fleet/store at 2026-12-05T10:05:00Z)"* ]]
    [[ "$output" != *"replicating since"* ]]
    # Never reached at all: no "last through".
    export STUB_FLEET_AGENT='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "ok", "data": {"capable": true, "store_id": "a5e1e000-0000-4000-8000-0000000000b1", "store_url": "https://a.example/fleet/store", "bucket_name": "node-x", "applied": true, "applied_at": "2026-12-05T10:00:00Z", "local": false, "forwarder": {"unreachable": 5, "unreachable_streak": 5, "last_unreachable_at": "2026-12-05T10:20:00Z"}}}'
    run "$CLI" fleet status
    [[ "$output" == *"NOT REACHING THE LEAD: the last 5 writes got through to none of its addresses"* ]]
    [[ "$output" != *"last through"* ]]
    # Through the address the lead gave: the line is as it was.
    export STUB_FLEET_AGENT='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "ok", "data": {"capable": true, "store_id": "a5e1e000-0000-4000-8000-0000000000b1", "store_url": "https://a.example/fleet/store", "bucket_name": "node-x", "applied": true, "applied_at": "2026-12-05T10:00:00Z", "local": false, "forwarder": {"last_store": "https://a.example/fleet/store", "last_at": "2026-12-05T10:05:00Z", "last_accepted_at": "2026-12-05T10:05:00Z"}}}'
    run "$CLI" fleet status
    [[ "$output" == *"store:      https://a.example/fleet/store (bucket node-x), replicating since 2026-12-05T10:00:00Z"* ]]
    [[ "$output" != *"address of the lead"* ]]
    [[ "$output" != *"NOT REACHING"* ]]
    [[ "$output" != *"did not get through"* ]]
}

@test "fleet status: how far the lead's copy is verified, and what waits for repair" {
    printf 'COMPOSE_PROFILES=influxdb,fleet\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://a.example\n' > "$SMOKING_PI_ENV_FILE"
    base='"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "ok"'
    store='"capable": true, "store_id": "a5e1e000-0000-4000-8000-0000000000b1", "store_url": "https://a.example/fleet/store", "bucket_name": "node-x", "applied": true, "applied_at": "2026-12-05T10:00:00Z", "local": false'
    # A lead that never asked (an older release): said, nothing invented.
    export STUB_FLEET_AGENT="{$base, \"data\": {$store, \"reconcile\": null}}"
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"verified:   not yet: no lead has asked to verify its copy (a lead of an older release never does)"* ]]
    # Holes: how many, the oldest, what was repaired, the lead holding more.
    export STUB_FLEET_AGENT="{$base, \"data\": {$store, \"reconcile\": {\"store_id\": \"a5e1e000-0000-4000-8000-0000000000b1\", \"since\": \"2026-11-05T11:00:00Z\", \"verified_through\": \"2026-12-07T03:00:00Z\", \"counted_through\": \"2026-12-08T09:00:00Z\", \"waiting\": 2, \"missing\": 3, \"unrepairable\": 1, \"oldest_hole\": \"2026-12-07T03:00:00Z\", \"hole_found_at\": \"2026-12-08T07:10:00Z\", \"repaired\": 4, \"lead_more\": 5, \"repair_bytes\": 2097152, \"error\": null, \"as_of\": \"2026-12-08T10:00:00Z\"}}}"
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"verified:   the lead's copy is complete up to 2026-12-07T03:00:00Z (from 2026-11-05T11:00:00Z; as of 2026-12-08T10:00:00Z); 2 h counted, waiting for the lead's answer; 3 h missing on the lead, being sent again (oldest 2026-12-07T03:00:00Z, found 2026-12-08T07:10:00Z); 1 h the lead still lacks after 3 tries"* ]]
    [[ "$output" == *"4 h repaired so far (2.0 MiB); 5 h where the lead holds more than this node (kept)"* ]]
    # All verified: one plain line.
    export STUB_FLEET_AGENT="{$base, \"data\": {$store, \"reconcile\": {\"store_id\": \"a5e1e000-0000-4000-8000-0000000000b1\", \"since\": \"2026-11-05T11:00:00Z\", \"verified_through\": \"2026-12-08T09:00:00Z\", \"counted_through\": \"2026-12-08T09:00:00Z\", \"waiting\": 0, \"missing\": 0, \"unrepairable\": 0, \"repaired\": 0, \"lead_more\": 0, \"repair_bytes\": 0, \"as_of\": \"2026-12-08T10:00:00Z\"}}}"
    run "$CLI" fleet status
    [[ "$output" == *"verified:   the lead's copy is complete up to 2026-12-08T09:00:00Z (from 2026-11-05T11:00:00Z; as of 2026-12-08T10:00:00Z)"* ]]
    [[ "$output" != *"missing on the lead"* ]]
}

@test "fleet status: what leaves the node, the queue and the seed" {
    printf 'COMPOSE_PROFILES=influxdb,fleet\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://a.example\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_AGENT='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "ok", "data": {"capable": true, "store_id": "a5e1e000-0000-4000-8000-0000000000b1", "store_url": "https://a.example/fleet/store", "bucket_name": "node-6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b", "applied": true, "applied_at": "2026-11-27T12:00:00Z", "local": false, "replication": {"remaining_bytes": 3145728, "max_queue_bytes": 268435456, "latest_response_code": 0, "latest_error": "Post: EOF", "queue_full": false, "as_of": "2026-11-27T12:09:00Z"}, "token_refused": 401, "forwarder": {"last_refused": "bad_request", "last_refused_at": "2026-11-27T12:05:00Z", "rejected": 2, "rejected_last_at": "2026-11-27T12:06:00Z", "local_refused": 5, "last_local_status": 411, "last_local_at": "2026-11-27T12:07:00Z", "cut_by_influxdb": 3, "last_cut_at": "2026-11-27T12:08:00Z", "unreachable": 4, "last_unreachable_at": "2026-11-27T12:08:30Z"}, "seed": {"state": "running", "since": "2026-10-01T00:00:00Z", "until": "2026-11-27T12:00:00Z", "cursor": "2026-10-15T00:00:00Z", "bytes_sent": 1048576, "rate": 32768, "as_of": "2026-11-27T12:09:00Z"}}}'
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    # Its last write did not get through (no streak recorded: no alarm).
    [[ "$output" == *"store:      https://a.example/fleet/store (bucket node-6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b), set up since 2026-11-27T12:00:00Z; the last write did not get through (at 2026-11-27T12:08:30Z), InfluxDB sends it again"* ]]
    [[ "$output" == *"queue:      3.0 MiB waiting, limit 256.0 MiB; InfluxDB's last answer: none (the store cannot be reached) (as of 2026-11-27T12:09:00Z; looked at once a minute)"* ]]
    [[ "$output" == *"cut:        3 write(s) from this node's InfluxDB cut short or unreadable, last at 2026-11-27T12:08:00Z"* ]]
    [[ "$output" == *"unreachable: 4 write(s) no lead could take"* ]]
    [[ "$output" == *"last error: Post: EOF"* ]]
    [[ "$output" == *"token:      the lead's InfluxDB refused this node's token or bucket (HTTP 401)"* ]]
    [[ "$output" == *"turned away: 5 request(s) from this node's InfluxDB the forwarder refused, last 411 at 2026-11-27T12:07:00Z"* ]]
    [[ "$output" == *"rejected:   2 batch(es) the lead's InfluxDB refused as invalid points, last at 2026-11-27T12:06:00Z"* ]]
    [[ "$output" == *"refused:    the lead last refused this node's writes ('bad_request') at 2026-11-27T12:05:00Z"* ]]
    [[ "$output" != *"recovered"* ]]
    [[ "$output" == *"seed:       running (as of 2026-11-27T12:09:00Z), 2026-10-01T00:00:00Z to 2026-11-27T12:00:00Z, copied up to 2026-10-15T00:00:00Z, 1.0 MiB sent at most 32.0 KiB/s"* ]]
    run bash -c "'$CLI' fleet status --json 2>/dev/null"
    echo "$output" | python3 -c '
import json, sys
d = json.load(sys.stdin)
assert d["data"]["replication"]["remaining_bytes"] == 3145728, d
assert d["data"]["seed"]["state"] == "running", d
'
    # The lead took a write after the refusal (it restarted during a move):
    # the refusal is past, shown with its time, never as the current state.
    export STUB_FLEET_AGENT='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "ok", "data": {"capable": true, "store_id": "a5e1e000-0000-4000-8000-0000000000b1", "store_url": "https://a.example/fleet/store", "applied": true, "local": false, "replication": {"remaining_bytes": 0, "max_queue_bytes": 268435456, "latest_response_code": 204, "queue_full": false}, "forwarder": {"last_refused": "unavailable", "last_refused_at": "2026-12-01T18:29:04Z", "last_accepted_at": "2026-12-01T18:30:10Z"}}}'
    run "$CLI" fleet status
    [[ "$output" == *"refused:    last at 2026-12-01T18:29:04Z ('unavailable'), recovered: the lead takes this node's writes again (last at 2026-12-01T18:30:10Z)"* ]]
    [[ "$output" != *"they stay queued here"* ]]
    export STUB_FLEET_AGENT='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "data": {"capable": false, "why_not": "this node stores its measurements in ClickHouse"}}'
    run "$CLI" fleet status
    [[ "$output" == *"data:       not sent: this node stores its measurements in ClickHouse"* ]]
    export STUB_FLEET_AGENT='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "data": {"capable": true, "store_id": null, "replication": {"remaining_bytes": 268000000, "max_queue_bytes": 268435456, "latest_response_code": 0, "queue_full": true}}}'
    run "$CLI" fleet status
    [[ "$output" == *"store:      none named by the lead yet"* ]]
    [[ "$output" == *"QUEUE FULL"* ]]
    # A replication that has sent nothing yet is not a store that cannot be reached.
    [[ "$output" == *"InfluxDB's last answer: none yet (nothing sent so far)"* ]]
}

@test "fleet status: a probe with no store shows its spool, dead letters and an unreadable spool" {
    printf 'COMPOSE_PROFILES=fleet\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://a.example\n' > "$SMOKING_PI_ENV_FILE"
    local base='"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "ok"'
    local store='"capable": true, "store_id": "a5e1e000-0000-4000-8000-0000000000b1", "store_url": "https://a.example/fleet/store", "applied": true, "local": false'
    export STUB_FLEET_AGENT="{$base, \"data\": {$store, \"replication\": {\"remaining_bytes\": 46920, \"max_queue_bytes\": 1073741824, \"latest_response_code\": 0, \"latest_error\": \"the store could not be reached\", \"queue_full\": false, \"stalled_since\": \"2026-12-11T02:00:00Z\", \"as_of\": \"2026-12-11T02:11:19Z\"}, \"spool\": {\"path\": \"/spool/measurements.db\", \"pending_lines\": 1020, \"oldest_point\": \"2026-12-10T20:00:00Z\", \"acked_lines\": 60, \"waiting_because\": \"the store could not be reached\", \"dead_lines\": 2, \"dead_hours\": 1, \"oldest_dead_point\": \"2026-12-10T21:10:00Z\"}, \"reconcile\": {\"store_id\": \"a5e1e000-0000-4000-8000-0000000000b1\", \"since\": \"2026-11-11T03:00:00Z\", \"verified_through\": \"2026-12-10T20:00:00Z\", \"counted_through\": null, \"spool\": true, \"missing\": 0, \"unrepairable\": 1, \"as_of\": \"2026-12-11T02:11:19Z\"}}}"
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"queue:      45.8 KiB waiting, limit 1.0 GiB; the store's last answer: none (the store cannot be reached) (as of 2026-12-11T02:11:19Z)"* ]]
    [[ "$output" != *"looked at once a minute"* ]]
    [[ "$output" == *"STALLED:    nothing has reached the lead since 2026-12-11T02:00:00Z"* ]]
    [[ "$output" == *"spool:      1020 line(s) to send, oldest point 2026-12-10T20:00:00Z; 60 stored on the lead since the agent started; waiting: the store could not be reached"* ]]
    [[ "$output" == *"dead letters: 2 line(s) the lead refused as invalid (1 h, oldest 2026-12-10T21:10:00Z)"* ]]
    [[ "$output" == *"verified:   the lead's copy is complete up to 2026-12-10T20:00:00Z"*"1 h the lead still lacks"* ]]
    export STUB_FLEET_AGENT="{$base, \"data\": {$store, \"spool\": {\"path\": \"/spool/measurements.db\", \"error\": \"the spool cannot be read (error id e-1)\"}}}"
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"spool:      the spool cannot be read (error id e-1) (/spool/measurements.db)"* ]]
}

@test "fleet status: once enrolled, the lead in use, heartbeats, the certificate, and revoked" {
    printf 'COMPOSE_PROFILES=influxdb,fleet\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://a.example\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_AGENT='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "ok", "lead_in_use": "https://b.example", "lead_urls": ["https://b.example", "https://a.example"], "last_heartbeat": "2026-11-27T12:00:00Z", "next_heartbeat": "2026-11-27T12:01:00Z", "failures": 0, "cert_not_after": "2027-02-25T12:00:00Z", "renew_after": "2027-01-26T12:00:00Z"}'
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"enrolled:   yes, fleet 0b1e2f3a-0000-4000-8000-000000000001"* ]]
    [[ "$output" == *"agent:      enrolled (link to the lead: ok)"* ]]
    [[ "$output" == *"lead now:   https://b.example"* ]]
    [[ "$output" == *"lead list:  https://b.example, https://a.example"* ]]
    [[ "$output" == *"heartbeat:  last 2026-11-27T12:00:00Z, next 2026-11-27T12:01:00Z"* ]]
    [[ "$output" == *"cert until: 2027-02-25T12:00:00Z"* ]]
    [[ "$output" != *"Join a fleet"* ]]
    run bash -c "'$CLI' fleet status --json 2>/dev/null"
    echo "$output" | python3 -c '
import json, sys
d = json.load(sys.stdin)
assert d["lead_in_use"] == "https://b.example" and d["lead_link"] == "ok", d
assert d["cert_not_after"] == "2027-02-25T12:00:00Z" and d["revoked_at"] is None, d
assert d["agent_lead_urls"] == ["https://b.example", "https://a.example"], d
'
    export STUB_FLEET_AGENT='{"state": "revoked", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "failing", "revoked_at": "2026-11-27T13:00:00Z"}'
    run "$CLI" fleet status
    [[ "$output" == *"enrolled:   revoked from fleet 0b1e2f3a-0000-4000-8000-000000000001 at 2026-11-27T13:00:00Z"* ]]
    [[ "$output" == *"smoking-pi fleet leave"* ]]
    export STUB_FLEET_AGENT='{"state": "cert_expired", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "failing", "cert_not_after": "2026-11-01T00:00:00Z"}'
    run "$CLI" fleet status
    [[ "$output" == *"certificate expired (2026-11-01T00:00:00Z)"* ]]
    [[ "$output" == *"fleet leave --force"* ]]
}

@test "enable fleet creates the node id before the agent starts, and lists both services" {
    run "$CLI" enable
    [[ "$output" == *"fleet      off "* ]]
    [[ "$output" == *"fleet-lead off "* ]]
    run "$CLI" enable fleet
    [ "$status" -eq 0 ]
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp,fleet' "$SMOKING_PI_ENV_FILE"
    id="$(sed -n 's/^FLEET_NODE_ID=//p' "$SMOKING_PI_ENV_FILE")"
    [[ "$id" =~ $FLEET_ID_RE ]]
    [[ "$output" == *"smoking-pi fleet status"* ]]
    compose_calls | grep -q 'up -d --remove-orphans'
    run "$CLI" enable fleet-lead
    [ "$status" -eq 0 ]
    grep -qx "FLEET_NODE_ID=$id" "$SMOKING_PI_ENV_FILE"
    run "$CLI" disable fleet fleet-lead
    [ "$status" -eq 0 ]
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp' "$SMOKING_PI_ENV_FILE"
    # Disabling keeps the identity: it belongs to the installation.
    grep -qx "FLEET_NODE_ID=$id" "$SMOKING_PI_ENV_FILE"
}

@test "config set refuses FLEET_NODE_ID: it is created once, never set" {
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    run "$CLI" config set FLEET_NODE_ID 6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b
    [ "$status" -eq 2 ]
    if grep -q '^FLEET_NODE_ID=' "$SMOKING_PI_ENV_FILE"; then false; fi
    run "$CLI" config set FLEET_LEAD_MODE elected
    [ "$status" -ne 0 ]
    run "$CLI" config set FLEET_LEAD_MODE dedicated --no-apply
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_MODE=dedicated' "$SMOKING_PI_ENV_FILE"
}

# --- fleet: the lead's commands --------------------------------------------------

FLEET_MADE='{"fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_id": "0b1e2f3a-0000-4000-8000-000000000002", "name": "Home", "created_at": "2026-11-27T12:00:00Z", "root_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}'

@test "fleet init asks where nodes reach the lead, then creates the fleet and turns the lead on" {
    run "$CLI" fleet init
    [ "$status" -eq 2 ]
    [[ "$output" == *"fleet init --url https://192.0.2.10:8443"* ]]
    if grep -q 'fleet.admin' "$DOCKER_LOG"; then false; fi
    export STUB_FLEET_ADMIN_OUT="$FLEET_MADE"
    run "$CLI" fleet init --url https://lead.example:8443 --url https://192.0.2.10:8443 --name Home
    [ "$status" -eq 0 ]
    # Not running: a one-off container, told the URLs directly.
    compose_calls | grep -q 'run --rm --no-deps -T -e FLEET_LEAD_URLS=https://lead.example:8443,https://192.0.2.10:8443 fleet-lead python -m fleet.admin init --name Home'
    grep -qx 'FLEET_LEAD_URLS=https://lead.example:8443,https://192.0.2.10:8443' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp,fleet-lead' "$SMOKING_PI_ENV_FILE"
    grep -q '^FLEET_NODE_ID=' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Created fleet 0b1e2f3a-0000-4000-8000-000000000001 (Home)"* ]]
    [[ "$output" == *"fleet token"* ]]
    [[ "$output" == *"fleet ca offline-root FILE"* ]]
    compose_calls | grep -q 'up -d --remove-orphans'
}

@test "fleet init that the lead refuses changes nothing in the env file" {
    export STUB_FLEET_ADMIN_RC=1 STUB_FLEET_ADMIN_ERR='A fleet is already initialized here (x).\n'
    run "$CLI" fleet init --url https://lead.example:8443
    [ "$status" -eq 1 ]
    [[ "$output" == *"already initialized"* ]]
    if grep -q '^FLEET_LEAD_URLS=' "$SMOKING_PI_ENV_FILE"; then false; fi
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp' "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet init --url "https://lead.example:8443/it's"
    [ "$status" -eq 2 ]
}

@test "fleet init on a running lead runs inside it and recreates it with the new URLs" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://pi.example:8443\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_LEAD_ID=abc123 STUB_FLEET_ADMIN_OUT="$FLEET_MADE"
    run "$CLI" fleet init
    [ "$status" -eq 0 ]
    compose_calls | grep -q 'exec -T -e FLEET_LEAD_URLS=https://pi.example:8443 fleet-lead python -m fleet.admin init --name fleet'
    compose_calls | grep -q 'up -d --no-deps --force-recreate fleet-lead'
}

@test "fleet token prints the join string alone on stdout, once" {
    export STUB_FLEET_ADMIN_OUT='spfleet1_eyJmbGVldCI6IngifQ\n'
    export STUB_FLEET_ADMIN_ERR='{"token_id": "1a2b3c4d", "expires_at": "2026-11-27T14:00:00Z", "node_name": "Office Pi", "site_name": null}\n'
    run bash -c "'$CLI' fleet token --name 'Office Pi' --ttl 2h 2>/dev/null"
    [ "$status" -eq 0 ]
    [ "$output" = "spfleet1_eyJmbGVldCI6IngifQ" ]
    compose_calls | grep -q 'fleet.admin token --name Office Pi --ttl 2h'
    run "$CLI" fleet token
    [[ "$output" == *"expires 2026-11-27T14:00:00Z"* ]]
    [[ "$output" == *"the lead is off"* ]]
    [ "$(grep -c '^spfleet1_' <<<"$output")" -eq 1 ]
    run "$CLI" fleet token --bogus
    [ "$status" -eq 2 ]
    export STUB_FLEET_ADMIN_RC=1 STUB_FLEET_ADMIN_OUT='' STUB_FLEET_ADMIN_ERR='No fleet is initialized on this lead: smoking-pi fleet init\n'
    run "$CLI" fleet token
    [ "$status" -eq 1 ]
    [[ "$output" == *"No fleet is initialized"* ]]
}

@test "fleet nodes and revoke ask the lead, and check their arguments" {
    export STUB_FLEET_ADMIN_OUT='[]\n'
    run "$CLI" fleet nodes --json
    [ "$status" -eq 0 ]
    compose_calls | grep -q 'fleet-lead python -m fleet.admin nodes --json'
    run "$CLI" fleet nodes --all
    [ "$status" -eq 2 ]
    run "$CLI" fleet revoke
    [ "$status" -eq 2 ]
    export STUB_FLEET_ADMIN_OUT='Revoked node 6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b (Kitchen Pi).\n'
    run "$CLI" fleet revoke "Kitchen Pi"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Revoked node"* ]]
    compose_calls | grep -q 'fleet.admin revoke Kitchen Pi'
}

@test "fleet label passes names on to the lead, and needs something to set" {
    run "$CLI" fleet label
    [ "$status" -eq 2 ]
    run "$CLI" fleet label "Kitchen Pi"
    [ "$status" -eq 2 ]
    [[ "$output" == *"fleet label NODE [--name NAME] [--site SITE] [--reset]"* ]]
    run "$CLI" fleet label "Kitchen Pi" --name
    [ "$status" -eq 2 ]
    if grep -q 'fleet.admin label' "$DOCKER_LOG"; then false; fi
    export STUB_FLEET_ADMIN_OUT="Node 6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b: name 'Cocina'.\n"
    run "$CLI" fleet label "Kitchen Pi" --name Cocina --site 'Casa de Ana'
    [ "$status" -eq 0 ]
    compose_calls | grep -q 'fleet.admin label Kitchen Pi --name Cocina --site Casa de Ana'
    run "$CLI" fleet label 6f1c2a3b --reset
    [ "$status" -eq 0 ]
    compose_calls | grep -q 'fleet.admin label 6f1c2a3b --reset'
}

@test "fleet delete-data: a node with no store has no copy of its own, and the prompt says so" {
    local about='{"node_id": "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b", "node_name": "Attic", "bucket_name": "node-x", "bucket_id": "0123456789abcdef", "deleted": false, "keeps_history": KEEPS}'
    STUB_FLEET_ADMIN_OUT="${about/KEEPS/false}" run "$CLI" fleet delete-data Attic --yes
    [[ "$output" == *"THE ONLY COPY"* && "$output" != *"own measurements, on the node, are not touched"* ]]
    STUB_FLEET_ADMIN_OUT="${about/KEEPS/null}" run "$CLI" fleet delete-data Attic --yes
    [[ "$output" == *"this may be the only copy"* ]]
    STUB_FLEET_ADMIN_OUT="${about/KEEPS/true}" run "$CLI" fleet delete-data Attic --yes
    [[ "$output" == *"own measurements, on the node, are not touched"* && "$output" != *"only copy"* ]]
}

@test "fleet status on a probe with no store: from when the lead's copy counts, and nothing verified before its first hour" {
    printf 'COMPOSE_PROFILES=fleet\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://a.example\n' > "$SMOKING_PI_ENV_FILE"
    local rec='{"state": "enrolled", "enrolled": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_link": "ok", "data": {"capable": true, "store_id": "a5e1e000-0000-4000-8000-0000000000b1", "store_url": "https://a.example/fleet/store", "bucket_name": "node-x", "applied": true, "applied_at": "2026-11-30T21:48:50Z", "local": false, "reconcile": {"spool": true, "since": "2026-12-03T00:00:00Z", "verified_through": THROUGH, "missing": 0, "unrepairable": 0, "starts_late": true, "as_of": "2026-12-03T05:00:00Z"}}}'
    STUB_FLEET_AGENT="${rec/THROUGH/null}" run "$CLI" fleet status
    [[ "$output" == *"verified:   nothing yet: the lead's copy counts from 2026-12-03T00:00:00Z"*"went to the lead of that time"* ]]
    [[ "$output" != *"complete up to"* ]]
    STUB_FLEET_AGENT="${rec/THROUGH/\"2026-12-03T04:00:00Z\"}" run "$CLI" fleet status
    [[ "$output" == *"complete up to 2026-12-03T04:00:00Z (from 2026-12-03T00:00:00Z"*"went to the lead of that time"* ]]
}

@test "fleet delete-data asks for the node's name, and deletes by id only then" {
    export STUB_FLEET_ADMIN_OUT='{"node_id": "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b", "node_name": "Kitchen Pi", "bucket_name": "node-6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b", "bucket_id": "0123456789abcdef", "deleted": false}\n'
    run "$CLI" fleet delete-data
    [ "$status" -eq 2 ]
    # Not on a terminal and no --yes: told what would go, nothing deleted.
    run bash -c "'$CLI' fleet delete-data 'Kitchen Pi' < /dev/null"
    [ "$status" -eq 1 ]
    [[ "$output" == *"bucket node-6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"* ]]
    [[ "$output" == *"--yes"* ]]
    if grep -q -- '--confirm' "$DOCKER_LOG"; then false; fi
    run "$CLI" fleet delete-data 'Kitchen Pi' --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"Deleted bucket node-6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"* ]]
    compose_calls | grep -q 'fleet.admin delete-data 6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b --confirm 6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b'
    # The lead refuses (an active node): nothing more is asked.
    : > "$DOCKER_LOG"
    export STUB_FLEET_ADMIN_RC=1 STUB_FLEET_ADMIN_OUT='' STUB_FLEET_ADMIN_ERR='Node x is active: revoke it first.\n'
    run "$CLI" fleet delete-data 'Kitchen Pi' --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"revoke it first"* ]]
    if grep -q -- '--confirm' "$DOCKER_LOG"; then false; fi
}

@test "fleet lead token prints a lead join string once, its facts on stderr" {
    export STUB_FLEET_ADMIN_OUT='spfleetlead1_SECRETxyz\n' STUB_FLEET_ADMIN_ERR='{"expires_at": "2027-01-15T09:00:00Z", "name": "Staging"}\n'
    run bash -c "'$CLI' fleet lead token --name Staging 2>/dev/null"
    [ "$status" -eq 0 ]
    [ "$output" = "spfleetlead1_SECRETxyz" ]
    compose_calls | grep -q 'fleet.admin lead-token --name Staging'
    run "$CLI" fleet lead token --name Staging
    [[ "$output" == *"expires 2027-01-15T09:00:00Z"* ]]
    [[ "$output" == *"fleet lead join --url"* ]]
    [[ "$output" == *"fleet lead approve NAME"* ]]
    export STUB_FLEET_ADMIN_RC=1 STUB_FLEET_ADMIN_OUT='' STUB_FLEET_ADMIN_ERR='This is not the fleet'"'"'s active lead: run this on the active lead.\n'
    run "$CLI" fleet lead token
    [ "$status" -eq 1 ]
    [[ "$output" == *"not the fleet's active lead"* ]]
}

@test "fleet lead join: the string from stdin only, its own URLs, then the lead turned on" {
    LJS="spfleetlead1_$(printf '{"fleet_id":"0b1e2f3a-0000-4000-8000-000000000001","lead_urls":["https://lead.example:8443"],"token":"SECRETTOKENxyzSECRETTOKENxyz12345678","root_sha256":"%064d"}' 0 | python3 -c 'import base64,sys; print(base64.urlsafe_b64encode(sys.stdin.buffer.read()).decode().rstrip("="))')"
    # Never as an argument.
    run "$CLI" fleet lead join "$LJS"
    [ "$status" -eq 2 ]
    if grep -q 'fleet.standby' "$DOCKER_LOG"; then false; fi
    # Its own address is required: never the env file's (on a probe, the active lead's).
    printf 'COMPOSE_PROFILES=influxdb,fleet\nFLEET_LEAD_URLS=https://lead.example:8443\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_NODE_NAME=Staging\n' > "$SMOKING_PI_ENV_FILE"
    run bash -c "printf '%s\n' '$LJS' | '$CLI' fleet lead join"
    [ "$status" -eq 2 ]
    [[ "$output" == *"fleet lead join --url https://"* ]]
    # ClickHouse: refused before anything runs.
    printf 'TSDB_TYPE=clickhouse\n' >> "$SMOKING_PI_ENV_FILE"
    run bash -c "printf '%s\n' '$LJS' | '$CLI' fleet lead join --url 192.0.2.20"
    [ "$status" -eq 2 ]
    [[ "$output" == *"ClickHouse"* ]]
    sed -i '/TSDB_TYPE/d' "$SMOKING_PI_ENV_FILE"
    export STUB_LEAD_JOIN='{"joined": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "role": "standby", "epoch": 4, "active": "https://lead.example:8443"}'
    run bash -c "printf '%s\n' '$LJS' | '$CLI' fleet lead join --url 192.0.2.20 --wait 600"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Joined as a standby lead (lead id 1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a)"* ]]
    [[ "$output" == *"lead list epoch 4"* ]]
    [[ "$output" != *"SECRETTOKEN"* ]]
    grep -q "$LJS" "$DOCKER_LOG.lead-stdin"
    if grep -q 'SECRETTOKEN' "$DOCKER_LOG"; then false; fi
    compose_calls | grep -q 'run --rm --no-deps -T -e FLEET_LEAD_URLS=https://192.0.2.20:8443 fleet-lead python -m fleet.standby join --name Staging --wait 600'
    grep -qx 'FLEET_LEAD_URLS=https://192.0.2.20:8443' "$SMOKING_PI_ENV_FILE"
    grep -q '^COMPOSE_PROFILES=.*fleet-lead' "$SMOKING_PI_ENV_FILE"
}

@test "fleet lead join refuses a Pi that already has lead state, and keeps nothing of a failed join" {
    LJS="spfleetlead1_eyJmbGVldF9pZCI6IjBiMWUyZjNhLTAwMDAtNDAwMC04MDAwLTAwMDAwMDAwMDAwMSJ9"
    export STUB_LEAD_VOLUME=1
    for state in '{"state": "lead", "role": "active", "joined_as": null}' '{"state": "lead", "role": "retired", "joined_as": "standby"}' \
            '{"state": "lead", "role": "standby", "joined_as": null}' '{"state": "partial"}' '{"state": "corrupt"}'; do
        export STUB_FLEET_LEAD_SELF="$state"
        run bash -c "printf '%s\n' '$LJS' | '$CLI' fleet lead join --url 192.0.2.20"
        [ "$status" -eq 1 ] || { echo "$state: $output"; false; }
        [[ "$output" == *"already has a lead's state"* ]] || { echo "$state: $output"; false; }
    done
    # A state nobody could read is not "none".
    unset STUB_FLEET_LEAD_SELF
    run bash -c "printf '%s\n' '$LJS' | '$CLI' fleet lead join --url 192.0.2.20"
    [ "$status" -eq 1 ]
    [[ "$output" == *"could not be read"*"Nothing was changed"* ]]
    if grep -q 'fleet.standby' "$DOCKER_LOG"; then false; fi
    unset STUB_LEAD_VOLUME
    export STUB_LEAD_JOIN='{"joined": false, "code": "token_invalid"}' STUB_LEAD_JOIN_RC=1
    # The volume the one-off container made is kept when it cannot be
    # confirmed empty (here the lead's state cannot be read)...
    run bash -c "printf '%s\n' '$LJS' | '$CLI' fleet lead join --url 192.0.2.20"
    [ "$status" -eq 1 ]
    [[ "$output" == *"is kept: it could not be confirmed empty"* ]]
    if grep -q 'volume rm' "$DOCKER_LOG"; then false; fi
    # ...and removed when it positively holds no lead state.
    rm -f "$DOCKER_LOG.lead-stdin"
    export STUB_FLEET_ADMIN_OUT='{"state": "none"}\n'
    run bash -c "printf '%s\n' '$LJS' | '$CLI' fleet lead join --url 192.0.2.20"
    [ "$status" -eq 1 ]
    grep -q 'volume rm pro_fleet-lead-state' "$DOCKER_LOG"
    if grep -q '^FLEET_LEAD_URLS=https://192.0.2.20' "$SMOKING_PI_ENV_FILE"; then false; fi
    if grep -q 'fleet-lead' <(grep '^COMPOSE_PROFILES' "$SMOKING_PI_ENV_FILE"); then false; fi
}

lead_join_string() {
    # A lead join string for fleet $1.
    printf 'spfleetlead1_%s' "$(printf '{"fleet_id":"%s","lead_urls":["https://lead.example:8443"],"token":"SECRETTOKENxyzSECRETTOKENxyz12345678","root_sha256":"%064d"}' "$1" 0 | python3 -c 'import base64,sys; print(base64.urlsafe_b64encode(sys.stdin.buffer.read()).decode().rstrip("="))')"
}

@test "role lead and fleet lead join: either order ends on the same settings, and a repeat changes nothing" {
    LJS="$(lead_join_string 0b1e2f3a-0000-4000-8000-000000000001)"
    export STUB_LEAD_JOIN='{"joined": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "role": "standby", "epoch": 4, "active": "https://lead.example:8443"}'
    standby='{"state": "lead", "role": "standby", "joined_as": "standby", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "urls": ["https://192.0.2.20:8443"]}'
    start='COMPOSE_PROFILES=influxdb,alerts\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n'
    # Join first, then the role.
    printf "$start" > "$SMOKING_PI_ENV_FILE"
    run bash -c "printf '%s\n' '$LJS' | '$CLI' fleet lead join --url 192.0.2.20"
    [ "$status" -eq 0 ]
    [[ "$output" == *"This Pi keeps measuring"* ]]
    run "$CLI" role lead
    [ "$status" -eq 0 ]
    sort "$SMOKING_PI_ENV_FILE" > "$BATS_TEST_TMPDIR/join-first"
    # The role first: the lead service runs, holding no fleet yet.
    rm -f "$DOCKER_LOG.lead-stdin"
    printf "$start" > "$SMOKING_PI_ENV_FILE"
    run "$CLI" role lead
    [ "$status" -eq 0 ]
    [[ "$output" == *"smoking-pi fleet lead join --url https://192.0.2.10:8443"* ]]
    export STUB_FLEET_LEAD_ID=l1 STUB_LEAD_VOLUME=1 STUB_FLEET_LEAD_SELF='{"state": "none"}' STUB_FLEET_LEAD='{"state": "no_fleet"}'
    : > "$DOCKER_LOG"
    run bash -c "printf '%s\n' '$LJS' | '$CLI' fleet lead join --url 192.0.2.20"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Joined as a standby lead"* ]]
    [[ "$output" != *"keeps measuring"* ]]
    # The idle service reads the lead state when it starts: a new container.
    compose_calls | grep -q 'up -d --no-deps --force-recreate fleet-lead'
    sort "$SMOKING_PI_ENV_FILE" > "$BATS_TEST_TMPDIR/role-first"
    diff "$BATS_TEST_TMPDIR/join-first" "$BATS_TEST_TMPDIR/role-first"
    grep -qx 'FLEET_LEAD_URLS=https://192.0.2.20:8443' "$SMOKING_PI_ENV_FILE"
    # Both again: nothing joins, starts or is written, and nothing fails.
    export STUB_FLEET_LEAD_SELF="$standby" STUB_FLEET_LEAD='{"state": "serving"}'
    : > "$DOCKER_LOG"
    run bash -c "printf '%s\n' '$LJS' | '$CLI' fleet lead join --url 192.0.2.20"
    [ "$status" -eq 0 ]
    [[ "$output" == *"already a standby lead of fleet 0b1e2f3a-0000-4000-8000-000000000001"* ]]
    run "$CLI" role lead
    [ "$status" -eq 0 ]
    if grep -q 'fleet.standby\| up -d' "$DOCKER_LOG"; then false; fi
    sort "$SMOKING_PI_ENV_FILE" | diff "$BATS_TEST_TMPDIR/join-first" -
}

@test "fleet lead join on a standby: finishes a join that stopped half-way, refuses another fleet's string" {
    export STUB_LEAD_VOLUME=1 STUB_FLEET_LEAD_ID=l1 STUB_FLEET_LEAD='{"state": "no_fleet"}'
    export STUB_FLEET_LEAD_SELF='{"state": "lead", "role": "standby", "joined_as": "standby", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "urls": ["https://192.0.2.20:8443"]}'
    # Joined, then stopped before the settings were written.
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\nFLEET_LEAD_MODE=dedicated\n' > "$SMOKING_PI_ENV_FILE"
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    run bash -c "printf '%s\n' '$(lead_join_string 0b1e2f3a-0000-4000-8000-000000000002)' | '$CLI' fleet lead join --url 192.0.2.20"
    [ "$status" -eq 1 ]
    [[ "$output" == *"standby lead of fleet 0b1e2f3a-0000-4000-8000-000000000001"*"0b1e2f3a-0000-4000-8000-000000000002"*"fleet lead leave"* ]]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    if grep -q ' up -d' "$DOCKER_LOG"; then false; fi
    # Cut short, a probe's join string, or none at all: errors, not "nothing to join".
    whole="$(lead_join_string 0b1e2f3a-0000-4000-8000-000000000001)"
    for js in "${whole:0:60}" spfleet1_abc ""; do
        run bash -c "printf '%s\n' '$js' | '$CLI' fleet lead join --url 192.0.2.20"
        [ "$status" -eq 2 ] || { echo "'$js': $output"; false; }
        [[ "$output" == *"Nothing was changed."* ]] && [[ "$output" != *"nothing to join"* ]]
    done
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    run bash -c "printf '%s\n' '$whole' | '$CLI' fleet lead join --url 192.0.2.20"
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_URLS=https://192.0.2.20:8443' "$SMOKING_PI_ENV_FILE"
    compose_calls | grep -q 'up -d --no-deps --force-recreate fleet-lead'
    if grep -q 'fleet.standby' "$DOCKER_LOG"; then false; fi
}

lead_join_on_a_tty() {
    # `fleet lead join` on a pty, fed $1; the command's exit status.
    command -v script >/dev/null || skip "no script(1) for a pty"
    printf '%b' "$1" | SHELL=/bin/bash timeout 60 script -qec "$CLI fleet lead join --url 192.0.2.20" /dev/null
}

@test "fleet lead join on a standby, at a terminal: asks which fleet, and Enter means the one it names" {
    export STUB_LEAD_VOLUME=1 STUB_FLEET_LEAD_ID=l1 STUB_FLEET_LEAD='{"state": "no_fleet"}'
    export STUB_FLEET_LEAD_SELF='{"state": "lead", "role": "standby", "joined_as": "standby", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "urls": ["https://192.0.2.20:8443"]}'
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\n' > "$SMOKING_PI_ENV_FILE"
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    whole="$(lead_join_string 0b1e2f3a-0000-4000-8000-000000000001)"
    run lead_join_on_a_tty "$(lead_join_string 0b1e2f3a-0000-4000-8000-000000000002)\n"
    [ "$status" -eq 1 ]
    [[ "$output" == *"already a standby lead of fleet 0b1e2f3a-0000-4000-8000-000000000001. Paste"* ]]
    [[ "$output" == *"is for fleet 0b1e2f3a-0000-4000-8000-000000000002"*"Nothing was changed."* ]]
    run lead_join_on_a_tty "${whole:0:60}\n"
    [ "$status" -eq 2 ]
    [[ "$output" == *"cut short"* ]]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    if grep -q ' up -d' "$DOCKER_LOG"; then false; fi
    for answer in "$whole\n" '\n'; do
        cp "$BATS_TEST_TMPDIR/before" "$SMOKING_PI_ENV_FILE"
        run lead_join_on_a_tty "$answer"
        [ "$status" -eq 0 ] || { echo "$output"; false; }
        grep -qx 'FLEET_LEAD_URLS=https://192.0.2.20:8443' "$SMOKING_PI_ENV_FILE"
    done
    if grep -q 'fleet.standby' "$DOCKER_LOG"; then false; fi
}

@test "fleet lead join on a serving standby makes the InfluxDB credential it lacks, once" {
    lead_env 'FLEET_LEAD_URLS=https://192.0.2.20:8443\n'
    export STUB_LEAD_VOLUME=1 STUB_FLEET_LEAD_ID=l1 STUB_INFLUX_ID=i1 STUB_FLEET_LEAD='{"state": "serving"}'
    export STUB_FLEET_LEAD_SELF='{"state": "lead", "role": "standby", "joined_as": "standby", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "urls": ["https://192.0.2.20:8443"]}'
    export STUB_CRED_ENSURE='{"action": "minted", "auth_id": "0aaa000000000001", "user_id": "0ccc000000000001", "token": "LEAD-SENTINEL"}'
    whole="$(lead_join_string 0b1e2f3a-0000-4000-8000-000000000001)"
    run bash -c "printf '%s\n' '$whole' | '$CLI' fleet lead join --url 192.0.2.20"
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_INFLUX_TOKEN=LEAD-SENTINEL' "$SMOKING_PI_ENV_FILE"
    : > "$DOCKER_LOG"
    run bash -c "printf '%s\n' '$whole' | '$CLI' fleet lead join --url 192.0.2.20"
    [ "$status" -eq 0 ]
    if grep -q 'fleet.credential\| up -d' "$DOCKER_LOG"; then false; fi
}

@test "fleet lead join that fails on a dedicated lead keeps the volume its lead service uses" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\nFLEET_LEAD_MODE=dedicated\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_LEAD_VOLUME=1 STUB_FLEET_LEAD_SELF='{"state": "none"}'
    export STUB_LEAD_JOIN='{"joined": false, "code": "token_invalid"}' STUB_LEAD_JOIN_RC=1
    run bash -c "printf '%s\n' '$(lead_join_string 0b1e2f3a-0000-4000-8000-000000000001)' | '$CLI' fleet lead join --url 192.0.2.20"
    [ "$status" -eq 1 ]
    grep -q 'fleet.standby join' "$DOCKER_LOG"
    if grep -q 'volume rm' "$DOCKER_LOG"; then false; fi
    if grep -q '^FLEET_LEAD_URLS=' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "fleet lead approve shows the request, asks for its name, and sends an offline root key on stdin only" {
    export STUB_FLEET_ADMIN_OUT='{"token_id": "ab12cd34", "lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "lead_name": "Staging", "urls": ["https://192.0.2.20:8443"], "requested_at": "2027-01-15T08:00:00Z", "key_sha256": "ff00", "root_key_online": false, "approved": false}\n'
    run "$CLI" fleet lead approve
    [ "$status" -eq 2 ]
    # The root key is offline and no FILE: refused before anything is signed.
    run "$CLI" fleet lead approve Staging --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"https://192.0.2.20:8443"* ]]
    [[ "$output" == *"--root-key FILE"* ]]
    if grep -q -- '--confirm' "$DOCKER_LOG"; then false; fi
    # Not on a terminal, no --yes: nothing signed.
    key="$BATS_TEST_TMPDIR/root-key.pem"
    printf -- '-----BEGIN PRIVATE KEY-----\nROOTKEYBODY\n-----END PRIVATE KEY-----\n' > "$key"
    run bash -c "'$CLI' fleet lead approve Staging --root-key '$key' < /dev/null"
    [ "$status" -eq 1 ]
    if grep -q -- '--confirm' "$DOCKER_LOG"; then false; fi
    run "$CLI" fleet lead approve Staging --root-key "$key" --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"Approved."* ]]
    compose_calls | grep -q 'fleet.admin lead-approve Staging --confirm 1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a:ff00 --root-key-stdin'
    grep -q 'ROOTKEYBODY' "$DOCKER_LOG.stdin"
    if grep -q 'ROOTKEYBODY' "$DOCKER_LOG"; then false; fi
    [[ "$output" != *"ROOTKEYBODY"* ]]
}

@test "fleet lead remove asks, and restarts the lead around the change" {
    export STUB_FLEET_ADMIN_OUT='{"lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "name": "Staging", "role": "standby", "urls": ["https://192.0.2.20:8443"], "removed": false}\n'
    run bash -c "'$CLI' fleet lead remove Staging < /dev/null"
    [ "$status" -eq 1 ]
    if grep -q -- '--confirm' "$DOCKER_LOG"; then false; fi
    export STUB_FLEET_LEAD_ID=abc123
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead remove Staging --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"fleet lead leave"* ]]
    [[ "$output" == *"it can still claim the fleet from probes that have not taken the new lead list"* ]]
    compose_calls | grep -n 'stop fleet-lead\|fleet.admin lead-remove 1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a --confirm\|up -d --no-deps fleet-lead' | cut -d: -f2- > "$BATS_TEST_TMPDIR/order"
    grep -c . "$BATS_TEST_TMPDIR/order" | grep -qx 3
    head -1 "$BATS_TEST_TMPDIR/order" | grep -q 'stop fleet-lead'
}

@test "fleet lead list shows the leads, what waits, and the probes" {
    export STUB_FLEET_ADMIN_OUT='{"fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_id": "aaaa", "epoch": 4, "superseded": null, "leads": [{"lead_id": "aaaaaaaa-0000-4000-8000-000000000001", "name": null, "role": "active", "urls": ["https://lead.example:8443"], "this_lead": true, "intermediate_not_after": "2031-11-27T00:00:00Z", "snapshot_at": null}, {"lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "name": "Staging", "role": "standby", "urls": ["https://192.0.2.20:8443"], "this_lead": false, "intermediate_not_after": "2031-12-01T00:00:00Z", "snapshot_at": "2027-01-15T08:10:00Z"}], "waiting": [{"token_id": "x", "lead_id": null, "lead_name": "Cabin", "urls": [], "state": "pending", "expires_at": "2027-01-15T09:00:00Z"}], "probes": {"active": 2, "on_epoch": 1}}\n'
    run "$CLI" fleet lead list
    [ "$status" -eq 0 ]
    [[ "$output" == *"lead list epoch 4"* ]]
    [[ "$output" == *"active   lead aaaaaaaa (this Pi): https://lead.example:8443"* ]]
    [[ "$output" == *"standby  Staging: https://192.0.2.20:8443; signs until 2031-12-01T00:00:00Z; registry copied 2027-01-15T08:10:00Z"* ]]
    [[ "$output" == *"waiting for approval: smoking-pi fleet lead approve Cabin"* ]]
    [[ "$output" == *"probes:  1 of 2 hold the current lead list"* ]]
    run bash -c "'$CLI' fleet lead list --json | python3 -c 'import json,sys; assert json.load(sys.stdin)[\"epoch\"] == 4'"
    [ "$status" -eq 0 ]
}

@test "fleet lead leave deletes only a lead state it positively reads as a standby" {
    export STUB_LEAD_VOLUME=1
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://192.0.2.20:8443\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    # Anything but a positive "standby that fleet lead join made": refused,
    # nothing stopped, nothing deleted.
    for case in fail empty nostate active retired unlisted standby-not-joined removed-first standby-led retired-led partial corrupt; do
        export STUB_FLEET_ADMIN_RC=0 STUB_FLEET_ADMIN_ERR=''
        case "$case" in
            fail) export STUB_FLEET_ADMIN_RC=1 STUB_FLEET_ADMIN_OUT='' STUB_FLEET_ADMIN_ERR='database is locked\n' ;;
            empty) export STUB_FLEET_ADMIN_OUT='{}\n' ;;
            nostate) export STUB_FLEET_ADMIN_OUT='not json\n' ;;
            active) export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "active", "joined_as": null}\n' ;;
            retired) export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "retired", "joined_as": "standby"}\n' ;;
            unlisted) export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "unlisted", "joined_as": "standby"}\n' ;;
            standby-not-joined) export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "standby", "joined_as": null}\n' ;;
            removed-first) export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "removed", "joined_as": null}\n' ;;
            # Joined as a standby, promoted, moved back (or stepped down) and
            # made a standby again: it keeps the key it led with.
            standby-led) export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "standby", "joined_as": "standby", "has_led": true}\n' ;;
            # The same, handed back by the planned move: retired, and removed
            # on the active lead, but this Pi has not heard so yet.
            retired-led) export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "retired", "joined_as": "standby", "has_led": true}\n' ;;
            partial) export STUB_FLEET_ADMIN_OUT='{"state": "partial"}\n' ;;
            corrupt) export STUB_FLEET_ADMIN_OUT='{"state": "corrupt"}\n' ;;
        esac
        : > "$DOCKER_LOG"
        run "$CLI" fleet lead leave --yes
        [ "$status" -eq 1 ] || { echo "case $case: status $status"; false; }
        [[ "$output" == *"Nothing was deleted"* ]] || { echo "case $case: $output"; false; }
        if grep -q 'volume rm\|stop fleet-lead\|rm -f' "$DOCKER_LOG"; then echo "case $case acted"; false; fi
        grep -q '^COMPOSE_PROFILES=.*fleet-lead' "$SMOKING_PI_ENV_FILE"
        case "$case" in standby-not-joined|removed-first)
            [[ "$output" == *"it was the fleet's first lead"* ]] || { echo "case $case: $output"; false; } ;;
        esac
        case "$case" in standby-led|retired-led)
            [[ "$output" == *"it led the fleet for a while"* ]] || { echo "case $case: $output"; false; }
            [[ "$output" == *"fleet lead remove NAME' first"* ]] || { echo "case $case: $output"; false; }
            # What it waits for, how long, and what to run then.
            [[ "$output" == *"until the active lead has removed it and this Pi has heard so"* ]] || { echo "case $case: $output"; false; }
            [[ "$output" == *"every 10 minutes while its lead service runs, so up to 10 minutes after the remove"* ]] || { echo "case $case: $output"; false; }
            [[ "$output" == *"smoking-pi restart fleet-lead' here asks at once"* ]] || { echo "case $case: $output"; false; }
            [[ "$output" == *"Then 'smoking-pi fleet lead leave' here again"* ]] || { echo "case $case: $output"; false; } ;;
        esac
        case "$case" in retired-led)
            [[ "$output" == *"This Pi's lead role is retired now"* ]] || { echo "case $case: $output"; false; }
            [[ "$output" != *"This Pi leads its fleet"* ]] || { echo "case $case: $output"; false; } ;;
        esac
    done
    # One that led, once the active lead removed it: deleted, and the text
    # says its signing key and its records from when it led go too.
    export STUB_FLEET_ADMIN_RC=0 STUB_FLEET_ADMIN_ERR='' STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "removed", "joined_as": "standby", "has_led": true, "name": "Staging"}\n'
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead leave --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"its SIGNING KEY, under which it issued probe certificates, and its RECORDS FROM WHEN IT LED are deleted too"* ]]
    grep -q 'volume rm pro_fleet-lead-state' "$DOCKER_LOG"
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://192.0.2.20:8443\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    # A standby the active lead removed (it joined as a standby): deleted.
    export STUB_FLEET_ADMIN_RC=0 STUB_FLEET_ADMIN_ERR='' STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "removed", "joined_as": "standby", "name": "Staging"}\n'
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead leave --yes
    [ "$status" -eq 0 ]
    grep -q 'volume rm pro_fleet-lead-state' "$DOCKER_LOG"
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://192.0.2.20:8443\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_ADMIN_RC=0 STUB_FLEET_ADMIN_ERR='' STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "standby", "joined_as": "standby", "name": "Staging"}\n'
    : > "$DOCKER_LOG"
    run bash -c "'$CLI' fleet lead leave < /dev/null"
    [ "$status" -eq 1 ]
    if grep -q 'volume rm' "$DOCKER_LOG"; then false; fi
    run "$CLI" fleet lead leave --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"no longer a lead"* ]]
    grep -q 'volume rm pro_fleet-lead-state' "$DOCKER_LOG"
    if grep -q '^COMPOSE_PROFILES=.*fleet-lead' "$SMOKING_PI_ENV_FILE"; then false; fi
    grep -qx 'FLEET_LEAD_URLS=' "$SMOKING_PI_ENV_FILE"
}

@test "fleet lead leave on a Pi that is also a probe: the agent's list back, or the setting kept" {
    export STUB_LEAD_VOLUME=1 STUB_FLEET_VOLUME=1
    printf 'COMPOSE_PROFILES=influxdb,fleet,fleet-lead\nFLEET_LEAD_URLS=https://192.0.2.20:8443\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "standby", "joined_as": "standby"}\n'
    # The agent's list cannot be read (the stub answers "no"): kept, and said.
    run "$CLI" fleet lead leave --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"FLEET_LEAD_URLS keeps https://192.0.2.20:8443"* ]]
    grep -qx 'FLEET_LEAD_URLS=https://192.0.2.20:8443' "$SMOKING_PI_ENV_FILE"
}

@test "fleet status on a probe that is also a standby says both roles" {
    printf 'COMPOSE_PROFILES=influxdb,fleet,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.0.2.20:8443\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_LEAD='{"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead": {"fleet_name": "Home", "nodes": {}, "role": "standby", "epoch": 4, "copy": {"state": "ok", "taken_at": "2027-01-15T08:10:00Z", "from": "https://lead.example:8443", "nodes": 2}}}'
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"role:       probe and standby lead: its agent reports and sends its data to the active lead"* ]]
    [[ "$output" == *"lead:       standby of fleet 0b1e2f3a-0000-4000-8000-000000000001 (Home)"* ]]
    [[ "$output" == *"copy:       the active lead's registry (2 node(s)), taken 2027-01-15T08:10:00Z from https://lead.example:8443"* ]]
    export STUB_FLEET_LEAD='{"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead": {"fleet_name": "Home", "nodes": {}, "role": "standby", "epoch": 4, "copy": {"state": "refused", "last_error": "not a standby"}}}'
    run "$CLI" fleet status
    [[ "$output" == *"copy:       REFUSED: not a standby"* ]]
    [[ "$output" == *"fleet lead leave"* ]]
}

@test "fleet status on a standby: its store is not used, and its list is as of the status time" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://192.0.2.20:8443\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_LEAD='{"role": "lead", "state": "serving", "at": 1800000000, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead": {"fleet_name": "Home", "nodes": {}, "role": "standby", "epoch": 6, "copy": {"state": "ok", "taken_at": "2027-01-15T07:58:27Z", "from": "https://lead.example:8443", "nodes": 1}, "store": {"state": "not_used", "detail": "a standby serves no probe and asks no store; once promoted (fleet lead promote) it keeps the probes'"'"' data in this Pi'"'"'s InfluxDB"}}}'
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"lead list:  epoch 6 as of 2027-01-15T08:00:00Z (this status is written every minute; the list changes at each copy below; 'smoking-pi fleet lead list' reads it now); this lead is standby"* ]]
    [[ "$output" == *"store:      not used: a standby serves no probe and asks no store"* ]]
    [[ "$output" != *"unreachable"* ]]
    # The time is the status file's own top-level "at", never the copy's.
    run bash -c "'$CLI' fleet status --json | python3 -c 'import json,sys; assert json.load(sys.stdin)[\"lead\"][\"as_of\"] == 1800000000'"
    [ "$status" -eq 0 ]
}

@test "fleet lead list on a standby counts the probes from its copy, with that copy's time" {
    local leads='"leads": [{"lead_id": "aaaaaaaa-0000-4000-8000-000000000001", "name": "Production", "role": "active", "urls": ["https://lead.example:8443"], "this_lead": false, "intermediate_not_after": "2031-11-27T00:00:00Z", "snapshot_at": null}, {"lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "name": "Staging", "role": "standby", "urls": ["https://192.0.2.20:8443"], "this_lead": true, "intermediate_not_after": "2031-12-01T00:00:00Z", "snapshot_at": null}], "waiting": []'
    export STUB_FLEET_ADMIN_OUT='{"fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "epoch": 7, "superseded": null, '"$leads"', "probes": {"source": "copy", "active": 1, "on_epoch": 1, "epoch": 7, "as_of": "2027-01-15T08:08:27Z"}}\n'
    run "$CLI" fleet lead list
    [ "$status" -eq 0 ]
    [[ "$output" == *"lead list epoch 7 (as of this lead's copy of the active lead's records, taken 2027-01-15T08:08:27Z)"* ]]
    [[ "$output" == *"probes:  1 of 1 held lead list epoch 7 when this lead's copy of the active lead's records was taken (2027-01-15T08:08:27Z); now: 'smoking-pi fleet lead list' on the active lead"* ]]
    [[ "$output" != *"hold the current lead list"* ]]
    export STUB_FLEET_ADMIN_OUT='{"fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "epoch": 7, "superseded": null, '"$leads"', "probes": {"source": "none", "active": 0, "on_epoch": 0, "epoch": null, "as_of": null}}\n'
    run "$CLI" fleet lead list
    [ "$status" -eq 0 ]
    [[ "$output" == *"Fleet 0b1e2f3a-0000-4000-8000-000000000001: lead list epoch 7"* ]]
    [[ "$output" != *"as of"* ]]
    [[ "$output" == *"probes:  this lead serves none and holds no copy of the active lead's records to count from"* ]]
}

@test "fleet lead promote: refused unless this Pi is a standby or a retired lead" {
    for out in '' '{"state": "none"}\n' '{"state": "lead", "role": "unlisted"}\n'; do
        export STUB_FLEET_ADMIN_OUT="$out"
        : > "$DOCKER_LOG"
        run "$CLI" fleet lead promote --yes
        [ "$status" -eq 1 ]
        if grep -q 'fleet.promote\|stop fleet-lead' "$DOCKER_LOG"; then false; fi
    done
}

@test "fleet lead promote: stop, promote, own URLs, the agent's old store dropped, start" {
    printf 'COMPOSE_PROFILES=influxdb,fleet,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.0.2.20:8443\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_VOLUME=1 STUB_FLEET_LEAD_ID=abc123
    export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "standby", "joined_as": "standby", "name": "Staging", "urls": ["https://192.0.2.20:8443"]}\n'
    export STUB_PROMOTE='{"promoted": true, "already": false, "epoch": 7, "urls": ["https://192.0.2.20:8443"], "old_lead": {"lead_id": "0ca55c2b-1111-4222-8333-444455556666", "name": null, "urls": ["https://192.0.2.10:8443", "https://100.64.0.10:8443"], "label": "lead 0ca55c2b", "described": "lead 0ca55c2b at https://192.0.2.10:8443 (also https://100.64.0.10:8443)"}}'
    run bash -c "'$CLI' fleet lead promote < /dev/null"
    [ "$status" -eq 1 ]
    if grep -q 'fleet.promote' "$DOCKER_LOG"; then false; fi
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead promote --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"This Pi is the fleet's lead (lead list epoch 7)"* ]]
    # A lead without a name: its short id and its first URL, never a joined list.
    [[ "$output" == *"The old lead, lead 0ca55c2b at https://192.0.2.10:8443 (also https://100.64.0.10:8443), is retired"* ]]
    [[ "$output" != *"8443,https"* ]]
    compose_calls | grep -n 'stop fleet-lead\|fleet.promote\|stop fleet-agent\|fleet.dropstore --force\|up -d --no-deps --force-recreate fleet-lead' | cut -d: -f2- > "$BATS_TEST_TMPDIR/order"
    head -1 "$BATS_TEST_TMPDIR/order" | grep -q 'stop fleet-lead'
    sed -n 2p "$BATS_TEST_TMPDIR/order" | grep -q 'fleet.promote'
    tail -1 "$BATS_TEST_TMPDIR/order" | grep -q 'force-recreate fleet-lead'
    grep -q 'fleet.dropstore --force' "$BATS_TEST_TMPDIR/order"
    grep -qx 'FLEET_LEAD_URLS=https://192.0.2.20:8443' "$SMOKING_PI_ENV_FILE"
}

PROMOTE_STANDBY='{"state": "lead", "role": "standby", "name": "Second", "urls": ["https://192.0.2.20:8443"]}'
PROMOTE_DONE='{"promoted": true, "already": false, "epoch": 7, "urls": ["https://192.0.2.20:8443"], "old_lead": {"lead_id": "0ca55c2b-1111-4222-8333-444455556666", "name": "First", "urls": ["https://192.0.2.10:8443"], "described": "First at https://192.0.2.10:8443"}}'
PLAN_RISK='{"risks": ["1 probe(s) keep no measurements of their own: Attic (971408b3). What they sent to First is only there"], "notes": []}'

@test "fleet lead promote: the probes whose history stays behind are named, and --yes alone is refused" {
    export STUB_FLEET_LEAD_ID=abc123 STUB_FLEET_LEAD_SELF="$PROMOTE_STANDBY" STUB_PROMOTE="$PROMOTE_DONE" STUB_PROMOTE_PLAN="$PLAN_RISK"
    run bash -c "'$CLI' fleet lead promote --yes < /dev/null"
    [ "$status" -eq 1 ]
    [[ "$output" == *"RISK: 1 probe(s) keep no measurements of their own: Attic (971408b3)"* ]]
    [[ "$output" == *"nothing changed"*"--yes --accept-risk"* ]]
    if grep -q 'fleet.promote\|stop fleet-lead' "$DOCKER_LOG"; then false; fi
    run bash -c "'$CLI' fleet lead promote --yes --accept-risk < /dev/null"
    [ "$status" -eq 0 ]
    [[ "$output" == *"This Pi is the fleet's lead (lead list epoch 7)"* ]]
    [[ "$output" == *"their history before this is on the old lead"*"fleet lead copy-history"* ]]
    compose_calls | grep -q 'fleet.promote'
}

@test "fleet lead promote: on a terminal the risk is typed, after the word promote" {
    command -v script >/dev/null || skip "no script(1)"
    export STUB_FLEET_LEAD_ID=abc123 STUB_FLEET_LEAD_SELF="$PROMOTE_STANDBY" STUB_PROMOTE="$PROMOTE_DONE" STUB_PROMOTE_PLAN="$PLAN_RISK"
    run bash -c "printf 'promote\nno\n' | script -qec \"'$CLI' fleet lead promote\" /dev/null"
    [[ "$output" == *"Type 'accept the risk'"*"Nothing changed."* ]]
    if grep -q 'fleet.promote' "$DOCKER_LOG"; then false; fi
    run bash -c "printf 'promote\naccept the risk\n' | script -qec \"'$CLI' fleet lead promote\" /dev/null"
    [[ "$output" == *"This Pi is the fleet's lead (lead list epoch 7)"* ]]
    compose_calls | grep -q 'fleet.promote'
}

@test "fleet lead promote: nothing left behind says nothing; what cannot be asked is a note" {
    export STUB_FLEET_LEAD_SELF="$PROMOTE_STANDBY" STUB_PROMOTE="$PROMOTE_DONE"
    STUB_PROMOTE_PLAN='{"risks": [], "notes": []}' run "$CLI" fleet lead promote --yes
    [ "$status" -eq 0 ]
    [[ "$output" != *"RISK:"* && "$output" != *"NOTE:"* && "$output" != *"copy-history"* ]]
    STUB_PROMOTE_PLAN='{"risks": [], "notes": ["First runs a release that does not say which"]}' run "$CLI" fleet lead promote --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"NOTE: First runs a release that does not say which"* ]]
    # A lead image older than promote-plan.
    run "$CLI" fleet lead promote --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"NOTE: which probes keep no measurements of their own could not be asked"* ]]
    [[ "$output" != *"invalid choice"* ]]
}

@test "fleet status on a lead: the probes whose history is not all here, and where the rest is" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_LEAD='{"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead": {"fleet_name": "Home", "nodes": {"active": 2}, "store": {"state": "ready", "retention_days": 0, "directory": {"state": "ok", "no_new_data": [], "history": [{"node_id": "971408b3", "node_name": "Attic", "starts": "2026-12-02T21:15:00Z", "missing": []}, {"node_id": "1a2b3c4d", "node_name": "Shed", "starts": null, "missing": [{"since": "2026-12-01T08:00:00Z", "until": "2026-12-02T21:15:00Z"}, {"since": "2026-12-04T08:00:00Z", "until": "2026-12-04T11:00:00Z"}]}]}}}}'
    run "$CLI" fleet status
    [[ "$output" == *"history:    not all here for Attic (starts 2026-12-02 21:15), Shed (lacks 2026-12-01 08:00 to 2026-12-02 21:15 and 1 more)"*"fleet lead copy-history"*"why the rest stays"* ]]
}

@test "fleet lead promote: a failed drop of the agent's old store is said, with the command to finish" {
    printf 'COMPOSE_PROFILES=influxdb,fleet,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.0.2.20:8443\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_VOLUME=1 STUB_FLEET_RC=1 STUB_FLEET_RESULT='{"dropped": false}'
    export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "active", "urls": ["https://192.0.2.20:8443"]}\n'
    run "$CLI" fleet lead promote
    [ "$status" -eq 3 ]
    [[ "$output" == *"still sends its data to the old lead"* ]]
    [[ "$output" == *"fleet lead promote' again here"* ]]
    [[ "$output" == *"STALLED after 10 minutes"* ]]
    compose_calls | grep -q 'force-recreate fleet-lead'
}

@test "fleet lead promote: a failure puts the lead service back and says to run it again" {
    export STUB_FLEET_LEAD_ID=abc123
    export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "standby", "joined_as": "standby", "urls": ["https://192.0.2.20:8443"]}\n'
    export STUB_PROMOTE='{"promoted": false, "code": "unreachable"}' STUB_PROMOTE_RC=1
    run "$CLI" fleet lead promote --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"Not promoted"* ]]
    compose_calls | grep -q 'up -d --no-deps fleet-lead'
    if compose_calls | grep -q 'fleet.dropstore'; then false; fi
}

@test "fleet lead promote on a Pi that is already the lead only finishes its own steps" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.0.2.99:8443\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "active", "urls": ["https://192.0.2.20:8443"]}\n'
    run "$CLI" fleet lead promote
    [ "$status" -eq 0 ]
    [[ "$output" == *"already the fleet's lead"* ]]
    if compose_calls | grep -q 'fleet.promote'; then false; fi
    grep -qx 'FLEET_LEAD_URLS=https://192.0.2.20:8443' "$SMOKING_PI_ENV_FILE"
}

SELF_JOINED='{"joined": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "site_id": "5e1e0000-0000-4000-8000-0000000000a1", "node_id": "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b", "lead_urls": ["https://192.0.2.10:8443"], "lead_in_use": "https://192.0.2.10:8443", "not_after": "2027-02-25T12:00:00Z", "store_received": false}'
LEAD_ENV='COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.0.2.10:8443\n'

# The join string never leaves the lead's admin command and the enrollment's stdin.
no_self_token_anywhere() {
    [[ "$output" != *SELFSECRET* ]]
    if grep -q SELFSECRET "$DOCKER_LOG" "$SMOKING_PI_ENV_FILE"; then false; fi
    # (every call's environment holds the stub's own STUB_FLEET_TOKEN)
    if grep SELFSECRET "$DOCKER_LOG.env" 2>/dev/null | grep -qv '^STUB_FLEET_TOKEN='; then false; fi
}

@test "fleet join --self: on the active lead its own agent joins with a string made there, never shown" {
    printf "$LEAD_ENV" > "$SMOKING_PI_ENV_FILE"
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://192.0.2.10:8443\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_TOKEN=spfleet1_SELFSECRETxyz
    # Not the active lead (a standby, a replaced lead): refused, nothing run,
    # and no node id created (the check comes first).
    for me in '{"state": "lead", "role": "standby"}' '{"state": "lead", "role": "active", "superseded": true}' '{"state": "none"}'; do
        : > "$DOCKER_LOG"
        STUB_FLEET_LEAD_SELF="$me" run "$CLI" fleet join --self
        [ "$status" -eq 1 ]
        [[ "$output" == *"Only the fleet's active lead joins its own fleet this way"* ]]
        if grep -q 'fleet.join\|fleet.admin token' "$DOCKER_LOG"; then false; fi
        if grep -q '^FLEET_NODE_ID=' "$SMOKING_PI_ENV_FILE"; then false; fi
    done
    printf "$LEAD_ENV" > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_LEAD_SELF='{"state": "lead", "role": "active", "superseded": false}'
    # A dedicated lead keeps its own data out of the fleet: nothing to join.
    printf 'FLEET_LEAD_MODE=dedicated\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet join --self
    [ "$status" -eq 1 ]
    [[ "$output" == *"dedicated"* ]]
    sed -i '/^FLEET_LEAD_MODE=/d' "$SMOKING_PI_ENV_FILE"
    # Whether the agent is enrolled cannot be checked: nothing is tried.
    : > "$DOCKER_LOG"
    STUB_FLEET_VOLUME=1 STUB_FLEET_ENROLLED_FAIL=1 run "$CLI" fleet join --self
    [ "$status" -eq 1 ]
    [[ "$output" == *"could not be checked"*"nothing was tried"* ]]
    if grep -q 'fleet.join\|fleet.admin token' "$DOCKER_LOG"; then false; fi
    : > "$DOCKER_LOG"; rm -f "$DOCKER_LOG.token"
    export STUB_FLEET_RESULT="$SELF_JOINED"
    run "$CLI" fleet join --self
    [ "$status" -eq 0 ]
    [[ "$output" == *"this lead gives it no store, since its data is this lead's own bucket"* ]]
    [[ "$output" == *"Joined fleet 0b1e2f3a-0000-4000-8000-000000000001"* ]]
    # The string went from the lead's admin command to the enrollment's stdin, nowhere else.
    compose_calls | grep -q 'fleet-lead python -m fleet.admin token$'
    [ "$(cat "$DOCKER_LOG.token")" -eq 1 ]
    grep -qx 'spfleet1_SELFSECRETxyz' "$DOCKER_LOG.fleet-stdin"
    no_self_token_anywhere
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet-lead,fleet' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_URLS=https://192.0.2.10:8443' "$SMOKING_PI_ENV_FILE"
    # Enrolled and on: nothing to do, nothing run again.
    : > "$DOCKER_LOG"; rm -f "$DOCKER_LOG.fleet-stdin"
    STUB_FLEET_VOLUME=1 STUB_FLEET_ENROLLED=1 run "$CLI" fleet join --self
    [ "$status" -eq 0 ]
    [[ "$output" == *"already enrolled and on: nothing to do"* ]]
    if grep -q 'fleet.join\|fleet.admin token' "$DOCKER_LOG"; then false; fi
    # Enrolled but its profile off: turned on, no new join.
    printf "$LEAD_ENV" > "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    STUB_FLEET_VOLUME=1 STUB_FLEET_ENROLLED=1 run "$CLI" fleet join --self
    [ "$status" -eq 0 ]
    [[ "$output" == *"enrolled but turned off: turning it on"* ]]
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet-lead,fleet' "$SMOKING_PI_ENV_FILE"
    if grep -q 'fleet.join\|fleet.admin token' "$DOCKER_LOG"; then false; fi
}

# A fleet with a standby: the join answer lists every lead, the standby's
# addresses after the active lead's own.
TWO_LEADS_JOINED='{"joined": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "site_id": "5e1e0000-0000-4000-8000-0000000000a1", "node_id": "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b", "lead_urls": ["https://192.168.1.10:8443", "https://100.64.0.10:8443", "https://192.168.1.11:8443", "https://100.64.0.11:8443"], "lead_in_use": "https://192.168.1.10:8443", "not_after": "2027-02-25T12:00:00Z", "store_received": false}'

@test "fleet join on a Pi that runs a lead keeps FLEET_LEAD_URLS: the lead's own addresses, never the whole list" {
    # --self on an active lead whose fleet has a standby.
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.168.1.10:8443,https://100.64.0.10:8443\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_TOKEN=spfleet1_SELFSECRETxyz
    export STUB_FLEET_LEAD_SELF='{"state": "lead", "role": "active", "superseded": false}'
    export STUB_FLEET_RESULT="$TWO_LEADS_JOINED"
    : > "$DOCKER_LOG"
    run "$CLI" fleet join --self
    [ "$status" -eq 0 ]
    [[ "$output" == *"FLEET_LEAD_URLS kept: https://192.168.1.10:8443,https://100.64.0.10:8443"* ]]
    grep -qx 'FLEET_LEAD_URLS=https://192.168.1.10:8443,https://100.64.0.10:8443' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet-lead,fleet' "$SMOKING_PI_ENV_FILE"
    # The lead is not restarted: nothing it reads changed.
    if compose_calls | grep -q 'force-recreate\|up .* fleet-lead'; then false; fi
    no_self_token_anywhere
    # A plain join on a standby that is also a probe keeps its own addresses too.
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.168.1.11:8443,https://100.64.0.11:8443\n' > "$SMOKING_PI_ENV_FILE"
    unset STUB_FLEET_LEAD_SELF
    : > "$DOCKER_LOG"
    run "$CLI" fleet join <<< "spfleet1_SELFSECRETxyz"
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_URLS=https://192.168.1.11:8443,https://100.64.0.11:8443' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet-lead,fleet' "$SMOKING_PI_ENV_FILE"
    if compose_calls | grep -q 'force-recreate\|up .* fleet-lead'; then false; fi
    # A probe-only Pi still records the whole list (its last resort).
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet join <<< "spfleet1_SELFSECRETxyz"
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_URLS=https://192.168.1.10:8443,https://100.64.0.10:8443,https://192.168.1.11:8443,https://100.64.0.11:8443' "$SMOKING_PI_ENV_FILE"
    # A lead whose service is off but kept (its state volume; `disable
    # fleet-lead` keeps the setting for `enable`): join and leave keep it too.
    export STUB_LEAD_VOLUME=1
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.168.1.10:8443\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet join <<< "spfleet1_SELFSECRETxyz"
    [ "$status" -eq 0 ]
    [[ "$output" == *"FLEET_LEAD_URLS kept: https://192.168.1.10:8443"* ]]
    grep -qx 'FLEET_LEAD_URLS=https://192.168.1.10:8443' "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_RESULT='{"left": true, "told_lead": true}'
    run "$CLI" fleet leave
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_URLS=https://192.168.1.10:8443' "$SMOKING_PI_ENV_FILE"
}

@test "fleet join --self: a lead that does not answer is tried again with one string, then the likely cause is said" {
    printf "$LEAD_ENV" > "$SMOKING_PI_ENV_FILE"
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.before"
    export STUB_FLEET_LEAD_SELF='{"state": "lead", "role": "active"}' STUB_FLEET_TOKEN=spfleet1_SELFSECRETxyz
    export STUB_FLEET_RESULT='{"joined": false, "code": "unreachable"}' STUB_FLEET_RC=1 STUB_FLEET_LEAD_ID=abc123
    run "$CLI" fleet join --self
    [ "$status" -eq 1 ]
    [ "$(compose_calls | grep -c 'fleet-agent python -m fleet.join')" -eq 6 ]
    [ "$(grep -c '^sleep 6$' "$DOCKER_LOG")" -eq 5 ]
    [ "$(cat "$DOCKER_LOG.token")" -eq 1 ]
    [[ "$output" == *"trying again in 6 s"* ]]
    [[ "$output" == *"this host's firewall or the route to that address is the likely cause"*"Reaching the lead"* ]]
    [[ "$output" == *"stays unused on this lead until it expires (15 minutes)"* ]]
    no_self_token_anywhere
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.before"
    # Refused at once for another reason: not tried again, nothing released.
    : > "$DOCKER_LOG"; rm -f "$DOCKER_LOG.token"
    STUB_FLEET_RESULT='{"joined": false, "code": "node_exists"}' run "$CLI" fleet join --self
    [ "$(compose_calls | grep -c 'fleet-agent python -m fleet.join')" -eq 1 ]
    if compose_calls | grep -q 'fleet.admin revoke'; then false; fi
    [[ "$output" != *"firewall"* ]]
    no_self_token_anywhere
}

@test "fleet join --self: an answer lost after the lead enrolled it is released and joined once more" {
    printf "$LEAD_ENV" > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_LEAD_SELF='{"state": "lead", "role": "active"}' STUB_FLEET_TOKEN=spfleet1_SELFSECRETxyz
    # unreachable (the lead committed, the answer was lost), then the same
    # string is spent, then a fresh one after the release joins.
    export STUB_FLEET_RESULTS='1 {"joined": false, "code": "unreachable"}|1 {"joined": false, "code": "token_invalid"}|0 '"$SELF_JOINED"
    run "$CLI" fleet join --self
    [ "$status" -eq 0 ]
    [[ "$output" == *"lost the lead's answer"* ]]
    compose_calls | grep -q 'fleet.admin revoke 6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b'
    [ "$(cat "$DOCKER_LOG.token")" -eq 2 ]
    [[ "$output" == *"Joined fleet"* ]]
    no_self_token_anywhere
    # The release refused: said, with the two commands; once only.
    printf "$LEAD_ENV" > "$SMOKING_PI_ENV_FILE"
    : > "$DOCKER_LOG"; rm -f "$DOCKER_LOG.runs" "$DOCKER_LOG.token"
    STUB_FLEET_REVOKE_RC=1 STUB_FLEET_RESULTS='1 {"joined": false, "code": "unreachable"}|1 {"joined": false, "code": "node_exists"}' run "$CLI" fleet join --self
    [ "$status" -eq 1 ]
    [[ "$output" == *"fleet revoke 6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b' here, then 'smoking-pi fleet join --self'"* ]]
    [ "$(compose_calls | grep -c 'fleet.admin revoke')" -eq 1 ]
    no_self_token_anywhere
}

@test "fleet lead promote: this Pi's own agent joins the fleet it now leads, unless it is a probe already" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.0.2.20:8443\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "standby", "name": "Staging", "urls": ["https://192.0.2.20:8443"]}\n'
    export STUB_PROMOTE='{"promoted": true, "already": false, "epoch": 7, "urls": ["https://192.0.2.20:8443"], "old_lead": {"lead_id": "0ca55c2b-1111-4222-8333-444455556666", "name": "Home", "urls": ["https://192.0.2.10:8443"], "described": "Home at https://192.0.2.10:8443"}}'
    # The promote's own lead-self call reads standby; from the second on
    # (once promoted), active.
    export STUB_FLEET_LEAD_SELF='{"state": "lead", "role": "active"}' STUB_FLEET_LEAD_SELF_FROM=2 STUB_FLEET_TOKEN=spfleet1_SELFSECRETxyz
    export STUB_FLEET_RESULT='{"joined": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "site_id": "5e1e0000-0000-4000-8000-0000000000a1", "node_id": "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b", "lead_urls": ["https://192.0.2.20:8443"], "lead_in_use": "https://192.0.2.20:8443", "not_after": "2027-02-25T12:00:00Z", "store_received": false}'
    run "$CLI" fleet lead promote --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"This Pi's own fleet agent joins the fleet it leads"* ]]
    [[ "$output" == *"Joined fleet"* ]]
    [[ "$output" == *"This Pi is the fleet's lead (lead list epoch 7)"* ]]
    [[ "$output" == *"The old lead's own measurements follow it here if its agent is in the fleet"* ]]
    compose_calls | grep -n 'fleet.promote\|force-recreate fleet-lead\|fleet-agent python -m fleet.join' | cut -d: -f2- > "$BATS_TEST_TMPDIR/order"
    sed -n 1p "$BATS_TEST_TMPDIR/order" | grep -q 'fleet.promote'
    sed -n 2p "$BATS_TEST_TMPDIR/order" | grep -q 'force-recreate fleet-lead'
    sed -n 3p "$BATS_TEST_TMPDIR/order" | grep -q 'fleet.join'
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet-lead,fleet' "$SMOKING_PI_ENV_FILE"
    no_self_token_anywhere
    # Its agent a probe already, and on (it drops its old store, as before): no join.
    : > "$DOCKER_LOG"; rm -f "$DOCKER_LOG.lead-self" "$DOCKER_LOG.fleet-stdin"
    STUB_FLEET_VOLUME=1 STUB_FLEET_ENROLLED=1 run "$CLI" fleet lead promote --yes
    [ "$status" -eq 0 ]
    [[ "$output" != *"own fleet agent joins"* ]]
    compose_calls | grep -q 'fleet.dropstore --force'
    if compose_calls | grep -q 'fleet-agent python -m fleet.join'; then false; fi
    # A join that fails is a note: the promote still succeeds.
    : > "$DOCKER_LOG"; rm -f "$DOCKER_LOG.lead-self" "$DOCKER_LOG.fleet-stdin"
    STUB_FLEET_RESULT='{"joined": false, "code": "token_invalid"}' STUB_FLEET_RC=1 run "$CLI" fleet lead promote --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"Note: this Pi's own agent is not in the fleet"*"fleet join --self"* ]]
    # Joined, but its agent did not start (fleet join's 3): said as such.
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.0.2.20:8443\n' > "$SMOKING_PI_ENV_FILE"
    : > "$DOCKER_LOG"; rm -f "$DOCKER_LOG.lead-self" "$DOCKER_LOG.fleet-stdin"
    STUB_UP_FAIL_MATCH=--remove-orphans run "$CLI" fleet lead promote --yes
    [[ "$output" == *"Note: this Pi's own agent is in the fleet, but the step above is left"* ]]
    [[ "$output" != *"own agent is not in the fleet"* ]]
}

@test "fleet init: this Pi's own agent joins the fleet it leads; a dedicated lead's does not" {
    export STUB_FLEET_ADMIN_OUT="$FLEET_MADE"
    export STUB_FLEET_LEAD_SELF='{"state": "lead", "role": "active"}' STUB_FLEET_TOKEN=spfleet1_SELFSECRETxyz
    export STUB_FLEET_RESULT='{"joined": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "site_id": "5e1e0000-0000-4000-8000-0000000000a1", "node_id": "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b", "lead_urls": ["https://lead.example:8443"], "lead_in_use": "https://lead.example:8443", "not_after": "2027-02-25T12:00:00Z", "store_received": false}'
    run "$CLI" fleet init --url https://lead.example:8443 --name Home
    [ "$status" -eq 0 ]
    [[ "$output" == *"Created fleet"* ]]
    [[ "$output" == *"Joined fleet 0b1e2f3a-0000-4000-8000-000000000001"* ]]
    [[ "$output" == *"fleet token"* ]]
    compose_calls | grep -q 'fleet-agent python -m fleet.join'
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp,fleet-lead,fleet' "$SMOKING_PI_ENV_FILE"
    no_self_token_anywhere
    # No join string to be had (the lead refused): a note, the fleet still made.
    printf 'COMPOSE_PROFILES=influxdb,mcp\nPOSTGRES_USER=smokeping\n' > "$SMOKING_PI_ENV_FILE"
    : > "$DOCKER_LOG"; rm -f "$DOCKER_LOG.fleet-stdin"
    STUB_FLEET_TOKEN= run "$CLI" fleet init --url https://lead.example:8443 --name Home
    [ "$status" -eq 0 ]
    [[ "$output" == *"Note: this Pi's own agent is not in the fleet"* ]]
    grep -qx 'COMPOSE_PROFILES=influxdb,mcp,fleet-lead' "$SMOKING_PI_ENV_FILE"
    # Dedicated: its own data stays out of the fleet by choice; nothing joins.
    printf 'COMPOSE_PROFILES=influxdb,mcp\nFLEET_LEAD_MODE=dedicated\n' > "$SMOKING_PI_ENV_FILE"
    : > "$DOCKER_LOG"
    run "$CLI" fleet init --url https://lead.example:8443 --name Home
    [ "$status" -eq 0 ]
    [[ "$output" != *"own fleet agent joins"* ]]
    if compose_calls | grep -q 'fleet.join\|fleet.admin token'; then false; fi
}

@test "fleet status on the active lead whose own agent is not in its fleet says what that costs" {
    printf "$LEAD_ENV" > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_LEAD='{"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead": {"fleet_name": "Home", "nodes": {}, "role": "active", "epoch": 3}}'
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"enrolled:   no, or its agent is off: its own measurements would not follow the lead role to another Pi ('smoking-pi fleet join --self' does both)"* ]]
    # A replaced lead (which join --self refuses): no such hint.
    STUB_FLEET_LEAD='{"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead": {"fleet_name": "Home", "nodes": {}, "role": "active", "epoch": 3, "superseded": {"epoch": 4, "lead_id": "x", "at": "2027-01-15T08:00:00Z"}}}' run "$CLI" fleet status
    [[ "$output" != *"join --self"* ]]
    [[ "$output" == *"enrolled:   no, or its agent is off: this host is not the fleet's active lead"* ]]
    printf 'FLEET_LEAD_MODE=dedicated\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet status
    [[ "$output" == *"enrolled:   not needed (this host is the lead)"* ]]
}

@test "fleet status on a retired or a standby lead whose own agent is off: its measurements reach no other lead" {
    local role
    for role in retired standby; do
        printf "$LEAD_ENV" > "$SMOKING_PI_ENV_FILE"
        export STUB_FLEET_LEAD="{\"role\": \"lead\", \"state\": \"serving\", \"fleet_id\": \"0b1e2f3a-0000-4000-8000-000000000001\", \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"$role\", \"epoch\": 3}}"
        run "$CLI" fleet status
        [ "$status" -eq 0 ]
        [[ "$output" == *"enrolled:   no, or its agent is off: this host is not the fleet's active lead, so its own measurements reach that lead only through its agent (sudo smoking-pi enable fleet, then look at this line again)"* ]]
        [[ "$output" != *"this host is the lead)"* ]]
        # Its own measurements are to stay out of the fleet, or there are none.
        printf 'FLEET_LEAD_MODE=dedicated\n' >> "$SMOKING_PI_ENV_FILE"
        run "$CLI" fleet status
        [[ "$output" == *"enrolled:   not needed (FLEET_LEAD_MODE=dedicated: this host's own measurements stay out of the fleet)"* ]]
        printf 'SMOKING_PI_ROLE=lead\n' >> "$SMOKING_PI_ENV_FILE"
        run "$CLI" fleet status
        [[ "$output" == *"enrolled:   not needed (this host measures nothing)"* ]]
    done
}

@test "fleet status on a lead that alerts for no probe names the probes with no store, and what to run" {
    lead_with() {
        export STUB_FLEET_LEAD="{\"role\": \"lead\", \"state\": \"serving\", \"fleet_id\": \"0b1e2f3a-0000-4000-8000-000000000001\", \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {\"active\": 2}, \"role\": \"active\", \"epoch\": 3, \"store\": {\"state\": \"ready\"}, $1}}"
    }
    printf "$LEAD_ENV" > "$SMOKING_PI_ENV_FILE"
    lead_with '"alerts_for_probes": false, "probes_with_no_store": ["Attic", "Cabin"]'
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"NO ALERTS:  nothing alerts for Attic, Cabin: a probe with no store runs no alerter, and alerts are off on this lead: smoking-pi enable alerts"* ]]
    printf 'SMOKING_PI_ROLE=lead\nFLEET_LEAD_MODE=dedicated\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet status
    [[ "$output" == *"this dedicated lead runs none either. To have alerts, give the probe its store again: on it, smoking-pi role probe --store, then smoking-pi enable alerts if it says that its own are off"* ]]
    [[ "$output" != *"alerts are off on this lead"* ]]
    # With no such probe, with alerts on, and from a lead too old to say.
    local facts
    for facts in '"alerts_for_probes": false, "probes_with_no_store": []' \
            '"alerts_for_probes": true, "probes_with_no_store": ["Cabin"]' '"nodes_ahead": 0'; do
        lead_with "$facts"
        run "$CLI" fleet status
        [ "$status" -eq 0 ]
        [[ "$output" != *"NO ALERTS"* ]]
    done
}

@test "fleet lead promote --old-lead-gone: says what is lost, needs the fleet's name, then takes the role" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://192.0.2.20:8443\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_LEAD_ID=abc123
    export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "standby", "name": "Staging", "urls": ["https://192.0.2.20:8443"]}\n'
    export STUB_PROMOTE='{"preview": true, "fleet_name": "Home fleet", "role": "standby", "as_of": "2027-01-15T08:00:00Z", "age_seconds": 2400, "age_text": "40 min old", "needs_ack": false, "risks": [], "known_epoch": 8, "copy": {"state": "failing", "taken_at": "2027-01-15T08:00:00Z", "failures": 4, "last_error": "https://192.0.2.10:8443: timeout"}, "nodes": 3, "old_lead": {"lead_id": "x", "name": "Home", "urls": ["https://192.0.2.10:8443"], "label": "Home", "described": "Home at https://192.0.2.10:8443"}, "promoted": true, "unplanned": true, "epoch": 9, "urls": ["https://192.0.2.20:8443"]}'
    # Not on a terminal, no name: what it would do, nothing changed.
    run bash -c "'$CLI' fleet lead promote --old-lead-gone < /dev/null"
    [ "$status" -eq 1 ]
    [[ "$output" == *"No lead of this fleet answers, from this Pi, at the address(es) of the active lead, Home at https://192.0.2.10:8443."* ]]
    [[ "$output" == *"taken at 2027-01-15T08:00:00Z: it is 40 min old (3 probe(s)). Enrollments, labels and REVOCATIONS"* ]]
    [[ "$output" == *"Its copy loop: failing, last success 2027-01-15T08:00:00Z, 4 failure(s) in a row, last error: https://192.0.2.10:8443: timeout"* ]]
    [[ "$output" == *"a broken path between these two Pis rather than a dead lead"* ]]
    [[ "$output" == *"REVOKE THEM AGAIN"* ]]
    [[ "$output" == *"Nothing is deleted"* ]]
    [[ "$output" == *"--fleet-name NAME"* ]]
    if [[ "$output" == *"--accept-risk"* ]]; then false; fi
    if grep -q -- '--confirm\|stop fleet-lead' "$DOCKER_LOG"; then false; fi
    # The wrong name: nothing changed.
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead promote --old-lead-gone --fleet-name "Home"
    [ "$status" -eq 1 ]
    [[ "$output" == *"not the fleet's name"* ]]
    if grep -q -- '--confirm\|stop fleet-lead' "$DOCKER_LOG"; then false; fi
    # The name: stop, promote with it, own URLs, start.
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead promote --old-lead-gone --fleet-name "Home fleet"
    [ "$status" -eq 0 ]
    [[ "$output" == *"without the old lead"* ]]
    [[ "$output" == *"REVOKE AGAIN, here, any probe you revoked on the old lead after 2027-01-15T08:00:00Z"* ]]
    [[ "$output" == *"adopted"* ]]
    [[ "$output" == *"steps down by itself"* ]]
    [[ "$output" == *"fleet lead standby Home"* ]]
    compose_calls | grep -n 'stop fleet-lead\|fleet.promote --old-lead-gone --confirm Home fleet\|force-recreate fleet-lead' | cut -d: -f2- > "$BATS_TEST_TMPDIR/order"
    grep -c . "$BATS_TEST_TMPDIR/order" | grep -qx 3
    head -1 "$BATS_TEST_TMPDIR/order" | grep -q 'stop fleet-lead'
    tail -1 "$BATS_TEST_TMPDIR/order" | grep -q 'force-recreate fleet-lead'
}

@test "fleet lead promote --old-lead-gone: each risk is shown and needs a second acknowledgement; --yes is refused" {
    export STUB_FLEET_LEAD_ID=abc123
    export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "retired", "urls": ["https://192.0.2.20:8443"]}\n'
    export STUB_PROMOTE='{"preview": true, "fleet_name": "Home fleet", "role": "retired", "as_of": "2027-01-15T08:00:00Z", "age_seconds": 11520, "age_text": "3 h 12 min old", "needs_ack": true, "risks": ["the records this Pi would lead from are 3 h 12 min old (more than 60 minutes): enrollments, labels and revocations made on the old lead since then are not on this Pi.", "something answers at https://192.0.2.30:8443, but it is not this fleet'"'"'s lead (no TLS at all)"], "notes": ["nothing accepted a connection at https://192.0.2.31:8443 within 5 s: from here, a Pi that is off and a firewall dropping this Pi'"'"'s packets look the same."], "known_epoch": 8, "copy": null, "nodes": 3, "old_lead": {"lead_id": "x", "name": "Cabin", "urls": ["https://192.0.2.30:8443", "https://192.0.2.31:8443"]}, "promoted": true, "unplanned": true, "epoch": 9, "urls": ["https://192.0.2.20:8443"]}'
    run "$CLI" fleet lead promote --old-lead-gone --yes
    [ "$status" -eq 2 ]
    [[ "$output" == *"--yes does not apply to --old-lead-gone"* ]]
    run bash -c "'$CLI' fleet lead promote --old-lead-gone --fleet-name 'Home fleet' < /dev/null"
    [ "$status" -eq 1 ]
    [[ "$output" == *"last knew the fleet at lead list epoch 8, when it handed the lead role over at 2027-01-15T08:00:00Z (3 h 12 min old)"* ]]
    # A lead image older than the command sends no "described": its URLs.
    [[ "$output" == *"at the address(es) of the active lead, https://192.0.2.30:8443, https://192.0.2.31:8443."* ]]
    [[ "$output" == *"RISK: the records this Pi would lead from are 3 h 12 min old"* ]]
    [[ "$output" == *"RISK: something answers at https://192.0.2.30:8443, but it is not this fleet's lead (no TLS at all)"* ]]
    [[ "$output" == *"NOTE: nothing accepted a connection at https://192.0.2.31:8443 within 5 s: from here, a Pi that is off and a firewall dropping this Pi's packets look the same."* ]]
    [[ "$output" == *"run it again with --accept-risk as well"* ]]
    if grep -q -- '--confirm\|stop fleet-lead' "$DOCKER_LOG"; then false; fi
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead promote --old-lead-gone --fleet-name "Home fleet" --accept-risk
    [ "$status" -eq 0 ]
    compose_calls | grep -q -- '--confirm Home fleet --accept-risk'
}

@test "fleet lead promote --old-lead-gone: refused while the old lead answers, and on the active lead" {
    export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "standby", "urls": ["https://192.0.2.20:8443"]}\n'
    export STUB_PROMOTE='{"promoted": false, "code": "old_lead_answers"}' STUB_PROMOTE_RC=1
    run "$CLI" fleet lead promote --old-lead-gone --fleet-name "Home fleet"
    [ "$status" -eq 1 ]
    [[ "$output" == *"Not promoted"* ]]
    if grep -q -- '--confirm\|stop fleet-lead' "$DOCKER_LOG"; then false; fi
    export STUB_FLEET_ADMIN_OUT='{"state": "lead", "role": "active", "urls": ["https://192.0.2.20:8443"]}\n'
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead promote --old-lead-gone --fleet-name "Home fleet"
    [ "$status" -eq 1 ]
    [[ "$output" == *"no lead to replace"* ]]
    if grep -q 'fleet.promote' "$DOCKER_LOG"; then false; fi
}

@test "fleet lead standby asks, and restarts the lead around the change" {
    export STUB_FLEET_ADMIN_OUT='{"lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "name": "Home", "urls": ["https://192.0.2.10:8443"], "label": "Home", "described": "Home at https://192.0.2.10:8443", "standby": false}\n'
    run bash -c "'$CLI' fleet lead standby Home < /dev/null"
    [ "$status" -eq 1 ]
    if grep -q -- '--confirm' "$DOCKER_LOG"; then false; fi
    export STUB_FLEET_LEAD_ID=abc123
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead standby Home --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"This makes Home at https://192.0.2.10:8443 (a retired lead; id 1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a) a standby again"* ]]
    compose_calls | grep -n 'stop fleet-lead\|fleet.admin lead-standby 1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a --confirm\|up -d --no-deps fleet-lead' | cut -d: -f2- > "$BATS_TEST_TMPDIR/order"
    grep -c . "$BATS_TEST_TMPDIR/order" | grep -qx 3
    head -1 "$BATS_TEST_TMPDIR/order" | grep -q 'stop fleet-lead'
    # The service did not stop: nothing is written under it.
    export STUB_LEAD_STOP_RC=1
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead standby Home --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"did not stop"*"nothing was changed"* ]]
    if compose_calls | grep -q -- '--confirm\|up -d'; then false; fi
}

# What `fleet.admin share-history` answers with --with: the reader now, the new one.
share_out() {
    local id=1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a key
    key="$(printf 'ab%.0s' {1..32})"
    printf '{"reader": %s, "new": {"lead_id": "%s", "name": %s, "described": "%s", "role": %s, "removed": %s, "replaces": %s, "key_sha256": "%s", "until": "2027-01-08T10:00:00Z", "value": "%s:%s,2027-01-01T10:00:00Z"}}\\n' \
        "${READER:-null}" "$id" "${NAME:-null}" "${DESCRIBED:-lead 1d2c3b4a}" "${ROLE:-null}" "${REMOVED:-false}" "${REPLACES:-null}" "$key" "$id" "$key"
}

@test "fleet lead share-history --with shows the lead, its id and its key, asks, and writes the setting" {
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_SERVICES='grafana\nfleet-lead\n'
    local id=1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a key; key="$(printf 'ab%.0s' {1..32})"
    STUB_FLEET_ADMIN_OUT="$(NAME='"Attic"' DESCRIBED='Attic at https://192.0.2.20:8443' ROLE='"active"' REPLACES='"Shed at https://192.0.2.30:8443"' share_out)"
    export STUB_FLEET_ADMIN_OUT
    run bash -c "'$CLI' fleet lead share-history --with $id:$key < /dev/null"
    [ "$status" -eq 1 ]
    [[ "$output" == *"Attic at https://192.0.2.20:8443"*"$id"*"$key"* ]]
    [[ "$output" == *"this ends it for Shed at https://192.0.2.30:8443"* ]]
    if grep -q '^FLEET_LEAD_SHARE_HISTORY=' "$SMOKING_PI_ENV_FILE"; then false; fi
    if compose_calls | grep -q ' up '; then false; fi
    run "$CLI" fleet lead share-history --with "$id:$key" --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"until 2027-01-08T10:00:00Z"*"copy-history"*"share-history --stop"* ]]
    compose_calls | grep -q "fleet.admin share-history --with $id:$key"
    grep -qx "FLEET_LEAD_SHARE_HISTORY=$id:$key,2027-01-01T10:00:00Z" "$SMOKING_PI_ENV_FILE"
    compose_calls | grep -q 'up -d fleet-lead'
}

@test "fleet lead share-history --with says when the lead is unknown here, or was removed" {
    local with; with="1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a:$(printf 'ab%.0s' {1..32})"
    STUB_FLEET_ADMIN_OUT="$(share_out)"; export STUB_FLEET_ADMIN_OUT
    run "$CLI" fleet lead share-history --with "$with" --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"is not on this one's list of leads"* ]]
    [[ "$output" != *"WARNING"* ]]
    STUB_FLEET_ADMIN_OUT="$(REMOVED=true share_out)"
    run "$CLI" fleet lead share-history --with "$with" --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"WARNING: that lead was removed from the fleet"* ]]
}

@test "fleet lead share-history writes nothing it was refused, or that names nobody" {
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    export STUB_FLEET_ADMIN_RC=1 STUB_FLEET_ADMIN_OUT=''
    run "$CLI" fleet lead share-history --with Attic --yes
    [ "$status" -eq 1 ]
    export STUB_FLEET_ADMIN_RC=0 STUB_FLEET_ADMIN_OUT='{"reader": null, "new": {"lead_id": "x", "value": "true"}}\n'
    run "$CLI" fleet lead share-history --with Attic --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"takes LEAD_ID:KEY_SHA256,SINCE"*"nothing changed"* ]]
    if grep -q '^FLEET_LEAD_SHARE_HISTORY=' "$SMOKING_PI_ENV_FILE"; then false; fi
    for bad in "--with" "--with x --stop" "Attic"; do
        # shellcheck disable=SC2086  # the words are the test
        run "$CLI" fleet lead share-history $bad
        [ "$status" -eq 2 ]
    done
}

@test "fleet lead share-history alone says who may read, and --stop ends it" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_SERVICES='grafana\nfleet-lead\n' STUB_FLEET_ADMIN_OUT='{"reader": null}\n'
    run "$CLI" fleet lead share-history
    [ "$status" -eq 0 ]
    [[ "$output" == *"No lead may read"*"copy-history"* ]]
    echo "FLEET_LEAD_SHARE_HISTORY=x" >> "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_ADMIN_OUT='{"reader": {"lead_id": "L", "key_sha256": "K", "said": "Attic may read it since A, until B"}}\n'
    run "$CLI" fleet lead share-history
    [[ "$output" == *"Attic may read it since A, until B"*"L"*"K"* ]]
    STUB_FLEET_LEAD='{"state": "serving", "lead": {"role": "retired", "epoch": 2, "history_reader": {"said": "Attic may read it since A, until B"}}}' run "$CLI" fleet status
    [[ "$output" == *"shared:     its history: Attic may read it since A, until B"* ]]
    run "$CLI" fleet lead share-history --stop
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_SHARE_HISTORY=' "$SMOKING_PI_ENV_FILE"
    compose_calls | grep -q 'up -d fleet-lead'
}

@test "fleet lead share-history --stop that could not be applied says so, and the next one applies it" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_SHARE_HISTORY=x\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_SERVICES='grafana\nfleet-lead\n' STUB_UP_FAIL_MATCH=fleet-lead
    for _ in 1 2; do
        run "$CLI" fleet lead share-history --stop
        [ "$status" -eq 1 ]
        [[ "$output" == *"Written, but not applied"*"goes by who could read before"* ]]
        [[ "$output" != *"No lead may read"* ]]
    done
    grep -qx 'FLEET_LEAD_SHARE_HISTORY=' "$SMOKING_PI_ENV_FILE"
    : > "$DOCKER_LOG"
    STUB_UP_FAIL_MATCH="" run "$CLI" fleet lead share-history --stop
    [ "$status" -eq 0 ]
    [[ "$output" == *"No lead may read this one's history."* ]]
    compose_calls | grep -q 'up -d fleet-lead'
}

@test "config set leaves who may read a lead's history to its command" {
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    for sub in "set FLEET_LEAD_SHARE_HISTORY true" "unset FLEET_LEAD_SHARE_HISTORY"; do
        # shellcheck disable=SC2086  # the words are the test
        run "$CLI" config $sub
        [ "$status" -eq 2 ]
        [[ "$output" == *"fleet lead share-history"* ]]
    done
}

@test "fleet lead commands that rewrite the lead's state never do it under a service that did not stop" {
    export STUB_FLEET_LEAD_ID=abc123 STUB_LEAD_STOP_RC=1
    export STUB_FLEET_ADMIN_OUT='{"lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "name": "Home", "urls": ["https://192.0.2.10:8443"]}\n'
    run "$CLI" fleet lead remove Home --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"did not stop"* ]]
    if compose_calls | grep -q -- '--confirm'; then false; fi
}

@test "fleet lead copy-history runs the copy in a one-off lead container, and its status stops nothing" {
    lead_env ''
    export STUB_INFLUX_ID=influx1 STUB_COPY_HISTORY="Done: every hour First holds is here"
    run "$CLI" fleet lead copy-history
    [ "$status" -eq 0 ]
    [[ "$output" == *"Done: every hour First holds is here"* ]]
    compose_calls | grep -q 'run --rm --no-deps -T fleet-lead python -m fleet.copyhistory$'
    run "$CLI" fleet lead copy-history --from First
    compose_calls | grep -q 'fleet.copyhistory --from=First$'
    # InfluxDB down: the status is still read, a copy is not started.
    : > "$DOCKER_LOG"
    STUB_INFLUX_ID="" run "$CLI" fleet lead copy-history --status
    [ "$status" -eq 0 ]
    compose_calls | grep -q 'fleet.copyhistory --status$'
    if grep -q ' stop \| up -d\| restart ' "$DOCKER_LOG"; then false; fi
    : > "$DOCKER_LOG"
    STUB_INFLUX_ID="" run "$CLI" fleet lead copy-history
    [ "$status" -eq 1 ]
    [[ "$output" == *"InfluxDB is not running here"* ]]
    if grep -q 'fleet.copyhistory' "$DOCKER_LOG"; then false; fi
}

@test "fleet lead copy-history: a copy that fails says so, and a Pi that is no lead is refused" {
    export STUB_INFLUX_ID=influx1
    run "$CLI" fleet lead copy-history
    [ "$status" -eq 1 ]
    [[ "$output" == *"runs no lead service"* ]]
    if grep -q 'fleet.copyhistory' "$DOCKER_LOG"; then false; fi
    lead_env ''
    STUB_COPY_HISTORY="NOT COPIED: 2 hours" STUB_COPY_HISTORY_RC=1 run "$CLI" fleet lead copy-history
    [ "$status" -eq 1 ]
    [[ "$output" == *"NOT COPIED: 2 hours"* ]]
    run "$CLI" fleet lead copy-history --from
    [ "$status" -eq 2 ]
    run "$CLI" fleet lead copy-history --all
    [ "$status" -eq 2 ]
}

@test "fleet lead catch-up shows the probes, asks, and restarts the lead around the change" {
    export STUB_FLEET_ADMIN_OUT='{"epoch": 1, "target": 201, "done": false, "nodes": [{"node_id": "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b", "node_name": "Kitchen Pi", "lead_epoch": 200}]}\n'
    # Not on a terminal and no --yes: told what would happen, nothing changed.
    run bash -c "'$CLI' fleet lead catch-up < /dev/null"
    [ "$status" -eq 1 ]
    [[ "$output" == *"This lead publishes lead list epoch 1"* ]]
    [[ "$output" == *"Kitchen Pi (6f1c2a3b): epoch 200"* ]]
    [[ "$output" == *"It will publish epoch 201"* ]]
    [[ "$output" == *"Never while another lead still serves"* ]]
    [[ "$output" == *"--yes"* ]]
    if grep -q -- '--confirm' "$DOCKER_LOG"; then false; fi
    if compose_calls | grep -q 'stop fleet-lead'; then false; fi
    # With --yes, on a running lead: stopped, set, started again, in that order.
    export STUB_FLEET_LEAD_ID=abc123
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead catch-up --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"This lead now publishes lead list epoch 201."* ]]
    compose_calls | grep -n 'stop fleet-lead\|fleet.admin catch-up --confirm 201\|up -d --no-deps fleet-lead' | cut -d: -f2- > "$BATS_TEST_TMPDIR/order"
    grep -c . "$BATS_TEST_TMPDIR/order" | grep -qx 3
    head -1 "$BATS_TEST_TMPDIR/order" | grep -q 'stop fleet-lead'
    tail -1 "$BATS_TEST_TMPDIR/order" | grep -q 'up -d --no-deps fleet-lead'
    # The lead refuses (no probe ahead): nothing is stopped.
    : > "$DOCKER_LOG"
    export STUB_FLEET_ADMIN_RC=1 STUB_FLEET_ADMIN_OUT='' STUB_FLEET_ADMIN_ERR='No active probe holds a newer lead list than this lead'"'"'s (epoch 1): nothing to catch up with.\n'
    run "$CLI" fleet lead catch-up --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"nothing to catch up with"* ]]
    if compose_calls | grep -q 'stop fleet-lead'; then false; fi
    run "$CLI" fleet lead bogus
    [ "$status" -eq 2 ]
}

@test "fleet lead dismiss-differences shows what goes, asks, and applies nothing else" {
    export STUB_FLEET_ADMIN_OUT='{"dismissed": 0, "leads": ["0ca55c2b-0000-4000-8000-000000000001"], "preview": true}\n'
    # Not on a terminal and no --yes: said what goes, nothing dismissed.
    run bash -c "'$CLI' fleet lead dismiss-differences < /dev/null"
    [ "$status" -eq 1 ]
    [[ "$output" == *"What lead(s) 0ca55c2b had that this lead does not"* ]]
    [[ "$output" == *"no probe, revocation, name or measurement changes"* ]]
    [[ "$output" == *"--yes"* ]]
    if grep -q -- 'dismiss-differences.*--apply' "$DOCKER_LOG"; then false; fi
    # One lead's, with --yes: the lead applies the dismissal; nothing restarts.
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead dismiss-differences 0ca55c2b --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"Dismissed."* ]]
    grep -q -- 'fleet.admin dismiss-differences --lead 0ca55c2b --apply' "$DOCKER_LOG"
    if compose_calls | grep -q 'stop fleet-lead'; then false; fi
    # Nothing pending: said so, nothing applied.
    : > "$DOCKER_LOG"
    export STUB_FLEET_ADMIN_OUT='{"dismissed": 0, "leads": [], "preview": true}\n'
    run "$CLI" fleet lead dismiss-differences --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"Nothing to dismiss"* ]]
    if grep -q -- '--apply' "$DOCKER_LOG"; then false; fi
    run "$CLI" fleet lead dismiss-differences a b
    [ "$status" -eq 2 ]
}

@test "fleet status after two leads resolved: why one stepped down, what the other lacks" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    base='"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001"'
    # The lead that stepped down says to whom and why, and what it did in its term.
    down='"stepped_down": {"at": "2027-01-15T08:00:00Z", "epoch": 6, "lead_id": "0ca55c2b-0000-4000-8000-000000000001", "rule": {"own": 4, "theirs": 5}, "notice": "pending", "term": {"since": "2027-01-10T08:00:00Z", "enrolled": [{"node_id": "7a8b9c0d-1e2f-4a3b-8c4d-5e6f7a8b9c0d", "node_name": "Garage Pi", "state": "active"}], "enrolled_not_listed": 0, "revoked": [], "revoked_not_listed": 0}}'
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"retired\", \"epoch\": 6, $down}}"
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"stepped down: at 2027-01-15T08:00:00Z, to lead 0ca55c2b: both served as the fleet's lead"* ]]
    [[ "$output" == *"its term began at lead list epoch 5, this lead's at 4"* ]]
    [[ "$output" == *"this lead enrolled 1 probe(s) (Garage Pi (7a8b9c0d)) and revoked 0"* ]]
    [[ "$output" != *"TWO LEADS"* ]]
    [[ "$output" == *"notice:     NOT DELIVERED YET: lead 0ca55c2b has not answered"* ]]
    # Delivered to a lead of an older release: it compared nothing.
    export STUB_FLEET_LEAD="${STUB_FLEET_LEAD/\"notice\": \"pending\"/\"notice\": \"older_release\", \"digest\": \"not_taken\"}"
    run "$CLI" fleet status
    [[ "$output" == *"notice:     delivered; lead 0ca55c2b runs an older release: it compared nothing"* ]]
    export STUB_FLEET_LEAD="${STUB_FLEET_LEAD/\"notice\": \"older_release\"/\"notice\": \"lead_gone\"}"
    run "$CLI" fleet status
    [[ "$output" == *"notice:     not delivered: lead 0ca55c2b is no longer in this lead's roster"* ]]
    # Two leads that do not resolve, and the one that keeps the role meanwhile.
    two='"two_leads": [{"lead_id": "9e8d7c6b-5a49-4382-a716-151413121110", "why": "awaited", "since": "2027-01-15T08:00:00Z", "own": 5, "theirs": 6}, {"lead_id": "1a2b3c4d-5a49-4382-a716-151413121110", "why": "keep", "since": "2027-01-15T08:00:00Z", "own": 7, "theirs": 5}]'
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"active\", \"epoch\": 7, \"nodes_ahead\": 0, $two}}"
    run "$CLI" fleet status
    [[ "$output" == *"TWO LEADS:  lead 9e8d7c6b also serves as this fleet's lead (seen since 2027-01-15T08:00:00Z), and it does not resolve by itself: the other lead is the one this lead took the role from"* ]]
    [[ "$output" == *"sudo smoking-pi fleet lead remove 9e8d7c6b"* ]]
    [[ "$output" == *"TWO LEADS:  lead 1a2b3c4d also serves as this fleet's lead (seen since 2027-01-15T08:00:00Z); its term began earlier (lead list epoch 5, this lead's 7), so it steps down by itself"* ]]
    # The lead that kept the role: no TWO LEADS once resolved; the
    # differences, each with its command, a name with a quote quoted.
    diff='"differences": [{"lead_id": "9e8d7c6b-5a49-4382-a716-151413121110", "at": "2027-01-15T08:00:00Z", "unknown_here": [{"node_id": "7a8b9c0d-1e2f-4a3b-8c4d-5e6f7a8b9c0d", "node_name": "Garage Pi", "site_name": null}], "unknown_here_not_listed": 0, "state_there": [{"node_id": "2b3c4d5e-6f7a-4b8c-9d0e-1f2a3b4c5d6e", "node_name": "Attic Pi", "state": "revoked"}], "state_there_not_listed": 0, "named_there": [{"node_id": "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b", "node_name": "O'"'"'Brien Pi", "site_name": null, "here_name": "Kitchen Pi", "here_site": "Home"}, {"node_id": "3c4d5e6f-7a8b-4c9d-8e0f-1a2b3c4d5e6f", "node_name": "-rf Pi", "site_name": null, "here_name": "Den Pi", "here_site": "Home"}], "named_there_not_listed": 2, "malformed": 3, "refused": null}]'
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"active\", \"epoch\": 7, \"nodes_ahead\": 0, \"replaced_publishing\": null, $diff}}"
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" != *"TWO LEADS"* ]]
    [[ "$output" == *"DIFFERS:    lead 9e8d7c6b stepped down to this one at 2027-01-15T08:00:00Z"* ]]
    [[ "$output" == *"unknown here: Garage Pi (7a8b9c0d), enrolled on 9e8d7c6b: it must join again"* ]]
    [[ "$output" == *"revoked there: Attic Pi (2b3c4d5e), active here: sudo smoking-pi fleet revoke 2b3c4d5e"* ]]
    [[ "$output" == *"sudo smoking-pi fleet label 6f1c2a3b --name 'O'\"'\"'Brien Pi'"* ]]
    [[ "$output" == *"by its own report, not verified here"* ]]
    [[ "$output" == *"is '-rf Pi' on 9e8d7c6b: a name starting with '-' is not one smoking-pi fleet label takes"* ]]
    [[ "$output" != *"--name -rf"* && "$output" != *"--name '-rf"* ]]
    [[ "$output" == *"and 2 more not listed"* ]]
    [[ "$output" == *"3 entries not shown: malformed"* ]]
    [[ "$output" == *"sudo smoking-pi fleet lead dismiss-differences 9e8d7c6b"* ]]
    run bash -c "'$CLI' fleet status --json 2>/dev/null"
    echo "$output" | python3 -c 'import json,sys; d=json.load(sys.stdin)["lead"]; assert d["differences"][0]["malformed"] == 3, d'
}

@test "fleet ca offline-root refuses a RAM-backed path: the only copy would vanish at reboot" {
    export STUB_FLEET_ADMIN_OUT='-----BEGIN PRIVATE KEY-----\nMIGHAgEA\n-----END PRIVATE KEY-----\n'
    for f in /dev/shm/fleet-root.pem /run/fleet-root.pem /tmp/fleet-root-$$.pem; do
        run "$CLI" fleet ca offline-root "$f"
        [ "$status" -eq 1 ]
        [[ "$output" == *"RAM-backed"* ]]
        [ ! -e "$f" ]
    done
    if grep -q 'fleet.admin' "$DOCKER_LOG"; then false; fi
}

@test "fleet ca offline-root writes the key 0600 and removes it only after the lead checked the copy" {
    # The test's scratch directory is under /tmp, which the command refuses.
    export FLEET_TMPFS_CHECK=off
    key="$BATS_TEST_TMPDIR/root-key.pem"
    export STUB_FLEET_ADMIN_OUT='-----BEGIN PRIVATE KEY-----\nMIGHAgEA\n-----END PRIVATE KEY-----\n'
    # Run from a terminal, stdin stays open: no admin call that is not
    # given the key may read it. A FIFO opened read-write never ends, so
    # the stub's read of it would wait, and timeout fails the test.
    mkfifo "$BATS_TEST_TMPDIR/open-stdin"
    run bash -c "timeout 20 '$CLI' fleet ca offline-root '$key' <> '$BATS_TEST_TMPDIR/open-stdin'"
    [ "$status" -eq 0 ]
    [ "$(stat -c %a "$key")" = 600 ]
    grep -q 'BEGIN PRIVATE KEY' "$key"
    compose_calls | grep -n 'fleet.admin ca' | grep -q 'export-root-key'
    [ "$(compose_calls | grep 'fleet.admin ca' | tail -1 | grep -c remove-root-key)" -eq 1 ]
    grep -q 'BEGIN PRIVATE KEY' "$DOCKER_LOG.stdin"
    # Never over an existing file.
    run "$CLI" fleet ca offline-root "$key"
    [ "$status" -eq 1 ]
    # An export that fails leaves no file behind.
    export STUB_FLEET_ADMIN_RC=1
    run "$CLI" fleet ca offline-root "$BATS_TEST_TMPDIR/other.pem"
    [ "$status" -eq 1 ]
    [ ! -e "$BATS_TEST_TMPDIR/other.pem" ]
    run "$CLI" fleet ca bogus
    [ "$status" -eq 2 ]
}

@test "fleet ca export-root: the key to a pipe, never a terminal, and still on the lead" {
    export STUB_FLEET_ADMIN_OUT='-----BEGIN PRIVATE KEY-----\nROOTKEYBODY\n-----END PRIVATE KEY-----\n'
    # The lead service is down: never through a one-off container, whose
    # stdout Docker logs to the disk.
    run bash -c "'$CLI' fleet ca export-root > /dev/null"
    [ "$status" -eq 1 ]
    [[ "$output" == *"not running"* ]]
    if grep -q 'export-root-key' "$DOCKER_LOG"; then false; fi
    export STUB_FLEET_LEAD_ID=abc123
    # stdout is the key alone: what a password manager stores is exactly it.
    run bash -c "'$CLI' fleet ca export-root 2>/dev/null"
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf -- '-----BEGIN PRIVATE KEY-----\nROOTKEYBODY\n-----END PRIVATE KEY-----')" ]
    compose_calls | grep -q 'fleet.admin ca export-root-key'
    # Exported only: nothing removed, and the next step said (on stderr).
    if compose_calls | grep -q 'remove-root-key'; then false; fi
    compose_calls | grep -q 'exec -T fleet-lead python -m fleet.admin ca export-root-key'
    if compose_calls | grep -q 'run --rm.*export-root-key'; then false; fi
    run bash -c "'$CLI' fleet ca export-root 2>&1 >/dev/null"
    [[ "$output" == *"still on this lead"* ]]
    [[ "$output" == *"fleet ca remove-root -"* ]]
    [[ "$output" != *"ROOTKEYBODY"* ]]
    # On a terminal: refused before the lead is asked.
    : > "$DOCKER_LOG"
    run on_a_tty "$CLI fleet ca export-root" ""
    [[ "$output" == *"never to a terminal"* ]]
    [[ "$output" != *"ROOTKEYBODY"* ]]
    if grep -q 'export-root-key' "$DOCKER_LOG"; then false; fi
    # No argument (it writes no file).
    run bash -c "'$CLI' fleet ca export-root /media/usb/key.pem > /dev/null"
    [ "$status" -eq 2 ]
    # On a lead without it (taken offline, or a standby): the lead refuses.
    export STUB_FLEET_ADMIN_OUT='' STUB_FLEET_ADMIN_RC=1 STUB_FLEET_ADMIN_ERR='The root key is not on this lead (it was taken offline).\n'
    run bash -c "'$CLI' fleet ca export-root > /dev/null"
    [ "$status" -eq 1 ]
    [[ "$output" == *"not on this lead"* ]]
    [[ "$output" != *"still on this lead"* ]]
}

@test "fleet ca remove-root -: the stored copy comes back on stdin, and only the lead's check removes the key" {
    printf -- '-----BEGIN PRIVATE KEY-----\nROOTKEYBODY\n-----END PRIVATE KEY-----\n' > "$BATS_TEST_TMPDIR/stored.pem"
    run bash -c "'$CLI' fleet ca remove-root - < '$BATS_TEST_TMPDIR/stored.pem'"
    [ "$status" -eq 0 ]
    compose_calls | grep -q 'fleet.admin ca remove-root-key'
    grep -q 'ROOTKEYBODY' "$DOCKER_LOG.stdin"
    # Never an argument, never on the screen.
    if grep -q 'ROOTKEYBODY' "$DOCKER_LOG"; then false; fi
    [[ "$output" != *"ROOTKEYBODY"* ]]
    [[ "$output" == *"the only one now"* ]]
    # A FILE works the same way.
    rm -f "$DOCKER_LOG.stdin"
    run "$CLI" fleet ca remove-root "$BATS_TEST_TMPDIR/stored.pem"
    [ "$status" -eq 0 ]
    grep -q 'ROOTKEYBODY' "$DOCKER_LOG.stdin"
    # Empty stdin (an empty item; a password manager that printed nothing):
    # refused before the lead is asked.
    : > "$DOCKER_LOG"
    run bash -c "printf '\n  \n' | '$CLI' fleet ca remove-root -"
    [ "$status" -eq 1 ]
    [[ "$output" == *"Nothing came on standard input"* ]]
    if grep -q 'remove-root-key' "$DOCKER_LOG"; then false; fi
    # A terminal: a key is never typed or pasted.
    run on_a_tty "$CLI fleet ca remove-root -" ""
    [[ "$output" == *"never typed or pasted"* ]]
    # Over the size cap: refused whole, never cut to fit.
    run bash -c "{ cat '$BATS_TEST_TMPDIR/stored.pem'; head -c 20000 /dev/zero | tr '\\0' '#'; } | '$CLI' fleet ca remove-root -"
    [ "$status" -eq 1 ]
    [[ "$output" == *"not one key"* ]]
    if grep -q 'remove-root-key' "$DOCKER_LOG"; then false; fi
    # The wrong key, or a copy with other text in it: the lead refuses, the
    # command says the key is still there.
    export STUB_FLEET_ADMIN_RC=1 STUB_FLEET_ADMIN_ERR='The key offered is not this fleet'"'"'s root key; nothing was removed.\n'
    run bash -c "'$CLI' fleet ca remove-root - < '$BATS_TEST_TMPDIR/stored.pem'"
    [ "$status" -eq 1 ]
    [[ "$output" == *"nothing was removed"* ]]
    [[ "$output" == *"still on the lead"* ]]
    [[ "$output" != *"the only one now"* ]]
    run "$CLI" fleet ca remove-root
    [ "$status" -eq 2 ]
    # offline-root writes a file: - is not one, and it says where to go.
    run "$CLI" fleet ca offline-root -
    [ "$status" -eq 2 ]
    [[ "$output" == *"fleet ca export-root"* ]]
    [ ! -e ./- ]
}

@test "fleet ca restore-root -: the key on stdin, refused on a terminal, empty, wrong or on a standby" {
    printf -- '-----BEGIN PRIVATE KEY-----\nROOTKEYBODY\n-----END PRIVATE KEY-----\n' > "$BATS_TEST_TMPDIR/stored.pem"
    export STUB_FLEET_ADMIN_OUT='The root key is back on this lead (mode 0600).\n'
    run bash -c "'$CLI' fleet ca restore-root - < '$BATS_TEST_TMPDIR/stored.pem'"
    [ "$status" -eq 0 ]
    compose_calls | grep -q 'fleet.admin ca restore-root-key'
    grep -q 'ROOTKEYBODY' "$DOCKER_LOG.stdin"
    if grep -q 'ROOTKEYBODY' "$DOCKER_LOG"; then false; fi
    : > "$DOCKER_LOG"
    run bash -c "'$CLI' fleet ca restore-root - < /dev/null"
    [ "$status" -eq 1 ]
    [[ "$output" == *"Nothing came on standard input"* ]]
    run on_a_tty "$CLI fleet ca restore-root -" ""
    [[ "$output" == *"never typed or pasted"* ]]
    if grep -q 'restore-root-key' "$DOCKER_LOG"; then false; fi
    export STUB_FLEET_ADMIN_OUT='' STUB_FLEET_ADMIN_RC=1 STUB_FLEET_ADMIN_ERR='This lead is a standby: it never holds the root key. Nothing was written.\n'
    run bash -c "'$CLI' fleet ca restore-root - < '$BATS_TEST_TMPDIR/stored.pem'"
    [ "$status" -eq 1 ]
    [[ "$output" == *"standby"* ]]
    export STUB_FLEET_ADMIN_ERR='The key offered is not this fleet'"'"'s root key; nothing was written.\n'
    run bash -c "'$CLI' fleet ca restore-root - < '$BATS_TEST_TMPDIR/stored.pem'"
    [ "$status" -eq 1 ]
    [[ "$output" == *"nothing was written"* ]]
}

@test "fleet lead approve --root-key -: the key on stdin, signed only for the id and key the person compared" {
    export STUB_FLEET_ADMIN_OUT='{"token_id": "ab12cd34", "lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "lead_name": "Staging", "urls": ["https://192.0.2.20:8443"], "requested_at": "2027-01-15T08:00:00Z", "key_sha256": "ff00", "root_key_online": false, "approved": false}\n'
    shown='1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a:ff00'
    printf -- '-----BEGIN PRIVATE KEY-----\nROOTKEYBODY\n-----END PRIVATE KEY-----\n' > "$BATS_TEST_TMPDIR/stored.pem"
    # The look (no key): it shows the request and the exact line to sign it.
    run "$CLI" fleet lead approve Staging
    [ "$status" -eq 1 ]
    [[ "$output" == *"--root-key - --confirm $shown"* ]]
    # No --confirm: stdin is the key, no prompt can be answered, and --yes
    # is not enough (it would sign whatever this run finds).
    for extra in "" "--yes"; do
        run bash -c "'$CLI' fleet lead approve Staging --root-key - $extra < '$BATS_TEST_TMPDIR/stored.pem'"
        [ "$status" -eq 1 ]
        [[ "$output" == *"key SHA-256: ff00"* ]]
        [[ "$output" == *"--confirm $shown"* ]]
    done
    if grep -q -- '--confirm' "$DOCKER_LOG"; then false; fi
    if grep -qs 'ROOTKEYBODY' "$DOCKER_LOG.stdin"; then false; fi
    # The request changed since the look: nothing signed.
    run bash -c "'$CLI' fleet lead approve Staging --root-key - --confirm 1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a:ee11 < '$BATS_TEST_TMPDIR/stored.pem'"
    [ "$status" -eq 1 ]
    [[ "$output" == *"not the one you compared"* ]]
    if grep -q -- '--confirm' "$DOCKER_LOG"; then false; fi
    # Empty stdin and a terminal: refused before the lead is asked.
    : > "$DOCKER_LOG"
    run bash -c "'$CLI' fleet lead approve Staging --root-key - --confirm $shown < /dev/null"
    [ "$status" -eq 1 ]
    [[ "$output" == *"Nothing came on standard input"* ]]
    run on_a_tty "$CLI fleet lead approve Staging --root-key - --confirm $shown" ""
    [[ "$output" == *"never typed or pasted"* ]]
    if grep -q 'lead-approve' "$DOCKER_LOG"; then false; fi
    # With what was compared: the key reaches the signing call alone; the
    # call that shows the request does not swallow it.
    rm -f "$DOCKER_LOG.stdin"
    run bash -c "'$CLI' fleet lead approve Staging --root-key - --confirm $shown < '$BATS_TEST_TMPDIR/stored.pem'"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Approved."* ]]
    compose_calls | grep -q "fleet.admin lead-approve Staging --confirm $shown --root-key-stdin"
    [ "$(grep -c 'ROOTKEYBODY' "$DOCKER_LOG.stdin")" -eq 1 ]
    if grep -q 'ROOTKEYBODY' "$DOCKER_LOG"; then false; fi
    [[ "$output" != *"ROOTKEYBODY"* ]]
    # The wrong key: the look succeeds, the signing call is refused by the
    # lead, and the command says nothing was approved.
    export STUB_FLEET_ADMIN_CONFIRM_RC=1 STUB_FLEET_ADMIN_ERR='The key offered is not this fleet'"'"'s root key; nothing was signed.\n'
    : > "$DOCKER_LOG"
    run bash -c "'$CLI' fleet lead approve Staging --root-key - --confirm $shown < '$BATS_TEST_TMPDIR/stored.pem'"
    [ "$status" -eq 1 ]
    compose_calls | grep -q "lead-approve Staging --confirm $shown --root-key-stdin"
    [[ "$output" == *"nothing was signed"* ]]
    [[ "$output" != *"Approved."* ]]
    # A key exported into the environment never reaches a child: FLEET_KEY
    # is the command's own.
    unset STUB_FLEET_ADMIN_CONFIRM_RC STUB_FLEET_ADMIN_ERR
    rm -f "$DOCKER_LOG.stdin"
    run bash -c "export FLEET_KEY=inherited; '$CLI' fleet lead approve Staging --root-key - --confirm $shown < '$BATS_TEST_TMPDIR/stored.pem'"
    [ "$status" -eq 0 ]
}

@test "fleet status shows the lead's role and lead list" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    base='"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001"'
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"active\", \"epoch\": 4, \"nodes_ahead\": 0}}"
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"lead list:  epoch 4"* ]]
    [[ "$output" != *"newer one"* ]]
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"active\", \"epoch\": 4, \"nodes_ahead\": 2}}"
    run "$CLI" fleet status
    [[ "$output" == *"lead list:  epoch 4; 2 probe(s) hold a newer one (smoking-pi doctor --live)"* ]]
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"active\", \"epoch\": 4, \"nodes_ahead\": 0, \"nodes_other_list\": 1}}"
    run "$CLI" fleet status
    [[ "$output" == *"lead list:  epoch 4; 1 probe(s) hold another lead's list at this epoch (smoking-pi doctor --live)"* ]]
    run bash -c "'$CLI' fleet status --json 2>/dev/null"
    echo "$output" | python3 -c 'import json,sys; d=json.load(sys.stdin)["lead"]; assert d["nodes_other_list"] == 1, d'
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"active\", \"epoch\": 4, \"nodes_ahead\": 0, \"replaced_publishing\": {\"lead_id\": \"0ca55c2b-0000-4000-8000-000000000001\", \"epoch\": 5, \"at\": \"2027-01-15T08:00:00Z\", \"nodes\": [\"6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\"]}}}"
    run "$CLI" fleet status
    [[ "$output" == *"TWO LEADS:  the lead this one replaced (0ca55c2b) still publishes lead lists, by the report of 1 probe(s) (6f1c2a3b; "* ]]
    [[ "$output" == *"one probe alone reports it, that probe is the problem: sudo smoking-pi fleet revoke PROBE"* ]]
    [[ "$output" == *"sudo smoking-pi fleet lead remove 0ca55c2b"* ]]
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"active\", \"epoch\": 4, \"superseded\": {\"epoch\": 5, \"lead_id\": \"9e8d7c6b-5a49-4382-a716-151413121110\"}}}"
    run "$CLI" fleet status
    [[ "$output" == *"lead list:  REPLACED: a probe reported epoch 5 from lead 9e8d7c6b-5a49-4382-a716-151413121110, above this lead's 4; this lead serves no probe"* ]]
    run bash -c "'$CLI' fleet status --json 2>/dev/null"
    echo "$output" | python3 -c 'import json,sys; d=json.load(sys.stdin)["lead"]; assert d["superseded"]["epoch"] == 5 and d["epoch"] == 4, d'
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"standby\", \"epoch\": 4}}"
    run "$CLI" fleet status
    [[ "$output" == *"lead list:  epoch 4; this lead is standby: it serves no probe"* ]]
    # A lead of v2.58 or older reports neither: nothing is shown.
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}}}"
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" != *"lead list:"* && "$output" != *"REPLACED"* && "$output" != *"serves no probe"* ]]
}

@test "fleet status shows what the lead serves" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_PORT=9443\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"lead:       not running (smoking-pi up)"* ]]
    export STUB_FLEET_LEAD='{"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead": {"fleet_name": "Home", "nodes": {"active": 2, "revoked": 1}, "root_key_online": true}}'
    run "$CLI" fleet status
    [[ "$output" == *"lead:       serving fleet 0b1e2f3a-0000-4000-8000-000000000001 (Home) on port 9443: 2 active, 1 revoked"* ]]
    [[ "$output" == *"root key:   on this lead; take it offline: smoking-pi fleet ca offline-root FILE"* ]]
    run bash -c "'$CLI' fleet status --json 2>/dev/null"
    echo "$output" | python3 -c '
import json, sys
d = json.load(sys.stdin)
assert d["lead"]["state"] == "serving" and d["lead"]["nodes"] == {"active": 2, "revoked": 1}, d
assert d["lead"]["port"] == 9443 and d["lead"]["root_key_online"] is True, d
'
    # The store: ready, or none on a ClickHouse lead.
    export STUB_FLEET_LEAD='{"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead": {"fleet_name": "Home", "nodes": {"active": 2}, "store": {"state": "ready", "retention_days": 365}}}'
    run "$CLI" fleet status
    [[ "$output" == *"store:      ready: each node in its own bucket node-<id>, kept 365 days"* ]]
    [[ "$output" != *"directory:"* ]]
    # The node directory, when it fails: which round, how many nodes, the error id.
    export STUB_FLEET_LEAD='{"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead": {"fleet_name": "Home", "nodes": {"active": 2}, "store": {"state": "ready", "retention_days": 0, "directory": {"state": "failing", "failing": ["targets"], "nodes_failing": 2, "error_ids": ["abc123"]}}}}'
    run "$CLI" fleet status
    [[ "$output" == *"kept forever"* ]]
    [[ "$output" == *"directory:  targets failing for 2 node(s): the Fleet views lack it (error id abc123; smoking-pi logs fleet-lead)"* ]]
    run bash -c "'$CLI' fleet status --json 2>/dev/null"
    echo "$output" | python3 -c 'import json,sys; assert json.load(sys.stdin)["lead"]["store"]["state"] == "ready"'
    export STUB_FLEET_LEAD='{"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead": {"fleet_name": "Home", "nodes": {}, "store": {"state": "off", "retention_days": 365}}}'
    run "$CLI" fleet status
    [[ "$output" == *"store:      none: this lead runs ClickHouse"* ]]
    export STUB_FLEET_LEAD='{"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead": {"fleet_name": "Home", "nodes": {}, "store": {"state": "unreachable", "detail": "InfluxDB did not answer"}}}'
    run "$CLI" fleet status
    [[ "$output" == *"store:      unreachable: InfluxDB did not answer"* ]]
    export STUB_FLEET_LEAD='{"role": "lead", "state": "no_fleet", "lead": null}'
    run "$CLI" fleet status
    [[ "$output" == *"lead:       no fleet yet (smoking-pi fleet init --url https://<this host>:9443)"* ]]
    # Not a lead: no lead line, and null in JSON.
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    run bash -c "'$CLI' fleet status --json 2>/dev/null"
    echo "$output" | python3 -c 'import json,sys; assert json.load(sys.stdin)["lead"] is None'
}

# --- fleet at install: one question, "no" by default ---------------------------

# The fleet module's own checks of an address and a name (fleet/protocol.py),
# which the command runs on the host.
fleet_lib() {
    mkdir -p "$STUB_HOME/shared/modules/fleet/fleet"
    cp "$REPO/shared/modules/fleet/fleet/__init__.py" "$REPO/shared/modules/fleet/fleet/protocol.py" \
       "$STUB_HOME/shared/modules/fleet/fleet/"
}

# CMD (words, split by the shell) on a pty, fed INPUT as typed answers.
on_a_tty() {
    command -v script >/dev/null || skip "no script(1) for a pty"
    printf '%b' "$2" | SHELL=/bin/bash timeout 60 script -qec "$1" /dev/null | tr -d '\r'
}

FLEET_JOINED='{"joined": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "site_id": "5e1e0000-0000-4000-8000-0000000000a1", "node_id": "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b", "lead_urls": ["https://lead.example:8443"], "lead_in_use": "https://lead.example:8443", "not_after": "2027-02-25T12:00:00Z", "store_received": true}'

@test "install, Fleet screen: the default answer changes nothing (the same env file and commands as --yes)" {
    rm -f "$SMOKING_PI_ENV_FILE"
    # Behind NAT: on a public uplink the install's exposure warning names
    # `fleet lead listen`, which is not the Fleet screen speaking.
    export STUB_V4=192.168.1.10
    stub_whiptail
    # Enter on the screen (the default), and an Esc: both "no".
    STUB_PICKS='"alerts"' STUB_FLEET=standalone run "$CLI" install
    [ "$status" -eq 0 ]
    grep -q 'whiptail .*--default-item standalone --menu Is this Pi part of a fleet?' "$DOCKER_LOG"
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.guided"
    compose_calls > "$BATS_TEST_TMPDIR/calls.guided"
    guided_output="$output"
    rm -f "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    STUB_PICKS='"alerts"' STUB_FLEET= run "$CLI" install
    [ "$status" -eq 0 ]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.guided"
    # The path that never shows the screen.
    rm -f "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    run "$CLI" install --yes --database influxdb --profiles alerts
    [ "$status" -eq 0 ]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.guided"
    diff <(compose_calls) "$BATS_TEST_TMPDIR/calls.guided"
    if grep -q 'FLEET' "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.guided"; then false; fi
    if grep -q 'fleet' "$BATS_TEST_TMPDIR/calls.guided"; then false; fi
    [[ "$guided_output" != *"fleet"* ]]
    [[ "$guided_output" != *"Fleet"* ]]
}

@test "install, Basic and Standard never see the Fleet screen; the fleet flags are Pro's" {
    rm -f "$SMOKING_PI_ENV_FILE"
    stub_whiptail
    STUB_EDITION=basic run "$CLI" install
    [ "$status" -eq 0 ]
    if grep -q 'part of a fleet' "$DOCKER_LOG"; then false; fi
    [[ "$output" != *"leet"* ]]
    rm -f "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    run "$CLI" install --yes --edition basic --fleet-init --fleet-url https://192.0.2.10:8443
    [ "$status" -eq 2 ]
    [[ "$output" == *"Fleet is part of the Pro edition"* ]]
    if grep -q SETUP "$DOCKER_LOG"; then false; fi
}

@test "install, Fleet screen, lead: the questions on a terminal, then fleet init, and what is next" {
    rm -f "$SMOKING_PI_ENV_FILE"
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    fleet_lib
    stub_whiptail
    export STUB_FLEET=lead STUB_FLEET_ADMIN_OUT="$FLEET_MADE"
    # Enter takes this Pi's address; then a name and a site.
    run on_a_tty "$CLI install" '\nLead Pi\nHome\n'
    [[ "$output" == *"Where will the other probes reach this lead?"* ]]
    [[ "$output" == *"Address or name [192.0.2.10]"* ]]
    compose_calls | grep -q 'run --rm --no-deps -T -e FLEET_LEAD_URLS=https://192.0.2.10:8443 fleet-lead python -m fleet.admin init --name fleet'
    grep -qx "FLEET_NODE_NAME='Lead Pi'" "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_SITE_NAME=Home' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet-lead' "$SMOKING_PI_ENV_FILE"
    # The next commands, then again under "Still to do".
    [[ "$output" == *"smoking-pi fleet token --name NAME"* ]]
    [[ "$output" == *"folder Fleet"* ]]
    [[ "$output" == *"Port 8443 (FLEET_LEAD_PORT) must be reachable from every probe"* ]]
    [[ "$output" == *"Still to do:"*"fleet: smoking-pi fleet token --name NAME"* ]]
    [[ "$output" == *"Installed: the pro edition"* ]]
}

@test "install, Fleet screen, lead without a terminal: this host's address, the default names" {
    rm -f "$SMOKING_PI_ENV_FILE"
    stub_whiptail
    STUB_FLEET=lead STUB_FLEET_ADMIN_OUT="$FLEET_MADE" run "$CLI" install
    [ "$status" -eq 0 ]
    compose_calls | grep -q 'FLEET_LEAD_URLS=https://192.0.2.10:8443 fleet-lead python -m fleet.admin init'
    if grep -q '^FLEET_NODE_NAME=.' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "install --fleet-init: the unattended lead, with its names" {
    rm -f "$SMOKING_PI_ENV_FILE"
    fleet_lib
    STUB_FLEET_ADMIN_OUT="$FLEET_MADE" run "$CLI" install --yes --database influxdb \
        --fleet-init --fleet-url 192.0.2.10 --fleet-url https://lead.example:8443 \
        --fleet-name Home --fleet-node-name "Lead Pi" --fleet-site Home
    [ "$status" -eq 0 ]
    compose_calls | grep -q 'FLEET_LEAD_URLS=https://192.0.2.10:8443,https://lead.example:8443 fleet-lead python -m fleet.admin init --name Home'
    grep -qx "FLEET_NODE_NAME='Lead Pi'" "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet-lead' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Still to do:"*"fleet: smoking-pi fleet token"* ]]
}

@test "install, a lead the fleet command refuses: installed, standalone, and the command to try again" {
    rm -f "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_ADMIN_RC=1 STUB_FLEET_ADMIN_ERR='A fleet is already initialized here (x).\n'
    run "$CLI" install --yes --database influxdb --fleet-init --fleet-url https://lead.example:8443
    [ "$status" -eq 0 ]
    [[ "$output" == *"The fleet was not created"* ]]
    [[ "$output" == *"Installed: the pro edition"* ]]
    [[ "$output" == *"Still to do:"*"fleet: not created, this Pi runs on its own. Try again: smoking-pi fleet init --url https://lead.example:8443"* ]]
    grep -qx 'COMPOSE_PROFILES=influxdb' "$SMOKING_PI_ENV_FILE"
}

@test "install, Fleet screen, join on a terminal: names, what is shared, a yes, then the hidden join string" {
    rm -f "$SMOKING_PI_ENV_FILE"
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    fleet_lib
    stub_whiptail
    export STUB_FLEET=join STUB_FLEET_RESULT="$FLEET_JOINED"
    run on_a_tty "$CLI install" 'Cabin\nLake\ny\nspfleet1_SECRETTOKENxyz\n'
    [[ "$output" == *"This Pi's name in the fleet [node-<the first 8 characters of its id>]"* ]]
    [[ "$output" == *"its public address, its"* ]]
    [[ "$output" == *"Join, and share this with the lead? [y/N]"* ]]
    [[ "$output" == *"Paste the join string"* ]]
    [[ "$output" == *"Joined fleet 0b1e2f3a-0000-4000-8000-000000000001"* ]]
    # The string reached the enrollment on its stdin, and no command line,
    # log or setting.
    grep -qx 'spfleet1_SECRETTOKENxyz' "$DOCKER_LOG.fleet-stdin"
    if grep -q SECRETTOKEN "$DOCKER_LOG" "$DOCKER_LOG.env" "$SMOKING_PI_ENV_FILE"; then false; fi
    grep -qx 'FLEET_NODE_NAME=Cabin' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_SITE_NAME=Lake' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_URLS=https://lead.example:8443' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Installed: the pro edition"* ]]
}

@test "install, Fleet screen, join declined (or no terminal): standalone, nothing of the fleet" {
    rm -f "$SMOKING_PI_ENV_FILE"
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    stub_whiptail
    export STUB_FLEET=join
    run on_a_tty "$CLI install" '\n\nn\n'
    [[ "$output" == *"Not joining. This Pi will run on its own. Join later: smoking-pi fleet join"* ]]
    [[ "$output" == *"Installed: the pro edition"* ]]
    if grep -q 'fleet\.' "$DOCKER_LOG"; then false; fi
    if grep -q '^FLEET_\(NODE\|SITE\)_NAME=.' "$SMOKING_PI_ENV_FILE"; then false; fi
    grep -qx 'COMPOSE_PROFILES=influxdb' "$SMOKING_PI_ENV_FILE"
    # The screen without a terminal: nobody to agree, nothing to paste into.
    rm -f "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    run "$CLI" install
    [ "$status" -eq 0 ]
    [[ "$output" == *"Not on a terminal, so not joining a fleet"* ]]
    if grep -q 'fleet\.' "$DOCKER_LOG"; then false; fi
}

@test "install --fleet-join: the join string from stdin to the enrollment only, never argv, log or env file" {
    rm -f "$SMOKING_PI_ENV_FILE"
    fleet_lib
    export STUB_FLEET_RESULT="$FLEET_JOINED"
    run bash -c "printf 'spfleet1_SECRETTOKENxyz\n' | '$CLI' install --yes --database influxdb --fleet-join --fleet-node-name Cabin --fleet-site Lake"
    [ "$status" -eq 0 ]
    grep -qx 'spfleet1_SECRETTOKENxyz' "$DOCKER_LOG.fleet-stdin"
    compose_calls | grep -q 'run --rm --no-deps -T fleet-agent python -m fleet.join'
    # $DOCKER_LOG holds every docker and setup.sh command line.
    if grep -q SECRETTOKEN "$DOCKER_LOG" "$DOCKER_LOG.env" "$SMOKING_PI_ENV_FILE"; then false; fi
    [[ "$output" != *SECRETTOKEN* ]]
    grep -qx 'FLEET_NODE_NAME=Cabin' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet' "$SMOKING_PI_ENV_FILE"
    # --yes: what is shared is the operator's call, not asked.
    [[ "$output" != *"share this with the lead"* ]]
}

@test "install --fleet-join that fails: the install completes standalone, no fleet profile left on, and says so" {
    rm -f "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_RESULT='{"joined": false, "code": "token_invalid"}' STUB_FLEET_RC=1
    run bash -c "printf 'spfleet1_SECRETTOKENxyz\n' | '$CLI' install --yes --database influxdb --fleet-join"
    [ "$status" -eq 0 ]
    [[ "$output" == *"The join did not complete"* ]]
    [[ "$output" == *"standalone"* ]]
    [[ "$output" == *"Installed: the pro edition"* ]]
    [[ "$output" == *"Still to do:"*"fleet: not joined, this Pi runs on its own. Try again: smoking-pi fleet join"* ]]
    grep -qx 'COMPOSE_PROFILES=influxdb' "$SMOKING_PI_ENV_FILE"
    if grep -q '^FLEET_LEAD_URLS=.' "$SMOKING_PI_ENV_FILE"; then false; fi
    if grep -q SECRETTOKEN "$DOCKER_LOG" "$DOCKER_LOG.env" "$SMOKING_PI_ENV_FILE"; then false; fi
    [[ "$output" != *SECRETTOKEN* ]]
}

@test "install --fleet-join-file: a file only its owner reads, and the string from it" {
    rm -f "$SMOKING_PI_ENV_FILE"
    printf 'spfleet1_SECRETTOKENxyz\n' > "$BATS_TEST_TMPDIR/join"
    chmod 644 "$BATS_TEST_TMPDIR/join"
    run "$CLI" install --yes --database influxdb --fleet-join-file "$BATS_TEST_TMPDIR/join" < /dev/null
    [ "$status" -eq 2 ]
    [[ "$output" == *"chmod 600"* ]]
    if grep -q SETUP "$DOCKER_LOG"; then false; fi
    [ ! -f "$SMOKING_PI_ENV_FILE" ]
    chmod 600 "$BATS_TEST_TMPDIR/join"
    STUB_FLEET_RESULT="$FLEET_JOINED" run "$CLI" install --yes --database influxdb --fleet-join-file "$BATS_TEST_TMPDIR/join" < /dev/null
    [ "$status" -eq 0 ]
    grep -qx 'spfleet1_SECRETTOKENxyz' "$DOCKER_LOG.fleet-stdin"
    if grep -q SECRETTOKEN "$DOCKER_LOG" "$DOCKER_LOG.env" "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "install refuses contradictory or wrong fleet flags before changing anything" {
    rm -f "$SMOKING_PI_ENV_FILE"
    fleet_lib
    refused() {
        run "$@" < /dev/null
        [ "$status" -eq 2 ] || { echo "not refused: $*"; return 1; }
        if grep -q SETUP "$DOCKER_LOG"; then echo "setup ran: $*"; return 1; fi
        [ ! -f "$SMOKING_PI_ENV_FILE" ]
    }
    refused "$CLI" install --yes --fleet-init --fleet-join --fleet-url https://lead.example
    [[ "$output" == *"not both"* ]]
    refused "$CLI" install --yes --fleet-url https://lead.example
    [[ "$output" == *"go with --fleet-init"* ]]
    refused "$CLI" install --yes --fleet-node-name Cabin
    refused "$CLI" install --yes --fleet-init
    [[ "$output" == *"--fleet-init needs --fleet-url"* ]]
    refused "$CLI" install --yes --fleet-init --fleet-url https://user:pw@lead.example
    [[ "$output" == *"not an address other probes can use"* ]]
    refused "$CLI" install --yes --fleet-init --fleet-url https://lead.example --fleet-node-name "it's"
    refused "$CLI" install --yes --fleet-join
    [[ "$output" == *"no join string on stdin"* ]]
    refused "$CLI" install --yes --fleet-join spfleet1_SECRETTOKENxyz
    [[ "$output" == *"Not as an argument"* ]]
    run bash -c "printf 'hello\n' | '$CLI' install --yes --fleet-join"
    [ "$status" -eq 2 ]
    [[ "$output" == *"not a join string"* ]]
    if grep -q SETUP "$DOCKER_LOG"; then false; fi
}

@test "fleet init and fleet join on a terminal ask what they lack; join shows what it shares first" {
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    fleet_lib
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_NODE_NAME=\nFLEET_SITE_NAME=\n' > "$SMOKING_PI_ENV_FILE"
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.before"
    # A wrong address is asked again; then the node id's default name.
    STUB_FLEET_ADMIN_OUT="$FLEET_MADE" run on_a_tty "$CLI fleet init" 'https://lead.example:8443?x\nlead.example\n\nHome\n'
    [[ "$output" == *"Not an address other probes can use"* ]]
    [[ "$output" == *"This Pi's name in the fleet [node-6f1c2a3b]"* ]]
    compose_calls | grep -q 'FLEET_LEAD_URLS=https://lead.example:8443 fleet-lead python -m fleet.admin init'
    grep -qx 'FLEET_NODE_NAME=' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_SITE_NAME=Home' "$SMOKING_PI_ENV_FILE"
    # join: declined after the list, nothing run or written.
    cp "$BATS_TEST_TMPDIR/env.before" "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    run on_a_tty "$CLI fleet join" 'Cabin\nLake\n\n'
    [[ "$output" == *"Never its passwords"* ]]
    [[ "$output" == *"Not joined. Nothing was changed."* ]]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.before"
    if grep -q 'fleet\.join' "$DOCKER_LOG"; then false; fi
    # --yes: no questions, only the join string.
    STUB_FLEET_RESULT="$FLEET_JOINED" run on_a_tty "$CLI fleet join --yes" 'spfleet1_SECRETTOKENxyz\n'
    [[ "$output" != *"name in the fleet"* ]]
    [[ "$output" == *"Joined fleet"* ]]
    grep -qx 'spfleet1_SECRETTOKENxyz' "$DOCKER_LOG.fleet-stdin"
}

# --- fleet at install: interruptions, failures and re-runs (review of #480) ----

# CMD (a bash -c string) as a terminal starts a job: SIGINT at its default
# disposition and a process group of its own. CI starts bats with SIGINT
# ignored, and a shell cannot trap a signal ignored on entry: there, Ctrl-C
# would do nothing at all, which is not what a person at a terminal gets.
as_a_terminal_job() {
    python3 -c 'import os, signal, sys
signal.signal(signal.SIGINT, signal.SIG_DFL)
os.setpgid(0, 0)
os.execvp("bash", ["bash", "-c", sys.argv[1]])' "$1"
}

@test "install --fleet-join interrupted (Ctrl-C) at the join: the install finishes, a standalone's env file" {
    rm -f "$SMOKING_PI_ENV_FILE"
    # The stub sends SIGINT to the whole process group, as Ctrl-C does: the
    # install's shell, the subshell running fleet join, docker.
    STUB_FLEET_INT=1 run as_a_terminal_job "printf 'spfleet1_SECRETTOKENxyz\n' | '$CLI' install --yes --database influxdb --fleet-join --fleet-node-name Cabin --fleet-site Lake"
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" == *"Interrupted."* ]] || { echo "$output"; false; }
    [[ "$output" == *"The join did not complete"* ]]
    [[ "$output" == *"Installed: the pro edition"* ]]
    [[ "$output" == *"Still to do:"*"fleet: not joined, this Pi runs on its own. Try again: smoking-pi fleet join"* ]]
    # Exactly what setup.sh wrote: no names, no node id, no profile.
    [ "$(cat "$SMOKING_PI_ENV_FILE")" = "COMPOSE_PROFILES=influxdb" ]
    if ls -a "$(dirname "$SMOKING_PI_ENV_FILE")" | grep -q '^\.env\.fleet\.'; then false; fi
    if grep -q SECRETTOKEN "$DOCKER_LOG" "$DOCKER_LOG.env" "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "install, a failed join with names given leaves exactly a standalone's env file" {
    rm -f "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_RESULT='{"joined": false, "code": "token_invalid"}' STUB_FLEET_RC=1
    run bash -c "printf 'spfleet1_SECRETTOKENxyz\n' | '$CLI' install --yes --database influxdb --fleet-join --fleet-node-name Cabin --fleet-site Lake"
    [ "$status" -eq 0 ]
    [ "$(cat "$SMOKING_PI_ENV_FILE")" = "COMPOSE_PROFILES=influxdb" ]
    [[ "$output" == *"nothing of the fleet is turned on or kept"* ]]
}

@test "install, a join that enrolled before it failed: the id stays, and leave --force is named" {
    rm -f "$SMOKING_PI_ENV_FILE"
    # Enrolled, then an answer the command cannot read; the probe finds the enrollment.
    export STUB_FLEET_RESULT='{"joined": true}'
    sed -i 's|^case "\$\*" in|case "$*" in\n    *"python -c from fleet.layout"*) echo enrolled; exit 0 ;;|' "$BATS_TEST_TMPDIR/bin/docker"
    run bash -c "printf 'spfleet1_SECRETTOKENxyz\n' | '$CLI' install --yes --database influxdb --fleet-join --fleet-node-name Cabin"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Still to do:"*"fleet: not joined, an enrollment is left. Clear it: smoking-pi fleet leave --force, then smoking-pi fleet join"* ]]
    grep -q '^FLEET_NODE_ID=.' "$SMOKING_PI_ENV_FILE"
    if grep -q '^FLEET_NODE_NAME=' "$SMOKING_PI_ENV_FILE"; then false; fi
    grep -qx 'COMPOSE_PROFILES=influxdb' "$SMOKING_PI_ENV_FILE"
}

@test "fleet init and fleet join that cannot start their service exit 3 and name the command; install says so" {
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    STUB_UP_FAILS=1 STUB_FLEET_ADMIN_OUT="$FLEET_MADE" run "$CLI" fleet init --url https://lead.example:8443
    [ "$status" -eq 3 ]
    [[ "$output" == *"The fleet was created, but the lead did not start (see above): smoking-pi up"* ]]
    [[ "$output" != *"Next:"* ]]
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    rm -f "$DOCKER_LOG.up"
    export STUB_FLEET_RESULT="$FLEET_JOINED"
    run bash -c "printf 'spfleet1_abc\n' | STUB_UP_FAILS=1 '$CLI' fleet join"
    [ "$status" -eq 3 ]
    [[ "$output" == *"Joined, but the fleet agent did not start (see above): smoking-pi up"* ]]
    [[ "$output" != *"keeps measuring as before"* ]]
    # From the installer: the fleet is there, only its service is not.
    rm -f "$SMOKING_PI_ENV_FILE" "$DOCKER_LOG.up"
    STUB_UP_FAILS=1 STUB_FLEET_ADMIN_OUT="$FLEET_MADE" run "$CLI" install --yes --database influxdb --fleet-init --fleet-url https://lead.example:8443
    [ "$status" -eq 0 ]
    [[ "$output" == *"Still to do:"*"fleet: created, but its service did not start: smoking-pi up"* ]]
    [[ "$output" != *"fleet token --name NAME for each probe"* ]]
}

@test "install, a lead refused before it exists: a standalone's env file, and fleet init to try again" {
    rm -f "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_ADMIN_RC=1 STUB_FLEET_ADMIN_ERR='refused\n'
    run "$CLI" install --yes --database influxdb --fleet-init --fleet-url https://lead.example:8443 --fleet-node-name "Lead Pi"
    [ "$status" -eq 0 ]
    [ "$(cat "$SMOKING_PI_ENV_FILE")" = "COMPOSE_PROFILES=influxdb" ]
    [[ "$output" == *"Try again: smoking-pi fleet init --url https://lead.example:8443"* ]]
}

@test "install on an installed Pi asks no fleet question and reads no join string" {
    stub_whiptail
    STUB_FLEET=join run "$CLI" install
    [ "$status" -eq 1 ]
    [[ "$output" == *"already installed"* ]]
    if grep -q 'part of a fleet' "$DOCKER_LOG"; then false; fi
    [[ "$output" != *"shares"* ]]
    # stdin left as it was: what follows the command still reads it all.
    run bash -c "printf 'spfleet1_SECRETTOKENxyz\nnext\n' | { '$CLI' install --yes --fleet-join; echo rc=\$?; cat; }"
    [[ "$output" == *"rc=1"*"spfleet1_SECRETTOKENxyz"*"next"* ]]
    printf 'spfleet1_SECRETTOKENxyz\n' > "$BATS_TEST_TMPDIR/join"; chmod 600 "$BATS_TEST_TMPDIR/join"
    run "$CLI" install --yes --fleet-join-file "$BATS_TEST_TMPDIR/join"
    [ "$status" -eq 1 ]
    if grep -q 'fleet\.' "$DOCKER_LOG"; then false; fi
}

@test "install --fleet-join piped without --yes is refused before anything is read" {
    rm -f "$SMOKING_PI_ENV_FILE"
    stub_whiptail
    run bash -c "printf 'spfleet1_SECRETTOKENxyz\n' | '$CLI' install --fleet-join"
    [ "$status" -eq 2 ]
    [[ "$output" == *"add --yes"* ]]
    if grep -q -e whiptail -e SETUP "$DOCKER_LOG"; then false; fi
}

@test "install --fleet-join-file: the sudo caller's own file, never a link, another's, or one in an open directory" {
    rm -f "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_RESULT="$FLEET_JOINED"
    me="$(id -u)"
    printf '#!/bin/sh\nif [ "$1" = -u ] && [ -n "${STUB_ID_U:-}" ]; then echo "$STUB_ID_U"; else exec /usr/bin/id "$@"; fi\n' > "$BATS_TEST_TMPDIR/bin/id"
    chmod +x "$BATS_TEST_TMPDIR/bin/id"
    mkdir -p "$BATS_TEST_TMPDIR/mine"; chmod 700 "$BATS_TEST_TMPDIR/mine"
    printf 'spfleet1_SECRETTOKENxyz\n' > "$BATS_TEST_TMPDIR/mine/join"; chmod 600 "$BATS_TEST_TMPDIR/mine/join"
    # Under sudo: running as root (id -u 0), the file is the caller's (SUDO_UID).
    STUB_ID_U=0 SUDO_UID="$me" run "$CLI" install --yes --database influxdb --fleet-join-file "$BATS_TEST_TMPDIR/mine/join" < /dev/null
    [ "$status" -eq 0 ]
    grep -qx 'spfleet1_SECRETTOKENxyz' "$DOCKER_LOG.fleet-stdin"
    # Someone else's.
    rm -f "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    STUB_ID_U=12345 run "$CLI" install --yes --database influxdb --fleet-join-file "$BATS_TEST_TMPDIR/mine/join" < /dev/null
    [ "$status" -eq 2 ]
    [[ "$output" == *"belongs to another user"* ]]
    # A link.
    ln -s "$BATS_TEST_TMPDIR/mine/join" "$BATS_TEST_TMPDIR/mine/link"
    run "$CLI" install --yes --database influxdb --fleet-join-file "$BATS_TEST_TMPDIR/mine/link" < /dev/null
    [ "$status" -eq 2 ]
    [[ "$output" == *"symbolic link"* ]]
    # A directory anyone can write to, without the sticky bit.
    mkdir -p "$BATS_TEST_TMPDIR/open"; chmod 777 "$BATS_TEST_TMPDIR/open"
    cp -p "$BATS_TEST_TMPDIR/mine/join" "$BATS_TEST_TMPDIR/open/join"
    run "$CLI" install --yes --database influxdb --fleet-join-file "$BATS_TEST_TMPDIR/open/join" < /dev/null
    [ "$status" -eq 2 ]
    [[ "$output" == *"can be written by anyone"* ]]
    if grep -q SETUP "$DOCKER_LOG"; then false; fi
}

@test "the lead's address: never .local, localhost or loopback; asked again on a terminal" {
    rm -f "$SMOKING_PI_ENV_FILE"
    for url in smoking-pi.local https://Smoking-Pi.LOCAL:8443 localhost 127.0.0.1 '[::1]'; do
        run "$CLI" install --yes --database influxdb --fleet-init --fleet-url "$url" < /dev/null
        [ "$status" -eq 2 ] || { echo "accepted: $url"; false; }
    done
    [[ "$output" == *"each probe itself"* ]]
    run "$CLI" install --yes --database influxdb --fleet-init --fleet-url smoking-pi.local < /dev/null
    [[ "$output" == *"cannot resolve it"* ]]
    if grep -q SETUP "$DOCKER_LOG"; then false; fi
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_NODE_NAME=x\nFLEET_SITE_NAME=y\n' > "$SMOKING_PI_ENV_FILE"
    STUB_FLEET_ADMIN_OUT="$FLEET_MADE" run on_a_tty "$CLI fleet init" 'smoking-pi.local\n192.0.2.20\n'
    [[ "$output" == *"Not https://smoking-pi.local:8443: a .local name does not reach a lead"* ]]
    compose_calls | grep -q 'FLEET_LEAD_URLS=https://192.0.2.20:8443 fleet-lead'
    # By hand with --url, as before (exit status unchanged), with a warning.
    STUB_FLEET_ADMIN_OUT="$FLEET_MADE" run "$CLI" fleet init --url https://smoking-pi.local:8443
    [ "$status" -eq 0 ]
    [[ "$output" == *"Warning: https://smoking-pi.local:8443: a .local name"* ]]
}

@test "fleet names without the fleet module: a strict check, never a sign awk or a shell reads" {
    rm -f "$SMOKING_PI_ENV_FILE"
    for name in 'a$b' 'a\b' "$(printf 'a\nb')" 'a`b`' 'a;b' ' a'; do
        run "$CLI" install --yes --database influxdb --fleet-init --fleet-url 192.0.2.10 --fleet-node-name "$name" < /dev/null
        [ "$status" -eq 2 ] || { echo "accepted: $name"; false; }
    done
    run "$CLI" install --yes --database influxdb --fleet-init --fleet-url 'https://lead.example:8443/a$b' < /dev/null
    [ "$status" -eq 2 ]
    STUB_FLEET_ADMIN_OUT="$FLEET_MADE" run "$CLI" install --yes --database influxdb --fleet-init --fleet-url 192.0.2.10 --fleet-node-name "Lead Pi (2)" --fleet-site "Café" < /dev/null
    [ "$status" -eq 0 ]
}

@test "fleet join declined on a node with no id yet: the env file is untouched, no id created" {
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.before"
    run on_a_tty "$CLI fleet join" '\n\nn\n'
    [[ "$output" == *"This Pi's name in the fleet [node-<the first 8 characters of its id>]"* ]]
    [[ "$output" == *"Not joined. Nothing was changed."* ]]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.before"
}

@test "what joining shares: the command's list and docs/fleet.md's are the same, word for word" {
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    run on_a_tty "$CLI fleet join" '\n\nn\n'
    shown="$output"
    # The docs' copy: the text block under "#### What joining shares".
    docs="$(awk '/^#### What joining shares/ { on = 1 } on && /^```text/ { body = 1; next } body && /^```/ { exit } body' "$REPO/docs/fleet.md")"
    [ "$(printf '%s\n' "$docs" | wc -l)" -gt 10 ]
    while IFS= read -r line; do
        [[ "$shown" == *"$line"* ]] || { echo "not shown: $line"; false; }
    done <<< "$docs"
    [[ "$shown" == *"alerts' records"* ]]
}

# --- fleet: the v2.56.0-rc.1 staging frictions ----------------------------------

@test "fleet init --url takes what install's --fleet-url takes, checked before anything runs" {
    fleet_lib
    export STUB_FLEET_ADMIN_OUT="$FLEET_MADE"
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_LEAD_PORT=9443\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet init --url 192.168.1.10 --url lead.example --url lead.example:7000 \
        --url 2001:db8::10 --url https://pi.example:8443
    [ "$status" -eq 0 ]
    want='https://192.168.1.10:9443,https://lead.example:9443,https://lead.example:7000,https://[2001:db8::10]:9443,https://pi.example:8443'
    compose_calls | grep -qF -- "-e FLEET_LEAD_URLS=$want fleet-lead python -m fleet.admin init"
    # Quoted in the env file: an IPv6 address's brackets are not plain characters.
    grep -qxF "FLEET_LEAD_URLS='$want'" "$SMOKING_PI_ENV_FILE"
    # Not an address the probes can use: refused before any container runs
    # (no image pulled, no node id created).
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    for bad in 'fe80::1' 'http://lead.example' 'lead.example/x?y=1' 'lead.example/x'; do
        run "$CLI" fleet init --url "$bad"
        [ "$status" -eq 2 ]
        [[ "$output" == *"--url $bad: not an address other probes can use"* ]]
    done
    # Credentials are refused and never shown back.
    run "$CLI" fleet init --url 'ana:s3cret@lead.example'
    [ "$status" -eq 2 ]
    [[ "$output" == *"--url <credentials removed>@lead.example: not an address"* ]]
    [[ "$output" != *s3cret* ]]
    run "$CLI" fleet init --url 'https://ana:s3cret@lead.example:8443'
    [ "$status" -eq 2 ]
    [[ "$output" != *s3cret* ]]
    # From the env file: named as such, not as --url.
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_LEAD_URLS=http://lead.example\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet init --yes
    [ "$status" -eq 2 ]
    [[ "$output" == *"FLEET_LEAD_URLS (the env file): http://lead.example: not an address"* ]]
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    if grep -q 'fleet.admin' "$DOCKER_LOG"; then false; fi
    if grep -q '^FLEET_' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "fleet join and install's join: no 'join a fleet' hint once joined; enable fleet says it only when not joined" {
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_RESULT="$FLEET_JOINED"
    run bash -c "printf 'spfleet1_abc\n' | '$CLI' fleet join"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Joined fleet"* ]]
    [[ "$output" != *"idles until"* ]]
    [[ "$output" != *"fleet join'"* ]]
    # enable fleet otherwise: whether the node joined is not known there
    # (FLEET_LEAD_URLS is also a former lead's, kept on purpose), so the
    # hint is conditional, never "it reports to its fleet".
    for env in 'COMPOSE_PROFILES=influxdb\n' \
               'COMPOSE_PROFILES=influxdb\nFLEET_LEAD_URLS=https://192.0.2.10:8443\n'; do
        printf "$env" > "$SMOKING_PI_ENV_FILE"
        run "$CLI" enable fleet
        [ "$status" -eq 0 ]
        [[ "$output" == *"If this node has not joined a fleet, the agent idles until it does: 'smoking-pi fleet join'"* ]]
        [[ "$output" != *"reports to"* ]]
    done
    # The install's join is the same fleet join.
    rm -f "$SMOKING_PI_ENV_FILE"; rm -f "$DOCKER_LOG.fleet-stdin"
    fleet_lib
    run bash -c "printf 'spfleet1_abc\n' | '$CLI' install --yes --database influxdb --fleet-join"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Joined fleet"* ]]
    [[ "$output" != *"idles until"* ]]
}

@test "fleet status on a lead: no join hint, and the role says what the lead mode means" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.0.2.10:8443\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"role:       lead, lead mode node (its own measurements are in the Fleet views)"* ]]
    [[ "$output" == *"leads:      https://192.0.2.10:8443"* ]]
    # No lead service answers: whether this host still leads is not known.
    [[ "$output" == *"enrolled:   not known: this host's lead service does not say now whether this host is the fleet's active lead."* ]]
    [[ "$output" != *"this host is the lead)"* ]]
    [[ "$output" != *"Join a fleet"* ]]
    [[ "$output" != *"enable fleet"* ]]
    printf 'FLEET_LEAD_MODE=dedicated\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet status
    [[ "$output" == *"lead mode dedicated (its own measurements stay out of the Fleet views)"* ]]
    # Neither a lead nor a node any more: the setting is kept, not "leads".
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.0.2.10:8443\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet status
    [[ "$output" == *"leads:      none in use (FLEET_LEAD_URLS keeps https://192.0.2.10:8443 for when Fleet is turned on again)"* ]]
    [[ "$output" == *"Join a fleet"* ]]
}

# A Grafana answering grafana_api: its folders, the Fleet folder's contents
# ($BATS_TEST_TMPDIR/fleet-folder, "[]" when absent), and DELETE logged.
stub_grafana() {
    cat > "$BATS_TEST_TMPDIR/bin/curl" <<'STUB'
#!/bin/sh
cfg=$(cat)
url=$(printf '%s\n' "$cfg" | sed -n 's/^url = "\(.*\)"$/\1/p')
req=$(printf '%s\n' "$cfg" | sed -n 's/^request = "\(.*\)"$/\1/p')
echo "GRAFANA $req ${url#http://127.0.0.1:3000}" >> "$DOCKER_LOG"
case "$req ${url#http://127.0.0.1:3000}" in
    "GET /api/folders") printf '[{"uid":"net","title":"Network"},{"uid":"flt","title":"Fleet"}]\n200' ;;
    "GET /api/search?folderUIDs=flt") cat "$BATS_TEST_TMPDIR/fleet-folder" 2>/dev/null || printf '[]'; printf '\n200' ;;
    "DELETE /api/folders/flt?forceDeleteRules=false") printf '{}\n200' ;;
    "GET /api/v1/provisioning/alert-rules") cat "$BATS_TEST_TMPDIR/alert-rules" 2>/dev/null || printf '[]'; printf '\n200' ;;
    "GET /api/library-elements?folderFilterUIDs=flt&perPage=1") printf '{"result":{"totalCount":%s}}\n200' "${STUB_LIBRARY:-0}" ;;
    *) printf '\n404' ;;
esac
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin/curl"
}

@test "disable fleet-lead: the empty Fleet folder goes, one with your dashboards stays; the fleet and its URLs are kept" {
    stub_grafana
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nGF_SECURITY_ADMIN_PASSWORD=pw\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.0.2.10:8443\n' > "$SMOKING_PI_ENV_FILE"
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.lead"
    # Grafana still unprovisioning Fleet's own dashboards: waited for.
    printf '[{"uid":"fleet-nodes-v1","type":"dash-db"}]' > "$BATS_TEST_TMPDIR/fleet-folder"
    sed -i 's|^echo "sleep \$\*" >> .*|&\nrm -f "$BATS_TEST_TMPDIR/fleet-folder"|' "$BATS_TEST_TMPDIR/bin/sleep"
    run "$CLI" disable fleet-lead
    [ "$status" -eq 0 ]
    grep -q '^GRAFANA DELETE /api/folders/flt?forceDeleteRules=false' "$DOCKER_LOG"
    [[ "$output" == *"Removed the empty Grafana folder Fleet."* ]]
    [[ "$output" == *"FLEET_LEAD_URLS stays set: 'smoking-pi enable fleet-lead' serves it again"* ]]
    grep -qx 'FLEET_LEAD_URLS=https://192.0.2.10:8443' "$SMOKING_PI_ENV_FILE"
    if grep -Eq 'volume rm|down -v|--volumes' "$DOCKER_LOG"; then false; fi
    # Something of yours in it: kept, at once, and never the other folders.
    cp "$BATS_TEST_TMPDIR/env.lead" "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    printf '[{"uid":"fleet-nodes-v1","type":"dash-db"},{"uid":"my-own","type":"dash-db"}]' > "$BATS_TEST_TMPDIR/fleet-folder"
    run "$CLI" disable fleet-lead
    [ "$status" -eq 0 ]
    [[ "$output" == *"holds dashboards of yours: it stays"* ]]
    if grep -q '^GRAFANA DELETE' "$DOCKER_LOG"; then false; fi
    # An alert rule or a library panel in it: kept, and said.
    rm -f "$BATS_TEST_TMPDIR/fleet-folder"
    cp "$BATS_TEST_TMPDIR/env.lead" "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    printf '[{"uid":"r1","folderUID":"flt"}]' > "$BATS_TEST_TMPDIR/alert-rules"
    run "$CLI" disable fleet-lead
    [[ "$output" == *"holds alert rules"*"it stays"* ]]
    rm -f "$BATS_TEST_TMPDIR/alert-rules"
    cp "$BATS_TEST_TMPDIR/env.lead" "$SMOKING_PI_ENV_FILE"
    STUB_LIBRARY=2 run "$CLI" disable fleet-lead
    [[ "$output" == *"holds library panels"*"it stays"* ]]
    if grep -q '^GRAFANA DELETE' "$DOCKER_LOG"; then false; fi
    # A ClickHouse lead never had the folder: Grafana is not asked.
    printf 'COMPOSE_PROFILES=clickhouse,fleet-lead\nGF_SECURITY_ADMIN_PASSWORD=pw\n' > "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    run "$CLI" disable fleet-lead
    if grep -q '^GRAFANA' "$DOCKER_LOG"; then false; fi
}

@test "fleet join that does not complete removes the agent volume it created, and only that" {
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_RESULT='{"joined": false, "code": "token_invalid"}' STUB_FLEET_RC=1
    run bash -c "printf 'spfleet1_abc\n' | '$CLI' fleet join"
    [ "$status" -eq 1 ]
    grep -qx 'docker volume rm pro_fleet-agent-state' "$DOCKER_LOG"
    # It was there before (an earlier join, a leave): kept.
    : > "$DOCKER_LOG"
    STUB_FLEET_VOLUME=1 run bash -c "printf 'spfleet1_abc\n' | '$CLI' fleet join"
    [ "$status" -eq 1 ]
    if grep -q 'volume rm' "$DOCKER_LOG"; then false; fi
    # Created by the attempt, but it holds an enrollment: kept.
    rm -f "$DOCKER_LOG.fleet-stdin"; : > "$DOCKER_LOG"
    STUB_FLEET_ENROLLED=1 run bash -c "printf 'spfleet1_abc\n' | '$CLI' fleet join"
    [ "$status" -eq 1 ]
    if grep -q 'volume rm' "$DOCKER_LOG"; then false; fi
    # Created by the attempt, but the check could not run: unknown is
    # kept (it may hold an enrolled node's key), and said.
    rm -f "$DOCKER_LOG.fleet-stdin"; : > "$DOCKER_LOG"
    STUB_FLEET_ENROLLED_FAIL=1 run bash -c "printf 'spfleet1_abc\n' | '$CLI' fleet join"
    [ "$status" -eq 1 ]
    if grep -q 'volume rm' "$DOCKER_LOG"; then false; fi
    [[ "$output" == *"pro_fleet-agent-state is kept: whether it holds an enrollment could not be checked"* ]]
}

@test "disable fleet-lead never ends silently: a refused login or a Grafana that does not answer says what to do" {
    printf '#!/bin/sh\ncat >/dev/null\necho "GRAFANA call" >> "$DOCKER_LOG"\nprintf "\\n401"\n' > "$BATS_TEST_TMPDIR/bin/curl"
    chmod +x "$BATS_TEST_TMPDIR/bin/curl"
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nGF_SECURITY_ADMIN_PASSWORD=pw\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" disable fleet-lead
    [ "$status" -eq 0 ]
    [[ "$output" == *"Could not check Grafana's Fleet folder (Grafana refused the admin login, HTTP 401)"*"delete it in Grafana"* ]]
    # At once: no waiting on a refusal.
    if grep -q '^sleep' "$DOCKER_LOG"; then false; fi
    # Nothing listening: six tries, then said.
    printf '#!/bin/sh\ncat >/dev/null\nprintf "\\n000"\n' > "$BATS_TEST_TMPDIR/bin/curl"
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nGF_SECURITY_ADMIN_PASSWORD=pw\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" disable fleet-lead
    [[ "$output" == *"Could not check Grafana's Fleet folder (Grafana did not answer)"* ]]
    # No admin password in the env file: said too.
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" disable fleet-lead
    [[ "$output" == *"Could not check Grafana's Fleet folder"* ]]
}

@test "install --fleet-join that fails keeps nothing of the fleet: the agent volume goes too" {
    rm -f "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_RESULT='{"joined": false, "code": "token_invalid"}' STUB_FLEET_RC=1
    run bash -c "printf 'spfleet1_abc\n' | '$CLI' install --yes --database influxdb --fleet-join"
    [ "$status" -eq 0 ]
    [[ "$output" == *"nothing of the fleet is turned on or kept"* ]]
    grep -qx 'docker volume rm pro_fleet-agent-state' "$DOCKER_LOG"
}

@test "openclaw: a removal the gateway did although rm failed is 'removed'; one still listed says OpenClaw's words; duplicates all go" {
    oc_env
    stub_openclaw
    oc_job "Smoking Pi heartbeat" hb-1 "x" telegram:4242 on '{}'
    oc_job "Smoking Pi heartbeat" hb-2 "x" telegram:4242 on '{}'
    # rm removes the job from the list, then exits 1 (what purge saw).
    cat > "$BATS_TEST_TMPDIR/bin/openclaw.rm" <<'STUB'
#!/bin/sh
python3 - "$BATS_TEST_TMPDIR/automations.json" "$3" <<'PY'
import json, sys
f, jid = sys.argv[1:3]
d = json.load(open(f))
d["jobs"] = [j for j in d["jobs"] if j["id"] != jid]
json.dump(d, open(f, "w"))
PY
echo "gateway timeout for telegram:4242" >&2
exit 1
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin/openclaw.rm"
    sed -i 's|^case "\$1 \$2" in$|case "$1 $2" in\n    "automations rm") echo "openclaw $*" >> "$DOCKER_LOG"; exec "$(dirname "$0")/openclaw.rm" "$@" ;;|' "$BATS_TEST_TMPDIR/bin/openclaw"
    run "$CLI" purge --yes
    [ "$status" -eq 0 ]
    grep -q '^openclaw automations rm hb-1' "$DOCKER_LOG"
    grep -q '^openclaw automations rm hb-2' "$DOCKER_LOG"
    [ "$(grep -c 'Smoking Pi heartbeat: removed (no MCP server)' <<<"$output")" -eq 2 ]
    [[ "$output" != *"could not be removed"* ]]
    # rm fails and the job stays: OpenClaw's own words, the chat masked.
    oc_job "Smoking Pi heartbeat" hb-3 "x" telegram:4242 on '{}'
    printf '#!/bin/sh\necho "gateway refused for telegram:4242" >&2\nexit 1\n' > "$BATS_TEST_TMPDIR/bin/openclaw.rm"
    oc_env
    run "$CLI" purge --yes
    [[ "$output" == *"WARNING: 'Smoking Pi heartbeat' (hb-3) could not be removed. OpenClaw said:"* ]]
    [[ "$output" == *"gateway refused for <chat>"* ]]
    [[ "$output" == *"openclaw automations rm hb-3"* ]]
    [[ "$output" != *"4242"* ]]
}

@test "openclaw automations never adds a second job of a name that exists" {
    oc_env
    stub_openclaw
    oc_job "Smoking Pi heartbeat" hb-1 "x" telegram:4242 off '{}'
    run "$CLI" openclaw automations
    [ "$status" -eq 0 ]
    grep -q '^openclaw automations edit hb-1 ' "$DOCKER_LOG"
    if grep -q '^openclaw automations add --name Smoking Pi heartbeat' "$DOCKER_LOG"; then false; fi
    [[ "$output" == *"Smoking Pi heartbeat: updated"* ]]
}

@test "restore names 'openclaw automations' when the agent push was set up: they are not in a backup" {
    make_backup_dir
    printf 'COMPOSE_PROFILES=influxdb,mcp\nMCP_API_TOKEN=frombackup\nOPENCLAW_PUSH=agent\nOPENCLAW_WEEKLY=agent\n' > "$BATS_TEST_TMPDIR/bk/env"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --force --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"connect it again: smoking-pi openclaw"* ]]
    [[ "$output" == *"set them up"*"again once OpenClaw is connected: smoking-pi openclaw automations"* ]]
    # The same token: no reconnect, but the automations are still gone.
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --force --yes
    [[ "$output" != *"connect it again"* ]]
    [[ "$output" == *"smoking-pi openclaw automations"* ]]
    # No agent push: nothing to set up.
    printf 'COMPOSE_PROFILES=influxdb,mcp\nMCP_API_TOKEN=frombackup\n' > "$BATS_TEST_TMPDIR/bk/env"
    run "$CLI" restore "$BATS_TEST_TMPDIR/bk" --force --yes
    [[ "$output" != *"openclaw automations"* ]]
}

@test "doctor --live is told this installation's Compose project; the static doctor asks Compose nothing" {
    mkdir -p "$STUB_HOME/shared/modules/doctor/doctor"
    printf 'import os, sys\nprint("PROJECT=" + os.environ.get("SMOKING_PI_COMPOSE_PROJECT", "<unset>"))\n' \
        > "$STUB_HOME/shared/modules/doctor/doctor/__main__.py"
    : > "$STUB_HOME/shared/modules/doctor/doctor/__init__.py"
    python3 -c 'import yaml' 2>/dev/null || skip "no PyYAML"
    run "$CLI" doctor --live
    [[ "$output" == *"PROJECT=pro"* ]]
    : > "$DOCKER_LOG"
    run "$CLI" doctor
    [[ "$output" == *"PROJECT="* ]]
    [[ "$output" != *"PROJECT=pro"* ]]
    if grep -q 'config --format json' "$DOCKER_LOG"; then false; fi
}

@test "fleet lead standby and remove name a lead without a name by its short id and first URL" {
    export STUB_FLEET_LEAD_ID=abc123
    export STUB_FLEET_ADMIN_OUT='{"lead_id": "0ca55c2b-1111-4222-8333-444455556666", "name": null, "role": "retired", "urls": ["https://192.0.2.27:8443", "https://100.64.0.77:8443"], "label": "lead 0ca55c2b", "described": "lead 0ca55c2b at https://192.0.2.27:8443 (also https://100.64.0.77:8443)", "standby": false, "removed": false}\n'
    run "$CLI" fleet lead standby 0ca55c2b --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"This makes lead 0ca55c2b at https://192.0.2.27:8443 (also https://100.64.0.77:8443) (a retired lead; id 0ca55c2b-1111-4222-8333-444455556666) a standby again"* ]]
    [[ "$output" == *"'smoking-pi fleet lead list' on lead 0ca55c2b at https://192.0.2.27:8443"* ]]
    [[ "$output" != *"8443,https"* ]]
    run "$CLI" fleet lead remove 0ca55c2b --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"This takes lead 0ca55c2b at https://192.0.2.27:8443 (also https://100.64.0.77:8443) (id 0ca55c2b-1111-4222-8333-444455556666) out of the fleet"* ]]
    [[ "$output" != *"8443,https"* ]]
}

@test "fleet status: the first line says what the lead is now" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.0.2.20:8443\n' > "$SMOKING_PI_ENV_FILE"
    base='"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001"'
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"active\", \"epoch\": 4}}"
    run "$CLI" fleet status
    [ "$status" -eq 0 ]
    [[ "$output" == *"role:       active lead, lead mode"* ]]
    # A lead that stepped down (planned move, or after an unplanned one).
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"retired\", \"epoch\": 5}}"
    run "$CLI" fleet status
    [[ "$output" == *"role:       retired lead: the role moved to another Pi"* ]]
    [[ "$output" != *"role:       lead, lead mode"* ]]
    [[ "$output" == *"lead:       retired from fleet"* ]]
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"standby\", \"epoch\": 5}}"
    run "$CLI" fleet status
    [[ "$output" == *"role:       standby lead: its lead service serves no probe"* ]]
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"unlisted\", \"epoch\": 6, \"removed\": {\"at\": \"2027-01-15T08:00:00Z\", \"by_lead\": \"x\"}}}"
    run "$CLI" fleet status
    [[ "$output" == *"role:       removed lead: the active lead removed it from the fleet's leads"* ]]
    [[ "$output" == *"fleet lead leave"* ]]
    # A probe that is also a retired lead says both.
    printf 'COMPOSE_PROFILES=influxdb,fleet,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_URLS=https://192.0.2.20:8443\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}, \"role\": \"retired\", \"epoch\": 5}}"
    run "$CLI" fleet status
    [[ "$output" == *"role:       probe and retired lead: its agent reports and sends its data to the active lead like any probe; the role moved to another Pi"* ]]
    # A lead of v2.58 or older reports no role: the line is as before.
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_LEAD="{$base, \"lead\": {\"fleet_name\": \"Home\", \"nodes\": {}}}"
    run "$CLI" fleet status
    [[ "$output" == *"role:       lead, lead mode"* ]]
}

@test "fleet lead name: names this lead or another, restarting the lead around the write" {
    export STUB_FLEET_LEAD_ID=abc123
    export STUB_FLEET_ADMIN_OUT='{"lead_id": "0ca55c2b-1111-4222-8333-444455556666", "name": null, "urls": ["https://192.0.2.27:8443"], "label": "lead 0ca55c2b", "described": "lead 0ca55c2b at https://192.0.2.27:8443", "role": "active", "this_lead": true, "new_name": "Production", "renamed": false}\n'
    # No confirmation word: it is reversible and changes no role.
    run bash -c "'$CLI' fleet lead name Production < /dev/null"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Renamed: lead 0ca55c2b (no name) -> Production (this lead)."* ]]
    [[ "$output" == *"This lead's Fleet service restarted"* ]]
    [[ "$output" == *"Standbys show the new name after their next copy"* ]]
    # Previewed first (without --ref: this lead), then applied to the lead
    # the preview named, between the stop and the start.
    compose_calls | grep -q 'fleet.admin lead-name -- Production'
    compose_calls | grep -n 'stop fleet-lead\|fleet.admin lead-name --ref 0ca55c2b-1111-4222-8333-444455556666 --apply -- Production\|up -d --no-deps fleet-lead' | cut -d: -f2- > "$BATS_TEST_TMPDIR/order"
    grep -c . "$BATS_TEST_TMPDIR/order" | grep -qx 3
    head -1 "$BATS_TEST_TMPDIR/order" | grep -q 'stop fleet-lead'
    tail -1 "$BATS_TEST_TMPDIR/order" | grep -q 'up -d --no-deps fleet-lead'
    # Another lead, by its short id, with a name with spaces: the old name said.
    export STUB_FLEET_ADMIN_OUT='{"lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "name": "Staging", "urls": ["https://192.0.2.20:8443"], "label": "Staging", "described": "Staging at https://192.0.2.20:8443", "role": "standby", "this_lead": false, "new_name": "Lab Pi", "renamed": false}\n'
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead name 1d2c3b4a "Lab Pi"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Renamed: Staging -> Lab Pi."* ]]
    compose_calls | grep -q 'fleet.admin lead-name --ref 1d2c3b4a -- Lab Pi'
    # Already called that: nothing stopped, nothing written.
    export STUB_FLEET_ADMIN_OUT='{"lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "name": "Lab Pi", "described": "Lab Pi at https://192.0.2.20:8443", "unchanged": true}\n'
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead name 1d2c3b4a "Lab Pi"
    [ "$status" -eq 0 ]
    [[ "$output" == *"is already called Lab Pi: nothing to change"* ]]
    if grep -q 'stop fleet-lead\|--apply' "$DOCKER_LOG"; then false; fi
}

@test "fleet lead name: a refusal changes nothing, and the usage is said" {
    export STUB_FLEET_LEAD_ID=abc123
    export STUB_FLEET_ADMIN_OUT='' STUB_FLEET_ADMIN_RC=1
    export STUB_FLEET_ADMIN_ERR="This is not the fleet's active lead: run this on the active lead; 'smoking-pi fleet lead list' says which it is. Nothing was changed.\n"
    run "$CLI" fleet lead name Production
    [ "$status" -eq 1 ]
    [[ "$output" == *"run this on the active lead"* ]]
    if grep -q 'stop fleet-lead\|--apply' "$DOCKER_LOG"; then false; fi
    run "$CLI" fleet lead name
    [ "$status" -eq 2 ]
    [[ "$output" == *"fleet lead name [LEAD] NEW_NAME"* ]]
    run "$CLI" fleet lead name a b c
    [ "$status" -eq 2 ]
    run "$CLI" fleet lead name --bogus x
    [ "$status" -eq 2 ]
    run "$CLI" fleet --help
    [[ "$output" == *"fleet lead name [LEAD] NEW_NAME"* ]]
    run "$CLI" fleet lead bogus
    [ "$status" -eq 2 ]
    [[ "$output" == *"standby, name, addresses, list"* ]]
}

@test "fleet lead name: a failed write still starts the lead again; a failed stop writes nothing" {
    export STUB_FLEET_LEAD_ID=abc123
    export STUB_FLEET_ADMIN_OUT='{"lead_id": "0ca55c2b-1111-4222-8333-444455556666", "name": null, "urls": ["https://192.0.2.27:8443"], "label": "lead 0ca55c2b", "described": "lead 0ca55c2b at https://192.0.2.27:8443", "role": "active", "this_lead": true, "new_name": "Production", "renamed": false}\n'
    # The preview passes, the stop works, the write fails: started again, exit 1.
    export STUB_FLEET_ADMIN_APPLY_RC=1
    run "$CLI" fleet lead name Production
    [ "$status" -eq 1 ]
    [[ "$output" != *"Renamed:"* ]]
    compose_calls | grep -n 'stop fleet-lead\|lead-name --ref 0ca55c2b-1111-4222-8333-444455556666 --apply\|up -d --no-deps fleet-lead' | cut -d: -f2- > "$BATS_TEST_TMPDIR/order"
    grep -c . "$BATS_TEST_TMPDIR/order" | grep -qx 3
    tail -1 "$BATS_TEST_TMPDIR/order" | grep -q 'up -d --no-deps fleet-lead'
    # The stop fails: no write, no start, exit 1.
    unset STUB_FLEET_ADMIN_APPLY_RC
    export STUB_LEAD_STOP_RC=1
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead name Production
    [ "$status" -eq 1 ]
    [[ "$output" == *"did not stop"*"nothing was changed"* ]]
    if grep -q -- '--apply' "$DOCKER_LOG"; then false; fi
    if grep -q 'up -d --no-deps fleet-lead' "$DOCKER_LOG"; then false; fi
}

@test "fleet lead addresses: a standby's addresses change on the active lead, around a restart" {
    export STUB_FLEET_LEAD_ID=abc123 STUB_LEAD_VOLUME=1
    export STUB_FLEET_ADMIN_OUT='{"lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "name": "Staging", "urls": ["https://192.168.1.20:8443"], "label": "Staging", "described": "Staging at https://192.168.1.20:8443", "role": "standby", "this_lead": false, "new_urls": ["https://192.168.1.20:8443", "https://100.64.0.20:8443"], "dropped": [], "changed": false}\n'
    # An address added, none dropped: no confirmation word.
    run bash -c "'$CLI' fleet lead addresses Staging https://192.168.1.20:8443,100.64.0.20 < /dev/null"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Staging at https://192.168.1.20:8443 gets the addresses: https://192.168.1.20:8443, https://100.64.0.20:8443."* ]]
    [[ "$output" == *"Done: the lead list moved to a new epoch"* ]]
    [[ "$output" == *"takes it with its next copy of this lead's records (within 10 minutes)"* ]]
    [[ "$output" != *"Type "* ]]
    # Checked as join checks them (a bare address gets https and the lead's
    # port), previewed, then applied between the stop and the start.
    compose_calls | grep -q 'fleet.admin lead-addresses --ref=Staging https://192.168.1.20:8443,https://100.64.0.20:8443'
    compose_calls | grep -n 'stop fleet-lead\|fleet.admin lead-addresses --ref 1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a --apply https://192.168.1.20:8443,https://100.64.0.20:8443\|up -d --no-deps fleet-lead' | cut -d: -f2- > "$BATS_TEST_TMPDIR/order"
    grep -c . "$BATS_TEST_TMPDIR/order" | grep -qx 3
    head -1 "$BATS_TEST_TMPDIR/order" | grep -q 'stop fleet-lead'
    tail -1 "$BATS_TEST_TMPDIR/order" | grep -q 'up -d --no-deps fleet-lead'
    # Another lead's addresses never go into this Pi's env file.
    if grep -q 'FLEET_LEAD_URLS=https://100.64.0.20' "$SMOKING_PI_ENV_FILE"; then false; fi
    # The same addresses: nothing stopped, nothing written.
    export STUB_FLEET_ADMIN_OUT='{"lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "name": "Staging", "described": "Staging at https://192.168.1.20:8443", "unchanged": true}\n'
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead addresses Staging https://192.168.1.20:8443
    [ "$status" -eq 0 ]
    [[ "$output" == *"already has exactly these addresses: nothing to change"* ]]
    if grep -q 'stop fleet-lead\|--apply' "$DOCKER_LOG"; then false; fi
}

@test "fleet lead addresses: this lead's own, with one dropped, asks first and sets FLEET_LEAD_URLS" {
    export STUB_FLEET_LEAD_ID=abc123 STUB_LEAD_VOLUME=1
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://192.168.1.10:8443\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_ADMIN_OUT='{"lead_id": "0ca55c2b-1111-4222-8333-444455556666", "name": null, "urls": ["https://192.168.1.10:8443"], "label": "lead 0ca55c2b", "described": "lead 0ca55c2b at https://192.168.1.10:8443", "role": "active", "this_lead": true, "new_urls": ["https://100.64.0.10:8443"], "dropped": ["https://192.168.1.10:8443"], "changed": false}\n'
    # Not on a terminal, without --yes: refused before anything stops.
    run bash -c "'$CLI' fleet lead addresses https://100.64.0.10:8443 < /dev/null"
    [ "$status" -eq 1 ]
    [[ "$output" == *"It drops https://192.168.1.10:8443: a probe or standby that took the new lead list"* ]]
    [[ "$output" == *"run it again with --yes"* ]]
    if grep -q 'stop fleet-lead\|--apply' "$DOCKER_LOG"; then false; fi
    grep -qx 'FLEET_LEAD_URLS=https://192.168.1.10:8443' "$SMOKING_PI_ENV_FILE"
    # With --yes: applied, and this lead's own setting follows.
    run "$CLI" fleet lead addresses https://100.64.0.10:8443 --yes
    [ "$status" -eq 0 ]
    [[ "$output" == *"(this lead) gets the addresses: https://100.64.0.10:8443."* ]]
    [[ "$output" == *"Keep a dropped address reachable until every probe and standby holds the new list"* ]]
    compose_calls | grep -q 'fleet.admin lead-addresses --ref 0ca55c2b-1111-4222-8333-444455556666 --apply https://100.64.0.10:8443'
    grep -qx 'FLEET_LEAD_URLS=https://100.64.0.10:8443' "$SMOKING_PI_ENV_FILE"
    # The repair for a setting that named another lead's address too (v2.66.0's
    # join --self): the roster already has these, so only the setting is
    # written, and nothing stops or restarts.
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://100.64.0.10:8443,https://192.168.1.11:8443\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_ADMIN_OUT='{"lead_id": "0ca55c2b-1111-4222-8333-444455556666", "name": null, "described": "lead 0ca55c2b at https://100.64.0.10:8443", "role": "active", "this_lead": true, "unchanged": true}\n'
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead addresses https://100.64.0.10:8443
    [ "$status" -eq 0 ]
    [[ "$output" == *"FLEET_LEAD_URLS on this Pi now names them too (it named others). Nothing restarts"* ]]
    grep -qx 'FLEET_LEAD_URLS=https://100.64.0.10:8443' "$SMOKING_PI_ENV_FILE"
    if grep -q 'stop fleet-lead\|--apply\|up -d' "$DOCKER_LOG"; then false; fi
    # Run again: nothing left to change; nor when the setting differs only in
    # spelling (compared as the lead compares addresses).
    run "$CLI" fleet lead addresses https://100.64.0.10:8443
    [[ "$output" == *"already has exactly these addresses: nothing to change"* ]]
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=HTTPS://100.64.0.10:8443/\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet lead addresses https://100.64.0.10:8443
    [[ "$output" == *"already has exactly these addresses: nothing to change"* ]]
    grep -qx 'FLEET_LEAD_URLS=HTTPS://100.64.0.10:8443/' "$SMOKING_PI_ENV_FILE"
}

@test "fleet lead addresses: refusals change nothing and say where to run it" {
    # A probe, or a Pi on its own: not a lead.
    run "$CLI" fleet lead addresses Staging https://192.168.1.20:8443
    [ "$status" -eq 1 ]
    [[ "$output" == *"This Pi is not a lead: run it on the fleet's active lead"* ]]
    if grep -q 'fleet.admin' "$DOCKER_LOG"; then false; fi
    export STUB_FLEET_LEAD_ID=abc123 STUB_LEAD_VOLUME=1
    # An address join would refuse: refused here before the lead is asked.
    run "$CLI" fleet lead addresses Staging https://user:pw@192.168.1.20:8443
    [ "$status" -eq 2 ]
    [[ "$output" == *"not an address other probes can use"* ]]
    if grep -q 'fleet.admin' "$DOCKER_LOG"; then false; fi
    # A standby: the lead says where the active lead is; nothing stopped.
    export STUB_FLEET_ADMIN_OUT='' STUB_FLEET_ADMIN_RC=1
    export STUB_FLEET_ADMIN_ERR="This is not the fleet's active lead: run this on the active lead (the lead this one knows of is at https://192.168.1.10:8443); 'smoking-pi fleet lead list' says which it is. Nothing was changed.\n"
    run "$CLI" fleet lead addresses https://192.168.1.20:8443
    [ "$status" -eq 1 ]
    [[ "$output" == *"run this on the active lead (the lead this one knows of is at https://192.168.1.10:8443)"* ]]
    if grep -q 'stop fleet-lead\|--apply' "$DOCKER_LOG"; then false; fi
    # The usage.
    run "$CLI" fleet lead addresses
    [ "$status" -eq 2 ]
    [[ "$output" == *"fleet lead addresses [LEAD] URL[,URL...] [--yes]"* ]]
    run "$CLI" fleet lead addresses a b c
    [ "$status" -eq 2 ]
    [[ "$output" == *"goes after --"* ]]
    # A LEAD that starts with "-" goes after --; not taken for an option.
    export STUB_FLEET_ADMIN_RC=1 STUB_FLEET_ADMIN_ERR="No lead named -lab in this fleet's roster.\n"
    run "$CLI" fleet lead addresses -- -lab https://192.168.1.20:8443
    [ "$status" -eq 1 ]
    compose_calls | grep -q 'fleet.admin lead-addresses --ref=-lab https://192.168.1.20:8443'
    [[ "$output" != *"unknown option"* ]]
    run "$CLI" fleet --help
    [[ "$output" == *"fleet lead addresses [LEAD] URL[,URL...] [--yes]"* ]]
    run "$CLI" fleet lead bogus
    [[ "$output" == *"name, addresses, list"* ]]
}

# ── fleet doc-images: a maintainer command, from a clone only ──

# A clone of the stub tree (a .git, the fleet module the tool imports, and
# the command itself: the tool runs only on the clone its command is in),
# run as $CLONE_CLI, and a python3 that records how it was called instead
# of running the tool.
doc_images_clone() {
    mkdir -p "$STUB_HOME/.git" "$STUB_HOME/shared/modules/fleet/fleet" "$STUB_HOME/cli"
    : > "$STUB_HOME/shared/modules/fleet/fleet/directory.py"
    cp -r "$REPO/cli/smoking-pi" "$REPO/cli/lib" "$STUB_HOME/cli/"
    CLONE_CLI="$STUB_HOME/cli/smoking-pi"
    printf '#!/bin/sh\necho "PYTHON3 $*" >> "%s"\nexit "${STUB_PY_RC:-0}"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/python3"
    chmod +x "$BATS_TEST_TMPDIR/bin/python3"
}

# --- fleet lead listen: the one address every published port listens on ------

listen_setup() {
    # A lead on a host with a public uplink, a LAN-less server: its tailnet
    # address 100.64.0.7 next to its public one.
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://100.64.0.7:8443\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_V4=203.0.113.7 STUB_ADDRS="203.0.113.7 100.64.0.7"
    mkdir -p "$BATS_TEST_TMPDIR/bin7"
    # Tailscale: `ip -4` prints STUB_TS_IP, or fails as a logged-out one does.
    cat > "$BATS_TEST_TMPDIR/bin7/tailscale" <<'STUB'
#!/bin/sh
echo "tailscale $*" >> "$DOCKER_LOG"
if [ "$1 $2" = "ip -4" ]; then
    [ -n "${STUB_TS_IP:-}" ] || { echo "no current Tailscale IPs; state: NeedsLogin" >&2; exit 1; }
    echo "$STUB_TS_IP"
fi
STUB
    # Names this host resolves: STUB_HOSTS, "name=address" space-separated.
    cat > "$BATS_TEST_TMPDIR/bin7/getent" <<'STUB'
#!/bin/sh
for pair in ${STUB_HOSTS:-}; do
    [ "${pair%%=*}" = "$2" ] && { echo "${pair#*=}      STREAM $2"; exit 0; }
done
exit 2
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin7/"*
    export PATH="$BATS_TEST_TMPDIR/bin7:$PATH" STUB_TS_IP=100.64.0.7
}

@test "fleet lead listen: alone, says where the ports listen and that the public address is open" {
    listen_setup
    run "$CLI" fleet lead listen
    [ "$status" -eq 0 ]
    [[ "$output" == *"Published ports: Grafana 3000, InfluxDB 8086, the web admin 8080, the fleet lead 8443."* ]]
    [[ "$output" == *"every address of this host"* ]]
    [[ "$output" == *"public address 203.0.113.7: they are open to the Internet"* ]]
    [[ "$output" == *"fleet lead listen tailscale"* ]]
    # Bound to the tailnet address: said so, and the public one is closed.
    echo SMOKING_PI_LISTEN_ADDRESS=100.64.0.7 >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet lead listen
    [ "$status" -eq 0 ]
    [[ "$output" == *"listen on 100.64.0.7, this host's tailnet address only."* ]]
    [[ "$output" == *"Nothing is published on the uplink's public address 203.0.113.7."* ]]
    [[ "$output" != *"does not lead to"* ]]
    # Nothing was started or written by looking.
    if compose_calls | grep -q ' up '; then false; fi
}

@test "fleet lead listen tailscale: resolves the tailnet address, writes it, recreates what publishes" {
    listen_setup
    run "$CLI" fleet lead listen tailscale
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_LISTEN_ADDRESS=100.64.0.7' "$SMOKING_PI_ENV_FILE"
    grep -q '^tailscale ip -4$' "$DOCKER_LOG"
    [[ "$output" == *"SMOKING_PI_LISTEN_ADDRESS=100.64.0.7:"*"listen on 100.64.0.7, this host's tailnet address only."* ]]
    # The enabled services that read it are recreated (the stub enables grafana).
    compose_calls | grep -q 'up -d grafana'
    # No unit enabled here (the stub's systemctl fails): said, with the fix.
    [[ "$output" == *"no smoking-pi unit is enabled here"* ]]
    [[ "$output" != *"open to the Internet"* ]]
    # Again: nothing to change, nothing recreated.
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead listen tailscale
    [ "$status" -eq 0 ]
    [[ "$output" == *"already listen on 100.64.0.7"*"nothing to change"* ]]
    if compose_calls | grep -q ' up '; then false; fi
    # all: back to every address, and the public uplink is said to be open.
    run "$CLI" fleet lead listen all
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_LISTEN_ADDRESS=' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"listen on every address of this host"* ]]
    [[ "$output" == *"public address 203.0.113.7: those ports are now open to the Internet"* ]]
}

@test "fleet lead listen tailscale: refused without Tailscale, logged out, or with an address no interface holds" {
    listen_setup
    before="$(cat "$SMOKING_PI_ENV_FILE")"
    # Logged out.
    export STUB_TS_IP=""
    run "$CLI" fleet lead listen tailscale
    [ "$status" -eq 1 ]
    [[ "$output" == *"Tailscale has no tailnet address on this host: it is logged out or stopped"* ]]
    [[ "$output" == *"sudo tailscale up"* ]]
    # Userspace networking: Tailscale has an address, no interface holds it.
    export STUB_TS_IP=100.64.0.99
    run "$CLI" fleet lead listen tailscale
    [ "$status" -eq 1 ]
    [[ "$output" == *"Tailscale reports 100.64.0.99, but no interface of this host holds it"* ]]
    # Not installed at all.
    rm "$BATS_TEST_TMPDIR/bin7/tailscale"
    mkdir -p "$BATS_TEST_TMPDIR/nots"
    for f in "$BATS_TEST_TMPDIR"/bin7/* "$BATS_TEST_TMPDIR"/bin/*; do
        [ -e "$BATS_TEST_TMPDIR/nots/${f##*/}" ] || ln -s "$f" "$BATS_TEST_TMPDIR/nots/${f##*/}"
    done
    for tool in bash sh sed head grep cat awk mkdir rm cp mv chmod ln date tr cut sort uniq tee wc env printf dirname basename readlink id hostname sleep touch stat mktemp find xargs python3 tail od flock seq; do
        p="$(command -v "$tool" 2>/dev/null)" && [ -n "$p" ] && [ ! -e "$BATS_TEST_TMPDIR/nots/$tool" ] && ln -sf "$p" "$BATS_TEST_TMPDIR/nots/$tool"
    done
    PATH="$BATS_TEST_TMPDIR/nots" run "$CLI" fleet lead listen tailscale
    [ "$status" -eq 1 ]
    [[ "$output" == *"Tailscale is not installed on this host"* ]]
    [[ "$output" == *"fleet lead listen ADDRESS"* ]]
    # None of them changed anything or started anything.
    [ "$(cat "$SMOKING_PI_ENV_FILE")" = "$before" ]
    if compose_calls | grep -q ' up '; then false; fi
}

@test "fleet lead listen ADDRESS: only an IPv4 address this host holds" {
    listen_setup
    before="$(cat "$SMOKING_PI_ENV_FILE")"
    for bad in 100.64.0.300 010.1.2.3 fe80::1 lead.example; do
        run "$CLI" fleet lead listen "$bad"
        [ "$status" -eq 2 ]
        [[ "$output" == *"is not tailscale, public, all or an IPv4 address"* ]]
    done
    run "$CLI" fleet lead listen 0.0.0.0
    [ "$status" -eq 2 ]
    [[ "$output" == *"0.0.0.0 is every address: smoking-pi fleet lead listen all"* ]]
    run "$CLI" fleet lead listen 192.0.2.50
    [ "$status" -eq 2 ]
    [[ "$output" == *"192.0.2.50 is not an address of this host"* ]]
    run "$CLI" fleet lead listen 100.64.0.7 extra
    [ "$status" -eq 2 ]
    [ "$(cat "$SMOKING_PI_ENV_FILE")" = "$before" ]
    # One it holds: taken as it is (Tailscale is asked only to name it).
    run "$CLI" fleet lead listen 100.64.0.7
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_LISTEN_ADDRESS=100.64.0.7' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"listen on 100.64.0.7, this host's tailnet address only."* ]]
    # The public address itself: allowed, and said to be open by choice.
    printf 'FLEET_LEAD_URLS=https://203.0.113.7:8443\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet lead listen 203.0.113.7
    [ "$status" -eq 0 ]
    [[ "$output" == *"203.0.113.7 is a public address: those ports are open to the Internet, as you chose"* ]]
}

@test "fleet lead listen: refused when no lead URL leads to the address, pointing at fleet lead addresses" {
    listen_setup
    # The lead's URL is its LAN address, bound to the tailnet: no probe could reach it.
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://192.168.1.10:8443,https://[2001:db8::10]:8443\n' > "$SMOKING_PI_ENV_FILE"
    before="$(cat "$SMOKING_PI_ENV_FILE")"
    run "$CLI" fleet lead listen tailscale
    [ "$status" -eq 2 ]
    [[ "$output" == *"https://192.168.1.10:8443: does not lead to 100.64.0.7"* ]]
    [[ "$output" == *"https://[2001:db8::10]:8443: does not lead to 100.64.0.7"* ]]
    [[ "$output" == *"None of this lead's URLs leads to 100.64.0.7"* ]]
    [[ "$output" == *"smoking-pi fleet lead addresses https://100.64.0.7:8443"* ]]
    [ "$(cat "$SMOKING_PI_ENV_FILE")" = "$before" ]
    if compose_calls | grep -q ' up '; then false; fi
    # --force: a port forward in front leads there; written.
    run "$CLI" fleet lead listen tailscale --force
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_LISTEN_ADDRESS=100.64.0.7' "$SMOKING_PI_ENV_FILE"
    # One URL leads there, one does not: applied, the other one named.
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://100.64.0.7:8443,https://192.168.1.10:8443\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet lead listen tailscale
    [ "$status" -eq 0 ]
    [[ "$output" == *"https://192.168.1.10:8443: does not lead to 100.64.0.7"* ]]
    grep -qx 'SMOKING_PI_LISTEN_ADDRESS=100.64.0.7' "$SMOKING_PI_ENV_FILE"
    # A name: what this host resolves it to decides; unresolvable is not refused.
    for case in "lead.tail9.ts.net=100.64.0.7:0:" "lead.example=192.0.2.5:2:does not lead to" ":0:cannot resolve its name"; do
        export STUB_HOSTS="${case%%:*}"; rest="${case#*:}"; want="${rest%%:*}"; says="${rest#*:}"
        printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://%s:8443\n' "${STUB_HOSTS%%=*}" > "$SMOKING_PI_ENV_FILE"
        [ -n "$STUB_HOSTS" ] || printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://lead.internal:8443\n' > "$SMOKING_PI_ENV_FILE"
        run "$CLI" fleet lead listen tailscale
        [ "$status" -eq "$want" ]
        [ -z "$says" ] || [[ "$output" == *"$says"* ]]
    done
    # Not a lead (no fleet-lead profile): a probe's FLEET_LEAD_URLS are another host's; not checked.
    printf 'COMPOSE_PROFILES=influxdb,fleet\nFLEET_LEAD_URLS=https://192.168.1.10:8443\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet lead listen tailscale
    [ "$status" -eq 0 ]
    [[ "$output" == *"Published"* || "$output" == *"listen on 100.64.0.7"* ]]
    [[ "$output" != *"the fleet lead 8443"* ]]
}

@test "fleet lead listen public: the lead's port on the public address, every other on loopback, and back" {
    listen_setup
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\nFLEET_LEAD_URLS=https://203.0.113.7:8443\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet lead listen public
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    grep -qx 'SMOKING_PI_LISTEN_ADDRESS=127.0.0.1' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_LISTEN_ADDRESS=203.0.113.7' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"the fleet lead's port 8443 listens on 203.0.113.7, a public address"* ]]
    [[ "$output" == *"Grafana 3000, InfluxDB 8086 listen on 127.0.0.1, this host's loopback only"* ]]
    [[ "$output" == *"the fleet lead's port is open to the Internet, as you chose"* ]]
    compose_calls | grep ' up -d' | grep -q -- '-f docker-compose.listen.yml'
    # Again: nothing to change, nothing recreated. Looking says the same.
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead listen public
    [ "$status" -eq 0 ]
    [[ "$output" == *"Set already: the fleet lead's port 8443 listens on 203.0.113.7"*"nothing to change"* ]]
    run "$CLI" fleet lead listen
    [ "$status" -eq 0 ]
    [[ "$output" == *"port 8443 listens on 203.0.113.7, a public address: open to the Internet, by your choice."* ]]
    [[ "$output" == *"Grafana 3000, InfluxDB 8086 listen on 127.0.0.1, this host's loopback only."* ]]
    [[ "$output" != *"Nothing is published on"* ]] && [[ "$output" != *"does not lead to"* ]]
    if compose_calls | grep -q ' up '; then false; fi
    # The page is on loopback: reached through SSH, at the address the lead has.
    run "$CLI" url
    [[ "$output" == *"http://127.0.0.1:3000/"*"answers on this host only"*"ssh -L 3000:localhost:3000 "*"@203.0.113.7 "* ]]
    # The lead's own hints name its own address, never loopback.
    printf 'COMPOSE_PROFILES=influxdb\nSMOKING_PI_LISTEN_ADDRESS=127.0.0.1\nFLEET_LEAD_LISTEN_ADDRESS=203.0.113.7\n' > "$SMOKING_PI_ENV_FILE"
    run bash -c "'$CLI' fleet init < /dev/null"
    [ "$status" -eq 2 ]
    [[ "$output" == *"fleet init --url https://203.0.113.7:8443"* ]]
    # Any other choice puts every port on one address again: the lead's own goes.
    for want in "100.64.0.7 100.64.0.7" "all "; do
        printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_LISTEN_ADDRESS=127.0.0.1\nFLEET_LEAD_LISTEN_ADDRESS=203.0.113.7\nFLEET_LEAD_URLS=https://100.64.0.7:8443\n' > "$SMOKING_PI_ENV_FILE"
        run "$CLI" fleet lead listen "${want%% *}"
        [ "$status" -eq 0 ]
        grep -qx "SMOKING_PI_LISTEN_ADDRESS=${want#* }" "$SMOKING_PI_ENV_FILE"
        grep -qx 'FLEET_LEAD_LISTEN_ADDRESS=' "$SMOKING_PI_ENV_FILE"
    done
}

# A lead that measures too, after `fleet lead listen public`.
public_lead_that_measures() {
    listen_setup
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=all\nSMOKING_PI_LISTEN_ADDRESS=127.0.0.1\nFLEET_LEAD_LISTEN_ADDRESS=203.0.113.7\nFLEET_LEAD_URLS=https://203.0.113.7:8443\n' > "$SMOKING_PI_ENV_FILE"
}

@test "url on a host whose pages are on loopback: one tunnel opens the web admin and Grafana" {
    public_lead_that_measures
    run "$CLI" url
    [[ "$output" == *"answers on this host only"*"ssh -L 8080:localhost:8080 -L 3000:localhost:3000 "*"@203.0.113.7 "* ]] || { echo "$output"; false; }
    [[ "$output" == *"http://localhost:8080/"*"Grafana at http://localhost:3000/"* ]]
    # A light probe has no Grafana to tunnel to.
    sed -i 's/^SMOKING_PI_ROLE=.*/SMOKING_PI_ROLE=probe/' "$SMOKING_PI_ENV_FILE"
    run "$CLI" url
    [[ "$output" == *"ssh -L 8080:localhost:8080 "* ]] && [[ "$output" != *"-L 3000:"* ]]
}

@test "fleet lead listen says SmokePing's page stays on the public address, but on a dedicated lead" {
    listen_setup
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://203.0.113.7:8443\n' > "$SMOKING_PI_ENV_FILE"
    port80="*SmokePing's own page (port 80) does not follow that address*203.0.113.7*"
    run "$CLI" fleet lead listen public
    [ "$status" -eq 0 ]
    [[ "$output" == $port80 ]] || { echo "$output"; false; }
    run "$CLI" fleet lead listen
    [[ "$output" == $port80 ]] || { echo "$output"; false; }
    run "$CLI" fleet lead listen tailscale --force
    [[ "$output" == $port80 ]] || { echo "$output"; false; }
    # Every address: the published ports are said open, nothing to follow.
    run "$CLI" fleet lead listen all
    [[ "$output" != $port80 ]]
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\nFLEET_LEAD_URLS=https://203.0.113.7:8443\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet lead listen public
    [[ "$output" != *"port 80)"* ]]
}

@test "links on a host whose pages are on loopback: no address of the network is written, a stored one is said dead" {
    public_lead_that_measures
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.first"
    for want in auto mdns; do
        run "$CLI" links --lan "$want"
        [ "$status" -eq 1 ] || { echo "$want: $output"; false; }
        [[ "$output" == *"listen on this host's loopback only"*"links --tunnel https://"* ]]
        cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.first"
    done
    dead="*Warning: *PUBLIC_BASE_HOST=192.168.1.10*nothing listens there*links --off*"
    run "$CLI" links --lan 192.168.1.10
    [ "$status" -eq 0 ]
    [[ "$output" == $dead ]] || { echo "$output"; false; }
    # A proxy in front of the ports is an address of its own.
    run "$CLI" links --lan https://pi.example
    [ "$status" -eq 0 ]
    [[ "$output" != *"nothing listens there"* ]]
    # The switch to `public` says it for the address that was there before.
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_URLS=https://203.0.113.7:8443\nPUBLIC_BASE_HOST=192.168.1.10\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet lead listen public
    [ "$status" -eq 0 ]
    [[ "$output" == $dead ]] || { echo "$output"; false; }
}

@test "the hints about Grafana name a tunnel when it is on loopback" {
    listen_setup
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_LISTEN_ADDRESS=127.0.0.1\nFLEET_LEAD_LISTEN_ADDRESS=203.0.113.7\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    tunnel="*http://localhost:3000/ through SSH: ssh -L 3000:localhost:3000 *@203.0.113.7*"
    export STUB_FLEET_ADMIN_OUT='{"fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "name": "fleet", "urls": ["https://203.0.113.7:8443"], "root_sha256": "ab"}\n'
    run "$CLI" fleet init --yes --url https://203.0.113.7:8443
    [[ "$output" == $tunnel ]] || { echo "$output"; false; }
    [[ "$output" != *"http://127.0.0.1:3000/"* ]]
    unset STUB_FLEET_ADMIN_OUT
    run "$CLI" role lead --stop-measuring
    [[ "$output" == $tunnel ]] || { echo "$output"; false; }
    [[ "$output" != *"http://127.0.0.1:3000/"* ]]
    for show in "role" ""; do
        run "$CLI" $show
        [[ "$output" == $tunnel ]] || { echo "'$show': $output"; false; }
    done
}

@test "a listen address of its own for a lead that does not run yet: said for when it does" {
    listen_setup
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet lead listen public
    [ "$status" -eq 0 ]
    [[ "$output" == *"8443 will listen on 203.0.113.7, a public address, once this host leads a fleet"* ]] || { echo "$output"; false; }
    [[ "$output" != *"is open to the Internet, as you chose"* ]] && [[ "$output" != *"8443 listens on"* ]]
    run "$CLI" fleet lead listen public
    [[ "$output" != *"already listens on"* ]] && [[ "$output" == *"nothing to change"* ]]
    run "$CLI" fleet lead listen
    [[ "$output" == *"8443 will listen on 203.0.113.7"* ]]
    [[ "$output" != *"by your choice"* ]] && [[ "$output" != *"8443 listens on"* ]]
}

@test "fleet lead listen public: refused behind NAT and when no lead URL leads to the public address" {
    listen_setup
    before="$(cat "$SMOKING_PI_ENV_FILE")"
    # The lead's URLs name its tailnet address only.
    run "$CLI" fleet lead listen public
    [ "$status" -eq 2 ]
    [[ "$output" == *"None of this lead's URLs leads to 203.0.113.7"*"fleet lead addresses https://203.0.113.7:8443"* ]]
    export STUB_V4=192.168.1.10 STUB_ADDRS=192.168.1.10
    run "$CLI" fleet lead listen public
    [ "$status" -eq 1 ]
    [[ "$output" == *"uplink holds 192.168.1.10, not a public address"*"fleet lead listen 192.168.1.10"* ]]
    [ "$(cat "$SMOKING_PI_ENV_FILE")" = "$before" ]
    if compose_calls | grep -q ' up '; then false; fi
}

@test "up waits for the lead's own address too, and recreates what could not bind it" {
    listen_setup
    printf 'SMOKING_PI_ROLE=lead\nSMOKING_PI_LISTEN_ADDRESS=127.0.0.1\nFLEET_LEAD_LISTEN_ADDRESS=203.0.113.7\n' >> "$SMOKING_PI_ENV_FILE"
    export STUB_ADDRS=192.0.2.10 STUB_ADDR_LATE=203.0.113.7 STUB_ADDR_AFTER=2
    export STUB_SERVICES='fleet-lead\ngrafana\n' STUB_ALL_IDS='a\nb\n'
    export STUB_INSPECT='fleet-lead|false|1|1|failed to bind host port 203.0.113.7:8443/tcp: cannot assign requested address\ngrafana|true|1|1|\n'
    printf '#!/bin/sh\necho "sleep $*" >> "$DOCKER_LOG"\n' > "$BATS_TEST_TMPDIR/bin7/sleep"; chmod +x "$BATS_TEST_TMPDIR/bin7/sleep"
    run bash -c "'$CLI' up < /dev/null"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Waiting up to 300s for 203.0.113.7"*"203.0.113.7 is up"* ]]
    [[ "$output" == *"Recreating fleet-lead: Docker started them before 203.0.113.7 was on this host"* ]]
    compose_calls | grep -q ' up -d --no-deps --force-recreate fleet-lead$'
}

@test "fleet lead listen: Pro only; config set points at it" {
    listen_setup
    SMOKING_PI_EDITION=basic run "$CLI" fleet lead listen tailscale
    [ "$status" -eq 2 ]
    [[ "$output" == *"Fleet is part of the Pro edition"* ]]
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    for key in SMOKING_PI_LISTEN_ADDRESS FLEET_LEAD_LISTEN_ADDRESS; do
        run "$CLI" config set "$key" 100.64.0.7
        [ "$status" -eq 2 ]
        [[ "$output" == *"smoking-pi fleet lead listen tailscale | public | ADDRESS | all"* ]]
        run "$CLI" config unset "$key"
        [ "$status" -eq 2 ]
        if grep -q "^$key=" "$SMOKING_PI_ENV_FILE"; then false; fi
        # Its type is in the schema: describe says what it takes.
        run "$CLI" config describe "$key"
        [ "$status" -eq 0 ]
        [[ "$output" == *"ipv4"* ]]
    done
    run "$CLI" fleet --help
    [[ "$output" == *"fleet lead listen [tailscale | public | ADDRESS | all] [--force] [--no-apply]"* ]]
    # --no-apply: checked and written, nothing recreated (a host not started yet).
    : > "$DOCKER_LOG"
    run "$CLI" fleet lead listen tailscale --no-apply
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_LISTEN_ADDRESS=100.64.0.7' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Not applied (--no-apply)"* ]]
    if compose_calls | grep -q ' up '; then false; fi
}

@test "up recreates what Docker could not bind before the listen address appeared, and only that" {
    listen_setup
    printf 'SMOKING_PI_LISTEN_ADDRESS=100.64.0.7\nSMOKING_PI_ROLE=lead\n' >> "$SMOKING_PI_ENV_FILE"
    # After a Docker restart with Tailscale late: fleet-lead and influxdb
    # failed to bind (influxdb's error text holds a "|"), grafana was
    # started anyway and runs without a network. Left alone: smokeping (no
    # ports), postgres (bound and fine), web-admin (the role leaves it
    # out), clickhouse (a leftover of a profile now off) and fleet-agent
    # (exited without the bind error: stopped, or crashed).
    export STUB_SERVICES='fleet-lead\ngrafana\ninfluxdb\nsmokeping\npostgres\nweb-admin\nfleet-agent\n'
    export STUB_ALL_IDS='a\nb\nc\nd\ne\nf\ng\nh\n'
    export STUB_INSPECT='fleet-lead|false|1|1|failed to set up container networking: driver failed programming external connectivity on endpoint x: failed to bind host port 100.64.0.7:8443/tcp: cannot assign requested address\ninfluxdb|false|1|1|a | b: failed to bind host port 100.64.0.7:8086/tcp: cannot assign requested address\ngrafana|true|1|0|\nsmokeping|true|0|1|\npostgres|true|1|1|\nweb-admin|false|1|1|cannot assign requested address\nclickhouse|false|1|1|cannot assign requested address\nfleet-agent|false|1|1|\n'
    run bash -c "'$CLI' up < /dev/null"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Recreating fleet-lead grafana influxdb: Docker started them before 100.64.0.7 was on this host"* ]]
    compose_calls | grep -q ' up -d --no-deps --force-recreate fleet-lead grafana influxdb$'
    # Before the stack's own `up`.
    rec=$(grep -n 'force-recreate' "$DOCKER_LOG" | head -1 | cut -d: -f1)
    last=$(grep -n 'compose.* up -d' "$DOCKER_LOG" | tail -1 | cut -d: -f1)
    [ "$rec" -lt "$last" ]
    if compose_calls | grep -- '--force-recreate' | grep -q 'web-admin\|postgres\|smokeping\|clickhouse\|fleet-agent'; then false; fi
    # `up grafana`: grafana alone. `up --no-start`: nothing recreated.
    : > "$DOCKER_LOG"
    run bash -c "'$CLI' up -d grafana < /dev/null"
    [ "$status" -eq 0 ]
    compose_calls | grep -q ' up -d --no-deps --force-recreate grafana$'
    : > "$DOCKER_LOG"
    run bash -c "'$CLI' up --no-start < /dev/null"
    if grep -q 'force-recreate' "$DOCKER_LOG"; then false; fi
    # The address never came: nothing recreated (it would fail to bind
    # again), and said.
    : > "$DOCKER_LOG"; rm -f "$DOCKER_LOG.addr"
    export STUB_ADDRS="203.0.113.7"
    SMOKING_PI_LISTEN_WAIT=0 run bash -c "'$CLI' up < /dev/null"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Not recreating fleet-lead grafana influxdb yet: 100.64.0.7 is not on this host"* ]]
    if grep -q 'force-recreate' "$DOCKER_LOG"; then false; fi
    # A healthy stack: nothing recreated.
    : > "$DOCKER_LOG"; export STUB_ADDRS="203.0.113.7 100.64.0.7"
    export STUB_INSPECT='fleet-lead|true|1|1|\ngrafana|true|1|1|\n'
    run bash -c "'$CLI' up < /dev/null"
    [ "$status" -eq 0 ]
    if grep -q 'force-recreate' "$DOCKER_LOG"; then false; fi
    # Unset: Docker is not even asked.
    : > "$DOCKER_LOG"
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    run bash -c "'$CLI' up < /dev/null"
    [ "$status" -eq 0 ]
    # (But for how Grafana signs people in, before every start.)
    if grep -v 'service=grafana$' "$DOCKER_LOG" | grep -q 'ps -aq --filter\|inspect --format'; then false; fi
}

@test "up waits off a terminal for the listen address to appear, then starts (the boot-order trap)" {
    listen_setup
    echo SMOKING_PI_LISTEN_ADDRESS=100.64.0.7 >> "$SMOKING_PI_ENV_FILE"
    # At boot: Docker is up, Tailscale's address is not yet (third listing).
    export STUB_ADDRS="203.0.113.7" STUB_ADDR_LATE=100.64.0.7 STUB_ADDR_AFTER=3
    printf '#!/bin/sh\necho "sleep $*" >> "$DOCKER_LOG"\n' > "$BATS_TEST_TMPDIR/bin7/sleep"; chmod +x "$BATS_TEST_TMPDIR/bin7/sleep"
    run bash -c "'$CLI' up < /dev/null"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Waiting up to 300s for 100.64.0.7"* ]]
    [[ "$output" == *"100.64.0.7 is up (after 4s); starting."* ]]
    [ "$(grep -c '^sleep 2$' "$DOCKER_LOG")" -eq 2 ]
    # The wait comes before Compose starts anything.
    first_sleep=$(grep -n '^sleep' "$DOCKER_LOG" | head -1 | cut -d: -f1)
    up=$(grep -n 'compose.* up -d' "$DOCKER_LOG" | head -1 | cut -d: -f1)
    [ "$first_sleep" -lt "$up" ]
    # It never comes: after SMOKING_PI_LISTEN_WAIT, said, and `up` goes on
    # (what does not publish ports still starts).
    rm -f "$DOCKER_LOG.addr"; : > "$DOCKER_LOG"
    export STUB_ADDR_LATE=""
    SMOKING_PI_LISTEN_WAIT=6 run bash -c "'$CLI' up < /dev/null"
    [ "$status" -eq 0 ]
    [ "$(grep -c '^sleep 2$' "$DOCKER_LOG")" -eq 3 ]
    [[ "$output" == *"Warning: 100.64.0.7 is not an address of this host after 6s"* ]]
    [[ "$output" == *"tailscale ip -4"* ]]
    compose_calls | grep -q ' up -d'
    # Already there: no wait, no word.
    : > "$DOCKER_LOG"; export STUB_ADDRS="203.0.113.7 100.64.0.7"
    run bash -c "'$CLI' up < /dev/null"
    [ "$status" -eq 0 ]
    [[ "$output" != *"Waiting"* ]]
    if grep -q '^sleep' "$DOCKER_LOG"; then false; fi
    # Bound: the loopback overlay comes with it, before packaged mode's.
    compose_calls | grep ' up -d' | grep -q -- '-f docker-compose.listen.yml'
    : > "$DOCKER_LOG"
    SMOKING_PI_PACKAGED=1 run bash -c "'$CLI' up < /dev/null"
    compose_calls | grep ' up -d' | grep -q -- '-f docker-compose.listen.yml -f docker-compose.packaged.yml'
    # Unset (every install before this): `ip` is not even asked, no overlay.
    rm -f "$DOCKER_LOG.addr"; : > "$DOCKER_LOG"
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    run bash -c "'$CLI' up < /dev/null"
    [ "$status" -eq 0 ]
    [ ! -e "$DOCKER_LOG.addr" ]
    if grep -q 'docker-compose.listen.yml' "$DOCKER_LOG"; then false; fi
}

@test "url and the fleet hints name the listen address, the only one that answers" {
    listen_setup
    echo SMOKING_PI_LISTEN_ADDRESS=100.64.0.7 >> "$SMOKING_PI_ENV_FILE"
    SSH_CONNECTION="198.51.100.9 50000 203.0.113.7 22" run "$CLI" url
    [ "$status" -eq 0 ]
    [[ "$output" == *"http://100.64.0.7:8080"* ]]
    [[ "$output" != *"203.0.113.7"* ]]
}

@test "the unit orders after tailscaled where it exists, and starts the stack with up" {
    unit="$REPO/packaging/systemd/smoking-pi.service"
    grep -qx 'After=docker.service network-online.target tailscaled.service' "$unit"
    # Ordering only: Tailscale is never required or pulled in.
    if grep -E '^(Requires|Wants|BindsTo)=.*tailscale' "$unit"; then false; fi
    grep -qx 'ExecStart=/usr/bin/smoking-pi up' "$unit"
    grep -qx 'TimeoutStartSec=infinity' "$unit"
}

@test "fleet init on a public host says what is exposed and names fleet lead listen" {
    listen_setup
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_ADMIN_OUT='{"fleet_id": "f1", "name": "fleet", "root_sha256": "ab"}\n'
    run bash -c "'$CLI' fleet init --url https://100.64.0.7:8443 --yes < /dev/null"
    [[ "$output" == *"Created fleet"* ]]
    [[ "$output" == *"public address 203.0.113.7, and its ports listen on every address"*"the fleet lead 8443 are open to the Internet"* ]]
    [[ "$output" == *"smoking-pi fleet lead listen tailscale"* ]]
    # Bound already: no exposure note; a URL that does not lead there is warned.
    printf 'COMPOSE_PROFILES=influxdb\nSMOKING_PI_LISTEN_ADDRESS=100.64.0.7\n' > "$SMOKING_PI_ENV_FILE"
    run bash -c "'$CLI' fleet init --url https://192.168.1.10:8443 --yes < /dev/null"
    [[ "$output" != *"open to the Internet"* ]]
    [[ "$output" == *"listens on 100.64.0.7 only"*"probes could not reach this lead"* ]]
    # Behind NAT, unbound: nothing said.
    export STUB_V4=192.168.1.10 STUB_ADDRS=192.168.1.10
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    run bash -c "'$CLI' fleet init --url https://192.168.1.10:8443 --yes < /dev/null"
    [[ "$output" == *"Created fleet"* ]]
    [[ "$output" != *"open to the Internet"* ]] && [[ "$output" != *"fleet lead listen"* ]]
}

@test "fleet lead addresses: refused when none leads to the address this lead listens on" {
    listen_setup
    export STUB_FLEET_LEAD_ID=abc123 STUB_LEAD_VOLUME=1
    echo SMOKING_PI_LISTEN_ADDRESS=100.64.0.7 >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet lead addresses https://192.168.1.10:8443 --yes
    [ "$status" -eq 2 ]
    [[ "$output" == *"listens on 100.64.0.7 only"*"fleet lead listen all | ADDRESS"* ]]
    if compose_calls | grep -q 'lead-addresses'; then false; fi
    grep -qx 'FLEET_LEAD_URLS=https://100.64.0.7:8443' "$SMOKING_PI_ENV_FILE"
    # Another lead's addresses (LEAD named) are that lead's business: not checked here.
    export STUB_FLEET_ADMIN_OUT='{"lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a", "name": "Staging", "described": "Staging", "unchanged": true}\n'
    run "$CLI" fleet lead addresses Staging https://192.168.1.20:8443
    [ "$status" -eq 0 ]
}

@test "fleet doc-images: refused outside a clone, in one sentence, before anything runs" {
    # The stub tree has no .git: a package's tree.
    run "$CLI" fleet doc-images
    [ "$status" -eq 1 ]
    [ "${#lines[@]}" -eq 1 ]
    [[ "$output" == *"runs only from a clone of the repository, not from an installed package"* ]]
    [ ! -s "$DOCKER_LOG" ]
    # A clone run as the package (SMOKING_PI_PACKAGED=1): refused the same.
    doc_images_clone
    SMOKING_PI_PACKAGED=1 run "$CLI" fleet doc-images --keep
    [ "$status" -eq 1 ]
    [[ "$output" == *"not from an installed package"* ]]
    [ ! -s "$DOCKER_LOG" ]
}

@test "fleet doc-images: on a package the refusal comes first, not a demand for sudo" {
    [ "$(id -u)" != 0 ] || skip "root reads any env file"
    chmod 000 "$SMOKING_PI_ENV_FILE"
    SMOKING_PI_PACKAGED=1 run "$CLI" fleet doc-images
    chmod 600 "$SMOKING_PI_ENV_FILE"
    [ "$status" -eq 1 ]
    [[ "$output" == *"not from an installed package"* ]]
    [[ "$output" != *"sudo"* ]]
}

@test "fleet doc-images: from a clone, the tool gets the clone and the options, whatever the edition" {
    doc_images_clone
    mkdir -p "$BATS_TEST_TMPDIR/img"
    # Basic has no Fleet: this is about the repository, not the install.
    SMOKING_PI_EDITION=basic run "$CLONE_CLI" fleet doc-images --out "$BATS_TEST_TMPDIR/img" --chromium=/opt/chromium --keep
    [ "$status" -eq 0 ]
    grep -qx "PYTHON3 $STUB_HOME/cli/lib/fleet_doc_images.py --root $STUB_HOME --out $BATS_TEST_TMPDIR/img --chromium=/opt/chromium --keep" "$DOCKER_LOG"
    # The command itself runs no docker: the tool's own project, nothing else.
    if grep -q '^docker' "$DOCKER_LOG"; then false; fi
    : > "$DOCKER_LOG"
    run "$CLONE_CLI" fleet doc-images --down
    [ "$status" -eq 0 ]
    grep -qx "PYTHON3 $STUB_HOME/cli/lib/fleet_doc_images.py --root $STUB_HOME --down" "$DOCKER_LOG"
    : > "$DOCKER_LOG"
    run "$CLONE_CLI" fleet doc-images --out="$BATS_TEST_TMPDIR/img"
    [ "$status" -eq 0 ]
    grep -qx "PYTHON3 $STUB_HOME/cli/lib/fleet_doc_images.py --root $STUB_HOME --out=$BATS_TEST_TMPDIR/img" "$DOCKER_LOG"
    # The tool's failure is the command's.
    STUB_PY_RC=1 run "$CLONE_CLI" fleet doc-images
    [ "$status" -eq 1 ]
}

@test "fleet doc-images: --out must be a directory it can write into, refused before anything starts" {
    doc_images_clone
    run "$CLONE_CLI" fleet doc-images --out "$BATS_TEST_TMPDIR/missing"
    [ "$status" -eq 2 ]
    [[ "$output" == *"--out $BATS_TEST_TMPDIR/missing is not a directory this user can write into"* ]]
    : > "$BATS_TEST_TMPDIR/a-file"
    run "$CLONE_CLI" fleet doc-images --out="$BATS_TEST_TMPDIR/a-file"
    [ "$status" -eq 2 ]
    if [ "$(id -u)" != 0 ]; then
        mkdir -p "$BATS_TEST_TMPDIR/ro" && chmod 555 "$BATS_TEST_TMPDIR/ro"
        run "$CLONE_CLI" fleet doc-images --out "$BATS_TEST_TMPDIR/ro"
        chmod 755 "$BATS_TEST_TMPDIR/ro"
        [ "$status" -eq 2 ]
    fi
    if grep -q 'PYTHON3\|^docker' "$DOCKER_LOG"; then false; fi
}

@test "fleet doc-images: refused when SMOKING_PI_HOME is another clone than the command's" {
    # The command of one clone, SMOKING_PI_HOME at another: its code would
    # write into the other tree. Refused, naming the clone it belongs to.
    doc_images_clone
    run "$CLI" fleet doc-images
    [ "$status" -eq 1 ]
    [[ "$output" == *"runs on the clone it belongs to ($REPO)"* ]]
    if grep -q PYTHON3 "$DOCKER_LOG"; then false; fi
}

@test "fleet doc-images: the package leaves its internals out" {
    grep -q "':(exclude)lib/fleet_doc_images.py'" "$REPO/packaging/deb/build.sh"
    grep -q 'fleet_doc_images.py' "$REPO/packaging/tests/check-package.sh"
}

@test "fleet doc-images: options are checked before the tool runs, and --help reads nothing" {
    doc_images_clone
    run "$CLONE_CLI" fleet doc-images --bogus
    [ "$status" -eq 2 ]
    [[ "$output" == *"unknown option --bogus (--keep, --down, --out DIR, --chromium PATH)"* ]]
    run "$CLI" fleet doc-images --keep --down
    [ "$status" -eq 2 ]
    [[ "$output" == *"--keep and --down do not go together"* ]]
    run "$CLI" fleet doc-images --out
    [ "$status" -eq 2 ]
    [[ "$output" == *"--out needs a value"* ]]
    run "$CLI" fleet doc-images --chromium ""
    [ "$status" -eq 2 ]
    if grep -q PYTHON3 "$DOCKER_LOG"; then false; fi
    # Its own entry only, and from a package too (help is not refused).
    rm -rf "$STUB_HOME/.git"
    run "$CLI" fleet doc-images --help
    [ "$status" -eq 0 ]
    [[ "${lines[0]}" == "  fleet doc-images [--keep | --down] [--out DIR] [--chromium PATH]" ]]
    [[ "$output" != *"fleet lead"* ]]
    [[ "$output" == *"from a repository clone only"* ]]
    # And in the fleet reference.
    run "$CLI" fleet --help
    [[ "$output" == *"fleet doc-images [--keep | --down]"* ]]
    run "$CLI" fleet bogus
    [[ "$output" == *"lead, doc-images)"* ]]
}

# ── a host without /etc/timezone (Ubuntu 26.04), and an install that fails ──

@test "no compose file bind-mounts /etc/timezone (Docker made it a directory where it was missing)" {
    for f in "$REPO"/editions/*/docker-compose*.yml; do
        if grep -n '/etc/timezone' "$f"; then false; fi
    done
    # The local time still reaches the containers that had it.
    grep -q '/etc/localtime:/etc/localtime:ro' "$REPO/editions/pro/docker-compose.yml"
}

@test "up removes the empty /etc/timezone directory an older mount left, and nothing else there" {
    mkdir "$SMOKING_PI_HOST_ETC/timezone"
    run "$CLI" up
    [ "$status" -eq 0 ]
    [ ! -e "$SMOKING_PI_HOST_ETC/timezone" ]
    [[ "$output" == *"Removed $SMOKING_PI_HOST_ETC/timezone"* ]]
    # A directory with something in it is not Docker's: kept.
    mkdir "$SMOKING_PI_HOST_ETC/timezone"; touch "$SMOKING_PI_HOST_ETC/timezone/x"
    run "$CLI" up
    [ "$status" -eq 0 ]
    [ -e "$SMOKING_PI_HOST_ETC/timezone/x" ]
    # The real file is never touched.
    rm -r "$SMOKING_PI_HOST_ETC/timezone"; printf 'America/Chicago\n' > "$SMOKING_PI_HOST_ETC/timezone"
    run "$CLI" up
    [ "$status" -eq 0 ]
    [ "$(cat "$SMOKING_PI_HOST_ETC/timezone")" = America/Chicago ]
    [[ "$output" != *"Removed"* ]]
}

@test "up on a host without /etc/localtime refuses before Docker makes it a directory" {
    rm "$SMOKING_PI_HOST_ETC/localtime"
    run "$CLI" up
    [ "$status" -eq 1 ]
    [[ "$output" == *"localtime is missing"* ]]
    [[ "$output" == *"timedatectl set-timezone"* ]]
    if grep -q ' up -d' "$DOCKER_LOG"; then false; fi
    # A link to no zone file is refused too, and said as such.
    ln -s /usr/share/zoneinfo/No/Such_Zone "$SMOKING_PI_HOST_ETC/localtime"
    run "$CLI" up
    [ "$status" -eq 1 ]
    [[ "$output" == *"points to /usr/share/zoneinfo/No/Such_Zone, which does not exist"* ]]
    [[ "$output" == *"timedatectl set-timezone"* ]]
    if grep -q ' up -d' "$DOCKER_LOG"; then false; fi
}

@test "an /etc/timezone directory up cannot remove is not a note at every start without a terminal" {
    mkdir "$SMOKING_PI_HOST_ETC/timezone"
    printf '#!/bin/sh\nexit 1\n' > "$BATS_TEST_TMPDIR/bin/rmdir"; chmod +x "$BATS_TEST_TMPDIR/bin/rmdir"
    run "$CLI" up
    [ "$status" -eq 0 ]
    [ -d "$SMOKING_PI_HOST_ETC/timezone" ]
    [[ "$output" != *"sudo rmdir"* ]]
}

@test "install whose setup fails exits 1, says the install did not finish, and enables nothing" {
    rm -f "$SMOKING_PI_ENV_FILE"
    export SMOKING_PI_DEFAULTS="$BATS_TEST_TMPDIR/defaults"
    printf 'SMOKING_PI_PACKAGED=1\n' > "$SMOKING_PI_DEFAULTS"
    printf '#!/bin/sh\necho "systemctl $*" >> "%s"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/systemctl"
    printf '#!/bin/sh\nprintf "COMPOSE_PROFILES=influxdb\\n" > "$SMOKING_PI_ENV_FILE"\necho "Error response from daemon: not a directory" >&2\nexit 1\n' \
        > "$STUB_HOME/editions/pro/setup.sh"
    run "$CLI" install --yes --edition pro
    [ "$status" -eq 1 ]
    [[ "$output" == *"The install did not finish"* ]]
    [[ "$output" != *"Installed:"* ]]
    if grep -q 'systemctl enable' "$DOCKER_LOG"; then false; fi
    # A later `up` does not enable the unit: the message says how.
    [[ "$output" == *"sudo systemctl enable smoking-pi"* ]]
}


# --- install --role lead and --listen: the first start is already the one asked for ---

fresh_setup() {
    # A host with a public uplink and a tailnet address, and no env file:
    # the real setup.sh, password generator and template, the stubbed docker.
    # Each compose call is logged with the role and address the env file has
    # when it runs.
    listen_setup
    rm -f "$SMOKING_PI_ENV_FILE"
    cp "$REPO/editions/pro/setup.sh" "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    cp "$REPO/shared/scripts/generate-passwords.sh" "$STUB_HOME/shared/scripts/"
    printf '#!/bin/sh\n' > "$BATS_TEST_TMPDIR/bin7/sleep"
    chmod +x "$BATS_TEST_TMPDIR/bin7/sleep" "$STUB_HOME/editions/pro/setup.sh" "$STUB_HOME/shared/scripts/generate-passwords.sh"
    mv "$BATS_TEST_TMPDIR/bin/docker" "$BATS_TEST_TMPDIR/bin/docker.stub"
    cat > "$BATS_TEST_TMPDIR/bin/docker" <<'STUB'
#!/bin/sh
echo "AT $(sed -n 's/^SMOKING_PI_ROLE=/role=/p; s/^SMOKING_PI_LISTEN_ADDRESS=/listen=/p; s/^FLEET_LEAD_LISTEN_ADDRESS=/lead-listen=/p' "$SMOKING_PI_ENV_FILE" 2>/dev/null | tr '\n' ' ')docker $*" >> "$DOCKER_LOG.at"
exec "$(dirname "$0")/docker.stub" "$@"
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin/docker"
    : > "$DOCKER_LOG.at"
}

@test "install --role lead --listen tailscale: nothing starts before the role and the address are set" {
    fresh_setup
    run "$CLI" install --yes --role lead --listen tailscale
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    grep -qx 'SMOKING_PI_ROLE=lead' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_MODE=dedicated' "$SMOKING_PI_ENV_FILE"
    grep -qx 'SMOKING_PI_LISTEN_ADDRESS=100.64.0.7' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet-lead' "$SMOKING_PI_ENV_FILE"
    # Every start or one-off run, the first included, has both overlays and both settings.
    grep -E ' (up|run|start|create) ' "$DOCKER_LOG.at" > "$BATS_TEST_TMPDIR/starts"
    [ -s "$BATS_TEST_TMPDIR/starts" ]
    if grep -v 'role=lead .*listen=100.64.0.7 .*-f docker-compose.role-lead.yml .*-f docker-compose.listen.yml' "$BATS_TEST_TMPDIR/starts" \
        | grep -v 'listen=100.64.0.7 .*role=lead .*-f docker-compose.role-lead.yml .*-f docker-compose.listen.yml'; then false; fi
    [[ "$output" == *"as a dedicated lead. It measures nothing."* ]]
    [[ "$output" == *"Published on 100.64.0.7, this host's tailnet address"*"the fleet lead 8443"* ]]
    [[ "$output" == *"fleet init --url https://100.64.0.7:8443"*"fleet lead join --url https://100.64.0.7:8443"* ]]
    [[ "$output" != *"first measurements"* ]] && [[ "$output" != *"open to the Internet"* ]]
}

@test "install --role lead --listen public: the first start has the lead alone on the public address" {
    fresh_setup
    run "$CLI" install --yes --role lead --listen public
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    grep -qx 'SMOKING_PI_LISTEN_ADDRESS=127.0.0.1' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_LISTEN_ADDRESS=203.0.113.7' "$SMOKING_PI_ENV_FILE"
    grep -E ' (up|run|start|create) ' "$DOCKER_LOG.at" > "$BATS_TEST_TMPDIR/starts"
    [ -s "$BATS_TEST_TMPDIR/starts" ]
    if grep -v 'listen=127.0.0.1 .*lead-listen=203.0.113.7 .*-f docker-compose.listen.yml' "$BATS_TEST_TMPDIR/starts"; then false; fi
    [[ "$output" == *"Published on 203.0.113.7, a public address: the fleet lead 8443, and no other port."* ]]
    [[ "$output" == *"On this host's loopback only: Grafana 3000, InfluxDB 8086."* ]]
    [[ "$output" == *"fleet init --url https://203.0.113.7:8443"* ]]
    [[ "$output" == *"This lead sends no alerts: a dedicated lead runs no alerter."* ]]
    [ "$(grep -c 'sends no alerts' <<< "$output")" -eq 1 ]
    # Without --listen, empty: the lead listens where every other port does.
    rm -f "$SMOKING_PI_ENV_FILE"
    run "$CLI" install --yes
    grep -qx 'FLEET_LEAD_LISTEN_ADDRESS=' "$SMOKING_PI_ENV_FILE"
}

@test "install --role lead --listen, packaged: the packaged file stays after the listen one" {
    fresh_setup
    export SMOKING_PI_DEFAULTS="$BATS_TEST_TMPDIR/defaults"
    printf 'SMOKING_PI_PACKAGED=1\n' > "$SMOKING_PI_DEFAULTS"
    printf '#!/bin/sh\necho "systemctl $*" >> "%s"\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin7/systemctl"
    chmod +x "$BATS_TEST_TMPDIR/bin7/systemctl"
    run "$CLI" install --yes --role lead --listen 100.64.0.7
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    compose_calls | grep ' up ' > "$BATS_TEST_TMPDIR/ups"
    [ -s "$BATS_TEST_TMPDIR/ups" ]
    if grep -v 'role-lead.yml .*-f docker-compose.listen.yml -f docker-compose.packaged.yml' "$BATS_TEST_TMPDIR/ups"; then false; fi
    # The unit waits for the address at boot: no note about that.
    [[ "$output" != *"no smoking-pi unit is enabled"* ]]
}

@test "install --listen on a host that measures: setup.sh's own first start has the address, packaged last" {
    fresh_setup
    run "$CLI" install --yes --listen 100.64.0.7
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    grep -qx 'SMOKING_PI_ROLE=' "$SMOKING_PI_ENV_FILE"
    grep ' up ' "$DOCKER_LOG.at" | head -1 | grep -q 'listen=100.64.0.7 .*-f docker-compose.yml -f docker-compose.listen.yml up -d'
    if grep ' up ' "$DOCKER_LOG.at" | grep -v 'docker-compose.listen.yml'; then false; fi
    # SmokePing's page is on the host network, and said to stay open.
    [[ "$output" == *"SmokePing's own page (port 80) does not follow that address"*"203.0.113.7"* ]]
    # No lead runs here yet: its port is not said to be published.
    rm -f "$SMOKING_PI_ENV_FILE"
    run "$CLI" install --yes --listen public
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" == *"Nothing is published on 203.0.113.7, a public address. The fleet lead's port 8443 will listen there once this host leads a fleet"* ]] || { echo "$output"; false; }
    [[ "$output" == *"SmokePing's own page (port 80) does not follow that address"* ]]
    [[ "$output" != *"is open to the Internet, as you chose"* ]]
    # ClickHouse and packaged: the order cli/lib/core.sh uses.
    rm -f "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    export SMOKING_PI_DEFAULTS="$BATS_TEST_TMPDIR/defaults"
    printf 'SMOKING_PI_PACKAGED=1\n' > "$SMOKING_PI_DEFAULTS"
    run "$CLI" install --yes --listen 100.64.0.7 --database clickhouse
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    compose_calls | grep -m1 ' up ' | grep -q -- '-f docker-compose.clickhouse.yml -f docker-compose.listen.yml -f docker-compose.packaged.yml up -d'
}

@test "install without --role or --listen writes and runs what it always did" {
    fresh_setup
    run "$CLI" install --yes
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    grep -qx 'SMOKING_PI_ROLE=' "$SMOKING_PI_ENV_FILE"
    grep -qx 'SMOKING_PI_LISTEN_ADDRESS=' "$SMOKING_PI_ENV_FILE"
    compose_calls | grep -q -- "--env-file $SMOKING_PI_ENV_FILE -f docker-compose.yml up -d\$"
    if grep -q 'docker-compose.listen.yml\|docker-compose.role-lead.yml' "$DOCKER_LOG"; then false; fi
    # --listen all is that default, said out loud.
    rm -f "$SMOKING_PI_ENV_FILE"
    run "$CLI" install --yes --listen all
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_LISTEN_ADDRESS=' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"public address 203.0.113.7"*"open to the Internet"* ]]
}

@test "install --role lead with a public uplink and no --listen is refused; behind NAT it is not" {
    fresh_setup
    run "$CLI" install --yes --role lead
    [ "$status" -eq 2 ]
    [[ "$output" == *"--listen tailscale"*"--listen all"*"Nothing was changed."* ]]
    [ ! -e "$SMOKING_PI_ENV_FILE" ]
    [ ! -s "$DOCKER_LOG.at" ]
    run "$CLI" install --yes --role lead --listen all
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" == *"its ports are open"*"the fleet lead 8443"* ]]
    [[ "$output" != *"the web admin 8080"* ]]
    rm -f "$SMOKING_PI_ENV_FILE"
    export STUB_V4=192.168.1.10
    run "$CLI" install --yes --role lead
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" != *"open to the Internet"* ]]
}

@test "install --role and --listen refuse what cannot work, before anything is written" {
    fresh_setup
    refused() {
        run "$CLI" install --yes "$@"
        [ "$status" -ne 0 ] || { echo "accepted: $*"; return 1; }
        [ ! -e "$SMOKING_PI_ENV_FILE" ] && [ ! -s "$DOCKER_LOG.at" ] || { echo "changed something: $*"; return 1; }
    }
    refused --role probe; [[ "$output" == *"fleet join"*"role probe"* ]]
    refused --role leader
    refused --role
    refused --listen 0.0.0.0; [[ "$output" == *"install --listen all"* ]]
    refused --listen 192.0.2.99; [[ "$output" == *"not an address of this host"* ]]
    refused --listen eth0
    refused --edition basic --listen 100.64.0.7; [[ "$output" == *"Pro edition"* ]]
    refused --edition standard --role lead --listen 100.64.0.7
    # The edition is refused before any advice on where to listen.
    refused --edition basic --role lead; [[ "$output" == *"Pro edition"* ]] && [[ "$output" != *"--listen all"* ]]
    refused --role lead --listen 100.64.0.7 --database clickhouse; [[ "$output" == *InfluxDB* ]]
    refused --role lead --listen 100.64.0.7 --profiles mcp
    refused --role lead --listen 100.64.0.7 --fleet-init --fleet-url 100.64.0.7; [[ "$output" == *"fleet lead join"* ]]
    # Logged out of the tailnet: said, with the way on.
    unset STUB_TS_IP
    refused --role lead --listen tailscale; [[ "$output" == *"no tailnet address"* ]]
    refused --edition basic --listen tailscale; [[ "$output" == *"Pro edition"* ]] && [[ "$output" != *"tailnet"* ]]
}

@test "install --role lead whose first start fails names the command that goes on, never one that measures" {
    fresh_setup
    export STUB_UP_FAILS=9
    run "$CLI" install --yes --role lead --listen 100.64.0.7
    [ "$status" -eq 1 ]
    [[ "$output" == *"The install did not finish"*"'smoking-pi up' starts the stack"* ]]
    # `up` is right: the role and the address are already written.
    grep -qx 'SMOKING_PI_ROLE=lead' "$SMOKING_PI_ENV_FILE"
    grep -qx 'SMOKING_PI_LISTEN_ADDRESS=100.64.0.7' "$SMOKING_PI_ENV_FILE"
    [[ "$output" != *"Installed:"* ]]
}

@test "install --role lead again on that lead: nothing is generated, what a cut run left is finished" {
    fresh_setup
    run "$CLI" install --yes --role lead --listen public
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.first"
    : > "$DOCKER_LOG"
    run "$CLI" install --yes --role lead --listen public
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" == *"already a dedicated lead"* ]]
    [[ "$output" == *"nothing to change"* ]]
    [[ "$output" == *"This lead sends no alerts: a dedicated lead runs no alerter."* ]]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.first"
    compose_calls | grep -q ' up -d'
    # Another --listen moves it; the passwords stay.
    run "$CLI" install --yes --role lead --listen tailscale
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    grep -qx 'SMOKING_PI_LISTEN_ADDRESS=100.64.0.7' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_LISTEN_ADDRESS=' "$SMOKING_PI_ENV_FILE"
    [ "$(grep PASSWORD "$SMOKING_PI_ENV_FILE")" = "$(grep PASSWORD "$BATS_TEST_TMPDIR/env.first")" ]
    # Without --role lead, an existing install is refused as before.
    run "$CLI" install --yes
    [ "$status" -eq 1 ]
    [[ "$output" == *"already installed"* ]]
}

@test "install --role lead over an install cut before anything started: set aside, and begun again" {
    fresh_setup
    # The password generator was cut: the template, half filled.
    cp "$REPO/editions/pro/.env.template" "$SMOKING_PI_ENV_FILE"
    run "$CLI" install --yes --role lead --listen tailscale
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" == *"stopped before it started anything"* ]]
    grep -qx 'SMOKING_PI_ROLE=lead' "$SMOKING_PI_ENV_FILE"
    grep -q '^POSTGRES_PASSWORD=.' "$SMOKING_PI_ENV_FILE"
    cmp "$SMOKING_PI_ENV_FILE".backup.* "$REPO/editions/pro/.env.template"
}

@test "install --role lead over an install that ran, or when Docker does not say: refused, untouched" {
    fresh_setup
    printf 'COMPOSE_PROFILES=influxdb\nPOSTGRES_PASSWORD=kept\n' > "$SMOKING_PI_ENV_FILE"
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.first"
    STUB_PROJECT_VOLUMES='pro_influxdb-data\n' run "$CLI" install --yes --role lead --listen tailscale
    [ "$status" -eq 1 ]
    [[ "$output" == *"already installed"* ]]
    STUB_ALL_IDS='c1\n' run "$CLI" install --yes --role lead --listen tailscale
    [ "$status" -eq 1 ]
    # (The stub itself, behind fresh_setup's logging one.)
    sed -i 's|^case "$\*" in|&\n    *"volume ls"*) exit 1 ;;|' "$BATS_TEST_TMPDIR/bin/docker.stub"
    run "$CLI" install --yes --role lead --listen tailscale
    [ "$status" -eq 1 ]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/env.first"
}

@test "fleet init again, same addresses: nothing created, the env file and the lead service finished" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_MODE=dedicated\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_INFLUX_TOKEN=t\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_LEAD_SELF='{"state": "lead", "role": "active", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "urls": ["https://lead.example:8443"]}'
    # Cut after the fleet was made, before its address was written.
    run "$CLI" fleet init --yes --url https://lead.example:8443
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" == *"already leads fleet 0b1e2f3a-0000-4000-8000-000000000001"*"nothing to create"* ]]
    grep -qx 'FLEET_LEAD_URLS=https://lead.example:8443' "$SMOKING_PI_ENV_FILE"
    compose_calls | grep -q 'up -d --no-deps --force-recreate fleet-lead'
    if grep -q 'fleet.admin init' "$DOCKER_LOG"; then false; fi
    # Finished and serving: nothing is touched.
    : > "$DOCKER_LOG"
    STUB_FLEET_LEAD='{"state": "serving"}' run "$CLI" fleet init --yes --url https://lead.example:8443
    [ "$status" -eq 0 ]
    if compose_calls | grep -q ' up -d'; then false; fi
    # Other addresses are not taken from here.
    run "$CLI" fleet init --yes --url https://other.example:8443
    [ "$status" -eq 1 ]
    [[ "$output" == *"fleet lead addresses https://other.example:8443"*"Nothing was changed"* ]]
    grep -qx 'FLEET_LEAD_URLS=https://lead.example:8443' "$SMOKING_PI_ENV_FILE"
}

@test "fleet init again on a lead that measures: its own agent joins, when the first run stopped before that" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_INFLUX_TOKEN=t\nFLEET_LEAD_URLS=https://203.0.113.7:8443\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_LEAD='{"state": "serving"}' STUB_FLEET_TOKEN=spfleet1_SELFSECRETxyz STUB_V4=203.0.113.7
    export STUB_FLEET_LEAD_SELF='{"state": "lead", "role": "active", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "urls": ["https://203.0.113.7:8443"]}'
    export STUB_FLEET_RESULT='{"joined": true, "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "site_id": "5e1e0000-0000-4000-8000-0000000000a1", "node_id": "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b", "lead_urls": ["https://203.0.113.7:8443"], "lead_in_use": "https://203.0.113.7:8443", "not_after": "2027-02-25T12:00:00Z", "store_received": false}'
    run "$CLI" fleet init --yes --url https://203.0.113.7:8443
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" == *"nothing to create"*"Joined fleet 0b1e2f3a-0000-4000-8000-000000000001"* ]] || { echo "$output"; false; }
    # What the first run did not get to say.
    [[ "$output" == *"open to the Internet"*"fleet lead listen tailscale"* ]]
    [[ "$output" == *"fleet token --name NAME"* ]]
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet-lead,fleet' "$SMOKING_PI_ENV_FILE"
    if grep -q 'fleet.admin init' "$DOCKER_LOG"; then false; fi
    # Enrolled already: not joined again.
    : > "$DOCKER_LOG"
    STUB_FLEET_VOLUME=1 STUB_FLEET_ENROLLED=1 run "$CLI" fleet init --yes --url https://203.0.113.7:8443
    [ "$status" -eq 0 ]
    if grep -q 'fleet.join' "$DOCKER_LOG"; then false; fi
}

@test "fleet init waits for another run on this host, and creates no second fleet" {
    command -v flock >/dev/null || skip "no flock"
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_LEAD_MODE=dedicated\nFLEET_LEAD_INFLUX_TOKEN=t\n' > "$SMOKING_PI_ENV_FILE"
    exec 8<"$STUB_HOME/editions/pro"; flock 8
    # Until the first run ends there is no fleet; then there is.
    ( "$CLI" fleet init --yes --url https://lead.example:8443 > "$BATS_TEST_TMPDIR/out" 2>&1; echo "rc $?" >> "$BATS_TEST_TMPDIR/out" ) 8<&- 3>&- &
    for _ in $(seq 100); do grep -q "waiting for it to finish" "$BATS_TEST_TMPDIR/out" && break; /bin/sleep 0.1; done
    grep -q "waiting for it to finish" "$BATS_TEST_TMPDIR/out"
    if grep -q 'fleet.admin' "$DOCKER_LOG"; then false; fi
    flock -u 8; exec 8<&-
    wait
    [ "$(grep -c 'fleet.admin init' "$DOCKER_LOG")" -eq 1 ]
}

@test "fleet lead join again while an earlier one waits for approval: that one is waited for, no second request" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\nFLEET_LEAD_MODE=dedicated\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_INFLUX_TOKEN=t\n' > "$SMOKING_PI_ENV_FILE"
    js="$(lead_join_string 0b1e2f3a-0000-4000-8000-000000000001)"
    export STUB_JOIN_LEFT=1
    # It is approved while this one waits.
    export STUB_FLEET_LEAD_SELF='{"state": "lead", "role": "standby", "joined_as": "standby", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "urls": ["https://100.64.0.7:8443"]}'
    run "$CLI" fleet lead join --yes --url https://100.64.0.7:8443 <<< "$js"
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" == *"still waits"*"fleet lead approve Server"*"already a standby lead"* ]] || { echo "$output"; false; }
    grep -q '^docker wait feedfacecafe1111' "$DOCKER_LOG"
    if grep -q 'fleet-lead python -m fleet.standby join' "$DOCKER_LOG"; then false; fi
    grep -qx 'FLEET_LEAD_URLS=https://100.64.0.7:8443' "$SMOKING_PI_ENV_FILE"
    # Nobody approved it: this run then asks for itself, with its own string.
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\nFLEET_LEAD_MODE=dedicated\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\nFLEET_LEAD_INFLUX_TOKEN=t\n' > "$SMOKING_PI_ENV_FILE"
    : > "$DOCKER_LOG"; rm -f "$DOCKER_LOG.join-ended" "$DOCKER_LOG.lead-self"
    export STUB_FLEET_LEAD_SELF='{"state": "none"}' STUB_FLEET_LEAD='{"state": "serving"}'
    export STUB_LEAD_JOIN='{"joined": true, "lead_id": "1e2f3a4b-0000-4000-8000-000000000002", "epoch": 3, "active": "Home"}'
    run "$CLI" fleet lead join --yes --url https://100.64.0.7:8443 <<< "$js"
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [ "$(grep -c 'fleet-lead python -m fleet.standby join' "$DOCKER_LOG")" -eq 1 ]
    [ "$(cat "$DOCKER_LOG.lead-stdin")" = "$js" ]
}

# --- fleet lead install: another host, over a simulated ssh --------------------

lead_host_setup() {
    # A host that answers what the command runs there, and keeps what that
    # changed in $SIM: the package, the settings and role, the fleet. With a
    # data device ($SIM/disk, what is on it) the settings and the fleet are
    # on that, and sim_new_server leaves them. Every ssh call's arguments are in $SSH_LOG, its standard input in
    # $SSH_LOG.stdin.N, and the environment it was given in $SSH_LOG.env.
    # SIM_CUT names a step whose connection drops once, half-way through it.
    # SIM_OPEN lists the address:port pairs that answer from here.
    export SIM="$BATS_TEST_TMPDIR/sim" SSH_LOG="$BATS_TEST_TMPDIR/ssh.log" HOME="$BATS_TEST_TMPDIR/me"
    export SIM_ADDR=203.0.113.7 SIM_OPEN="203.0.113.7:8443" SIM_VERSIONS="9.9.8 9.9.9"
    unset XDG_STATE_HOME SMOKING_PI_APT_URL SIM_CUT SUDO_USER
    KNOWN="$HOME/.local/state/smoking-pi/known_hosts"
    mkdir -p "$SIM" "$HOME" "$BATS_TEST_TMPDIR/bin8"
    : > "$SSH_LOG"; : > "$SSH_LOG.env"
    printf 'system debian:13\nsystem_name Debian GNU/Linux 13 (trixie)\narch amd64\nsudo yes\nram_mb 3900\ndisk_mb 35000\nlistening 0016\nuplink 203.0.113.7\naddresses 127.0.0.1 203.0.113.7 100.64.0.7\ntailnet 100.64.0.7\ntailscale Running\n' > "$SIM/base"
    ssh-keygen -q -t ed25519 -N '' -C sim -f "$SIM/hostkey"
    cp "$REPO/cli/tests/fake_ssh.sh" "$BATS_TEST_TMPDIR/bin8/ssh"
    # The two ways this machine looks out: the repository's index, a port.
    cat > "$BATS_TEST_TMPDIR/bin8/curl" <<'STUB'
#!/bin/sh
echo "curl $*" >> "$SSH_LOG"
[ -n "$SIM_VERSIONS" ] || { echo "curl: (22) The requested URL returned error: 404" >&2; exit 22; }
for v in $SIM_VERSIONS; do printf 'Package: smoking-pi\nVersion: %s\nFilename: pool/x.deb\n\n' "$v"; done
STUB
    cat > "$BATS_TEST_TMPDIR/bin8/timeout" <<'STUB'
#!/bin/sh
for p; do prev="$last"; last="$p"; done
case " $SIM_OPEN " in *" $prev:$last "*) exit 0 ;; esac
exit 1
STUB
    chmod +x "$BATS_TEST_TMPDIR/bin8/"*
    export PATH="$BATS_TEST_TMPDIR/bin8:$PATH"
}

# The simulated host as it was before anything was installed on it.
sim_new_host() {
    local f
    for f in package older role volumes fleet urls release up disk mounted formatted was_cut generated created; do rm -f "${SIM:?}/$f"; done
    : > "$SSH_LOG"
}

# A new server with the old one's data device.
sim_new_server() { rm -f "${SIM:?}/package" "$SIM/mounted" "$SIM/up" "$SIM/was_cut"; : > "$SSH_LOG"; }

# What the command ran on the host, one line each, without ssh's own options.
lead_host_ran() { sed -n 's/.* -- admin@192\.0\.2\.10 //p' "$SSH_LOG" | grep -vx "sh -s\( -- '/dev/.*'\)\?" || true; }

lead_install() { run "$CLI" fleet lead install admin@192.0.2.10 "$@" < /dev/null; }

@test "fleet lead install: what it needs is asked for before any connection" {
    lead_host_setup
    lead_install
    [ "$status" -eq 2 ]
    [[ "$output" == *"--listen says where"*"--init creates a fleet"* ]]
    lead_install --init
    [ "$status" -eq 2 ]
    [[ "$output" == *"tailscale (recommended), public (8443 only)"* ]]
    lead_install --listen public
    [ "$status" -eq 2 ]
    lead_install --listen public --init --join
    [ "$status" -eq 2 ]
    lead_install --listen wan --init
    [ "$status" -eq 2 ]
    lead_install --listen all --init
    [ "$status" -eq 2 ]
    [[ "$output" == *"--url https://ADDRESS:8443"* ]]
    lead_install --listen public --init --url 'https://lead.example:8443/$(id)'"'"
    [ "$status" -eq 2 ]
    lead_install --listen public --init --name "it's"
    [ "$status" -eq 2 ]
    lead_install --listen public --init --version latest
    [ "$status" -eq 2 ]
    lead_install --listen public --join spfleetlead1_abc
    [ "$status" -eq 2 ]
    [[ "$output" == *"Not as an argument"* ]]
    run "$CLI" fleet lead install -oProxyCommand=id --listen public --init
    [ "$status" -eq 2 ]
    run "$CLI" fleet lead install 'admin@h;id' --listen public --init
    [ "$status" -eq 2 ]
    # Piped in, a join string that is no lead's.
    run "$CLI" fleet lead install admin@192.0.2.10 --listen public --join <<< "spfleet1_notalead"
    [ "$status" -eq 2 ]
    [ ! -s "$SSH_LOG" ]
}

@test "fleet lead install --plan: the checks and the steps, the key shown once, nothing run on the host" {
    lead_host_setup
    lead_install --listen public --init --name "Home (2)" --plan
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" == *"First connection to admin@192.0.2.10"*"SHA256:"*"(ED25519)"* ]]
    grep -qxF "  $(ssh-keygen -l -f "$SIM/hostkey.pub" | cut -d' ' -f2) (ED25519)" <<< "$output"
    [[ "$output" == *"ok  system      Debian GNU/Linux 13 (trixie)"* ]]
    [[ "$output" == *"ok  listen      8443 on the public address 203.0.113.7, the others on the host's loopback"* ]]
    [[ "$output" == *"ok  version     smoking-pi 9.9.9 is in the apt repository"* ]]
    [[ "$output" == *"install smoking-pi=9.9.9"* ]]
    [[ "$output" == *"smoking-pi install --role lead --listen public --yes"* ]]
    [[ "$output" == *"smoking-pi fleet init --yes --url 'https://203.0.113.7:8443' --name 'Home (2)'"* ]]
    [[ "$output" == *"Nothing was changed on the host."* ]]
    [ -z "$(lead_host_ran)" ]
    [ "$(wc -l < "$KNOWN")" -eq 1 ]
    # ssh asks nobody anything, lends no agent, and trusts only this file.
    grep -q -- '-o BatchMode=yes' "$SSH_LOG"
    grep -q -- '-o ForwardAgent=no' "$SSH_LOG"
    grep -q -- '-o ControlPath=none' "$SSH_LOG"
    grep -qF -- "-o UserKnownHostsFile=\"$KNOWN\"" "$SSH_LOG"
    lead_install --listen tailscale --init --plan
    [ "$status" -eq 0 ]
    [[ "$output" != *"First connection"* ]]
    [[ "$output" == *"--url 'https://100.64.0.7:8443'"* ]]
}

@test "fleet lead install: a host it cannot use is refused with every reason, and left alone" {
    lead_host_setup
    says_no() {  # says_no FACT VALUE TEXT [arguments]: that fact alone refuses
        local fact="$1" value="$2" text="$3"; shift 3
        cp "$SIM/base" "$SIM/base.good"
        sed -i "/^$fact /d" "$SIM/base"; echo "$fact $value" >> "$SIM/base"
        lead_install --init "$@"
        cp "$SIM/base.good" "$SIM/base"
        [ "$status" -eq 1 ] || { echo "$fact=$value was taken"; false; }
        [[ "$output" == *"no  "*"$text"*"1 of these must change first. Nothing was changed on the host."* ]] || { echo "$output"; false; }
        [ -z "$(lead_host_ran)" ]
    }
    says_no system debian:11 "not a supported host" --listen public
    says_no arch armhf "amd64 and arm64 only" --listen public
    says_no sudo no "no sudo without a password" --listen public
    says_no ram_mb 1024 "1024 MB (a lead needs 1800)" --listen public
    says_no ram_mb "a[\$(touch $SIM/ran)]" "(a lead needs 1800)" --listen public
    [ ! -e "$SIM/ran" ]
    says_no disk_mb 4000 "4000 MB free" --listen public
    says_no listening "0016 0BB8" "in use by something else: 3000" --listen public
    says_no traces "pro_influxdb-data" "whose settings are not here" --listen public
    says_no tailnet "" "Tailscale is not connected there. This command does not install it" --listen tailscale
    # An address, and a sign-in that ended.
    says_no tailscale NeedsLogin "Tailscale is not connected there" --listen tailscale
    says_no uplink 10.0.0.5 "not a public one" --listen public
    says_no uplink 203.0.113.7 "203.0.113.7 is public, and Grafana and InfluxDB would be there too" --listen 203.0.113.7
    says_no uplink 203.0.113.7 "one of its addresses is public (203.0.113.7)" --listen all --url https://203.0.113.7:8443
    says_no addresses 10.0.0.5 "192.0.2.77 is not an address of this host" --listen 192.0.2.77
    # A repository address that is no address reaches no shell as root.
    : > "$SSH_LOG"
    SMOKING_PI_APT_URL="http://192.0.2.9/'; id #" lead_install --init --listen public
    [ "$status" -eq 2 ]
    [[ "$output" == *"SMOKING_PI_APT_URL"* ]]
    [ ! -s "$SSH_LOG" ]
    # A version nobody published, and an index that does not answer.
    lead_install --init --listen public --version 9.9.7
    [ "$status" -eq 1 ]
    [[ "$output" == *"smoking-pi 9.9.7 is not in the apt repository"* ]]
    SIM_VERSIONS="" lead_install --init --listen public
    [ "$status" -eq 1 ]
    [[ "$output" == *"the apt repository did not answer"* ]]
    # A host that measures.
    echo all > "$SIM/role"; echo pro_influxdb-data > "$SIM/volumes"
    lead_install --init --listen public
    [ "$status" -eq 1 ]
    [[ "$output" == *"a Smoking Pi with the role all"* ]]
    # No key that logs in.
    touch "$SIM/down"
    lead_install --init --listen public
    [ "$status" -eq 1 ]
    [[ "$output" == *"asks for no password"* ]]
    [ -z "$(lead_host_ran)" ]
}

@test "fleet lead install: a clone off a release says which version, a candidate is spelled as its package" {
    lead_host_setup
    mkdir "$STUB_HOME/.git"
    printf '#!/bin/sh\nexit 0\n' > "$BATS_TEST_TMPDIR/bin8/git"; chmod +x "$BATS_TEST_TMPDIR/bin8/git"
    lead_install --init --listen public --plan
    [ "$status" -eq 2 ]
    [[ "$output" == *"This checkout is not on a release"*"--version X.Y.Z"* ]]
    SIM_VERSIONS="9.9.9~rc.2" lead_install --init --listen public --version 9.9.9-rc.2 --plan
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" == *"install smoking-pi=9.9.9~rc.2"* ]]
}

@test "fleet lead install --init: package, dedicated lead, fleet, then the ports, with no env file read" {
    lead_host_setup
    lock_env dir
    lead_install --listen public --init --name Home
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [ "$(lead_host_ran)" = "sudo -n bash -s -- '9.9.9' 'https://estcarisimo.github.io/smoking-pi/apt'
sudo -n smoking-pi install --role lead --listen public --yes
sudo -n smoking-pi fleet init --yes --url 'https://203.0.113.7:8443' --name 'Home'" ]
    [[ "$output" == *"203.0.113.7 answers on: 8443 (not on: 3000 8086)"* ]]
    [[ "$output" == *"the lead answers at https://203.0.113.7:8443"* ]]
    [[ "$output" == *"ssh admin@192.0.2.10 sudo smoking-pi fleet token --name NAME"* ]]
    [[ "$output" == *"ssh -L 3000:localhost:3000 admin@192.0.2.10"* ]]
    [[ "$output" != *promote* ]]
    [[ "${lines[-2]}" == "This lead sends no alerts: a dedicated lead runs no alerter."* ]]
    [[ "${lines[-1]}" == *"own, once they are on there (smoking-pi enable alerts). Nothing alerts for a probe with no store"* ]]
    # The host's standard input gets the package script, and nothing after it.
    [ -s "$SSH_LOG.stdin.2" ]
    [ ! -s "$SSH_LOG.stdin.3" ]
    [ ! -s "$SSH_LOG.stdin.4" ]
    # As root there is no sudo to go through.
    sim_new_host
    sed -i 's/^sudo yes/sudo root/' "$SIM/base"
    lead_install --listen public --init
    [ "$status" -eq 0 ]
    if lead_host_ran | grep -q sudo; then false; fi
    # A host that did its work but for Grafana's sign-in (status 75) goes on.
    sim_new_host
    touch "$SIM/grafana_wrong"
    lead_install --listen public --init
    [ "$status" -eq 0 ]
    lead_host_ran | grep -q 'smoking-pi fleet init'
}

@test "fleet lead install --join: the string reaches the host on standard input and nowhere else" {
    lead_host_setup
    js="$(lead_join_string 0b1e2f3a-0000-4000-8000-000000000001)"
    export SIM_OPEN=100.64.0.7:8443
    run "$CLI" fleet lead install admin@192.0.2.10 --listen tailscale --join <<< "$js"
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    lead_host_ran | grep -qx "sudo -n smoking-pi fleet lead join --yes --url 'https://100.64.0.7:8443'"
    [ "$(cat "$SSH_LOG.stdin.4")" = "$js" ]
    if grep -q "$js" "$SSH_LOG" "$SSH_LOG.env" "$SSH_LOG.stdin.1" "$SSH_LOG.stdin.2" "$SSH_LOG.stdin.3"; then false; fi
    if grep -rq "$js" "$HOME" "$SIM"; then false; fi
    [[ "$output" != *"$js"* ]]
    [[ "$output" == *"is a standby lead"*"This command promotes no lead"* ]]
    # Again: it is a standby already, and nothing is asked of the fleet.
    : > "$SSH_LOG"
    run "$CLI" fleet lead install admin@192.0.2.10 --listen tailscale --join <<< "$js"
    [ "$status" -eq 0 ]
    [[ "$output" == *"standby lead of fleet 0b1e2f3a-0000-4000-8000-000000000001 already"* ]]
    [ "$(lead_host_ran)" = "sudo -n smoking-pi install --role lead --listen tailscale --yes" ]
    # A string of another fleet is refused, not passed over.
    : > "$SSH_LOG"
    run "$CLI" fleet lead install admin@192.0.2.10 --listen tailscale --join <<< "$(lead_join_string 0b1e2f3a-0000-4000-8000-0000000000ff)"
    [ "$status" -eq 1 ]
    [[ "$output" == *"standby lead of fleet 0b1e2f3a-0000-4000-8000-000000000001"*"string is for fleet 0b1e2f3a-0000-4000-8000-0000000000ff"* ]]
    [ -z "$(lead_host_ran)" ]
    # And it does not create one.
    lead_install --listen tailscale --init
    [ "$status" -eq 1 ]
    [[ "$output" == *"so it creates none: --join"* ]]
}

@test "fleet lead install --join --name: the lead's name in the fleet, the one a person approves" {
    lead_host_setup
    export SIM_OPEN=100.64.0.7:8443
    run "$CLI" fleet lead install admin@192.0.2.10 --listen tailscale --join --name Server <<< "$(lead_join_string 0b1e2f3a-0000-4000-8000-000000000001)"
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    lead_host_ran | grep -qx "sudo -n smoking-pi fleet lead join --yes --url 'https://100.64.0.7:8443' --name 'Server'"
}

@test "fleet lead install --join cut while it waits for approval: the same command again ends as a standby" {
    lead_host_setup
    export SIM_OPEN=100.64.0.7:8443 SIM_CUT=fleet
    js="$(lead_join_string 0b1e2f3a-0000-4000-8000-000000000001)"
    run "$CLI" fleet lead install admin@192.0.2.10 --listen tailscale --join <<< "$js"
    [ "$status" -eq 1 ]
    [[ "$output" == *"failed or dropped (smoking-pi fleet lead join)"*"run the same command again"* ]]
    run "$CLI" fleet lead install admin@192.0.2.10 --listen tailscale --join <<< "$js"
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [ "$(cat "$SIM/fleet")" = standby ]
    [ "$(cat "$SSH_LOG.stdin.$(cat "$SSH_LOG.n")")" = "$js" ]
}

@test "fleet lead install on a lead of an earlier release: said, with the upgrade to run there" {
    lead_host_setup
    echo lead > "$SIM/role"; echo 9.9.1 > "$SIM/package"; echo pro_influxdb-data > "$SIM/volumes"; touch "$SIM/older"
    for more in "--plan" ""; do
        lead_install --init --listen public $more
        [ "$status" -eq 1 ] || { echo "$output"; false; }
        [[ "$output" == *"no  installed"*"smoking-pi 9.9.1"*"sudo smoking-pi upgrade"* ]] || { echo "$output"; false; }
        [ -z "$(lead_host_ran)" ]
    done
}

# The facts the real script reads on a host whose /etc/smoking-pi is $1, with
# `docker` answering only for the Compose project $SIM_PROJECT. $2 is a data
# device: a file, on a host where $1.lock is the lock and $SIM_LABELED lists
# the disks that carry the label.
real_facts() {
    cat > "$BATS_TEST_TMPDIR/bin8/docker" <<'STUB'
#!/bin/sh
[ -z "${SIM_DOCKER_DOWN:-}" ] || exit 1
case "$*" in
    "volume ls"*"label=com.docker.compose.project=$SIM_PROJECT") echo "$SIM_VOLUME" ;;
esac
exit 0
STUB
    printf '#!/bin/sh\n[ "$1" != -n ] || shift\nexec "$@"\n' > "$BATS_TEST_TMPDIR/bin8/sudo"
    printf '#!/bin/sh\nexit 1\n' > "$BATS_TEST_TMPDIR/bin8/tailscale"
    printf '#!/bin/sh\nexit 1\n' > "$BATS_TEST_TMPDIR/bin8/findmnt"
    cat > "$BATS_TEST_TMPDIR/bin8/blkid" <<'STUB'
#!/bin/sh
for dev; do :; done
case "$*" in
    *"-t LABEL=smoking-pi-data") printf '%s\n' $SIM_LABELED ;;
    *"-s LABEL "*) case " $SIM_LABELED " in *" $dev "*) echo smoking-pi-data ;; esac ;;
esac
STUB
    printf '#!/bin/sh\necho sdx\n' > "$BATS_TEST_TMPDIR/bin8/lsblk"
    printf '#!/bin/sh\n' > "$BATS_TEST_TMPDIR/bin8/wipefs"
    chmod +x "$BATS_TEST_TMPDIR/bin8/"*
    bash -c '. "$1"; lead_host_facts_script' _ "$REPO/cli/lib/leadhost.sh" \
        | sed "s#/etc/smoking-pi#$1#g; s#/run/smoking-pi-data.lock#$1.lock#g; s#flock -s -w [0-9]*#flock -s -w 1#; s#\[ -b \"\$dev\" \]#[ -s \"\$dev\" ]#" \
        | sh -s -- ${2:+"$2"}
}

@test "fleet lead install --data-device: what the host says of a disk while another carries the label, or another run is at work" {
    lead_host_setup
    etc="$BATS_TEST_TMPDIR/hostetc"; mkdir -p "$etc"
    disk="$BATS_TEST_TMPDIR/new-disk"; truncate -s 1M "$disk"
    says() { found="$(real_facts "$etc" "$disk" | sed -n 's/^data //p')"; [ "$found" = "$1" ] || { echo "$found, not $1"; false; }; }
    SIM_LABELED="" says blank
    SIM_LABELED="$disk" says ours
    SIM_LABELED="$BATS_TEST_TMPDIR/hostkey" says "twin $BATS_TEST_TMPDIR/hostkey"
    SIM_LABELED="$BATS_TEST_TMPDIR/hostkey $disk" says "twin $BATS_TEST_TMPDIR/hostkey"
    # A run that ended left its lock file.
    touch "$etc.lock"
    SIM_LABELED="$disk" says ours
    exec 8>"$etc.lock"; flock 8
    SIM_LABELED="" says busy
    exec 8>&-
}

@test "fleet lead install: a Basic or Standard host that measures is refused, never taken for one that never started" {
    lead_host_setup
    etc="$BATS_TEST_TMPDIR/hostetc"; mkdir -p "$etc"
    try() {  # try TEXT: the host's own facts, in the plan's output
        real_facts "$etc" | grep -E '^(env|edition|role|docker|traces|volumes|fleet|settles) ' > "$BATS_TEST_TMPDIR/found"
        cp "$SIM/base" "$SIM/base.good"; cat "$BATS_TEST_TMPDIR/found" >> "$SIM/base"
        lead_install --init --listen public
        cp "$SIM/base.good" "$SIM/base"
        [[ "$output" == *"$1"* ]] || { cat "$BATS_TEST_TMPDIR/found"; echo "$output"; false; }
    }
    for e in basic standard; do
        printf 'POSTGRES_PASSWORD=kept\n' > "$etc/env"; echo "$e" > "$etc/edition"
        for SIM_VOLUME in "smokeping-$e-data" ""; do
            export SIM_VOLUME SIM_PROJECT="$e"
            try "no  installed   the $e edition"
            [ "$status" -eq 1 ]
            [ -z "$(lead_host_ran)" ]
        done
        # Its settings lost, its data there.
        mv "$etc/env" "$etc/env.away"
        SIM_VOLUME="smokeping-$e-data" try "whose settings are not here (smokeping-$e-data)"
        [ "$status" -eq 1 ]
    done
    # Pro, measuring, under a project name of its own.
    printf 'COMPOSE_PROJECT_NAME=house\n' > "$etc/env"; echo pro > "$etc/edition"
    SIM_PROJECT=house SIM_VOLUME=house_influxdb-data try "no  installed   a Smoking Pi with the role all"
    [ "$status" -eq 1 ]
    SIM_DOCKER_DOWN=1 try "Docker does not answer"
    [ "$status" -eq 1 ]
    [ -z "$(lead_host_ran)" ]
    # And Pro that never started anything is begun again.
    SIM_PROJECT=house SIM_VOLUME="" try "ok  installed   an install that stopped before it started anything"
    [ "$status" -eq 0 ]
}

@test "fleet lead install knows a package that it can go on with by its own help text" {
    # Asked by the facts, and after the install of the package.
    said="$(grep -A 2 'case "$(smoking-pi fleet --help' "$REPO/cli/lib/leadhost.sh" | sed -n 's/.*\*"\(.*\)"\*).*/\1/p')"
    [ "$said" = "--data-device
--data-device" ] || { echo "$said"; false; }
    run "$CLI" fleet --help
    [[ "$output" == *--data-device* ]]
}

@test "fleet lead install: a package too old for this command stops every run, not only the one that installed it" {
    lead_host_setup
    for disk in "" "blank" "ours"; do
        sim_new_host; touch "$SIM/older"
        more=(); [ -z "$disk" ] || { echo "$disk" > "$SIM/disk"; more=(--data-device "$DISK"); }
        # (A lead that comes with its disk.)
        [ "$disk" != ours ] || { echo lead > "$SIM/role"; echo active > "$SIM/fleet"; echo https://203.0.113.7:8443 > "$SIM/urls"; }
        for again in 1 2 3; do
            lead_install --listen public --init --version 9.9.8 "${more[@]}"
            [ "$status" -eq 1 ] || { echo "$disk, run $again: $output"; false; }
            [[ "$output" == *"smoking-pi 9.9.8 is too old"* ]] || { echo "$disk, run $again: $output"; false; }
        done
        if lead_host_ran | grep 'smoking-pi install'; then false; fi
    done
    # A newer one, as the message asks.
    sim_new_host; touch "$SIM/older"
    lead_install --listen public --init --version 9.9.8
    rm "$SIM/older"
    lead_install --listen public --init --version 9.9.9
    [ "$status" -eq 0 ] || { echo "$output"; false; }
}

@test "fleet lead install cut at any step: the same command again finishes, and does nothing twice" {
    lead_host_setup
    for step in package install fleet; do
        sim_new_host
        SIM_CUT=$step lead_install --listen public --init
        [ "$status" -eq 1 ] || { echo "$step: $output"; false; }
        [[ "$output" == *"failed or dropped"*"run the same command again"* ]]
        [ -f "$SIM/was_cut" ]
        SIM_CUT=$step lead_install --listen public --init
        [ "$status" -eq 0 ] || { echo "$step: $output"; false; }
        [ "$(cat "$SIM/package") $(cat "$SIM/role") $(cat "$SIM/fleet")" = "9.9.9 lead active" ]
        [ "$(wc -l < "$SIM/created")" -eq 1 ]
        # A third time: the package and the settings stay as they are.
        : > "$SSH_LOG"; : > "$SIM/generated"
        lead_install --listen public --init
        [ "$status" -eq 0 ]
        [[ "$output" == *"a dedicated lead already, smoking-pi 9.9.9"* ]]
        if lead_host_ran | grep -q 'bash -s'; then false; fi
        [ ! -s "$SIM/generated" ]
        [ "$(wc -l < "$SIM/created")" -eq 1 ]
    done
}

DISK=/dev/disk/by-id/scsi-0HC_Volume_12345

@test "fleet lead install --data-device: any disk but a blank one or a lead's own is refused, and never touched" {
    lead_host_setup
    says_no() {  # says_no TEXT FACT...: those facts alone refuse
        local text="$1"; shift
        cp "$SIM/base" "$SIM/base.good"; printf '%s\n' "$@" >> "$SIM/base"
        for more in --plan ""; do
            lead_install --init --listen public --data-device "$DISK" $more
            [ "$status" -eq 1 ] || { echo "$*: was taken"; false; }
            [[ "$output" == *"no  data "*"$text"*"1 of these must change first. Nothing was changed on the host."* ]] || { echo "$output"; false; }
        done
        cp "$SIM/base.good" "$SIM/base"
        [ -z "$(lead_host_ran)" ]
    }
    says_no "$DISK is not a disk of this host" "data missing"
    says_no "$DISK, 10G: in use, mounted on /srv" "data mounted /srv" "data_size 10G"
    says_no "it has partitions" "data divided"
    says_no "it holds something else (ext4)" "data foreign ext4"
    says_no "sudo wipefs --all $DISK && sudo blkdiscard --zeroout $DISK" "data foreign ext4"
    says_no "it is not blank, and what it holds is not known" "data content"
    says_no "this host keeps its lead's data on /dev/sdc already" "data another /dev/sdc"
    says_no "/dev/sdc of this host has the label smoking-pi-data already" "data twin /dev/sdc" "data_size 10G"
    says_no "another run of this command is at work on the host's data device" "data busy"
    says_no "the host's own disk has data already (/etc/smoking-pi/env)" "data blank" "own /etc/smoking-pi/env"
    says_no "Docker keeps its data in /srv/docker there" "data blank" "docker_root /srv/docker"
    # Nothing to erase a disk that another run is formatting, nor a lead's.
    for data in "data busy" "data twin /dev/sdc"; do
        cp "$SIM/base" "$SIM/base.good"; echo "$data" >> "$SIM/base"
        lead_install --init --listen public --data-device "$DISK"
        [[ "$output" != *wipefs* ]]
        cp "$SIM/base.good" "$SIM/base"
    done
    # An answer with no word of the disk.
    says_no "it is not blank" "data_size 10G"
    # A name that could be anything else on the host's command line.
    : > "$SSH_LOG"
    for bad in sdb /dev/ "/dev/sdb'; id #" '/dev/$(id)' "/dev/sd b"; do
        lead_install --init --listen public --data-device "$bad"
        [ "$status" -eq 2 ] || { echo "$bad: $output"; false; }
    done
    [ ! -s "$SSH_LOG" ]
}

@test "fleet lead install --data-device: a blank disk is prepared before the package, and --plan only says so" {
    lead_host_setup
    echo blank > "$SIM/disk"
    lead_install --init --listen public --data-device "$DISK" --plan
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" == *"ok  data        $DISK, 10G: it looks blank, so it is read to its end and then formatted"* ]]
    [[ "$output" == *"read $DISK to its end, and format it (ext4) if every byte is zero"*"mount $DISK"*"install smoking-pi=9.9.9"* ]]
    [ -z "$(lead_host_ran)" ]
    lead_install --init --listen public --data-device "$DISK"
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [ "$(lead_host_ran)" = "sudo -n bash -s -- '$DISK'
sudo -n bash -s -- '9.9.9' 'https://estcarisimo.github.io/smoking-pi/apt'
sudo -n smoking-pi install --role lead --listen public --yes
sudo -n smoking-pi fleet init --yes --url 'https://203.0.113.7:8443'" ]
}

@test "fleet lead install --data-device cut at any step: the same command again finishes, and formats once" {
    lead_host_setup
    for step in format mount package install fleet; do
        sim_new_host; echo blank > "$SIM/disk"
        SIM_CUT=$step lead_install --listen public --init --data-device "$DISK"
        [ "$status" -eq 1 ] || { echo "$step: $output"; false; }
        [[ "$output" == *"failed or dropped"*"run the same command again"* ]]
        [ -f "$SIM/was_cut" ]
        for again in 2 3; do
            SIM_CUT=$step lead_install --listen public --init --data-device "$DISK"
            [ "$status" -eq 0 ] || { echo "$step, run $again: $output"; false; }
            [ "$(cat "$SIM/package") $(cat "$SIM/role") $(cat "$SIM/fleet")" = "9.9.9 lead active" ]
            [ "$(wc -l < "$SIM/formatted")" -eq 1 ]
            [ "$(wc -l < "$SIM/created")" -eq 1 ]
        done
    done
}

@test "fleet lead install --data-device on a new server: the lead on the disk starts, and no fleet is made" {
    lead_host_setup
    echo blank > "$SIM/disk"
    lead_install --listen public --init --data-device "$DISK"
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    for step in none mount package start; do
        sim_new_server
        lead_install --listen public --init --data-device "$DISK" --plan
        [ "$status" -eq 0 ] || { echo "$output"; false; }
        [[ "$output" == *"it holds a lead's data"*"a dedicated lead, on the data device"*"smoking-pi 9.9.9 wrote the data, and 9.9.9 reads it"* ]]
        [[ "$output" == *"none is created or joined"* && "$output" != *"fleet init"* && "$output" != *"format it"* ]]
        [ -z "$(lead_host_ran)" ]
        if [ "$step" != none ]; then
            SIM_CUT=$step lead_install --listen public --init --data-device "$DISK"
            [ "$status" -eq 1 ]
            [ -f "$SIM/was_cut" ]
        fi
        SIM_CUT=$step lead_install --listen public --init --data-device "$DISK"
        [ "$status" -eq 0 ] || { echo "$step: $output"; false; }
        [ "$step" = start ] || [[ "$output" == *"The active lead of fleet 0b1e2f3a-0000-4000-8000-000000000001 is back, with its data."* ]]
        [[ "$output" == *"the lead answers at https://203.0.113.7:8443"* ]]
        [ "$(wc -l < "$SIM/formatted") $(wc -l < "$SIM/created") $(wc -l < "$SIM/generated")" = "1 1 1" ]
    done
    # The memory, the disk and the ports are looked at again: it is a new server.
    sim_new_server
    sed -i 's/^ram_mb .*/ram_mb 900/' "$SIM/base"
    lead_install --listen public --init --data-device "$DISK"
    [ "$status" -eq 1 ]
    [[ "$output" == *"900 MB (a lead needs 1800)"* ]]
}

@test "fleet lead install on a new server: a package older than the data is refused, before the disk is mounted" {
    lead_host_setup
    export SIM_VERSIONS="9.9.8 9.9.9~rc.2 9.9.9 9.10.0"
    echo ours > "$SIM/disk"; echo lead > "$SIM/role"; echo active > "$SIM/fleet"; echo https://203.0.113.7:8443 > "$SIM/urls"
    try() {  # try DATA PACKAGE STATUS
        echo "$1" > "$SIM/release"; sim_new_server
        lead_install --listen public --init --data-device "$DISK" --version "$2"
        [ "$status" -eq "$3" ] || { echo "$*: $output"; false; }
    }
    try 9.9.9 9.9.8 1
    [[ "$output" == *"no  release     smoking-pi 9.9.9 wrote the data, and 9.9.8 is older: --version 9.9.9, or a newer one"* ]]
    [ -z "$(lead_host_ran)" ]
    try 9.9.9 9.9.9-rc.2 1
    try 9.10.0 9.9.9 1
    try 9.9.9~rc.2 9.9.9 0
    try 9.9.9 9.10.0 0
    # Its package is there already, and older than the data.
    echo 9.10.0 > "$SIM/release"; sim_new_server; echo 9.9.9 > "$SIM/package"
    lead_install --listen public --init --data-device "$DISK"
    [ "$status" -eq 1 ]
    [[ "$output" == *"9.9.9, installed there, is older"* ]]
    [ -z "$(lead_host_ran)" ]
}

@test "fleet lead install on a new server at another address: refused, or told that the lead's address leads there" {
    lead_host_setup
    echo ours > "$SIM/disk"; echo lead > "$SIM/role"; echo standby > "$SIM/fleet"; echo https://lead.example:8443,https://198.51.100.4:8443 > "$SIM/urls"
    lead_install --listen public --join --plan --data-device "$DISK"
    [ "$status" -eq 1 ]
    [[ "$output" == *"no  address     probes reach this lead at https://lead.example:8443, https://198.51.100.4:8443, and here it would be at https://203.0.113.7:8443"* ]]
    lead_install --listen public --init --url https://lead.example:8443 --data-device "$DISK"
    [ "$status" -ne 1 ] || { echo "$output"; false; }
    [ "$(lead_host_ran | tail -n 2)" = "sudo -n smoking-pi fleet lead listen public --force --no-apply
sudo -n smoking-pi install --role lead --listen public --yes" ]
    # What it is comes from its data, not from --init.
    [[ "$output" == *"The standby lead of fleet"*"is back, with its data."* ]]
}

@test "fleet lead install without --data-device: a disk that holds a lead's data is said, not passed over" {
    lead_host_setup
    echo "data unused /dev/sdb" >> "$SIM/base"
    lead_install --listen public --init
    [ "$status" -eq 1 ]
    [[ "$output" == *"/dev/sdb holds a lead's data, and nothing here uses it: --data-device /dev/sdb"* ]]
    # A host prepared for one that is gone: nothing is installed in its place.
    sed -i 's/^data .*/data absent/' "$SIM/base"
    lead_install --listen public --init
    [ "$status" -eq 1 ]
    [[ "$output" == *"this host's data device is not attached"* ]]
    [ -z "$(lead_host_ran)" ]
}

@test "a data device keeps the newest release that ran on it, and purge --config forgets it" {
    export SMOKING_PI_HOST_DATA="$BATS_TEST_TMPDIR/hostdata"
    kept() { cat "$SMOKING_PI_HOST_DATA/release"; }
    run "$CLI" up
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [ ! -e "$SMOKING_PI_HOST_DATA" ]
    mkdir -p "$SMOKING_PI_HOST_DATA/etc"
    printf 'version: 2.72.0-rc.2\n' > "$STUB_HOME/CITATION.cff"
    "$CLI" up
    [ "$(kept)" = "2.72.0~rc.2" ]
    printf 'version: 2.72.0\n' > "$STUB_HOME/CITATION.cff"
    "$CLI" up
    [ "$(kept)" = 2.72.0 ]
    printf 'version: 2.72.0-rc.3\n' > "$STUB_HOME/CITATION.cff"
    "$CLI" up
    [ "$(kept)" = 2.72.0 ]
    printf 'version: 2.100.1\n' > "$STUB_HOME/CITATION.cff"
    "$CLI" up
    [ "$(kept)" = 2.100.1 ]
    run "$CLI" purge --yes --config
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [ ! -e "$SMOKING_PI_HOST_DATA/release" ]
}

@test "a data device records the images that wrote on it, not the package that started them" {
    export SMOKING_PI_HOST_DATA="$BATS_TEST_TMPDIR/hostdata"
    printf 'version: 2.72.0\n' > "$STUB_HOME/CITATION.cff"
    for pair in 2.73.0=2.73.0 2.73.0-rc.1=2.73.0~rc.1 2.71.0=2.71.0 dev=2.72.0 latest=2.72.0; do
        rm -rf "$SMOKING_PI_HOST_DATA"; mkdir -p "$SMOKING_PI_HOST_DATA/etc"
        SMOKING_PI_VERSION="${pair%%=*}" "$CLI" up
        [ "$(cat "$SMOKING_PI_HOST_DATA/release")" = "${pair#*=}" ] || { echo "$pair: $(cat "$SMOKING_PI_HOST_DATA/release")"; false; }
    done
}

@test "purge --config keeps the data device's release while a volume is still there" {
    export SMOKING_PI_HOST_DATA="$BATS_TEST_TMPDIR/hostdata"
    mkdir -p "$SMOKING_PI_HOST_DATA/etc"; echo 2.100.1 > "$SMOKING_PI_HOST_DATA/release"
    fail_docker_on 'volume rm'
    run "$CLI" purge --yes --config
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" == *"some volumes could not be removed"* ]]
    [ "$(cat "$SMOKING_PI_HOST_DATA/release")" = 2.100.1 ]
}

@test "fleet lead install: a port nobody asked for on a public address fails the run" {
    lead_host_setup
    # The provider translates 203.0.113.7 to the host's 10.0.0.5, all ports.
    sed -i 's/^uplink .*/uplink 10.0.0.5/; s/^addresses .*/addresses 127.0.0.1 10.0.0.5/' "$SIM/base"
    SIM_OPEN="203.0.113.7:8443 203.0.113.7:3000" lead_install --listen 10.0.0.5 --init --url https://203.0.113.7:8443
    [ "$status" -eq 1 ]
    [[ "$output" == *"Open to the Internet, and --listen 10.0.0.5 did not ask for it: 203.0.113.7:3000"* ]]
    [[ "$output" != *"fleet token"* ]]
    # The lead's own port there is the operator's to open.
    SIM_OPEN="203.0.113.7:8443" lead_install --listen 10.0.0.5 --init --url https://203.0.113.7:8443
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    # Reached over SSH at another address: the --url's is still looked at.
    SIM_ADDR=10.0.0.5 SIM_OPEN="203.0.113.7:8443 203.0.113.7:3000" lead_install --listen 10.0.0.5 --init --url https://203.0.113.7:8443
    [ "$status" -eq 1 ] || { echo "$output"; false; }
    [[ "$output" == *"did not ask for it: 203.0.113.7:3000"* ]]
    # Not even with every address asked for: none of the host's is public.
    SIM_OPEN="203.0.113.7:8443 203.0.113.7:8086" lead_install --listen all --init --url https://203.0.113.7:8443
    [ "$status" -eq 1 ]
    [[ "$output" == *"every address, none of them public"* ]]
    [[ "$output" == *"--listen all did not ask for it: 203.0.113.7:8086"* ]]
    # A public IPv6 address counts.
    echo "public_v6 2001:db8::7" >> "$SIM/base"
    lead_install --listen all --init --url https://203.0.113.7:8443
    [ "$status" -eq 1 ]
    [[ "$output" == *"one of its addresses is public (2001:db8::7)"* ]]
}

@test "fleet lead install: a lead that does not answer from here is an error only on a public address" {
    lead_host_setup
    SIM_OPEN="" lead_install --listen public --init
    [ "$status" -eq 3 ]
    [[ "$output" == *"Open port 8443 in the provider's firewall"* ]]
    sim_new_host
    SIM_OPEN="" lead_install --listen tailscale --init
    [ "$status" -eq 0 ]
    [[ "$output" == *"this machine may not be on that network"* ]]
}

@test "fleet lead install checks for the systems the packaging guide lists" {
    systems="$(sed -n 's/^LEAD_HOST_SYSTEMS="\(.*\)"$/\1/p' "$REPO/cli/lib/leadhost.sh")"
    listed="$(sed -n '/^## Supported hosts/,/^## /p' "$REPO/docs/packaging.md" | grep '^| ' | grep -v 'No, without\|Not supported' \
        | grep -o 'Debian [0-9][0-9]*\|Ubuntu [0-9.]*[0-9]' | sort -u | tr 'A-Z ' 'a-z:' | tr '\n' ' ')"
    [ "$systems " = "$listed" ] || { echo "command: $systems"; echo "guide: $listed"; false; }
}

@test "fleet lead install's look at the host runs under sh and reads every fact" {
    lead_host_setup
    # sudo that asks for a password.
    printf '#!/bin/sh\nexit 1\n' > "$BATS_TEST_TMPDIR/bin8/sudo"; chmod +x "$BATS_TEST_TMPDIR/bin8/sudo"
    printf '#!/bin/sh\nexit 1\n' > "$BATS_TEST_TMPDIR/bin8/tailscale"; chmod +x "$BATS_TEST_TMPDIR/bin8/tailscale"
    bash -c '. "$1"; lead_host_facts_script' _ "$REPO/cli/lib/leadhost.sh" > "$BATS_TEST_TMPDIR/facts.sh"
    run sh -s < "$BATS_TEST_TMPDIR/facts.sh"
    [ "$status" -eq 0 ]
    for key in system system_name arch sudo ram_mb disk_mb listening uplink addresses tailnet package traces; do
        [[ "$output" == *"$key "* ]] || { echo "no $key"; echo "$output"; false; }
    done
    [[ "$output" == *"uplink 192.0.2.10"* ]]
    grep -Eqx 'ram_mb [0-9]+' <<< "$output"
    grep -Eqx 'disk_mb [0-9]+' <<< "$output"
}

@test "fleet lead install waits for another apt on the host, and for nothing else that fails" {
    lead_host_setup
    # dpkg's own words while a run whose connection dropped still installs.
    cat > "$BATS_TEST_TMPDIR/bin8/dpkg" <<'STUB'
#!/bin/sh
echo "dpkg $*" >> "$SSH_LOG"
[ "$(grep -c '^dpkg ' "$SSH_LOG")" -ge 3 ] || { echo "dpkg: error: dpkg frontend lock was locked by <unknown> process with pid 3915" >&2; exit 2; }
STUB
    printf '#!/bin/sh\necho "apt-get $*" >> "$SSH_LOG"\necho "E: The repository is not signed." >&2\nexit 100\n' > "$BATS_TEST_TMPDIR/bin8/apt-get"
    chmod +x "$BATS_TEST_TMPDIR/bin8/"*
    bash -c '. "$1"; lead_host_package_script' _ "$REPO/cli/lib/leadhost.sh" > "$BATS_TEST_TMPDIR/package.sh"
    run bash -s -- 9.9.9 http://192.0.2.9 < "$BATS_TEST_TMPDIR/package.sh"
    [ "$status" -ne 0 ]
    [ "$output" = "E: The repository is not signed." ]
    [ "$(grep -c '^dpkg --configure -a' "$SSH_LOG")" -eq 3 ]
    [ "$(grep -c '^apt-get ' "$SSH_LOG")" -eq 1 ]
}

# --- the lead's own InfluxDB credential (fleet/credential.py) -----------------

lead_env() {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nTSDB_TYPE=influxdb\nINFLUX_TOKEN=OPERATOR-SENTINEL-TOKEN\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n%b' "${1:-}" > "$SMOKING_PI_ENV_FILE"
}

@test "upgrade moves a lead off the operator token: minted, written, recreated, then the old tokens go" {
    lead_env
    export STUB_INFLUX_ID=i1 STUB_FLEET_LEAD_ID=l1
    export STUB_CRED_ENSURE='{"action": "minted", "auth_id": "0aaa000000000001", "token": "LEAD-CRED-SENTINEL", "user_id": "0ccc000000000001", "users_deleted": 0}'
    export STUB_CRED_SETTLE='{"retired": 0, "adopted": 3}'
    run "$CLI" upgrade --skip-doctor </dev/null
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_INFLUX_TOKEN=LEAD-CRED-SENTINEL' "$SMOKING_PI_ENV_FILE"
    # Its user's id, recorded where the credential cannot change it.
    grep -qx 'FLEET_LEAD_INFLUX_USER=0ccc000000000001' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"now runs on its own InfluxDB credential"* ]]
    [[ "$output" == *"3 probe write token(s) made with the operator token were replaced"* ]]
    # In this order: mint, the lead recreated on it, then settle keeps it.
    run compose_calls
    local ensure up settle
    ensure="$(grep -n 'fleet.credential ensure' <<<"$output" | head -1 | cut -d: -f1)"
    up="$(grep -n 'up -d --no-deps fleet-lead' <<<"$output" | head -1 | cut -d: -f1)"
    settle="$(grep -n 'fleet.credential settle --keep 0aaa000000000001' <<<"$output" | head -1 | cut -d: -f1)"
    [ -n "$ensure" ] && [ -n "$up" ] && [ -n "$settle" ]
    [ "$ensure" -lt "$up" ] && [ "$up" -lt "$settle" ]
    # In a one-off container (`run --rm`), never the serving one.
    grep -q 'run --rm --no-deps -T fleet-lead python -m fleet.credential ensure' "$DOCKER_LOG"
    if grep -q 'exec .*fleet.credential' "$DOCKER_LOG"; then false; fi
    # The operator token only on that container's stdin, as JSON; neither
    # token in any argument or environment.
    grep -q '"operator": "OPERATOR-SENTINEL-TOKEN"' "$DOCKER_LOG.cred-stdin"
    # (The stub's own STUB_ variables hold it; nothing else may.)
    if grep -v '^STUB_' "$DOCKER_LOG.env" | grep -q 'SENTINEL' || grep -q 'SENTINEL' "$DOCKER_LOG"; then false; fi
}

@test "upgrade keeps a lead credential InfluxDB still accepts, records its user, and settles nothing new" {
    lead_env 'FLEET_LEAD_INFLUX_TOKEN=KEPT-SENTINEL\nFLEET_LEAD_INFLUX_USER=0ccc000000000001\n'
    export STUB_INFLUX_ID=i1 STUB_FLEET_LEAD_ID=l1
    export STUB_CRED_ENSURE='{"action": "kept", "auth_id": "0aaa000000000001", "user_id": "0ccc000000000001", "users_deleted": 0}'
    run "$CLI" upgrade --skip-doctor </dev/null
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_INFLUX_TOKEN=KEPT-SENTINEL' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_INFLUX_USER=0ccc000000000001' "$SMOKING_PI_ENV_FILE"
    # The recorded user went on stdin with the current credential.
    grep -q '"user_id": "0ccc000000000001"' "$DOCKER_LOG.cred-stdin"
    [[ "$output" != *"now runs on its own"* ]]
    grep -q 'fleet.credential settle --keep 0aaa000000000001$' "$DOCKER_LOG"
    # The current one went on stdin, for InfluxDB to check.
    grep -q '"current": "KEPT-SENTINEL"' "$DOCKER_LOG.cred-stdin"
}

@test "an upgrade that cannot mint the lead credential still succeeds, says so, and deletes nothing" {
    lead_env
    export STUB_INFLUX_ID=i1 STUB_FLEET_LEAD_ID=l1 STUB_CRED_ENSURE_RC=1
    run "$CLI" upgrade --skip-doctor </dev/null
    [ "$status" -eq 0 ]
    [[ "$output" == *"the lead keeps the operator token until 'smoking-pi fleet lead credential' succeeds"* ]]
    if grep -q 'fleet.credential settle' "$DOCKER_LOG"; then false; fi
    if grep -q '^FLEET_LEAD_INFLUX_TOKEN=.' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "no lead credential without the lead, on ClickHouse, or with an answer it does not understand" {
    export STUB_INFLUX_ID=i1
    printf 'COMPOSE_PROFILES=influxdb,fleet\nINFLUX_TOKEN=OPERATOR-SENTINEL-TOKEN\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" upgrade --skip-doctor </dev/null
    [ "$status" -eq 0 ]
    if grep -q 'fleet.credential' "$DOCKER_LOG"; then false; fi
    lead_env
    sed -i 's/^TSDB_TYPE=.*/TSDB_TYPE=clickhouse/' "$SMOKING_PI_ENV_FILE"
    run "$CLI" upgrade --skip-doctor </dev/null
    if grep -q 'fleet.credential' "$DOCKER_LOG"; then false; fi
    lead_env
    export STUB_CRED_ENSURE='{"action": "minted", "auth_id": "0aaa000000000001", "user_id": "0ccc000000000001"}'
    run "$CLI" fleet lead credential </dev/null
    [ "$status" -eq 1 ]
    [[ "$output" == *"came back empty: nothing changed"* ]]
    # A user id that is not an InfluxDB id: not understood, nothing written.
    export STUB_CRED_ENSURE='{"action": "minted", "auth_id": "0aaa000000000001", "token": "T-SENTINEL", "user_id": "x\nINFLUX_TOKEN=y"}'
    run "$CLI" fleet lead credential </dev/null
    [ "$status" -eq 1 ]
    [[ "$output" == *"does not understand; nothing changed"* ]]
    if grep -q '^FLEET_LEAD_INFLUX' "$SMOKING_PI_ENV_FILE"; then false; fi
    if grep -q 'fleet.credential settle' "$DOCKER_LOG"; then false; fi
}

@test "fleet lead credential --rotate replaces it; refused when the lead is off or InfluxDB is down" {
    lead_env 'FLEET_LEAD_INFLUX_TOKEN=OLD-SENTINEL\n'
    run "$CLI" fleet lead credential </dev/null
    [ "$status" -eq 1 ]
    [[ "$output" == *"InfluxDB is not running"* ]]
    export STUB_INFLUX_ID=i1
    export STUB_CRED_ENSURE='{"action": "minted", "auth_id": "0aaa000000000002", "token": "NEW-SENTINEL", "user_id": "0ccc000000000002", "users_deleted": 1}'
    export STUB_CRED_SETTLE='{"retired": 0, "adopted": 0, "evicted": 0, "orphans": 0}'
    run "$CLI" fleet lead credential --rotate </dev/null
    [ "$status" -eq 0 ]
    grep -q 'fleet.credential ensure --rotate' "$DOCKER_LOG"
    # The old user was deleted by ensure, with every token and any login.
    [[ "$output" == *"former InfluxDB user was deleted, with every token it held"*"any login made with it"* ]]
    grep -qx 'FLEET_LEAD_INFLUX_TOKEN=NEW-SENTINEL' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_INFLUX_USER=0ccc000000000002' "$SMOKING_PI_ENV_FILE"
    # The lead service is not running: not started by this command.
    if grep -q 'up -d --no-deps fleet-lead' "$DOCKER_LOG"; then false; fi
    grep -q 'fleet.credential settle --keep 0aaa000000000002$' "$DOCKER_LOG"
    [[ "$output" == *"credential is in place"* ]]
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" fleet lead credential </dev/null
    [ "$status" -eq 1 ]
    [[ "$output" == *"enable fleet-lead"* ]]
}

@test "enable fleet-lead mints the lead credential; disable fleet-lead deletes it and clears the setting" {
    stub_grafana
    printf 'COMPOSE_PROFILES=influxdb\nTSDB_TYPE=influxdb\nINFLUX_TOKEN=OPERATOR-SENTINEL-TOKEN\nGF_SECURITY_ADMIN_PASSWORD=pw\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_INFLUX_ID=i1 STUB_FLEET_LEAD_ID=l1
    export STUB_CRED_ENSURE='{"action": "minted", "auth_id": "0aaa000000000001", "token": "LEAD-CRED-SENTINEL", "user_id": "0ccc000000000001", "users_deleted": 0}'
    run "$CLI" enable fleet-lead </dev/null
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_INFLUX_TOKEN=LEAD-CRED-SENTINEL' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_INFLUX_USER=0ccc000000000001' "$SMOKING_PI_ENV_FILE"
    run "$CLI" disable fleet-lead </dev/null
    [ "$status" -eq 0 ]
    grep -q 'fleet.credential remove' "$DOCKER_LOG"
    # The recorded user went to remove, which deletes it.
    grep -q '"user_id": "0ccc000000000001"' "$DOCKER_LOG.cred-stdin"
    grep -qx 'FLEET_LEAD_INFLUX_TOKEN=' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_INFLUX_USER=' "$SMOKING_PI_ENV_FILE"
    # (The stub's own STUB_ variables hold it; nothing else may.)
    if grep -v '^STUB_' "$DOCKER_LOG.env" | grep -q 'SENTINEL' || grep -q 'SENTINEL' "$DOCKER_LOG"; then false; fi
}

@test "disable fleet-lead keeps the lead credential and its user's id when InfluxDB cannot delete them, and says so" {
    stub_grafana
    lead_env 'FLEET_LEAD_INFLUX_TOKEN=LEAD-CRED-SENTINEL\nFLEET_LEAD_INFLUX_USER=0ccc000000000001\nGF_SECURITY_ADMIN_PASSWORD=pw\n'
    export STUB_INFLUX_ID=i1 STUB_CRED_REMOVE_RC=1
    run "$CLI" disable fleet-lead </dev/null
    [ "$status" -eq 0 ]
    [[ "$output" == *"could not be deleted"*"0ccc000000000001 (smoking-pi-fleet-lead)"* ]]
    # The id is the only way to a user a holder renamed: never dropped
    # before the user is gone.
    grep -qx 'FLEET_LEAD_INFLUX_USER=0ccc000000000001' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_INFLUX_TOKEN=LEAD-CRED-SENTINEL' "$SMOKING_PI_ENV_FILE"
}

@test "fleet status says when the lead still holds the operator token" {
    lead_env
    export STUB_FLEET_LEAD='{"role": "lead", "state": "serving", "fleet_id": "0b1e2f3a-0000-4000-8000-000000000001", "lead": {"fleet_name": "Home", "nodes": {"active": 1}, "store": {"state": "ready", "retention_days": 0, "credential": "operator"}}}'
    run "$CLI" fleet status </dev/null
    [[ "$output" == *"credential: this lead holds InfluxDB's operator token"*"fleet lead credential"* ]]
    export STUB_FLEET_LEAD="${STUB_FLEET_LEAD/\"operator\"/\"own\"}"
    run "$CLI" fleet status </dev/null
    [[ "$output" != *"credential:"* ]]
}

@test "an upgrade that finds a stray token of the lead user deletes it and says to rotate" {
    lead_env 'FLEET_LEAD_INFLUX_TOKEN=KEPT-SENTINEL\n'
    export STUB_INFLUX_ID=i1 STUB_FLEET_LEAD_ID=l1
    export STUB_CRED_ENSURE='{"action": "kept", "auth_id": "0aaa000000000001", "user_id": "0ccc000000000001", "users_deleted": 0}'
    export STUB_CRED_SETTLE='{"retired": 0, "adopted": 0, "evicted": 1}'
    run "$CLI" upgrade --skip-doctor </dev/null
    [ "$status" -eq 0 ]
    [[ "$output" == *"1 token(s) of the lead's InfluxDB user that are neither"*"fleet lead credential --rotate"* ]]
}

# -- The role (docs/fleet.md, "A dedicated lead") ------------------------------------------

@test "role: the lead role adds its overlay before the Fleet views and packaged mode; all adds nothing" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" up
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "$output" != *"role-lead.yml"* ]]
    : > "$DOCKER_LOG"
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=all\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" up
    run compose_calls
    [[ "$output" != *"role-lead.yml"* ]]
    : > "$DOCKER_LOG"
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\n' > "$SMOKING_PI_ENV_FILE"
    SMOKING_PI_PACKAGED=1 run "$CLI" up
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "$output" == *"-f docker-compose.yml -f docker-compose.role-lead.yml -f docker-compose.fleet-lead.yml -f docker-compose.packaged.yml up -d"* ]]
    # Another edition has no roles: the key is ignored there.
    : > "$DOCKER_LOG"
    SMOKING_PI_EDITION=basic run "$CLI" up
    run compose_calls
    [[ "$output" != *"role-lead.yml"* ]]
}

@test "role: shows the role, all by default; a hand-edited value is named, not guessed" {
    run "$CLI" role
    [ "$status" -eq 0 ]
    [[ "$output" == *"Role: all: this host measures, stores and shows"* ]]
    [[ "$output" == *"role lead"* ]]
    printf 'SMOKING_PI_ROLE=lead\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" role
    [[ "$output" == *"Role: lead: this host stores a fleet's data"*"measures nothing"* ]]
    [[ "$output" == *"Grafana: http://192.0.2.10:3000/"* ]]
    printf 'SMOKING_PI_ROLE=edge\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" role
    [[ "$output" == *"edge: not a role this release knows"* ]]
    run "$CLI" role banana
    [ "$status" -eq 2 ]
    [[ "$output" == *"unknown role: banana"* ]]
    run "$CLI" role --stop-measuring
    [ "$status" -eq 2 ]
}

@test "role lead on a host that has measured: refused, nothing written, until --stop-measuring" {
    printf 'COMPOSE_PROFILES=influxdb,mcp,alerts,pathmeter\n' > "$SMOKING_PI_ENV_FILE"
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    export STUB_MEASURED=2026-11-02T10:00:00Z
    run "$CLI" role lead
    [ "$status" -eq 1 ]
    [[ "$output" == *"This host has measured: its SmokePing data volume exists (created 2026-11-02T10:00:00Z)"* ]]
    [[ "$output" == *"What it measured is kept"* ]]
    [[ "$output" == *"role lead --stop-measuring"* ]]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    run compose_calls
    [[ "$output" != *" up "* ]]
    : > "$DOCKER_LOG"
    run "$CLI" role lead --stop-measuring
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_ROLE=lead' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_MODE=dedicated' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet-lead' "$SMOKING_PI_ENV_FILE"
    grep -q '^FLEET_NODE_ID=' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Turned off (a lead does not run them): mcp alerts pathmeter"* ]]
    [[ "$output" == *"What it measured before is kept"* ]]
    [[ "$output" == *"This lead sends no alerts: a dedicated lead runs no alerter."* ]]
    [[ "$output" == *"Next, create the fleet: smoking-pi fleet init --url https://192.0.2.10:8443"* ]]
    run compose_calls
    [[ "$output" == *"-f docker-compose.yml -f docker-compose.role-lead.yml -f docker-compose.fleet-lead.yml up -d --remove-orphans"* ]]
    # Nothing is deleted: no volume removed.
    if grep -q 'volume rm' "$DOCKER_LOG"; then false; fi
    run "$CLI" role lead
    [[ "$output" == *"already lead: nothing changed"* ]]
}

@test "role lead on a host that never measured needs no flag; one Docker cannot answer for is refused" {
    printf 'COMPOSE_PROFILES=influxdb\nFLEET_LEAD_URLS=https://192.0.2.10:8443\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" role lead
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_ROLE=lead' "$SMOKING_PI_ENV_FILE"
    [[ "$output" != *"measured before"* ]]
    [[ "$output" == *"'smoking-pi fleet status' shows its fleet and its place in it"* ]]
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    fail_docker_on "volume ls -q"
    run "$CLI" role lead
    [ "$status" -eq 1 ]
    [[ "$output" == *"could not be checked"* ]]
    if grep -q SMOKING_PI_ROLE "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "role lead refuses ClickHouse (no fleet store) and a running DNS observer (the house's DNS)" {
    printf 'COMPOSE_PROFILES=clickhouse\nTSDB_TYPE=clickhouse\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" role lead --stop-measuring
    [ "$status" -eq 1 ]
    [[ "$output" == *"runs ClickHouse, which has no fleet store"* ]]
    printf 'COMPOSE_PROFILES=influxdb,dns\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" role lead --stop-measuring
    [ "$status" -eq 1 ]
    [[ "$output" == *"smoking-pi dns disable"* ]]
    if grep -q SMOKING_PI_ROLE "$SMOKING_PI_ENV_FILE"; then false; fi
    SMOKING_PI_EDITION=basic run "$CLI" role lead
    [ "$status" -eq 2 ]
    [[ "$output" == *"Roles are part of the Pro edition"* ]]
}

@test "role all: measurement comes back over the kept data; a dedicated lead mode is said, not changed" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\nFLEET_LEAD_MODE=dedicated\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" role all
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_ROLE=all' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_MODE=dedicated' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"This host measures again"* ]]
    [[ "$output" == *"config set FLEET_LEAD_MODE node, then smoking-pi fleet join --self"* ]]
    run compose_calls
    [[ "$output" == *"up -d --remove-orphans"* ]]
    [[ "$output" != *"role-lead.yml"* ]]
}

@test "role: only the role command writes the role; a lead keeps its dedicated lead mode" {
    config_setup
    run "$CLI" config set SMOKING_PI_ROLE lead
    [ "$status" -eq 2 ]
    [[ "$output" == *"smoking-pi role all | lead"* ]]
    if grep -q SMOKING_PI_ROLE "$SMOKING_PI_ENV_FILE"; then false; fi
    printf 'SMOKING_PI_ROLE=lead\nFLEET_LEAD_MODE=dedicated\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" config set FLEET_LEAD_MODE node
    [ "$status" -eq 2 ]
    [[ "$output" == *"its lead mode is dedicated"* ]]
    run "$CLI" config unset FLEET_LEAD_MODE
    [ "$status" -eq 2 ]
    grep -qx 'FLEET_LEAD_MODE=dedicated' "$SMOKING_PI_ENV_FILE"
}

@test "role: a lead refuses its measuring services, turning the lead off, and joining as a probe" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\nFLEET_LEAD_MODE=dedicated\n' > "$SMOKING_PI_ENV_FILE"
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    for name in mcp alerts inference pathmeter; do
        run "$CLI" enable "$name"
        [ "$status" -eq 2 ]
        [[ "$output" == *"$name does not run on a dedicated lead"* ]]
        [[ "$output" == *"smoking-pi role all, then smoking-pi enable $name"* ]]
    done
    run "$CLI" enable fleet
    [ "$status" -eq 2 ]
    [[ "$output" == *"A dedicated lead is no probe of any fleet"* ]]
    run "$CLI" enable dns
    [ "$status" -eq 2 ]
    run "$CLI" dns enable --yes
    [ "$status" -eq 2 ]
    [[ "$output" == *"dns does not run on a dedicated lead"* ]]
    run "$CLI" disable fleet-lead
    [ "$status" -eq 2 ]
    [[ "$output" == *"fleet-lead is what a dedicated lead runs"* ]]
    run "$CLI" fleet join --yes </dev/null
    [ "$status" -eq 1 ]
    [[ "$output" == *"This host is a dedicated lead"* ]]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    run compose_calls
    [[ "$output" != *" up "* ]]
    run "$CLI" enable
    [[ "$output" == *"pathmeter  off  "*"not on a dedicated lead"* ]]
    [[ "$output" == *"fleet-lead on   "* ]]
}

@test "role: status, fleet status and url say a lead is a lead; with the role all they are as before" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nFLEET_NODE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" status
    [[ "$output" != *"Role:"* ]]
    run "$CLI" fleet status
    [[ "$output" != *"host role:"* ]]
    run "$CLI" fleet status --json
    [[ "$output" == *'"host_role": "all"'* ]]
    run "$CLI" url
    [[ "$output" == *"Web admin  http://192.0.2.10:8080/"* ]]
    printf 'SMOKING_PI_ROLE=lead\nFLEET_LEAD_MODE=dedicated\nGF_SECURITY_ADMIN_USER=grafadmin\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" status
    [[ "${lines[0]}" == "Role: lead -- a dedicated lead: stores, leads and shows a fleet, measures nothing (smoking-pi role)" ]]
    run "$CLI" fleet status
    [[ "$output" == *"host role:  lead: a dedicated lead, it stores, leads and shows, and measures nothing (smoking-pi role)"* ]]
    run "$CLI" fleet status --json
    [[ "$output" == *'"host_role": "lead"'* ]]
    run "$CLI" url
    [[ "$output" == *"Grafana    http://192.0.2.10:3000/   (user grafadmin)"* ]]
    [[ "$output" != *"Web admin"* ]]
    [[ "$output" != *":8080"* ]]
    run "$CLI"
    [[ "$output" == *"Open:     http://192.0.2.10:3000/   (Grafana, on Fleet – Nodes)"* ]]
}

@test "role --help is its entry in the reference" {
    run "$CLI" role --help
    [ "$status" -eq 0 ]
    [[ "$output" == *"role [all | lead [--stop-measuring] | probe [--lead-grafana URL] [--no-store [--without-alerts] | --store] [--wait S]]"* ]]
    [[ "$output" == *"measures nothing"* ]]
}

@test "role: on a lead the alerts and openclaw commands, and up naming a measuring service, start nothing" {
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\nFLEET_LEAD_MODE=dedicated\n' > "$SMOKING_PI_ENV_FILE"
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    run "$CLI" alerts --telegram --yes </dev/null
    [ "$status" -eq 2 ]
    [[ "$output" == *"alerts does not run on a dedicated lead"* ]]
    run "$CLI" openclaw </dev/null
    [ "$status" -eq 2 ]
    [[ "$output" == *"mcp does not run on a dedicated lead"* ]]
    run "$CLI" up alerter
    [ "$status" -eq 2 ]
    [[ "$output" == *"alerter does not run on a dedicated lead"* ]]
    run "$CLI" up -d --no-deps mcp-server
    [ "$status" -eq 2 ]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    run compose_calls
    [[ "$output" != *" up "* ]]
    # What a lead runs is still started by name.
    run "$CLI" up grafana
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "$output" == *"up -d grafana"* || "$output" == *"up grafana"* ]]
}

@test "role: on a lead COMPOSE_PROFILES keeps influxdb and fleet-lead; role all takes no --stop-measuring" {
    config_setup
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\nFLEET_LEAD_MODE=dedicated\n' > "$SMOKING_PI_ENV_FILE"
    for v in influxdb fleet-lead clickhouse,fleet-lead,influxdb; do
        run "$CLI" config set COMPOSE_PROFILES "$v"
        [ "$status" -eq 2 ]
    done
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet-lead' "$SMOKING_PI_ENV_FILE"
    run "$CLI" config set COMPOSE_PROFILES fleet-lead,influxdb --no-apply
    [ "$status" -eq 0 ]
    run "$CLI" role all --stop-measuring
    [ "$status" -eq 2 ]
    grep -qx 'SMOKING_PI_ROLE=lead' "$SMOKING_PI_ENV_FILE"
}

@test "role: the services up refuses on a lead are exactly those the overlay leaves out" {
    want="$(awk '/^  [a-z-]+:$/ { s = $1; sub(":", "", s) } /profiles: !override \[role-lead-excluded\]/ { print s }' "$REPO/editions/pro/docker-compose.role-lead.yml" | sort | paste -sd' ' -)"
    got="$(bash -c ". '$REPO/cli/lib/role.sh'; echo \"\$ROLE_LEAD_EXCLUDED_SERVICES\"" | tr ' ' '\n' | sort | paste -sd' ' -)"
    [ -n "$want" ]
    [ "$want" = "$got" ]
}

@test "role lead gives the lead its own InfluxDB credential; role all, then disable fleet-lead, deletes it" {
    stub_grafana
    printf 'COMPOSE_PROFILES=influxdb\nTSDB_TYPE=influxdb\nINFLUX_TOKEN=OPERATOR-SENTINEL-TOKEN\nGF_SECURITY_ADMIN_PASSWORD=pw\n' > "$SMOKING_PI_ENV_FILE"
    export STUB_INFLUX_ID=i1 STUB_FLEET_LEAD_ID=l1
    export STUB_CRED_ENSURE='{"action": "minted", "auth_id": "0aaa000000000001", "token": "LEAD-CRED-SENTINEL", "user_id": "0ccc000000000001", "users_deleted": 0}'
    run "$CLI" role lead
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_ROLE=lead' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_INFLUX_TOKEN=LEAD-CRED-SENTINEL' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_INFLUX_USER=0ccc000000000001' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"now runs on its own InfluxDB credential"* ]]
    # Minted once the stack runs the role, in a one-off lead container; the
    # operator token only on its stdin.
    run compose_calls
    local up ensure
    up="$(grep -n 'up -d --remove-orphans' <<<"$output" | head -1 | cut -d: -f1)"
    ensure="$(grep -n 'fleet.credential ensure' <<<"$output" | head -1 | cut -d: -f1)"
    [ -n "$up" ] && [ -n "$ensure" ] && [ "$up" -lt "$ensure" ]
    if grep -v '^STUB_' "$DOCKER_LOG.env" | grep -q 'SENTINEL' || grep -q 'SENTINEL' "$DOCKER_LOG"; then false; fi
    run "$CLI" role all
    [ "$status" -eq 0 ]
    # Still the lead (fleet-lead stays on): the credential stays.
    grep -qx 'FLEET_LEAD_INFLUX_TOKEN=LEAD-CRED-SENTINEL' "$SMOKING_PI_ENV_FILE"
    run "$CLI" disable fleet-lead </dev/null
    [ "$status" -eq 0 ]
    grep -q 'fleet.credential remove' "$DOCKER_LOG"
    grep -q '"user_id": "0ccc000000000001"' "$DOCKER_LOG.cred-stdin"
    grep -qx 'FLEET_LEAD_INFLUX_TOKEN=' "$SMOKING_PI_ENV_FILE"
    grep -qx 'FLEET_LEAD_INFLUX_USER=' "$SMOKING_PI_ENV_FILE"
}

# -- The light probe (docs/fleet.md, "A light probe") ---------------------------------------

PROBE_ID=6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b
PROBE_AGENT_OK='{"state":"enrolled","enrolled":true,"data":{"capable":true,"route":null}}'

# An enrolled probe whose data plane sends, with mcp and inference on.
probe_ready() {
    printf 'COMPOSE_PROFILES=influxdb,mcp,alerts,inference,fleet\nFLEET_NODE_ID=%s\nFLEET_LEAD_URLS=https://192.0.2.50:8443\n' "$PROBE_ID" > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_AGENT="$PROBE_AGENT_OK"
}

# A light probe, set.
probe_set() {
    printf 'COMPOSE_PROFILES=influxdb,alerts,fleet\nSMOKING_PI_ROLE=probe\nFLEET_NODE_ID=%s\nFLEET_LEAD_URLS=https://192.0.2.50:8443\n' "$PROBE_ID" > "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_AGENT="$PROBE_AGENT_OK"
}

@test "role probe: its overlay comes after the base and before packaged mode; all and lead never read it" {
    probe_set
    SMOKING_PI_PACKAGED=1 run "$CLI" up
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "$output" == *"-f docker-compose.yml -f docker-compose.role-probe.yml -f docker-compose.packaged.yml up -d"* ]]
    [[ "$output" != *"role-lead.yml"* ]]
    : > "$DOCKER_LOG"
    printf 'COMPOSE_PROFILES=influxdb,fleet\nSMOKING_PI_ROLE=all\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" up
    run compose_calls
    [[ "$output" != *"role-probe.yml"* ]]
    : > "$DOCKER_LOG"
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" up
    run compose_calls
    [[ "$output" != *"role-probe.yml"* ]]
}

@test "role probe: an enrolled probe that sends loses Grafana, the MCP server and inference, and nothing else" {
    probe_ready
    run "$CLI" role probe
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_ROLE=probe' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,alerts,fleet' "$SMOKING_PI_ENV_FILE"
    grep -qx "FLEET_NODE_ID=$PROBE_ID" "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Turned off (a light probe does not run them): mcp inference"* ]]
    [[ "$output" == *"Assistants connected to this host's MCP server"* ]]
    [[ "$output" == *"SmokePing's own graphs on port 80"* ]]
    # No lead Grafana given: no link is guessed, the command to give it is said.
    if grep -q FLEET_LEAD_GRAFANA_URL "$SMOKING_PI_ENV_FILE"; then false; fi
    [[ "$output" == *"alerts carry no Grafana link"* ]]
    [[ "$output" == *"smoking-pi links --lead-grafana http://192.0.2.50:3000"* ]]
    [[ "$output" == *"Not when that lead listens with 'fleet lead listen public'"* ]]
    run compose_calls
    [[ "$output" == *"-f docker-compose.yml -f docker-compose.role-probe.yml up -d --remove-orphans"* ]]
    # Nothing is deleted: no volume removed.
    if grep -q 'volume rm' "$DOCKER_LOG"; then false; fi
    run "$CLI" role probe
    [[ "$output" == *"already probe: nothing changed"* ]]
}

@test "role probe: the tunnel to Grafana goes with Grafana, and the role all does not bring it back" {
    probe_ready
    sed -i 's/^COMPOSE_PROFILES=.*/&,tunnel/' "$SMOKING_PI_ENV_FILE"
    run "$CLI" role probe
    [ "$status" -eq 0 ]
    if grep -q '^COMPOSE_PROFILES=.*tunnel' "$SMOKING_PI_ENV_FILE"; then false; fi
    run "$CLI" role all
    [ "$status" -eq 0 ]
    if grep -q '^COMPOSE_PROFILES=.*tunnel' "$SMOKING_PI_ENV_FILE"; then false; fi
}

@test "role probe --lead-grafana writes where the lead's Grafana is, and names this node's view there" {
    probe_ready
    run "$CLI" role probe --lead-grafana http://lead.example.net:3000/
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_GRAFANA_URL=http://lead.example.net:3000' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Dashboards: on its lead: http://lead.example.net:3000/d/fleet-node-overview-v1?var-node=node-$PROBE_ID"* ]]
    [[ "$output" != *"alerts carry no Grafana link"* ]]
    # A bad address is refused before anything changes.
    probe_ready
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    for bad in lead.example.net:3000 http://localhost:3000 'http://lead.example.net:3000/?x=1' http:// \
            http://0.0.0.0:3000 http://127.0.0.2:3000 http://lead.example.net:abc 'http://[::1]:3000'; do
        run "$CLI" role probe --lead-grafana "$bad"
        [ "$status" -eq 2 ]
    done
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    # A name that only starts like a loopback address is a name.
    run "$CLI" role probe --lead-grafana http://127.example.net:3000
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_GRAFANA_URL=http://127.example.net:3000' "$SMOKING_PI_ENV_FILE"
    # `off` is "no link", as for `links --lead-grafana off`.
    probe_ready
    run "$CLI" role probe --lead-grafana off
    [ "$status" -eq 0 ]
    if grep -q '^FLEET_LEAD_GRAFANA_URL=.' "$SMOKING_PI_ENV_FILE"; then false; fi
    [[ "$output" == *"alerts carry no Grafana link"* ]]
    run "$CLI" role all --lead-grafana http://lead.example.net:3000
    [ "$status" -eq 2 ]
    run "$CLI" role probe --stop-measuring
    [ "$status" -eq 2 ]
}

@test "role probe refuses, changing nothing, unless an enrolled probe whose data plane sends, on InfluxDB, leading no fleet" {
    refused() {
        cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
        : > "$DOCKER_LOG"
        run "$CLI" role probe
        [ "$status" -eq 1 ]
        [[ "$output" == *"$1"* ]]
        [[ "$output" == *"Nothing was changed"* ]]
        cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
        if compose_calls | grep -q ' up '; then false; fi
    }
    probe_ready
    sed -i 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=influxdb,mcp/' "$SMOKING_PI_ENV_FILE"
    refused "its fleet agent is off"
    probe_ready
    sed -i 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=influxdb,fleet,fleet-lead/' "$SMOKING_PI_ENV_FILE"
    refused "This host leads a fleet"
    [[ "$output" == *"the active lead, or a standby"* ]]
    probe_ready
    sed -i 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=clickhouse,fleet/' "$SMOKING_PI_ENV_FILE"
    refused "runs ClickHouse, which has no data plane"
    probe_ready
    unset STUB_FLEET_AGENT
    refused "could not be checked: its fleet agent is not running"
    probe_ready
    export STUB_FLEET_AGENT='{"state":"not_enrolled","enrolled":false}'
    refused "not an enrolled probe now (its state: not_enrolled)"
    probe_ready
    export STUB_FLEET_AGENT='{"state":"enrolled","enrolled":true,"data":{"capable":false,"why_not":"INFLUX_ORG, INFLUX_BUCKET or INFLUX_TOKEN is empty"}}'
    refused "data plane cannot send (INFLUX_ORG, INFLUX_BUCKET or INFLUX_TOKEN is empty)"
    probe_ready
    export STUB_FLEET_AGENT='{"state":"enrolled","enrolled":true,"data":{"capable":true,"route":"the lead has named no store for this node yet"}}'
    refused "sends nothing to its lead now (the lead has named no store for this node yet)"
    probe_ready
    printf 'OPENCLAW_PUSH=agent\n' >> "$SMOKING_PI_ENV_FILE"
    refused "OpenClaw's automations"
    [[ "$output" == *"smoking-pi openclaw --push message"* ]]
    # A dedicated lead: it measures nothing, so it is no probe.
    printf 'COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\nFLEET_LEAD_MODE=dedicated\n' > "$SMOKING_PI_ENV_FILE"
    refused "This host is a dedicated lead"
    SMOKING_PI_EDITION=basic run "$CLI" role probe
    [ "$status" -eq 2 ]
}

@test "role: a light probe goes to lead only through all; a lead to probe is refused (above)" {
    probe_set
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    run "$CLI" role lead --stop-measuring
    [ "$status" -eq 1 ]
    [[ "$output" == *"This host is a light probe"* ]]
    [[ "$output" == *"smoking-pi role all"*"smoking-pi fleet leave"*"smoking-pi role lead"* ]]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
}

@test "role all on a light probe brings Grafana back over its volume, without the overlay; mcp and inference stay off" {
    probe_set
    run "$CLI" role all
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_ROLE=all' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,alerts,fleet' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Grafana and its own dashboards are back, over Grafana's kept volume"* ]]
    [[ "$output" == *"smoking-pi enable mcp, smoking-pi enable inference"* ]]
    [[ "$output" != *"FLEET_LEAD_MODE"* ]]
    run compose_calls
    [[ "$output" == *"-f docker-compose.yml up -d --remove-orphans"* ]]
    [[ "$output" != *"role-probe.yml"* ]]
    if grep -q 'volume rm' "$DOCKER_LOG"; then false; fi
}

@test "role probe: what a light probe does not run is refused by name, and so is leaving its fleet or leading one" {
    probe_set
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    for name in mcp inference; do
        run "$CLI" enable "$name"
        [ "$status" -eq 2 ]
        [[ "$output" == *"$name does not run on a light probe"* ]]
        [[ "$output" == *"smoking-pi role all, then smoking-pi enable $name"* ]]
    done
    run "$CLI" enable fleet-lead
    [ "$status" -eq 2 ]
    [[ "$output" == *"fleet-lead does not run on a light probe"* ]]
    run "$CLI" disable fleet
    [ "$status" -eq 2 ]
    [[ "$output" == *"smoking-pi role all, then smoking-pi disable fleet"* ]]
    run "$CLI" fleet leave --force
    [ "$status" -eq 1 ]
    [[ "$output" == *"smoking-pi role all, then smoking-pi fleet leave"* ]]
    for cmd in "fleet init --yes --url https://192.0.2.10:8443" "fleet lead join --url https://192.0.2.10:8443 --yes" "fleet lead promote --yes"; do
        # shellcheck disable=SC2086
        run "$CLI" $cmd </dev/null
        [ "$status" -eq 1 ]
        [[ "$output" == *"This host is a light probe (no Grafana)"* ]]
    done
    run "$CLI" openclaw </dev/null
    [ "$status" -eq 2 ]
    [[ "$output" == *"mcp does not run on a light probe"* ]]
    run "$CLI" connect claude </dev/null
    [ "$status" -eq 2 ]
    [[ "$output" == *"mcp does not run on a light probe"* ]]
    for svc in grafana mcp-server inference; do
        run "$CLI" up -d "$svc"
        [ "$status" -eq 2 ]
        [[ "$output" == *"$svc does not run on a light probe"* ]]
    done
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    run compose_calls
    [[ "$output" != *" up "* ]]
    # Measuring services are still started by name.
    run "$CLI" up -d smokeping
    [ "$status" -eq 0 ]
    run "$CLI" enable
    [[ "$output" == *"mcp        off  "*"not on a light probe"* ]]
    [[ "$output" == *"fleet      on   "* ]]
}

@test "role probe: COMPOSE_PROFILES keeps influxdb and fleet, and takes neither clickhouse nor fleet-lead" {
    config_setup
    probe_set
    for v in influxdb fleet influxdb,fleet,fleet-lead clickhouse,fleet,influxdb; do
        run "$CLI" config set COMPOSE_PROFILES "$v"
        [ "$status" -eq 2 ]
        [[ "$output" == *"A light probe needs influxdb and fleet"* ]]
    done
    grep -qx 'COMPOSE_PROFILES=influxdb,alerts,fleet' "$SMOKING_PI_ENV_FILE"
    run "$CLI" config set COMPOSE_PROFILES fleet,influxdb --no-apply
    [ "$status" -eq 0 ]
    run "$CLI" config set SMOKING_PI_ROLE all
    [ "$status" -eq 2 ]
    [[ "$output" == *"smoking-pi role all | lead | probe"* ]]
    # OpenClaw's automations need the MCP server a light probe does not run.
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    for k in OPENCLAW_PUSH OPENCLAW_WEEKLY; do
        run "$CLI" config set "$k" agent --no-apply
        [ "$status" -eq 2 ]
        [[ "$output" == *"$k=agent calls this host's MCP server"* ]]
    done
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
}

@test "role probe: status, url, the brief, fleet status, links and the Avahi record say there is no Grafana here" {
    probe_set
    run "$CLI" status
    [[ "${lines[0]}" == "Role: probe -- a light probe: measures and sends to its lead, no Grafana here; dashboards on its lead's Grafana"*"smoking-pi links --lead-grafana URL)" ]]
    run "$CLI" url
    [[ "$output" == *"Web admin  http://192.0.2.10:8080/"* ]]
    [[ "$output" == *"Grafana    none here (a light probe): dashboards on its lead's Grafana"* ]]
    [[ "$output" != *":3000/"* ]]
    run "$CLI"
    [[ "$output" == *"Role:     probe -- a light probe: measures and sends to its lead, no Grafana here"* ]]
    [[ "$output" == *"Open:     http://192.0.2.10:8080/   (dashboards on its lead's Grafana"* ]]
    [[ "$output" != *"Grafana on :3000"* ]]
    run "$CLI" fleet status
    [[ "$output" == *"host role:  probe: a light probe, it measures and sends, and shows nothing of its own"* ]]
    run "$CLI" fleet status --json
    [[ "$output" == *'"host_role": "probe"'* ]]
    run "$CLI" role
    [[ "$output" == *"Role: probe: a light probe"* ]]
    [[ "$output" == *"Change: smoking-pi role all"* ]]
    run "$CLI" links
    [[ "$output" == *"Grafana:       none (a light probe has none; the lead's: smoking-pi links --lead-grafana http://LEAD:3000)"* ]]
    printf 'GF_SECURITY_ADMIN_USER=grafadmin\nFLEET_LEAD_GRAFANA_URL=http://lead.example.net:3000\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" status
    [[ "${lines[0]}" == *"dashboards on its lead: http://lead.example.net:3000/d/fleet-node-overview-v1?var-node=node-$PROBE_ID" ]]
    run "$CLI" url
    [[ "$output" == *"Grafana    none here (a light probe): dashboards on its lead: http://lead.example.net:3000/d/fleet-node-overview-v1?var-node=node-$PROBE_ID"* ]]
}

@test "role probe: the Avahi record and the quick tunnels leave Grafana out; a lead's tunnels are Grafana's alone" {
    probe_set
    export SMOKING_PI_AVAHI_FILE="$BATS_TEST_TMPDIR/avahi/smoking-pi.service"
    mkdir -p "$BATS_TEST_TMPDIR/avahi"
    run "$CLI" up
    [ "$status" -eq 0 ]
    [ -f "$SMOKING_PI_AVAHI_FILE" ]
    if grep -q 'grafana=3000' "$SMOKING_PI_AVAHI_FILE"; then false; fi
    grep -q '<port>8080</port>' "$SMOKING_PI_AVAHI_FILE"
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"
    run "$CLI" up
    grep -q 'grafana=3000' "$SMOKING_PI_AVAHI_FILE"
    # The quick tunnels: one per page this host's role runs.
    pages() {
        printf '%b' "$1" > "$SMOKING_PI_ENV_FILE"
        SMOKING_PI_EDITION=pro ENV_FILE="$SMOKING_PI_ENV_FILE" bash -c \
            ". '$REPO/cli/lib/env.sh'; . '$REPO/cli/lib/core.sh'; . '$REPO/cli/lib/tunnel.sh'; tunnel_targets pro" | cut -d' ' -f1 | paste -sd' ' -
    }
    [ "$(pages 'SMOKING_PI_ROLE=probe\n')" = "smokeping webadmin" ]
    [ "$(pages 'SMOKING_PI_ROLE=lead\n')" = "grafana" ]
    [ "$(pages '')" = "smokeping webadmin grafana" ]
}

@test "role: the services up refuses on a light probe are exactly those its overlay leaves out" {
    want="$(awk '/^  [a-z-]+:$/ { s = $1; sub(":", "", s) } /profiles: !override \[role-probe-excluded\]/ { print s }' "$REPO/editions/pro/docker-compose.role-probe.yml" | sort | paste -sd' ' -)"
    got="$(bash -c ". '$REPO/cli/lib/role.sh'; echo \"\$ROLE_PROBE_EXCLUDED_SERVICES\"" | tr ' ' '\n' | sort | paste -sd' ' -)"
    [ "$want" = "cloudflared grafana inference mcp-server" ]
    [ "$want" = "$got" ]
    # ...and the profiles it turns off are those services' profiles.
    for name in $(bash -c ". '$REPO/cli/lib/role.sh'; echo \"\$ROLE_PROBE_EXCLUDED_PROFILES\""); do
        grep -q "^ *profiles: \[$name\]" "$REPO/editions/pro/docker-compose.yml"
    done
}

@test "role probe: backup and purge take Grafana's kept volume too, when it exists; restore puts a backup's back" {
    probe_set
    run "$CLI" backup "$BATS_TEST_TMPDIR/bk"
    [ "$status" -eq 0 ]
    grep -qx 'volume=grafana-data=pro_grafana-data' "$BATS_TEST_TMPDIR/bk/manifest"
    [ -f "$BATS_TEST_TMPDIR/bk/volumes/grafana-data.tgz" ]
    # Rendered with the role's left-out services, never started: the stack
    # comes back through the overlay.
    grep -q 'COMPOSE_PROFILES=influxdb,alerts,fleet,role-probe-excluded' "$DOCKER_LOG.env"
    run compose_calls
    [[ "$output" == *"-f docker-compose.role-probe.yml up -d"* ]]
    if compose_calls | grep 'up -d' | grep -qv 'role-probe.yml'; then false; fi
    # A Grafana volume that was never created is not made by the backup,
    # and that is no news.
    rm -rf "$BATS_TEST_TMPDIR/bk"; : > "$DOCKER_LOG"
    cp "$BATS_TEST_TMPDIR/bin/docker" "$BATS_TEST_TMPDIR/docker.orig"
    absent_volume pro_grafana-data
    run "$CLI" backup "$BATS_TEST_TMPDIR/bk"
    [ "$status" -eq 0 ]
    if grep -q grafana "$BATS_TEST_TMPDIR/bk/manifest"; then false; fi
    [[ "$output" != *"Could not tell"* ]]
    # Docker not answering is said, never a silent omission.
    rm -rf "$BATS_TEST_TMPDIR/bk"
    cp "$BATS_TEST_TMPDIR/docker.orig" "$BATS_TEST_TMPDIR/bin/docker"
    fail_docker_on "volume inspect pro_grafana-data"
    run "$CLI" backup "$BATS_TEST_TMPDIR/bk"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Could not tell whether pro_grafana-data exists"* ]]
    if grep -q grafana "$BATS_TEST_TMPDIR/bk/manifest"; then false; fi
    grep -qx 'volume=postgres-data=pro_postgres-data' "$BATS_TEST_TMPDIR/bk/manifest"
    run bash -c "echo pro | '$CLI' purge"
    [ "$status" -eq 0 ]
    grep -q 'volume rm pro_postgres-data smokeping-pro-config$' "$DOCKER_LOG"
}

@test "role probe: purge removes Grafana's kept volume; restore fills it even on a probe that never had it" {
    probe_set
    run bash -c "echo pro | '$CLI' purge"
    [ "$status" -eq 0 ]
    grep -q 'volume rm pro_postgres-data pro_grafana-data smokeping-pro-config' "$DOCKER_LOG"
    : > "$DOCKER_LOG"
    probe_set
    make_backup_dir
    tarball "$BATS_TEST_TMPDIR/bk/volumes/grafana-data.tgz"
    fail_docker_on "volume inspect pro_grafana-data"
    run bash -c "echo pro | '$CLI' restore '$BATS_TEST_TMPDIR/bk'"
    [ "$status" -eq 0 ]
    grep -q 'volume create --label com.docker.compose.project=pro --label com.docker.compose.volume=grafana-data pro_grafana-data' "$DOCKER_LOG"
    run compose_calls
    [[ "$output" == *"-f docker-compose.role-probe.yml up -d"* ]]
}

@test "role probe: an upgrade keeps the role, pulls and starts no Grafana, and touches no Grafana API" {
    probe_set
    printf 'GF_SECURITY_ADMIN_PASSWORD=s3cret\n' >> "$SMOKING_PI_ENV_FILE"
    printf '#!/bin/sh\necho "CURL $*" >> "%s"\ncat >/dev/null\necho 200\n' "$DOCKER_LOG" > "$BATS_TEST_TMPDIR/bin/curl"
    chmod +x "$BATS_TEST_TMPDIR/bin/curl"
    SMOKING_PI_VERSION=2.99.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_ROLE=probe' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,alerts,fleet' "$SMOKING_PI_ENV_FILE"
    run compose_calls
    [[ "${lines[0]}" == *"-f docker-compose.yml -f docker-compose.role-probe.yml pull" ]]
    [[ "$output" == *"-f docker-compose.role-probe.yml up -d --remove-orphans"* ]]
    if compose_calls | grep -v 'role-probe.yml'; then false; fi
    if grep -q '^CURL' "$DOCKER_LOG"; then false; fi
    [[ "$output" != *"retired dashboard"* ]]
}

# -- A probe with no store (docs/fleet.md, "A probe with no store") ------------------------

NO_STORE_DRAINED='{"drained": true, "remaining_bytes": 0, "replication": true}'

# A light probe with a store whose agent runs, sends, and has sent it all.
PROBE_AGENT_LEAD_ALERTS='{"state":"enrolled","enrolled":true,"lead_alerts":true,"data":{"capable":true,"route":null}}'

no_store_ready() {
    probe_set
    export STUB_FLEET_AGENT="$PROBE_AGENT_LEAD_ALERTS"
    export STUB_FLEET_AGENT_ID=abc123 STUB_FLEET_DRAIN="$NO_STORE_DRAINED"
    export STUB_RUNNING='postgres\nsmokeping\nnetmeter\nfleet-agent\n'
}

@test "role probe --no-store: writers pause, what they wrote reaches the lead, then InfluxDB and the alerter go" {
    no_store_ready
    run "$CLI" role probe --no-store
    [ "$status" -eq 0 ]
    grep -qx 'MEASUREMENT_SINK=spool' "$SMOKING_PI_ENV_FILE"
    grep -qx 'SMOKING_PI_ROLE=probe' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Measuring pauses (smokeping netmeter)"* ]]
    [[ "$output" == *"Everything it measured is on the lead."* ]]
    [[ "$output" == *"Its lead alerts for this probe"* ]]
    [[ "$output" == *"InfluxDB's volume is kept"* ]]
    run compose_calls
    # Paused, drained, then the stack with both overlays.
    [[ "$output" == *"stop smokeping netmeter"* ]]
    [[ "$output" == *"exec -T fleet-agent python -m fleet.drain --timeout 600"* ]]
    [[ "$output" == *"-f docker-compose.yml -f docker-compose.role-probe.yml -f docker-compose.role-probe-no-store.yml up -d --remove-orphans"* ]]
    if grep -q 'volume rm' "$DOCKER_LOG"; then false; fi
    # From then on every command reads the no-store overlay, an upgrade too.
    : > "$DOCKER_LOG"
    SMOKING_PI_VERSION=2.99.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    grep -qx 'MEASUREMENT_SINK=spool' "$SMOKING_PI_ENV_FILE"
    run compose_calls
    [[ "$output" == *"-f docker-compose.role-probe-no-store.yml up -d --remove-orphans"* ]]
    if compose_calls | grep -v 'role-probe-no-store.yml'; then false; fi
    run "$CLI" role
    [[ "$output" == *"probe, no store"* ]]
    [[ "$output" == *"role probe --store"* ]]
}

@test "role probe --no-store from the role all: a light probe and no store in one step" {
    probe_ready
    export STUB_FLEET_AGENT_ID=abc123 STUB_FLEET_DRAIN="$NO_STORE_DRAINED" STUB_FLEET_AGENT="$PROBE_AGENT_LEAD_ALERTS"
    run "$CLI" role probe --no-store --wait 30
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_ROLE=probe' "$SMOKING_PI_ENV_FILE"
    grep -qx 'MEASUREMENT_SINK=spool' "$SMOKING_PI_ENV_FILE"
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet' "$SMOKING_PI_ENV_FILE"
    grep -q 'fleet.drain --timeout 30' "$DOCKER_LOG"
}

@test "role probe --no-store refuses, changing nothing: a lead, ClickHouse, no fleet, not sending, not drained" {
    no_store_ready
    before="$(cat "$SMOKING_PI_ENV_FILE")"
    for profiles in influxdb,fleet,fleet-lead clickhouse,fleet influxdb; do
        sed -i "s/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=$profiles/" "$SMOKING_PI_ENV_FILE"
        run "$CLI" role probe --no-store
        [ "$status" -eq 1 ]
        [[ "$output" == *"Nothing was changed"* ]]
        if grep -q MEASUREMENT_SINK "$SMOKING_PI_ENV_FILE"; then false; fi
    done
    printf '%s\n' "$before" > "$SMOKING_PI_ENV_FILE"
    STUB_FLEET_AGENT='{"state":"enrolled","enrolled":true,"data":{"capable":true,"route":"the lead refused the token"}}' \
        run "$CLI" role probe --no-store
    [ "$status" -eq 1 ]
    [[ "$output" == *"sends nothing to its lead now"* ]]
    # Not everything reached the lead in time: the writers run again.
    : > "$DOCKER_LOG"
    STUB_FLEET_DRAIN='{"drained": false, "remaining_bytes": 4096, "replication": true}' STUB_FLEET_DRAIN_RC=1 \
        run "$CLI" role probe --no-store
    [ "$status" -eq 1 ]
    [[ "$output" == *"4096 bytes of measurements had not reached the lead"* ]]
    [ "$(cat "$SMOKING_PI_ENV_FILE")" = "$before" ]
    run compose_calls
    [[ "$output" == *"stop smokeping netmeter"* ]]
    [[ "$output" == *"start smokeping netmeter"* ]]
    [[ "$output" != *"up -d"* ]]
    # No agent running: nothing paused at all.
    : > "$DOCKER_LOG"
    STUB_FLEET_AGENT_ID= run "$CLI" role probe --no-store
    [ "$status" -eq 1 ]
    [[ "$output" == *"The fleet agent is not running"* ]]
    if grep -q ' stop ' "$DOCKER_LOG"; then false; fi
    # --no-store and --store belong to role probe; the sink is the role's.
    run "$CLI" role all --no-store
    [ "$status" -eq 2 ]
    cp "$REPO/editions/pro/.env.template" "$STUB_HOME/editions/pro/"
    run "$CLI" config set MEASUREMENT_SINK spool
    [ "$status" -eq 2 ]
    [[ "$output" == *"role probe --no-store"* ]]
}

@test "role probe --store and role all: the spool reaches the lead first, then InfluxDB is back over its volume" {
    no_store_ready
    printf 'MEASUREMENT_SINK=spool\n' >> "$SMOKING_PI_ENV_FILE"
    sed -i 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=influxdb,fleet/' "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_DRAIN='{"drained": true, "remaining_bytes": 0, "replication": false, "spool": true}'
    run "$CLI" role probe --store
    [ "$status" -eq 0 ]
    grep -qx 'MEASUREMENT_SINK=influxdb' "$SMOKING_PI_ENV_FILE"
    grep -qx 'SMOKING_PI_ROLE=probe' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Its own alerts are off, as they were before no store"* ]]
    run compose_calls
    [[ "$output" == *"fleet.drain"* ]]
    [[ "$(compose_calls | tail -2)" != *"role-probe-no-store.yml"* ]]
    # A spool that does not drain keeps the probe with no store.
    sed -i 's/^MEASUREMENT_SINK=.*/MEASUREMENT_SINK=spool/' "$SMOKING_PI_ENV_FILE"
    STUB_FLEET_DRAIN='{"drained": false, "remaining_bytes": 512, "replication": false, "spool": true}' \
        run "$CLI" role all
    [ "$status" -eq 1 ]
    grep -qx 'SMOKING_PI_ROLE=probe' "$SMOKING_PI_ENV_FILE"
    grep -qx 'MEASUREMENT_SINK=spool' "$SMOKING_PI_ENV_FILE"
    run "$CLI" role all
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_ROLE=all' "$SMOKING_PI_ENV_FILE"
    grep -qx 'MEASUREMENT_SINK=influxdb' "$SMOKING_PI_ENV_FILE"
}

@test "role probe --no-store: what it does not run is refused by name, and the overlay leaves out exactly that" {
    no_store_ready
    printf 'MEASUREMENT_SINK=spool\n' >> "$SMOKING_PI_ENV_FILE"
    run "$CLI" enable alerts
    [ "$status" -ne 0 ]
    [[ "$output" == *"Its lead alerts for it"* ]]
    for svc in influxdb alerter; do
        run "$CLI" up "$svc"
        [ "$status" -eq 2 ]
    done
    # MEASUREMENT_SINK=spool means nothing on a host that is not a light probe.
    sed -i 's/^SMOKING_PI_ROLE=.*/SMOKING_PI_ROLE=all/' "$SMOKING_PI_ENV_FILE"
    : > "$DOCKER_LOG"
    run "$CLI" up
    [[ "$(compose_calls)" != *"no-store"* ]]
    want="$(awk '/^  [a-z-]+:$/ { s = $1; sub(":", "", s) } /profiles: !override \[role-probe-excluded\]/ { print s }' "$REPO/editions/pro/docker-compose.role-probe-no-store.yml" | sort | paste -sd' ' -)"
    got="$(bash -c ". '$REPO/cli/lib/role.sh'; echo \"\$ROLE_NO_STORE_EXCLUDED_SERVICES\"" | tr ' ' '\n' | sort | paste -sd' ' -)"
    [ "$want" = "alerter influxdb" ]
    [ "$want" = "$got" ]
}

@test "role probe --no-store: refused while the host alerts and its lead does not say it alerts for it, unless --without-alerts" {
    no_store_ready
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    export STUB_FLEET_AGENT="$PROBE_AGENT_OK"
    run "$CLI" role probe --no-store
    [ "$status" -eq 1 ]
    [[ "$output" == *"not known yet"* ]]
    [[ "$output" == *"role probe --no-store --without-alerts"* ]]
    export STUB_FLEET_AGENT='{"state":"enrolled","enrolled":true,"lead_alerts":false,"data":{"capable":true,"route":null}}'
    run "$CLI" role probe --no-store
    [ "$status" -eq 1 ]
    [[ "$output" == *"lead does not alert for its probes"* ]]
    [[ "$output" == *"A dedicated lead runs no alerter, so it never alerts for a probe: under one, keep this probe's store."* ]]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    run compose_calls
    [[ "$output" != *" stop "* ]]
    run "$CLI" role probe --store --without-alerts
    [ "$status" -eq 2 ]
    run "$CLI" role probe --no-store --without-alerts
    [ "$status" -eq 0 ]
    [[ "$output" == *"Nothing alerts for this host now"* ]]
    grep -qx 'MEASUREMENT_SINK=spool' "$SMOKING_PI_ENV_FILE"
    grep -qx 'NO_STORE_RESTORE_ALERTS=true' "$SMOKING_PI_ENV_FILE"
}

@test "role probe --no-store: with its alerts already off, a lead that does not alert is said, not refused" {
    no_store_ready
    sed -i 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=influxdb,fleet/' "$SMOKING_PI_ENV_FILE"
    export STUB_FLEET_AGENT='{"state":"enrolled","enrolled":true,"lead_alerts":false,"data":{"capable":true,"route":null}}'
    run "$CLI" role probe --no-store
    [ "$status" -eq 0 ]
    [[ "$output" == *"Nothing alerts for this host now"* ]]
    if grep -q '^NO_STORE_RESTORE_ALERTS=true' "$SMOKING_PI_ENV_FILE"; then false; fi
    # Back: alerts stay as they were, off, and it says how to turn them on.
    run "$CLI" role probe --store
    [ "$status" -eq 0 ]
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"enable alerts turns them on"* ]]
}

@test "role probe --no-store in packaged mode: its overlay comes after packaged mode, so the spool survives SmokePing's !override" {
    no_store_ready
    printf 'MEASUREMENT_SINK=spool\n' >> "$SMOKING_PI_ENV_FILE"
    cp "$REPO/editions/pro/docker-compose.packaged.yml" "$STUB_HOME/editions/pro/"
    SMOKING_PI_PACKAGED=1 run "$CLI" up
    [ "$status" -eq 0 ]
    run compose_calls
    [[ "$output" == *"-f docker-compose.role-probe.yml -f docker-compose.packaged.yml -f docker-compose.role-probe-no-store.yml up -d"* ]]
}

@test "fleet status: says whether the lead alerts for this probe, as role probe --no-store reads it" {
    no_store_ready
    run "$CLI" fleet status --json
    [ "$status" -eq 0 ]
    [ "$(echo "$output" | python3 -c 'import json,sys; print(json.load(sys.stdin)["lead_alerts"])')" = True ]
    run "$CLI" fleet status
    [[ "$output" == *"lead alerts: yes"* ]]
    export STUB_FLEET_AGENT="$PROBE_AGENT_OK"
    run "$CLI" fleet status --json
    [ "$(echo "$output" | python3 -c 'import json,sys; print(json.load(sys.stdin)["lead_alerts"])')" = None ]
    run "$CLI" fleet status
    [[ "$output" == *"lead alerts: not known yet"* ]]
    [[ "$output" != *"episode traces:"* ]]
}

@test "fleet status: on a probe with no store and a path meter, says whether the lead tells of loss episodes" {
    no_store_ready
    export STUB_FLEET_AGENT='{"state":"enrolled","enrolled":true,"lead_alerts":true,"episodes_told":true,"data":{"capable":true,"route":null}}'
    run "$CLI" fleet status
    [[ "$output" == *"episode traces: yes"* ]]
    run "$CLI" fleet status --json
    [ "$(echo "$output" | python3 -c 'import json,sys; print(json.load(sys.stdin)["episodes_told"])')" = True ]
    export STUB_FLEET_AGENT='{"state":"enrolled","enrolled":true,"lead_alerts":true,"episodes_told":false,"data":{"capable":true,"route":null}}'
    run "$CLI" fleet status
    [[ "$output" == *"episode traces: no (the lead does not say"* ]]
}

@test "role probe --store and role all: the alerts no store turned off come back on" {
    no_store_ready
    run "$CLI" role probe --no-store
    [ "$status" -eq 0 ]
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet' "$SMOKING_PI_ENV_FILE"
    run "$CLI" role probe --store
    [ "$status" -eq 0 ]
    grep -qx 'COMPOSE_PROFILES=influxdb,fleet,alerts' "$SMOKING_PI_ENV_FILE"
    grep -qx 'NO_STORE_RESTORE_ALERTS=' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Turned on again"* ]]
    [[ "$output" == *"Its own alerts are on, as they were before no store"* ]]
    run "$CLI" role probe --no-store
    [ "$status" -eq 0 ]
    run "$CLI" role all
    [ "$status" -eq 0 ]
    grep -qx 'SMOKING_PI_ROLE=all' "$SMOKING_PI_ENV_FILE"
    grep -q '^COMPOSE_PROFILES=.*alerts' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"gap marked as this switch, not as loss"* ]]
    # A failed drain back changes nothing: alerts stay off, the mark stays.
    run "$CLI" role probe --no-store
    export STUB_FLEET_DRAIN='{"drained": false, "remaining_bytes": 4096, "spool": true}'
    run "$CLI" role probe --store
    [ "$status" -eq 1 ]
    grep -qx 'NO_STORE_RESTORE_ALERTS=true' "$SMOKING_PI_ENV_FILE"
    grep -qx 'MEASUREMENT_SINK=spool' "$SMOKING_PI_ENV_FILE"
}

@test "role probe --no-store and --store: the pause is an upgrade-style window, written where the points go" {
    no_store_ready
    export STUB_INFLUX_ID="$INFLUX_C" STUB_SPOOL_MARK=1
    SMOKING_PI_VERSION=2.68.0 run "$CLI" role probe --no-store
    [ "$status" -eq 0 ]
    # Going: the start into InfluxDB (replicated) before the writers stop,
    # the end into the spool (shipped) after the stack is up.
    grep -Eqx 'upgrade,phase=start,change=no_store,from_version=2\.68\.0,to_version=2\.68\.0 value=1 [0-9]{19}' "$DOCKER_LOG.stdin"
    grep -Eqx 'upgrade,phase=end,change=no_store,from_version=2\.68\.0,to_version=2\.68\.0,result=ok value=1 [0-9]{19}' "$DOCKER_LOG.spool"
    start=$(grep -n '^docker exec -i infx1 ' "$DOCKER_LOG" | head -1 | cut -d: -f1)
    stop=$(grep -n ' stop smokeping' "$DOCKER_LOG" | head -1 | cut -d: -f1)
    up=$(grep -n ' up -d --remove-orphans' "$DOCKER_LOG" | tail -1 | cut -d: -f1)
    end=$(grep -n 'exec -T fleet-agent python -c' "$DOCKER_LOG" | tail -1 | cut -d: -f1)
    [ "$start" -lt "$stop" ] && [ "$up" -lt "$end" ]
    : > "$DOCKER_LOG"; : > "$DOCKER_LOG.stdin"; : > "$DOCKER_LOG.spool"
    # Coming back: the start into the spool (drained to the lead first),
    # the end into InfluxDB.
    SMOKING_PI_VERSION=2.68.0 run "$CLI" role probe --store
    [ "$status" -eq 0 ]
    grep -Eqx 'upgrade,phase=start,change=store,from_version=2\.68\.0,to_version=2\.68\.0 value=1 [0-9]{19}' "$DOCKER_LOG.spool"
    grep -Eqx 'upgrade,phase=end,change=store,from_version=2\.68\.0,to_version=2\.68\.0,result=ok value=1 [0-9]{19}' "$DOCKER_LOG.stdin"
    start=$(grep -n 'exec -T fleet-agent python -c' "$DOCKER_LOG" | head -1 | cut -d: -f1)
    drain=$(grep -n 'fleet.drain' "$DOCKER_LOG" | head -1 | cut -d: -f1)
    [ "$start" -lt "$drain" ]
    # A drain that fails closes the window as failed, where it opened.
    : > "$DOCKER_LOG.stdin"
    export STUB_FLEET_DRAIN='{"drained": false, "remaining_bytes": 4096, "replication": true}'
    run "$CLI" role probe --no-store
    [ "$status" -eq 1 ]
    grep -Eq 'upgrade,phase=end,change=no_store,.*,result=failed value=1' "$DOCKER_LOG.stdin"
}

@test "role probe --no-store --lead-grafana: a bad address is refused before anything pauses" {
    no_store_ready
    cp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    run "$CLI" role probe --no-store --lead-grafana ftp://192.0.2.50:3000
    [ "$status" -eq 2 ]
    cmp "$SMOKING_PI_ENV_FILE" "$BATS_TEST_TMPDIR/before"
    run compose_calls
    [[ "$output" != *" stop "* ]]
    [[ "$output" != *"fleet.drain"* ]]
    run "$CLI" role probe --no-store --lead-grafana http://192.0.2.50:3000
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_GRAFANA_URL=http://192.0.2.50:3000' "$SMOKING_PI_ENV_FILE"
}

@test "role probe --store --leave-unsent: a lead that is gone does not lock the probe in no store, and nothing is deleted" {
    no_store_ready
    run "$CLI" role probe --no-store
    [ "$status" -eq 0 ]
    : > "$DOCKER_LOG"
    # The agent is down (the lead gone, the stack stopped): refused, as before.
    export STUB_FLEET_AGENT_ID=""
    run "$CLI" role probe --store
    [ "$status" -eq 1 ]
    grep -qx 'MEASUREMENT_SINK=spool' "$SMOKING_PI_ENV_FILE"
    run "$CLI" role probe --store --leave-unsent
    [ "$status" -eq 0 ]
    grep -qx 'MEASUREMENT_SINK=influxdb' "$SMOKING_PI_ENV_FILE"
    grep -q '^COMPOSE_PROFILES=.*alerts' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"stays in its spool volume, kept"* ]]
    run compose_calls
    [[ "$output" != *"fleet.drain"* ]]
    if grep -q 'volume rm' "$DOCKER_LOG"; then false; fi
    # With the agent up it says how much stays.
    export STUB_FLEET_AGENT_ID=abc123
    run "$CLI" role probe --no-store
    [ "$status" -eq 0 ]
    export STUB_FLEET_DRAIN='{"drained": false, "remaining_bytes": 4096, "spool": true}'
    run "$CLI" role probe --store --leave-unsent
    [ "$status" -eq 0 ]
    [[ "$output" == *"4096 bytes of what this host measured"* ]]
    run "$CLI" role probe --no-store --leave-unsent
    [ "$status" -eq 2 ]
    run "$CLI" role lead --wait 5
    [ "$status" -eq 2 ]
}

@test "upgrade and restart on a probe with no store: the window goes into the spool, and no InfluxDB is waited for" {
    no_store_ready
    run "$CLI" role probe --no-store
    [ "$status" -eq 0 ]
    : > "$DOCKER_LOG"
    export STUB_SPOOL_MARK=1
    SMOKING_PI_VERSION=2.68.0 run "$CLI" upgrade --skip-doctor
    [ "$status" -eq 0 ]
    grep -Eq '^upgrade,phase=start,from_version=[^,]+,to_version=2\.68\.0 value=1 [0-9]{19}$' "$DOCKER_LOG.spool"
    grep -Eq '^upgrade,phase=end,from_version=[^,]+,to_version=2\.68\.0,result=ok value=1 [0-9]{19}$' "$DOCKER_LOG.spool"
    [[ "$output" != *"InfluxDB did not take"* ]]
    : > "$DOCKER_LOG"
    printf '#!/bin/sh\necho SYNC >> "%s"\n' "$DOCKER_LOG" > "$STUB_HOME/editions/pro/sync-influx-token.sh"
    chmod +x "$STUB_HOME/editions/pro/sync-influx-token.sh"
    run "$CLI" restart
    [ "$status" -eq 0 ]
    if grep -q 'exec -T influxdb influx ping\|^SYNC' "$DOCKER_LOG"; then false; fi
}

@test "role probe --store: purge and backup still take the spool volume, even when no running service mounts it" {
    probe_set
    printf 'MEASUREMENT_SINK=influxdb\n' >> "$SMOKING_PI_ENV_FILE"
    run bash -c "echo pro | '$CLI' purge"
    [ "$status" -eq 0 ]
    if grep 'volume rm' "$DOCKER_LOG" | grep -q pro_spool; then false; fi
    : > "$DOCKER_LOG"
    export STUB_SPOOL_VOLUME=1
    run bash -c "echo pro | '$CLI' purge"
    [ "$status" -eq 0 ]
    grep 'volume rm' "$DOCKER_LOG" | grep -q 'pro_spool'
}

@test "links --lead-grafana: written, checked, recreates the readers only on a light probe" {
    probe_set
    run "$CLI" links --lead-grafana http://lead.example.net:3000
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_GRAFANA_URL=http://lead.example.net:3000' "$SMOKING_PI_ENV_FILE"
    [[ "$output" == *"Grafana:       the lead's, this node's Fleet views: http://lead.example.net:3000/d/fleet-node-overview-v1?var-node=node-$PROBE_ID"* ]]
    [[ "$output" == *"Applying: recreating"* ]]
    run "$CLI" links --lead-grafana ftp://lead.example.net
    [ "$status" -eq 2 ]
    grep -qx 'FLEET_LEAD_GRAFANA_URL=http://lead.example.net:3000' "$SMOKING_PI_ENV_FILE"
    run "$CLI" links --lead-grafana off
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_GRAFANA_URL=' "$SMOKING_PI_ENV_FILE"
    # role probe --lead-grafana on a probe already is the same command.
    run "$CLI" role probe --lead-grafana http://lead.example.net:3000
    [ "$status" -eq 0 ]
    grep -qx 'FLEET_LEAD_GRAFANA_URL=http://lead.example.net:3000' "$SMOKING_PI_ENV_FILE"
    # On another role: written, said to be unused, nothing recreated.
    printf 'COMPOSE_PROFILES=influxdb\n' > "$SMOKING_PI_ENV_FILE"; : > "$DOCKER_LOG"
    run "$CLI" links --lead-grafana http://lead.example.net:3000
    [ "$status" -eq 0 ]
    [[ "$output" == *"read on a light probe only"* ]]
    run compose_calls
    [[ "$output" != *" up "* ]]
}

@test "role probe --help and links --help name the options" {
    run "$CLI" role --help
    [[ "$output" == *"probe [--lead-grafana URL]"* ]]
    [[ "$output" == *"a light probe"* ]]
    run "$CLI" links --help
    [[ "$output" == *"--lead-grafana"* ]]
}


# --- fleet dead-letters ------------------------------------------------------

DEAD_LIST='{"groups": [{"hour": "2026-01-31T05:00:00Z", "status": 400, "lines": 12, "bytes": 1300, "held_since": "2026-01-31T05:07:00Z", "tries": 1}, {"hour": "2026-01-31T06:00:00Z", "status": 422, "lines": 3, "bytes": 200, "held_since": "2026-01-31T06:02:00Z", "tries": 2}], "lines": 15, "bytes": 1500}'

@test "fleet dead-letters: lists what the lead refused, by hour, with why, since when and how often" {
    no_store_ready
    export STUB_DEAD_LIST="$DEAD_LIST"
    run "$CLI" fleet dead-letters
    [ "$status" -eq 0 ]
    [[ "$output" == *"Held apart, never deleted: 15 lines"* ]]
    [[ "$output" == *"2026-01-31T05:00:00Z  12 lines (1.3 KiB)  HTTP 400: the lead could not read them"* ]]
    [[ "$output" == *"held since 2026-01-31T05:07:00Z"* ]]
    [[ "$output" == *"refused 2 times"* ]]
    [[ "$output" == *"fleet dead-letters --requeue --all"* ]]
    run "$CLI" fleet dead-letters --json
    [ "$status" -eq 0 ]
    [ "$output" = "$DEAD_LIST" ]
    export STUB_DEAD_LIST='{"groups": [], "lines": 0, "bytes": 0}'
    run "$CLI" fleet dead-letters
    [[ "$output" == *"No dead letters"* ]]
    if grep -q 'volume rm\|delete' "$DOCKER_LOG"; then false; fi
}

@test "fleet dead-letters --requeue: all or by hour, through the agent; never deletes; says what a second refusal does" {
    no_store_ready
    export STUB_DEAD_REQUEUE='{"requeued_lines": 12, "requeued_bytes": 1300, "hours": ["2026-01-31T05:00:00Z"]}'
    run "$CLI" fleet dead-letters --requeue --hour 2026-01-31T05:00:00Z --hour 2026-01-31T06
    [ "$status" -eq 0 ]
    compose_calls | grep -q 'fleet.deadletters requeue --hour 2026-01-31T05:00:00Z --hour 2026-01-31T06:00:00Z'
    [[ "$output" == *"Put back in the sending order: 12 lines (1.3 KiB), hours 2026-01-31T05:00:00Z"* ]]
    [[ "$output" == *"refuses again is held apart again"* ]]
    run "$CLI" fleet dead-letters --requeue --all
    [ "$status" -eq 0 ]
    compose_calls | grep -q 'fleet.deadletters requeue --all'
    # Wrong uses: exit 2, nothing asked of the agent.
    : > "$DOCKER_LOG"
    run "$CLI" fleet dead-letters --requeue
    [ "$status" -eq 2 ]
    run "$CLI" fleet dead-letters --all
    [ "$status" -eq 2 ]
    run "$CLI" fleet dead-letters --requeue --all --hour 2026-01-31T05:00:00Z
    [ "$status" -eq 2 ]
    run "$CLI" fleet dead-letters --requeue --hour yesterday
    [ "$status" -eq 2 ]
    if grep -q 'fleet.deadletters' "$DOCKER_LOG"; then false; fi
}

@test "fleet dead-letters: no agent running, or a spool it cannot read, says so" {
    no_store_ready
    export STUB_FLEET_AGENT_ID=""
    run "$CLI" fleet dead-letters
    [ "$status" -eq 1 ]
    [[ "$output" == *"fleet agent is not running"* ]]
    export STUB_FLEET_AGENT_ID=abc123 STUB_DEAD_LIST='{"error": "database disk image is malformed"}' STUB_DEAD_RC=1
    run "$CLI" fleet dead-letters
    [ "$status" -eq 1 ]
    [[ "$output" == *"The spool could not be read (database disk image is malformed)"* ]]
    # An agent older than the command: no JSON at all.
    export STUB_DEAD_LIST=""
    run "$CLI" fleet dead-letters
    [ "$status" -eq 1 ]
    [[ "$output" == *"upgrade' first"* ]]
    # The agent refusing the arguments is a usage error, not a damaged spool.
    export STUB_DEAD_REQUEUE='{"error": "an hour must be on the hour"}' STUB_DEAD_RC=2
    run "$CLI" fleet dead-letters --requeue --all
    [ "$status" -eq 2 ]
    [[ "$output" == *"refused that: an hour must be on the hour"* ]]
}
