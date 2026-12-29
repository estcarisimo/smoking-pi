#!/bin/bash
# Grafana custom entrypoint.
#
# Responsibilities (all before hand-off):
#   1. Select the datasource provisioning file matching TSDB_TYPE, when possible.
#   2. Optionally reset the admin password on an existing database.
#   3. Give each data source a credential that can only read ("The data
#      sources' credentials" below).
#   4. exec the stock /run.sh so Grafana is PID-adjacent to Docker's signal
#      handling — `docker stop` delivers SIGTERM straight to Grafana instead of
#      timing out and SIGKILLing a backgrounded process.
#
# Datasource selection mechanism
# ------------------------------
# The image keeps a pristine copy of all datasource YAMLs in
# /etc/grafana/datasources-available/. If /etc/grafana/provisioning/datasources
# is writable we clear it and copy in only the file for the selected TSDB.
#
# In editions/pro, docker-compose.yml bind-mounts the repo's
# provisioning/datasources directory READ-ONLY over that path, so the copy is
# impossible. In that case ALL datasource files present in the mount are
# provisioned (currently influxdb.yaml + clickhouse.yaml). This is deliberate
# and documented: influxdb.yaml carries isDefault: true, clickhouse.yaml
# isDefault: false, so there is no default-datasource conflict. In influxdb
# mode the ClickHouse datasource simply shows as "plugin not found" in the UI
# (its plugin is not installed); it does not affect the InfluxDB dashboards.

set -euo pipefail

echo "grafana-entrypoint: starting (TSDB_TYPE=${TSDB_TYPE:-influxdb})"

TSDB_TYPE="${TSDB_TYPE:-influxdb}"
AVAILABLE_DIR="/etc/grafana/datasources-available"
ACTIVE_DIR="/etc/grafana/provisioning/datasources"

BAKED_PLUGINS_DIR="/opt/grafana-plugins"
PLUGINS_DIR="${GF_PATHS_PLUGINS:-/var/lib/grafana/plugins}"
CH_DASHBOARD_DIR="/etc/grafana/provisioning/dashboards-clickhouse"
# Writable provisioning tree used in ClickHouse mode (see below).
ACTIVE_PROV="${GF_PATHS_DATA:-/var/lib/grafana}/provisioning-active"
skip_datasource_selection=0

