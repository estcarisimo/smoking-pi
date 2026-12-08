#!/bin/bash
# Grafana custom entrypoint.
#
# Responsibilities (all before hand-off):
#   1. Select the datasource provisioning file matching TSDB_TYPE, when possible.
#   2. Optionally reset the admin password on an existing database.
#   3. exec the stock /run.sh so Grafana is PID-adjacent to Docker's signal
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

if [ "$LEAD_ONLY" = 1 ] && [ "${FLEET_VIEWS:-}" != "on" ]; then
    echo "grafana-entrypoint: WARNING — dedicated lead, but the Fleet views are off (the fleet-lead profile is off?): Grafana shows its local dashboards, which this host does not feed" >&2
    LEAD_ONLY=0
fi
if [ "${FLEET_VIEWS:-}" = "on" ]; then
    if [ "$TSDB_TYPE" = clickhouse ]; then
        echo "grafana-entrypoint: FLEET_VIEWS is on, but this lead runs ClickHouse (no fleet store): no Fleet folder"
    elif [ ! -f "$FLEET_PROV_SRC" ]; then
        echo "grafana-entrypoint: WARNING — FLEET_VIEWS is on but $FLEET_PROV_SRC is missing; no Fleet folder" >&2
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
                                 without_postgres < "$extra"influxdb.yaml > "$ACTIVE_PROV/datasources/influxdb.yaml"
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
reset_admin_password() {
    if command -v grafana >/dev/null 2>&1; then
        grafana cli --homepath /usr/share/grafana \
            admin reset-admin-password "$1" >/dev/null 2>&1 && return 0
    fi
    if command -v grafana-cli >/dev/null 2>&1; then
        grafana-cli --homepath /usr/share/grafana \
            admin reset-admin-password "$1" >/dev/null 2>&1 && return 0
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

echo "grafana-entrypoint: handing off to /run.sh"
exec /run.sh
