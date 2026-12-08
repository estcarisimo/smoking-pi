# shellcheck shell=bash
# smoking-pi role: what this installation is for (docs/fleet.md, "A
# dedicated lead"). Sourced by cli/smoking-pi, never run on its own.
#
#   all   The default: it measures, stores and shows. Every install before
#         roles existed is this, and renders exactly as it did.
#   lead  A dedicated lead: it stores a fleet's data, leads the fleet and
#         shows the Fleet views in Grafana, and measures nothing
#         (editions/pro/docker-compose.role-lead.yml, added by core.sh).
#
# The role is SMOKING_PI_ROLE in the env file, and this is the only code
# that writes it (`config set` refuses it): a change of role starts or
# stops measurement, and this is where that is said -- and, on a host that
# has measured, asked for by name. Nothing here removes data.

# The optional profiles whose services a dedicated lead does not run (the
# overlay leaves them out whatever COMPOSE_PROFILES says; `role lead` takes
# them off the list so that `enable` shows what runs).
ROLE_LEAD_EXCLUDED_PROFILES="mcp alerts inference pathmeter fleet dns"
# The services docker-compose.role-lead.yml leaves out: `compose up` refuses
# to name one on a lead (core.sh), since naming a service starts it whatever
# its profile. Kept equal to the overlay by a test.
ROLE_LEAD_EXCLUDED_SERVICES="smokeping netmeter pathmeter inference dns-observer config-manager postgres web-admin mcp-server alerter fleet-agent"

role_describe() {
    case "$1" in
        all) echo "all: this host measures, stores and shows (SmokePing, the web admin, Grafana)" ;;
        lead) echo "lead: this host stores a fleet's data, leads the fleet and shows the Fleet views in Grafana; it measures nothing" ;;
        *) echo "$1: not a role this release knows (all or lead): $ENV_FILE was edited by hand" ;;
    esac
}

# `status` and the like: one line, on a lead only (with the role `all` the
# output is what it always was).
role_status_line() {
    [ "$(host_role)" = lead ] || return 0
    echo "Role: lead -- a dedicated lead: stores, leads and shows a fleet, measures nothing ($(cli_name) role)"
}

# On a lead, whether the optional profile $1 is refused (said, return 0).
role_refuses_profile() {
    [ "$(host_role)" = lead ] || return 1
    case " $ROLE_LEAD_EXCLUDED_PROFILES " in *" $1 "*) ;; *) return 1 ;; esac
    local cli; cli="$(cli_name)"
    echo "$1 does not run on a dedicated lead: this host stores and shows a fleet, and measures nothing ('$cli role')." >&2
    if [ "$1" = fleet ]; then
        echo "A dedicated lead is no probe of any fleet; measure on another host and join it to this fleet ('$cli fleet token' here)." >&2
    else
        echo "To run it here, this host measures again first: $cli role all, then $cli enable $1." >&2
    fi
    return 0
}

# On a lead, whether turning the lead itself off is refused (said, return 0).
role_refuses_lead_off() {
    [ "$(host_role)" = lead ] || return 1
    local cli; cli="$(cli_name)"
    echo "fleet-lead is what a dedicated lead runs: without it this host would keep InfluxDB and an empty Grafana." >&2
    echo "To stop leading, this host measures again first: $cli role all, then $cli disable fleet-lead." >&2
    return 0
}

# Whether this host has measured: its SmokePing data volume exists (Compose
# created it the first time SmokePing started). 0 yes, with its creation
# time on stdout; 1 no; 2 not known (Compose or Docker did not answer).
role_measured_here() {
    local proj created
    proj="$(project 2>/dev/null)" || proj=""
    [ -n "$proj" ] || return 2
    if created="$(docker volume inspect -f '{{.CreatedAt}}' "${proj}_smokeping-data" 2>/dev/null)"; then
        echo "${created:-at a time Docker does not say}"
        return 0
    fi
    # No such volume, or no daemon: only a daemon that answers says "no".
    docker volume ls -q >/dev/null 2>&1 || return 2
    return 1
}

role_show() {
    local role="$1" cli
    cli="$(cli_name)"
    echo "Role: $(role_describe "$role")"
    case "$role" in
        all)
            if [ "$SMOKING_PI_EDITION" = pro ]; then
                echo "Change: $cli role lead   (a dedicated lead that measures nothing: docs/fleet.md, \"A dedicated lead\")"
            fi ;;
        lead)
            echo "Grafana: http://$(host_address):3000/   (it opens on Fleet – Nodes)"
            echo "Change: $cli role all   (this host measures again; what it measured before is still there)" ;;
        *)
            echo "Set one: $cli role all   or   $cli role lead" ;;
    esac
}