case "$TSDB_TYPE" in
    clickhouse)
        datasource_file="clickhouse.yaml"

        # The ClickHouse plugin is baked into the image at build time, but
        # /var/lib/grafana is a volume that shadows it at runtime. Stage it in
        # on first boot instead of downloading — a Pi that starts before its
        # network is up would otherwise come up with no datasource plugin.
        if [ -d "$BAKED_PLUGINS_DIR" ] && [ ! -d "$PLUGINS_DIR/grafana-clickhouse-datasource" ]; then
            echo "grafana-entrypoint: staging baked ClickHouse plugin into $PLUGINS_DIR"
            mkdir -p "$PLUGINS_DIR"
            cp -r "$BAKED_PLUGINS_DIR"/. "$PLUGINS_DIR"/ \
                || echo "grafana-entrypoint: warning — could not stage plugins" >&2
        fi

        # ClickHouse mode needs a provisioning tree the influxdb one cannot
        # supply: the ClickHouse dashboards live outside the scanned providers
        # directory, and the InfluxDB provider must NOT load (its dashboards
        # query a datasource that is not configured here).
        #
        # The repo bind-mounts provisioning/ read-only, and Docker cannot even
        # create a mountpoint for a file inside a read-only bind mount, so
        # neither the entrypoint nor a compose overlay can add a provider in
        # place. Build a writable tree instead and point Grafana at it.
        echo "grafana-entrypoint: building ClickHouse provisioning tree in $ACTIVE_PROV"
        rm -rf "$ACTIVE_PROV"
        mkdir -p "$ACTIVE_PROV/datasources" "$ACTIVE_PROV/dashboards"

        # Only the ClickHouse datasource here, so it can safely be the default.
        # The committed file keeps isDefault: false because influxdb mode
        # provisions both files from a read-only mount, and Grafana refuses to
        # start if two datasources claim default. Flip it in our own copy.
        sed 's/^\( *\)isDefault: false/\1isDefault: true/' \
            "$AVAILABLE_DIR/clickhouse.yaml" > "$ACTIVE_PROV/datasources/clickhouse.yaml"

        # Copy any non-dashboard providers (alerting, plugins, ...) verbatim.
        for extra in /etc/grafana/provisioning/*/; do
            name="$(basename "$extra")"
            case "$name" in
                datasources|dashboards|dashboards-clickhouse|dashboards-fleet) continue ;;
            esac
            cp -r "$extra" "$ACTIVE_PROV/$name"
        done

        if [ -f "$CH_DASHBOARD_DIR/dashboard.yaml" ]; then
            cp "$CH_DASHBOARD_DIR/dashboard.yaml" \
               "$ACTIVE_PROV/dashboards/clickhouse-dashboards.yaml"
            echo "grafana-entrypoint: ClickHouse dashboard provider activated"
        else
            echo "grafana-entrypoint: WARNING — no dashboard.yaml in $CH_DASHBOARD_DIR;" \
                 "ClickHouse dashboards will not load" >&2
        fi

        export GF_PATHS_PROVISIONING="$ACTIVE_PROV"
        # The datasource copy below is redundant in this mode.
        skip_datasource_selection=1
        ;;
    *)
        datasource_file="influxdb.yaml"
        ;;
esac

if [ "$skip_datasource_selection" = "1" ]; then
    echo "grafana-entrypoint: datasources provisioned from $ACTIVE_PROV"
elif [ -w "$ACTIVE_DIR" ]; then
    echo "grafana-entrypoint: activating $datasource_file in $ACTIVE_DIR"
    rm -f "$ACTIVE_DIR"/*.yaml "$ACTIVE_DIR"/*.yml 2>/dev/null || true
    cp "$AVAILABLE_DIR/$datasource_file" "$ACTIVE_DIR/$datasource_file"
else
    echo "grafana-entrypoint: $ACTIVE_DIR is read-only (bind mount) — all datasource files in it will be provisioned; isDefault is resolved in the YAML files themselves"
fi

# The Fleet folder (docs/fleet.md, "Seeing the fleet"), on a lead only:
# docker-compose.fleet-lead.yml sets FLEET_VIEWS=on, and nothing else does.
# Off (every standalone install, every node), none of this runs and Grafana
# reads /etc/grafana/provisioning exactly as before. On, the same tree is
# rebuilt writable (as ClickHouse mode does: provisioning/dashboards is a
# read-only bind mount, so a provider cannot be added in place) with one more
# dashboard provider. Its dashboards read the node buckets of this host's
# InfluxDB: a ClickHouse lead has no store, so it gets no Fleet folder.
FLEET_PROV_SRC="/etc/grafana/provisioning/dashboards-fleet/dashboard.yaml"
LEAD_ONLY=0
[ "${SMOKING_PI_ROLE:-}" = lead ] && LEAD_ONLY=1

# A datasource file with every `type: postgres` item left out (each item
# starts at "  - "; the keys before the list are kept as they are).
without_postgres() {
    awk '
        function flush() { if (item && !pg) printf "%s", buf; buf = ""; item = 0; pg = 0 }
        /^  - / { flush(); item = 1; buf = $0 "\n"; next }
        item && /^[^ #]/ { flush() }
        item { buf = buf $0 "\n"; if ($0 ~ /^ +type: *postgres *$/) pg = 1; next }
        { print }
        END { flush() }'
}

# The names of those items, one per line: on a host that was provisioned
# before it became a lead, Grafana keeps a datasource that is only dropped
# from the file, so the lead's file asks for its deletion by name
# (deleteDatasources; deleting one that does not exist is a no-op).
postgres_names() {
    awk '
        function flush() { if (item && pg && name != "") print name; item = 0; pg = 0; name = "" }
        /^  - / { flush(); item = 1 }
        item && /^[^ #]/ { flush() }
        item && /^  - name: / { name = $0; sub(/^  - name: */, "", name) }
        item && /^    name: / { name = $0; sub(/^    name: */, "", name) }
        item && /^ +type: *postgres *$/ { pg = 1 }
        END { flush() }'
}

