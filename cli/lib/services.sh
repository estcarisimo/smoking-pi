# shellcheck shell=bash
# smoking-pi services: `enable` / `disable`, the optional services by profile.
# Sourced by cli/smoking-pi, never run on its own.

# COMPOSE_PROFILES decides which optional services exist at all, and it
# must list every one in use: a service started once with
# `COMPOSE_PROFILES=mcp docker compose up -d` runs unmanaged, and the next
# `down` + `up -d` silently drops it (.env.template says so at length).
# These commands are the only way the docs tell anyone to change it.

# The optional profiles a person turns on and off, with what each runs.
# The backend profiles (influxdb, clickhouse) are not here: they follow
# TSDB_TYPE, which the data volumes fix at install.
optional_profiles() {
    cat <<'PROFILES'
mcp        MCP server: the assistant tools (docs/mcp-server.md)
alerts     alerting engine (docs/alerting.md; 'smoking-pi alerts' chooses where they go)
inference  EXPERIMENTAL congestion and degradation detectors (docs/inference.md)
pathmeter  EXPERIMENTAL traceroute to every destination, hourly (docs/path.md)
fleet      Fleet node agent: this host reports to a lead (docs/fleet.md)
fleet-lead Fleet lead: other hosts report here (docs/fleet.md)
tunnel     Cloudflare Tunnel to Grafana, behind a login (docs/cloudflare-tunnel-setup.md; same as 'smoking-pi tunnel enable')
dns        DNS observer on port 53 (docs/dns-observer.md; same as 'smoking-pi dns enable')
PROFILES
}

profiles_defined() {
    # The profiles that compose files $@ name. Both spellings in use:
    # `profiles: [mcp]` and a `- alerts` list item. Not a role overlay's
    # `!override [role-...]`, which is for what that role leaves out.
    awk '
        /^ +profiles: *\[/ { s = $0; gsub(/.*\[|\].*/, "", s); n = split(s, a, / *, */)
                              for (i = 1; i <= n; i++) print a[i]; next }
        /^ +profiles: *$/   { inlist = 1; next }
        inlist && /^ +- /   { s = $0; sub(/^ +- +/, "", s); print s; next }
                            { inlist = 0 }
    ' "$@"
}

edition_has_profile() {
    # Whether this edition's compose files define a service under profile $1.
    grep -Fqx -e "$1" <(profiles_defined "$EDITION_DIR"/docker-compose*.yml)
}

# A profile list as Compose reads it: spaces around an item do not count.
profiles_clean() {
    printf '%s' "$1" | awk 'BEGIN { RS = "," }
        { gsub(/^[[:space:]]+|[[:space:]]+$/, "") } $0 != "" { printf "%s%s", sep, $0; sep = "," }'
}

# The list $1 for Compose, which reads `*` as every profile: here it is every
# one that the compose files $2... name except `tunnel`, which publishes Grafana
# and has to be named itself.
profiles_expanded() {
    local list
    list="$(profiles_clean "$1")"; shift
    { profiles_defined "$@" | grep -vx tunnel || true; tr ',' '\n' <<<"$list" | grep -vFx '*' || true; } | sort -u | paste -sd, -
}

profile_on() {
    case ",$(profiles_clean "$(env_get COMPOSE_PROFILES)")," in *",$1,"*) return 0 ;; esac
    return 1
}

services_list() {
    local name desc state any=0
    while read -r name desc; do
        edition_has_profile "$name" || continue
        any=1
        if profile_on "$name"; then state=on; else state=off; fi
        # (A dedicated lead or a light probe runs none of its role's
        # excluded services, whatever the list says.)
        case " $(role_excluded_profiles) " in
            *" $name "*) state=off; desc="$desc -- not on $(role_title "$(host_role)")" ;;
        esac
        printf '  %-10s %-4s %s\n' "$name" "$state" "$desc"
    done < <(optional_profiles)
    if [ "$any" = 0 ]; then
        echo "The $SMOKING_PI_EDITION edition has no optional services; Pro does."
    else
        echo
        echo "Turn one on or off: $(cli_name) enable NAME | $(cli_name) disable NAME"
    fi
}