role_to_lead() {
    local stop="$1" cli p next name off=() created rc=0
    cli="$(cli_name)"
    p="$(env_get COMPOSE_PROFILES)"
    case ",$p," in
        *,clickhouse,*)
            echo "A dedicated lead keeps its fleet's data in InfluxDB and shows it in Grafana's Fleet views; this host runs ClickHouse, which has no fleet store (docs/fleet-reference.md). Nothing was changed." >&2
            return 1 ;;
        *,influxdb,*) ;;
        *)
            echo "COMPOSE_PROFILES ('$p') names no measurement backend, so the lead would have no store. Put it back first: $cli config set COMPOSE_PROFILES influxdb${p:+,$p}. Nothing was changed." >&2
            return 1 ;;
    esac
    # The DNS observer may be the house's resolver (the router forwards to
    # it): removing it with the role could take the house offline. Its own
    # command says what to change on the router first.
    case ",$p," in
        *,dns,*)
            echo "The DNS observer runs here, and the house's DNS may go through it: a dedicated lead does not run it." >&2
            echo "Turn it off first ('$cli dns disable' says what to change on the router), then: $cli role lead. Nothing was changed." >&2
            return 1 ;;
    esac
    created="$(role_measured_here)" || rc=$?
    if [ "$stop" != 1 ]; then
        case "$rc" in
            0)
                echo "This host has measured: its SmokePing data volume exists (created $created)." >&2
                echo "As a dedicated lead it stops measuring: SmokePing, the web admin, the config API, PostgreSQL and" >&2
                echo "the traffic meter stop and are removed from this host, with every optional measuring service." >&2
                echo "What it measured is kept: InfluxDB keeps its data, and the SmokePing and PostgreSQL volumes stay;" >&2
                echo "'$cli role all' measures again over them. While it leads, Grafana shows only the Fleet folder," >&2
                echo "so this host's own history is not on screen." >&2
                echo "Nothing was changed. To go ahead: $cli role lead --stop-measuring" >&2
                return 1 ;;
            2)
                echo "Whether this host has measured could not be checked (Compose or Docker did not answer): nothing was changed." >&2
                echo "A dedicated lead measures nothing; if this host should stop measuring: $cli role lead --stop-measuring" >&2
                return 1 ;;
        esac
    fi
    next="$p"
    for name in $ROLE_LEAD_EXCLUDED_PROFILES; do
        case ",$next," in *",$name,"*) off+=("$name"); next="$(profiles_from "$next" remove "$name")" ;; esac
    done
    next="$(profiles_from "$next" add fleet-lead)"
    # The lead's own row in Fleet – Nodes is this id (fleet/lead.py).
    fleet_ensure_node_id || return 1
    env_set SMOKING_PI_ROLE lead
    # A lead that measures nothing has no measurements of its own for the
    # Fleet views; `fleet join --self` refuses in this mode.
    env_set FLEET_LEAD_MODE dedicated
    env_set COMPOSE_PROFILES "$next"
    echo "SMOKING_PI_ROLE=lead, FLEET_LEAD_MODE=dedicated, COMPOSE_PROFILES=$next"
    [ "${#off[@]}" -eq 0 ] || echo "Turned off (a lead does not run them): ${off[*]}"
    if ! config_apply COMPOSE_PROFILES; then
        echo "The role is written, but the stack did not apply it (see above): $cli up, then $cli fleet lead credential" >&2
        return 3
    fi
    # The lead service on its own InfluxDB credential, never the operator
    # token, as `enable fleet-lead` does (cli/lib/fleet.sh). A failure is
    # said; the lead runs on the operator token until it is done.
    fleet_lead_credential_ensure || true
    echo
    echo "This host is a dedicated lead: it stores, leads and shows a fleet, and measures nothing."
    if [ "$rc" = 0 ]; then
        echo "What it measured before is kept (InfluxDB, and the SmokePing and PostgreSQL volumes); '$cli role all' measures again."
    fi
    echo "Grafana: http://$(host_address):3000/   (it opens on Fleet – Nodes; it removes the local dashboards' folders"
    echo "         itself once they are empty, and names any that holds a dashboard of yours: $(cli_name) logs grafana)"
    if [ -z "$(env_get FLEET_LEAD_URLS)" ]; then
        echo "Next, create the fleet: $cli fleet init --url https://$(host_address):$(fleet_lead_port)"
    else
        echo "'$cli fleet status' shows the fleet it leads."
    fi
}

role_to_all() {
    local cli
    cli="$(cli_name)"
    env_set SMOKING_PI_ROLE all
    echo "SMOKING_PI_ROLE=all"
    if ! config_apply COMPOSE_PROFILES; then
        echo "The role is written, but the stack did not apply it (see above): $cli up" >&2
        return 3
    fi
    echo
    echo "This host measures again: SmokePing, the web admin and Grafana's own dashboards are back, over the data it kept."
    echo "Optional services stay as they are ('$cli enable' lists them). It still leads its fleet (fleet-lead is on)."
    if [ "$(env_get FLEET_LEAD_MODE)" = dedicated ]; then
        echo "FLEET_LEAD_MODE stays dedicated: this host's measurements stay out of the Fleet views. To put them in:"
        echo "  $cli config set FLEET_LEAD_MODE node, then $cli fleet join --self"
    fi
}

cmd_role() {
    need_edition
    local want="" stop=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --stop-measuring) stop=1; shift ;;
            -h|--help) command_help role; return 0 ;;
            -*) echo "unknown option $1" >&2; return 2 ;;
            *)
                [ -z "$want" ] || { echo "one role only: all or lead" >&2; return 2; }
                want="$1"; shift ;;
        esac
    done
    local now
    now="$(host_role)"
    if [ -z "$want" ]; then
        [ "$stop" = 0 ] || { echo "--stop-measuring goes with a role: $(cli_name) role lead --stop-measuring" >&2; return 2; }
        role_show "$now"
        return 0
    fi
    if [ "$SMOKING_PI_EDITION" != pro ]; then
        echo "Roles are part of the Pro edition. This is $SMOKING_PI_EDITION: it measures, stores and shows (all)." >&2
        return 2
    fi
    case "$want" in
        all|lead) ;;
        *) echo "unknown role: $want (all or lead)" >&2; return 2 ;;
    esac
    if [ "$want" = all ] && [ "$stop" = 1 ]; then
        echo "--stop-measuring goes with 'role lead'; 'role all' starts measuring." >&2
        return 2
    fi
    if [ "$want" = "$now" ]; then
        echo "This host's role is already $now: nothing changed."
        return 0
    fi
    case "$want" in
        lead) role_to_lead "$stop" ;;
        all) role_to_all ;;
    esac
}