# A lead's datasource file: $1 without its PostgreSQL items, then a
# deleteDatasources entry for each of them.
lead_datasources() {
    local names name
    without_postgres < "$1"
    names="$(postgres_names < "$1")"
    [ -n "$names" ] || return 0
    printf '\n# A dedicated lead has no PostgreSQL: delete what an earlier role provisioned.\ndeleteDatasources:\n'
    while IFS= read -r name; do
        printf '  - name: %s\n    orgId: 1\n' "$name"
    done <<< "$names"
}

# A request to this Grafana's own API, once it answers: $1 method, $2 path.
# The body, then the HTTP status on the last line ("000": no answer).
# Credentials on stdin (curl -K -), never in argv.
GRAFANA_LOCAL_URL="${GRAFANA_LOCAL_URL:-http://127.0.0.1:3000}"
curl_cfg_quote() { printf '%s' "$1" | sed 's/[\\"]/\\&/g'; }
grafana_call() {
    printf 'url = "%s%s"\nrequest = "%s"\nsilent\nmax-time = 10\nwrite-out = "\\n%%{http_code}"\nuser = "%s:%s"\n' \
        "$GRAFANA_LOCAL_URL" "$2" "$1" \
        "$(curl_cfg_quote "${GF_SECURITY_ADMIN_USER:-admin}")" \
        "$(curl_cfg_quote "${GF_SECURITY_ADMIN_PASSWORD:-}")" \
        | curl -K - 2>/dev/null || printf '\n000'
}