cmd_services() {
    # enable|disable [NAME...] (no NAME: list them).
    local action="$1"; shift
    need_edition
    case "${1:-}" in
        -h|--help) usage; return 0 ;;
        "") services_list; return 0 ;;
    esac
    local name changed=() next
    next="$(env_get COMPOSE_PROFILES)"
    # No backend profile in the list is an env file something else broke:
    # applying it would remove InfluxDB or ClickHouse with everything else
    # the list leaves out. Fixed by hand, not compounded here.
    case ",$next," in
        *,influxdb,*|*,clickhouse,*) ;;
        *) if [ "$SMOKING_PI_EDITION" = pro ]; then
               echo "COMPOSE_PROFILES ('$next') names no measurement backend (influxdb or clickhouse)," >&2
               echo "so applying it would stop the database. Put the backend back first, matching TSDB_TYPE:" >&2
               echo "  $(cli_name) config set COMPOSE_PROFILES influxdb${next:+,$next}" >&2
               return 1
           fi ;;
    esac
    for name in "$@"; do
        case "$name" in
            influxdb|clickhouse)
                echo "$name is the measurement backend, fixed at install (TSDB_TYPE): switching is a reinstall, see docs/clickhouse.md." >&2
                return 2 ;;
        esac
        if ! grep -q "^$name " <(optional_profiles); then
            echo "unknown service: $name (one of: $(optional_profiles | awk '{print $1}' | paste -sd' ' -))" >&2
            return 2
        fi
        if ! edition_has_profile "$name"; then
            echo "$name is not part of the $SMOKING_PI_EDITION edition; Pro has it." >&2
            return 2
        fi
        # A dedicated lead measures nothing (cli/lib/role.sh): its
        # measuring services are refused, and so is turning the lead off.
        # A light probe shows nothing: Grafana's, the MCP server's and
        # inference's services, and leading, are refused, and so is
        # turning off the agent its data reaches a screen through.
        if [ "$action" = enable ] && role_refuses_profile "$name"; then return 2; fi
        if [ "$action" = disable ] && [ "$name" = fleet-lead ] && role_refuses_lead_off; then return 2; fi
        if [ "$action" = disable ] && [ "$name" = fleet ] && role_refuses_probe_off "$(cli_name) disable fleet"; then return 2; fi
        # The DNS observer takes over port 53 and the house's DNS may come
        # to depend on it: its own command checks the port first and says
        # what to change on the router, before and after.
        if [ "$name" = dns ]; then
            if [ $# -gt 1 ]; then
                echo "dns is enabled and disabled on its own: $(cli_name) $action dns" >&2
                return 2
            fi
            cmd_dns "$action"
            return
        fi
        # What it publishes is checked from outside before and after it starts.
        if [ "$name" = tunnel ]; then
            if [ $# -gt 1 ]; then
                echo "tunnel is enabled and disabled on its own: $(cli_name) $action tunnel" >&2
                return 2
            fi
            cmd_tunnel "$action"
            return
        fi
        if [ "$action" = enable ]; then
            profile_on "$name" && continue
            next="$(profiles_from "$next" add "$name")"
        else
            profile_on "$name" || continue
            next="$(profiles_from "$next" remove "$name")"
        fi
        changed+=("$name")
    done
    if [ "${#changed[@]}" -eq 0 ]; then
        echo "Nothing to change: $* already ${action}d."
        return 0
    fi
    # Fleet's services read the installation's node id: it must exist
    # before they start (cli/lib/fleet.sh).
    if [ "$action" = enable ] && [[ " ${changed[*]} " == *" fleet"* ]]; then
        fleet_ensure_node_id || return 1
    fi
    env_set COMPOSE_PROFILES "$next"
    echo "COMPOSE_PROFILES=$next"
    config_apply COMPOSE_PROFILES || return 1
    for name in "${changed[@]}"; do
        [ "$action" = enable ] || continue
        case "$name" in
            alerts) [ -n "$(env_get NOTIFY_MODE)" ] || echo "Alerts are on but go nowhere yet: $(cli_name) alerts --telegram (or --openclaw, --webhook)." ;;
            mcp) echo "Next: $(cli_name) connect (an assistant) or $(cli_name) openclaw (OpenClaw on this machine)." ;;
            pathmeter) echo "The first paths arrive about two minutes after start; what they cost shows in '$(cli_name) budget' after the first cycle." ;;
            # Not after a join (fleet join turns it on). Otherwise whether
            # this node is enrolled is not known here (FLEET_LEAD_URLS is
            # also a former lead's, kept on purpose): said conditionally.
            fleet) [ -n "${FLEET_JUST_JOINED:-}" ] \
                       || echo "If this node has not joined a fleet, the agent idles until it does: '$(cli_name) fleet join'. '$(cli_name) fleet status' shows which." ;;
            fleet-lead) echo "The lead serves nodes once a fleet exists ('$(cli_name) fleet init' creates one); '$(cli_name) fleet status' shows it."
                        # Its own InfluxDB credential, never the operator token
                        # (cli/lib/fleet.sh). A failure is said; the lead runs
                        # on the operator token until it is done.
                        fleet_lead_credential_ensure || true
                        profile_on clickhouse || echo "Grafana was restarted once to add the Fleet folder (Fleet – Nodes, Fleet – Compare): docs/fleet.md, \"Seeing the fleet\"." ;;
        esac
    done
    # The lead off: Grafana was recreated without the Fleet provider, which
    # took the Fleet dashboards; their folder goes too when nothing else is
    # in it. The fleet itself (its CA, registry, the probes' buckets) stays,
    # and so does FLEET_LEAD_URLS, so that enabling the lead resumes it.
    if [ "$action" = disable ] && [[ " ${changed[*]} " == *" fleet-lead "* ]]; then
        profile_on clickhouse || fleet_views_folder_cleanup || true
        # The lead's own InfluxDB credential goes with the service; enabling
        # it again mints a new one.
        fleet_lead_credential_remove || true
        echo "The fleet stays in the lead's volume (its certificates, its probes, their data in InfluxDB),"
        echo "and FLEET_LEAD_URLS stays set: '$(cli_name) enable fleet-lead' serves it again. The probes keep"
        echo "measuring on their own meanwhile (docs/fleet.md, \"What remains after disable\")."
    fi
    # The OpenClaw automations' checks call the MCP server: without it, every
    # one of their runs would be an error.
    if [ "$action" = disable ] && [[ " ${changed[*]} " == *" mcp "* ]]; then
        openclaw_automations_cleanup || true
    fi
    [ "$action" = enable ] || echo "Their data stays in the volumes until '$(cli_name) purge'."
}

profiles_from() {
    # $1 a profile list, $2 add|remove, $3 the profile: the new list, order
    # kept, no duplicates, no empty items.
    local list op="$2" p="$3"
    list="$(profiles_clean "$1")"
    if [ "$op" = add ]; then
        case ",$list," in *",$p,"*) echo "$list" ;; *) echo "${list:+$list,}$p" ;; esac
    else
        tr ',' '\n' <<<"$list" | { grep -vx -e "$p" -e '' || true; } | paste -sd, -
    fi
}