# On a dedicated lead, the folders of the local dashboards ($1: their
# titles, one per line), once Grafana has dropped their dashboards: a host
# that was provisioned before it became a lead keeps them, empty. Each is
# deleted only when empty (no dashboard, no subfolder; Grafana itself
# refuses a folder that holds alert rules or library panels). Grafana drops
# a removed provider's dashboards when it starts, so this waits for its API,
# then looks a few times; a folder that keeps a dashboard of someone's is
# left and named. Runs in the background, so Grafana's start never waits.
lead_folders_cleanup() {
    local titles="$1" tries="${LEAD_CLEANUP_TRIES:-30}" pause="${LEAD_CLEANUP_WAIT:-10}"
    local i=0 listing out code uid title kept answered=0 last=000 why
    while [ "$i" -lt "$tries" ]; do
        i=$((i + 1))
        listing="$(grafana_call GET /api/folders)"; code="${listing##*$'\n'}"
        if [ "$code" != 200 ]; then last="$code"; sleep "$pause"; continue; fi
        answered=1
        kept=""
        # One folder per line ({...} objects, no nesting), uid<TAB>title.
        while IFS=$'\t' read -r uid title; do
            [ -n "$uid" ] || continue
            printf '%s\n' "$titles" | grep -Fqx -- "$title" || continue
            out="$(grafana_call GET "/api/search?folderUIDs=$uid&limit=1")"
            if [ "${out##*$'\n'}" = 200 ] && [ "${out%$'\n'*}" = "[]" ]; then
                out="$(grafana_call DELETE "/api/folders/$uid?forceDeleteRules=false")"
                if [ "${out##*$'\n'}" = 200 ]; then
                    echo "grafana-entrypoint: dedicated lead — removed the empty local folder $title"
                    continue
                fi
            fi
            kept="${kept:+$kept, }$title"
        done < <(printf '%s' "${listing%$'\n'*}" | tr '{' '\n' | awk '
            { u = ""; t = ""
              if (match($0, /"uid":"[^"]*"/)) u = substr($0, RSTART + 7, RLENGTH - 8)
              if (match($0, /"title":"[^"]*"/)) t = substr($0, RSTART + 9, RLENGTH - 10)
              if (u != "" && t != "") print u "\t" t }')
        [ -n "$kept" ] || return 0
        sleep "$pause"
    done
    if [ "$answered" = 0 ] && [ "$last" = 000 ]; then
        echo "grafana-entrypoint: dedicated lead — Grafana's API did not answer; emptied local folders, if any, were not removed" >&2
    elif [ "$answered" = 0 ]; then
        case "$last" in
            401|403) why=" (is GF_SECURITY_ADMIN_PASSWORD Grafana's admin password?)" ;;
            *) why="" ;;
        esac
        echo "grafana-entrypoint: dedicated lead — Grafana's API answered HTTP $last to the folder listing$why; emptied local folders, if any, were not removed" >&2
    else
        echo "grafana-entrypoint: dedicated lead — local folder(s) kept, not empty: $kept (dashboards of yours, or not dropped yet)" >&2
    fi
}

if [ "$LEAD_ONLY" = 1 ] && [ "${FLEET_VIEWS:-}" != "on" ]; then
    echo "grafana-entrypoint: WARNING — dedicated lead, but the Fleet views are off (the fleet-lead profile is off?): Grafana shows its local dashboards, which this host does not feed" >&2
    LEAD_ONLY=0
fi
if [ "${FLEET_VIEWS:-}" = "on" ]; then
    if [ "$TSDB_TYPE" = clickhouse ]; then
        echo "grafana-entrypoint: FLEET_VIEWS is on, but this lead runs ClickHouse (no fleet store): no Fleet folder"
        LEAD_ONLY=0
    elif [ ! -f "$FLEET_PROV_SRC" ]; then
        echo "grafana-entrypoint: WARNING — FLEET_VIEWS is on but $FLEET_PROV_SRC is missing; no Fleet folder" >&2
        LEAD_ONLY=0
    else
        echo "grafana-entrypoint: fleet lead — adding the Fleet dashboard provider in $ACTIVE_PROV"
        rm -rf "$ACTIVE_PROV"
        mkdir -p "$ACTIVE_PROV"
        for extra in /etc/grafana/provisioning/*/; do
            name="$(basename "$extra")"
            case "$name" in
                dashboards-clickhouse|dashboards-fleet) continue ;;
                # A dedicated lead (SMOKING_PI_ROLE=lead, set only by
                # docker-compose.role-lead.yml) measures nothing: no local
                # dashboards, whose every panel would be empty, and no
                # PostgreSQL datasource, whose database is not on this host.
                dashboards) mkdir -p "$ACTIVE_PROV/dashboards"
                            [ "$LEAD_ONLY" = 1 ] && continue
                            # Only the provider file: its path still points
                            # at the dashboards in /etc/grafana/provisioning,
                            # so the JSON (and its bind mount on a clone) is
                            # read where it always was.
                            cp "$extra"dashboard.yaml "$ACTIVE_PROV/dashboards/" ;;
                datasources) if [ "$LEAD_ONLY" = 1 ]; then
                                 mkdir -p "$ACTIVE_PROV/datasources"
                                 lead_datasources "$extra"influxdb.yaml > "$ACTIVE_PROV/datasources/influxdb.yaml"
                             else
                                 cp -r "$extra" "$ACTIVE_PROV/$name"
                             fi ;;
                # Datasources too, as the selection above left them (every
                # file of a read-only mount; the selected one otherwise): the
                # lead's datasources are the same as before it led.
                *) cp -r "$extra" "$ACTIVE_PROV/$name" ;;
            esac
        done
        cp "$FLEET_PROV_SRC" "$ACTIVE_PROV/dashboards/fleet-dashboards.yaml"
        [ "$LEAD_ONLY" = 0 ] || echo "grafana-entrypoint: dedicated lead — the Fleet folder only, and the InfluxDB datasource only"
        export GF_PATHS_PROVISIONING="$ACTIVE_PROV"
    fi
fi

# Re-apply the admin password on an existing database. On first boot Grafana
# itself honors GF_SECURITY_ADMIN_PASSWORD, so this only matters when the
# password in .env changed after the grafana.db volume was created.
# grafana-cli operates directly on the database, so it must run BEFORE the
# server starts.
# Grafana 11 deprecated the standalone `grafana-cli` binary and 13 removed it;
# the CLI now lives behind `grafana cli`. Prefer the subcommand and fall back
# to the old binary so this script also works on older base images. Losing
# this step silently would pin the admin password to whatever the database
# already held, so a failure here is an error, not a passing remark.
# On stdin: as an argument, a password that starts with - reads as an option,
# and ps shows it.
reset_admin_password() {
    if command -v grafana >/dev/null 2>&1; then
        printf '%s\n' "$1" | grafana cli --homepath /usr/share/grafana \
            admin reset-admin-password --password-from-stdin >/dev/null 2>&1 && return 0
    fi
    if command -v grafana-cli >/dev/null 2>&1; then
        printf '%s\n' "$1" | grafana-cli --homepath /usr/share/grafana \
            admin reset-admin-password --password-from-stdin >/dev/null 2>&1 && return 0
    fi
    return 1
}

if [ -n "${GF_SECURITY_ADMIN_PASSWORD:-}" ] && [ -f "${GF_PATHS_DATA:-/var/lib/grafana}/grafana.db" ]; then
    echo "grafana-entrypoint: syncing admin password on existing database"
    if ! reset_admin_password "$GF_SECURITY_ADMIN_PASSWORD"; then
        echo "grafana-entrypoint: ERROR — admin password reset failed; the" \
             "password in the database is unchanged and GF_SECURITY_ADMIN_PASSWORD" \
             "will NOT take effect (continuing)" >&2
    fi
fi

# Best effort: nothing here may stop Grafana from starting (set -e), so an
# empty or missing local tree is an empty list, not a failed loop.
if [ "$LEAD_ONLY" = 1 ] && [ -n "${GF_SECURITY_ADMIN_PASSWORD:-}" ] && command -v curl >/dev/null 2>&1; then
    lead_titles="$(for d in /etc/grafana/provisioning/dashboards/*/; do if [ -d "$d" ]; then basename "$d"; fi; done)"
    if [ -n "$lead_titles" ]; then
        echo "grafana-entrypoint: dedicated lead — removing the local dashboards' folders in the background, once empty"
        lead_folders_cleanup "$lead_titles" &
    fi
elif [ "$LEAD_ONLY" = 1 ]; then
    echo "grafana-entrypoint: dedicated lead — no admin password or no curl: emptied local folders, if any, are left to remove by hand" >&2
fi

# The data sources' credentials
# -----------------------------
# Anyone who can log in to Grafana, a Viewer included, can send any query to
# a data source (POST /api/ds/query). So none of them holds the credential
# that writes: each backend gets a reader of its own, made here, at every
# start, with the stack's own credentials. Grafana's process does not get
# those, so a data source either reads or has no working credential at all.
# The background shells below, which run as Grafana's user, keep them in their
# environment until their backend's reader is in place.
#
# PostgreSQL and ClickHouse: the user grafana_reader. Its password is a hash
# of the backend's own, so Grafana knows it without asking and there is
# nothing to store. InfluxDB 2 chooses its tokens itself and shows each one
# once, so the read token is kept in Grafana's volume, and a new one is made
# when InfluxDB refuses it.
#
# In the background, because the databases may still be starting: Grafana's
# start never waits for them, and a database that comes up late is set up
# then. One process per backend, and a time limit on every call, so that none
# waits for another and each one that fails says so.
READER=grafana_reader
INFLUX_READ_TOKEN_FILE="${GF_PATHS_DATA:-/var/lib/grafana}/influxdb-read-token"

reader_password() { printf 'smoking-pi %s %s' "$READER" "$1" | sha256sum | cut -d' ' -f1; }

# A request to a database: $1 URL, $2 the credential as a curl config line,
# $3 the body (without one, a GET). The answer's body, then the HTTP status
# on the last line ("000": no answer). On stdin (curl -K -), never in argv.
database_call() {
    { printf 'url = "%s"\n%s\n' "$1" "$2"
      printf 'silent\nmax-time = 10\nwrite-out = "\\n%%{http_code}"\n'
      [ -z "${3:-}" ] || printf 'data = "%s"\n' "$(curl_cfg_quote "$3")"
    } | curl -K - 2>/dev/null || printf '\n000'
}

# Each *_reader makes its backend's reader, or finds it made. Status 1: not
# yet, and WHY says what was in the way.
postgres_reader() {
    local error
    # The table is the one the dashboards read. PostgreSQL lets every role
    # make temporary tables and large objects (and, on a database older than
    # version 15, tables), so that is taken back from PUBLIC. The owner is a
    # superuser and needs no grant. A role may change its own password and
    # settings, for every database or for one, so a start sets them back.
    #
    # The connection limit keeps the rest of the server's 100 for the stack:
    # without it a user's queries could shut config-manager and the web admin
    # out. The dashboards need one connection (a variable, in ClickHouse
    # mode). The data source's pool is 5 (maxOpenConns), for a person's own
    # panels. A reload opens a new pool while the old one ends its queries, so
    # there can be 10 for a moment.
    #
    # The role's sessions end first: one that has changed the role and not
    # committed holds the lock that ALTER ROLE needs, and outlives the Grafana
    # that opened it. All are told at once: a wait for each costs 0.1 s or
    # more, and with many of them Grafana was already serving new ones. When
    # PostgreSQL answers late, Grafana may serve some anyway: a try can then end
    # on lock_timeout, and it comes again. A statement_timeout on the role would
    # not keep a session from holding the lock: the role can change that
    # setting, and a DO block can catch the cancellation.
    #
    # No `timeout` around psql: BusyBox's leaves a process behind each time,
    # and Grafana, PID 1 by then, reaps none. The connection's own limits end
    # psql when PostgreSQL does not take the connection or its machine is
    # gone. One case has no limit: a PostgreSQL that is paused or frozen after
    # it took the connection. Its machine still answers for it, so psql waits,
    # and nothing is logged, until PostgreSQL runs again or restarts.
    #
    # The server logs no statement of this session, because ALTER ROLE has the
    # password in it, and sends errors only, because the first line of the
    # output is the log's reason.
    if error="$(PGPASSWORD="$POSTGRES_PASSWORD" \
        PGOPTIONS="-c lock_timeout=5s -c statement_timeout=10s -c client_min_messages=error -c log_statement=none -c log_min_error_statement=panic -c log_min_duration_statement=-1" \
        psql -X -q -v ON_ERROR_STOP=1 -v VERBOSITY=terse \
        "host=postgres user=smokeping dbname=smokeping_targets connect_timeout=10 tcp_user_timeout=10000 keepalives_idle=10 keepalives_interval=5 keepalives_count=2" \
        2>&1 >/dev/null <<'SQL'
\getenv password GRAFANA_POSTGRES_READER_PASSWORD
SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'grafana_reader';
BEGIN;
SELECT 'CREATE ROLE grafana_reader'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'grafana_reader') \gexec
ALTER ROLE grafana_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    CONNECTION LIMIT 10 PASSWORD :'password';
ALTER ROLE grafana_reader RESET ALL;
ALTER ROLE grafana_reader IN DATABASE :"DBNAME" RESET ALL;
GRANT USAGE ON SCHEMA public TO grafana_reader;
GRANT SELECT ON targets TO grafana_reader;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE TEMPORARY ON DATABASE :"DBNAME" FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION lo_creat(integer), lo_create(oid), lo_from_bytea(oid, bytea) FROM PUBLIC;
COMMIT;
SQL
    )"; then return 0; fi
    WHY="${error%%$'\n'*}"
    WHY="${WHY:-PostgreSQL does not answer}"
    return 1
}

clickhouse_reader() {
    local url="http://${CLICKHOUSE_HOST:-clickhouse}:8123/" admin sql
    WHY="ClickHouse does not answer, or refuses CLICKHOUSE_PASSWORD"
    admin="user = \"$(curl_cfg_quote "${CLICKHOUSE_USER:-smokeping}:$CLICKHOUSE_PASSWORD")\""
    # readonly = 2: no write and no DDL, but a query may still carry settings,
    # as the Grafana plugin's do. url(), remote() and the like need grants of
    # their own, which this user does not get.
    for sql in \
        "CREATE USER OR REPLACE $READER IDENTIFIED WITH sha256_password BY '$GRAFANA_CLICKHOUSE_READER_PASSWORD' SETTINGS readonly = 2" \
        "GRANT SELECT ON \`${CLICKHOUSE_DB:-smokeping}\`.* TO $READER"; do
        sql="$(database_call "$url" "$admin" "$sql")"
        [ "${sql##*$'\n'}" = 200 ] || return 1
    done
}

# Grafana read the token's file when it started, or is about to.
influxdb_reload() {
    local answer
    RELOAD_DUE=1
    answer="$(grafana_call POST /api/admin/provisioning/datasources/reload)"
    answer="${answer##*$'\n'}"
    case "$answer" in
        200) RELOAD_DUE="" ;;
        000)
            # No answer. Grafana's first start migrates its database, which
            # took over a minute with five of them at once on a fast machine.
            # Five minutes since this script started is several times that,
            # for a small one. Until then there is nothing to warn of.
            WHY=""
            [ "$SECONDS" -lt 300 ] || WHY="Grafana does not answer, so it has not loaded the new read token"
            return 1 ;;
        401|403)
            # Not again: a wrong password sent every minute locks the account.
            echo "grafana-entrypoint: WARNING — influxdb: Grafana's read-only credential is made, but Grafana refused its admin password and did not load it: restart Grafana" >&2
            exit ;;
        *)
            WHY="Grafana has not loaded the new read token (HTTP $answer)"
            return 1 ;;
    esac
}

RELOAD_DUE=""
influxdb_reader() {
    local url=http://influxdb:8086/api/v2 new="$INFLUX_READ_TOKEN_FILE.new" operator token answer org id
    WHY="InfluxDB does not answer"
    token="$(cat "$INFLUX_READ_TOKEN_FILE")"
    if [ -n "$token" ]; then
        answer="$(database_call "$url/buckets?limit=1" "header = \"Authorization: Token $(curl_cfg_quote "$token")\"")"
        case "${answer##*$'\n'}" in
            200)
                if [ -n "$RELOAD_DUE" ]; then influxdb_reload; return; fi
                return 0 ;;
            401) ;;
            *) return 1 ;;
        esac
    fi
    operator="header = \"Authorization: Token $(curl_cfg_quote "$INFLUX_TOKEN")\""
    answer="$(database_call "$url/orgs" "$operator"$'\n'"url-query = \"org=$(curl_cfg_quote "${INFLUX_ORG:-smokeping}")\"")"
    [ "${answer##*$'\n'}" != 401 ] || WHY="InfluxDB refuses INFLUX_TOKEN"
    [ "${answer##*$'\n'}" = 200 ] || return 1
    org="$(grep -oE '"id": *"[0-9a-f]{16}"' <<< "$answer" | head -n 1 | grep -oE '[0-9a-f]{16}')"
    # InfluxDB keeps each token it makes, so this makes none that has no
    # place: a write of the same size first, and the token deleted if its own
    # write still fails. One case is left: a token whose answer comes after
    # database_call's 10 seconds stays in InfluxDB, unused.
    WHY="Grafana's volume (grafana-data) takes no file: it is full or read-only"
    { printf '%0100d\n' 0 > "$new"; } 2>/dev/null || return 1
    WHY="InfluxDB did not make a read token"
    # Every bucket: a fleet lead makes one per node, when the node enrolls.
    answer="$(database_call "$url/authorizations" "$operator" \
        "{\"orgID\":\"$org\",\"description\":\"smoking-pi grafana: read only\",\"permissions\":[{\"action\":\"read\",\"resource\":{\"type\":\"buckets\",\"orgID\":\"$org\"}}]}")"
    [ "${answer##*$'\n'}" = 201 ] || return 1
    token="$(grep -oE '"token": *"[^"]+"' <<< "$answer" | cut -d'"' -f4)"
    if ! { [ -n "$token" ] && printf '%s\n' "$token" > "$new" && mv -f "$new" "$INFLUX_READ_TOKEN_FILE"; } 2>/dev/null; then
        WHY="the read token could not be kept in Grafana's volume (grafana-data)"
        id="$(grep -oE '"id": *"[0-9a-f]{16}"' <<< "$answer" | head -n 1 | grep -oE '[0-9a-f]{16}')"
        answer="$(database_call "$url/authorizations/$id" "$operator"$'\n''request = "DELETE"')"
        [ "${answer##*$'\n'}" = 204 ] || echo "grafana-entrypoint: WARNING — InfluxDB did not delete the read token it had made for Grafana, so an unused one stays (authorization $id)" >&2
        return 1
    fi
    echo "grafana-entrypoint: InfluxDB made Grafana's read token"
    influxdb_reload
}

# $1: a *_reader step. Again until it is done. After a minute, one line for
# each new reason that it is not.
make_reader() {
    local tries=0 said="" since=$SECONDS
    until "$1"; do
        tries=$((tries + 1))
        if [ "$tries" -le 12 ] && [ $((SECONDS - since)) -lt 60 ]; then sleep 5; continue; fi
        if [ -n "$WHY" ] && [ "$WHY" != "$said" ]; then
            said="$WHY"
            echo "grafana-entrypoint: WARNING — ${1%_reader}: Grafana's read-only credential is not in place yet, so its panels stay empty. $WHY. Still trying." >&2
        fi
        sleep 60
    done
    echo "grafana-entrypoint: ${1%_reader}: Grafana's read-only credential is in place"
}

# What the data source files name, set before Grafana reads them.
GRAFANA_POSTGRES_READER_PASSWORD="$(reader_password "${POSTGRES_PASSWORD:-}")"
GRAFANA_CLICKHOUSE_READER_PASSWORD="$(reader_password "${CLICKHOUSE_PASSWORD:-}")"
# Grafana replaces the variable first and then reads the file it names. Not
# the file in the YAML itself: an image from before this mounts a newer
# checkout's YAML, has no such file, and Grafana would refuse to start.
GRAFANA_INFLUXDB_READ_TOKEN="\$__file{$INFLUX_READ_TOKEN_FILE}"
export GRAFANA_POSTGRES_READER_PASSWORD GRAFANA_CLICKHOUSE_READER_PASSWORD GRAFANA_INFLUXDB_READ_TOKEN
umask_was="$(umask)"; umask 077
[ -e "$INFLUX_READ_TOKEN_FILE" ] || : > "$INFLUX_READ_TOKEN_FILE"
# A dedicated lead has no PostgreSQL.
if [ -n "${POSTGRES_PASSWORD:-}" ] && [ "${SMOKING_PI_ROLE:-}" != lead ]; then make_reader postgres_reader & fi
if [ "$TSDB_TYPE" = clickhouse ]; then
    if [ -n "${CLICKHOUSE_PASSWORD:-}" ]; then make_reader clickhouse_reader & fi
elif [ -n "${INFLUX_TOKEN:-}" ]; then
    make_reader influxdb_reader &
fi
umask "$umask_was"
unset INFLUX_TOKEN POSTGRES_PASSWORD CLICKHOUSE_PASSWORD

echo "grafana-entrypoint: handing off to /run.sh"
exec /run.sh
