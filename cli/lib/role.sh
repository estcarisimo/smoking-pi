# shellcheck shell=bash
# smoking-pi role: what this installation is for (docs/fleet.md, "A
# dedicated lead", "A light probe"). Sourced by cli/smoking-pi, never run on
# its own.
#
#   all   The default: it measures, stores and shows. Every install before
#         roles existed is this, and renders exactly as it did.
#   lead  A dedicated lead: it stores a fleet's data, leads the fleet and
#         shows the Fleet views in Grafana, and measures nothing
#         (editions/pro/docker-compose.role-lead.yml, added by core.sh).
#   probe A light probe: a probe of a fleet that measures, stores and sends,
#         and shows nothing of its own -- no Grafana, MCP server or
#         inference; its dashboards are its lead's Fleet views
#         (editions/pro/docker-compose.role-probe.yml, added by core.sh).
#         With --no-store (MEASUREMENT_SINK=spool) it keeps no database
#         either: no InfluxDB or alerter; its measurements go through a
#         spool to its lead, which alerts for it
#         (docker-compose.role-probe-no-store.yml, added after it).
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

# A light probe's: the profiles and the services docker-compose.role-probe.yml
# leaves out, the same way. Grafana has no profile (it always runs), so it is
# only in the services. Kept equal to the overlay by a test.
ROLE_PROBE_EXCLUDED_PROFILES="mcp inference tunnel"
ROLE_PROBE_EXCLUDED_SERVICES="grafana mcp-server inference cloudflared"
# A light probe with no store leaves these out as well
# (docker-compose.role-probe-no-store.yml). Kept equal to it by a test.
ROLE_NO_STORE_EXCLUDED_PROFILES="alerts"
ROLE_NO_STORE_EXCLUDED_SERVICES="influxdb alerter"
# The services that write measurements: paused while what they wrote
# reaches the lead, before the store goes or comes back.
ROLE_WRITERS="smokeping netmeter pathmeter"
# How long `role probe --no-store` / `--store` waits for that, by default.
ROLE_DRAIN_WAIT=600
# Set by `role probe --no-store` when it turned this host's alerts off; the
# way back (`role probe --store`, `role all`) turns them on again.
ROLE_ALERTS_KEY=NO_STORE_RESTORE_ALERTS

# The services this host's role leaves out (none with the role `all`).
role_excluded_services() {
    case "$(host_role)" in
        lead) echo "$ROLE_LEAD_EXCLUDED_SERVICES" ;;
        probe)
            if [ "$(probe_sink)" = spool ]; then
                echo "$ROLE_PROBE_EXCLUDED_SERVICES $ROLE_NO_STORE_EXCLUDED_SERVICES"
            else
                echo "$ROLE_PROBE_EXCLUDED_SERVICES"
            fi ;;
    esac
}

# The optional profiles this host's role leaves out (none with `all`).
role_excluded_profiles() {
    case "$(host_role)" in
        lead) echo "$ROLE_LEAD_EXCLUDED_PROFILES" ;;
        probe)
            if [ "$(probe_sink)" = spool ]; then
                echo "$ROLE_PROBE_EXCLUDED_PROFILES $ROLE_NO_STORE_EXCLUDED_PROFILES"
            else
                echo "$ROLE_PROBE_EXCLUDED_PROFILES"
            fi ;;
    esac
}

# What the role is called where a person reads it.
role_title() {
    case "$1" in
        lead) echo "a dedicated lead" ;;
        probe)
            if [ "$(probe_sink)" = spool ]; then echo "a light probe with no store"; else echo "a light probe"; fi ;;
        *) echo "this role" ;;
    esac
}

# This node's view on its lead (Fleet – Node overview, the node's bucket as
# the Fleet views name it: fleet/store.py), from the lead's Grafana address
# the person gave (FLEET_LEAD_GRAFANA_URL, `smoking-pi links --lead-grafana`).
# Empty when that address is not set or the node id is not known: nothing
# here can derive it (the lead list holds the fleet port's URLs).
role_lead_view_url() {
    local base id
    base="$(env_get FLEET_LEAD_GRAFANA_URL)"; base="${base%/}"
    id="$(env_get FLEET_NODE_ID)"
    [ -n "$base" ] && [ -n "$id" ] || return 0
    echo "$base/d/fleet-node-overview-v1?var-node=node-$id"
}

# Where a light probe's dashboards are, in one line.
role_probe_dashboards_line() {
    local url; url="$(role_lead_view_url)"
    if [ -n "$url" ]; then
        echo "on its lead: $url"
    else
        echo "on its lead's Grafana, Fleet – Node overview, this node (its address is not set here: $(cli_name) links --lead-grafana URL)"
    fi
}

# Said at the end of whatever makes a dedicated lead: `role lead`, `install
# --role lead`, `fleet lead install` and `cloud apply`.
role_lead_no_alerts_said() {
    echo "This lead sends no alerts: a dedicated lead runs no alerter. A probe that keeps its store sends its"
    echo "own, once they are on there (smoking-pi enable alerts). Nothing alerts for a probe with no store under it."
}

role_describe() {
    case "$1" in
        all) echo "all: this host measures, stores and shows (SmokePing, the web admin, Grafana)" ;;
        lead) echo "lead: this host stores a fleet's data, leads the fleet and shows the Fleet views in Grafana; it measures nothing" ;;
        probe)
            if [ "$(probe_sink)" = spool ]; then
                echo "probe, no store: a light probe that keeps no database -- this host measures and sends everything to its lead through a spool; no InfluxDB, alerter, Grafana, MCP server or inference here; its lead alerts for it if that lead alerts for its probes"
            else
                echo "probe: a light probe -- this host measures, stores and sends to its lead, and shows nothing of its own (no Grafana, MCP server or inference here)"
            fi ;;
        *) echo "$1: not a role this release knows (all, lead or probe): $ENV_FILE was edited by hand" ;;
    esac
}

# `status` and the like: one line, on a lead or a light probe only (with
# the role `all` the output is what it always was).
role_status_line() {
    case "$(host_role)" in
        lead) echo "Role: lead -- a dedicated lead: stores, leads and shows a fleet, measures nothing ($(cli_name) role)" ;;
        probe)
            if [ "$(probe_sink)" = spool ]; then
                echo "Role: probe, no store -- measures and sends everything to its lead (no InfluxDB or Grafana here; alerts come from the lead, if it alerts for its probes); dashboards $(role_probe_dashboards_line)"
            else
                echo "Role: probe -- a light probe: measures and sends to its lead, no Grafana here; dashboards $(role_probe_dashboards_line)"
            fi ;;
    esac
}

# On a lead or a light probe, whether the optional profile $1 is refused
# (said, return 0).
role_refuses_profile() {
    local role; role="$(host_role)"
    local cli; cli="$(cli_name)"
    case "$role" in
        lead)
            case " $ROLE_LEAD_EXCLUDED_PROFILES " in *" $1 "*) ;; *) return 1 ;; esac
            echo "$1 does not run on a dedicated lead: this host stores and shows a fleet, and measures nothing ('$cli role')." >&2
            if [ "$1" = fleet ]; then
                echo "A dedicated lead is no probe of any fleet; measure on another host and join it to this fleet ('$cli fleet token' here)." >&2
            else
                echo "To run it here, this host measures again first: $cli role all, then $cli enable $1." >&2
            fi
            return 0 ;;
        probe)
            if [ "$(probe_sink)" = spool ] && [ "$1" = alerts ]; then
                echo "alerts does not run on a light probe with no store: there is no database here for it to read. Its lead alerts for it, if that lead alerts for its probes ('$cli role')." >&2
                echo "To alert from this host, it keeps a store again first: $cli role probe --store, then $cli enable alerts." >&2
                return 0
            fi
            case " $ROLE_PROBE_EXCLUDED_PROFILES fleet-lead " in *" $1 "*) ;; *) return 1 ;; esac
            if [ "$1" = fleet-lead ]; then
                echo "fleet-lead does not run on a light probe: a lead shows its fleet in Grafana, which a light probe does not run ('$cli role')." >&2
                echo "To lead from this host, it shows again first: $cli role all." >&2
            else
                echo "$1 does not run on a light probe: this host has no Grafana, MCP server or inference of its own; its dashboards are its lead's ('$cli role')." >&2
                echo "To run it here, this host shows again first: $cli role all, then $cli enable $1." >&2
            fi
            return 0 ;;
    esac
    return 1
}

# On a light probe, whether leaving its fleet, or turning its agent off, is
# refused (said, return 0): its data would then reach no screen at all.
role_refuses_probe_off() {
    [ "$(host_role)" = probe ] || return 1
    local cli; cli="$(cli_name)"
    echo "A light probe shows nothing of its own: its lead is where its measurements are seen. Without the fleet agent nothing would show them." >&2
    echo "Nothing was changed. To leave the fleet, this host shows again first: $cli role all, then $1." >&2
    return 0
}

# On a light probe, whether becoming a lead (fleet init, fleet lead join,
# fleet lead promote) is refused (said, return 0).
role_refuses_lead_here() {
    [ "$(host_role)" = probe ] || return 1
    local cli; cli="$(cli_name)"
    echo "This host is a light probe (no Grafana): a lead shows its fleet in Grafana's Fleet views. Nothing was changed." >&2
    echo "To lead from this host, it shows again first: $cli role all." >&2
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
                echo "        $cli role probe  (a light probe, no Grafana here: docs/fleet.md, \"A light probe\")"
            fi ;;
        lead)
            echo "Grafana: $(grafana_at)   (it opens on Fleet – Nodes)"
            echo "Change: $cli role all   (this host measures again; what it measured before is still there)" ;;
        probe)
            echo "Dashboards: $(role_probe_dashboards_line)"
            if [ "$(probe_sink)" = spool ]; then
                echo "Change: $cli role probe --store   (InfluxDB runs here again, over its kept volume, once the spool has reached the lead)"
                echo "        $cli role all   (the same, and Grafana, the MCP server and inference can run here again)"
            else
                echo "Change: $cli role all   (Grafana, the MCP server and inference can run here again, over their kept volumes)"
                echo "        $cli role probe --no-store   (no InfluxDB here either: everything goes to the lead through a spool)"
            fi ;;
        *)
            echo "Set one: $cli role all, $cli role lead or $cli role probe" ;;
    esac
}

role_to_lead() {
    local stop="$1" quiet="${2:-}" cli p next name off=() created rc=0
    cli="$(cli_name)"
    # A light probe is a probe of a fleet; a dedicated lead is no probe and
    # leads one. Through `all` (Grafana back, the agent still on), so that
    # leaving the old fleet is a step the person takes, not a side effect.
    if [ "$(host_role)" = probe ]; then
        echo "This host is a light probe: a probe of a fleet, which a dedicated lead is not (it leads one and measures nothing). Nothing was changed." >&2
        echo "Go back first: $cli role all; leave the fleet it sends to if it is to lead its own ($cli fleet leave); then $cli role lead." >&2
        return 1
    fi
    p="$(profiles)"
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
    # A lead that measures nothing has no measurements of its own for the
    # Fleet views; `fleet join --self` refuses in this mode.
    env_set FLEET_LEAD_MODE dedicated
    env_set COMPOSE_PROFILES "$next"
    # Last: a host with the role has the two above (install_lead_settle).
    env_set SMOKING_PI_ROLE lead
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
    echo "Grafana: $(grafana_at)   (it opens on Fleet – Nodes; it removes the local dashboards' folders"
    echo "         itself once they are empty, and names any that holds a dashboard of yours: $(cli_name) logs grafana)"
    if [ -z "$(env_get FLEET_LEAD_URLS)" ]; then
        echo "Next, create the fleet: $cli fleet init --url https://$(lead_host_address):$(fleet_lead_port)"
        echo "Or make this host a standby lead of a fleet that has a lead: $cli fleet lead join --url https://$(lead_host_address):$(fleet_lead_port)"
    else
        echo "'$cli fleet status' shows its fleet and its place in it."
    fi
    [ "$quiet" = quiet ] || role_lead_no_alerts_said
}

# Whether this host's fleet agent is an enrolled probe whose data plane
# sends (the agent's own status: fleet/agent.py data_report). Prints "ok",
# or the reason it is not, in one sentence. Read, never interpolated.
role_probe_verdict() {
    ROLE_AGENT="$(fleet_agent_status)" python3 - <<'PY'
import json, os

def clean(value):
    return " ".join(str(value).split())[:200]

raw = os.environ.get("ROLE_AGENT", "").strip()
try:
    agent = json.loads(raw) if raw else None
except ValueError:
    agent = None
if not isinstance(agent, dict) or not agent.get("state"):
    print("Whether this host is an enrolled probe could not be checked: its fleet agent is not running, or did not answer.")
elif agent.get("state") != "enrolled" or not agent.get("enrolled"):
    print(f"This host's fleet agent is not an enrolled probe now (its state: {clean(agent.get('state'))}), "
          "so its data would reach no lead.")
else:
    data = agent.get("data") if isinstance(agent.get("data"), dict) else {}
    if not data.get("capable"):
        print(f"This probe's data plane cannot send ({clean(data.get('why_not') or 'no reason given')}), "
              "so its data would reach no lead.")
    elif data.get("route") is not None:
        print(f"This probe sends nothing to its lead now ({clean(data['route'])}).")
    else:
        print("ok")
PY
}

# A lead's Grafana address as given (`role probe --lead-grafana`, `links
# --lead-grafana`): http(s)://host[:port][/path], printed without a
# trailing slash; refused (said, return 2) otherwise. Never guessed.
lead_grafana_url_check() {
    local v="${1%/}"
    case "$v" in
        http://*|https://*) ;;
        *) echo "--lead-grafana takes the lead's Grafana as a URL, http(s)://host:port (a lead's Grafana listens on 3000)." >&2; return 2 ;;
    esac
    if [[ "$v" =~ [[:space:]\?\#@] ]]; then
        echo "--lead-grafana: a URL without spaces, credentials, query or fragment." >&2; return 2
    fi
    local hostport="${v#*://}" host port=""
    hostport="${hostport%%/*}"
    case "$hostport" in
        \[*\]*) host="${hostport%%]*}]"; port="${hostport#"$host"}"; port="${port#:}" ;;
        *:*) host="${hostport%%:*}"; port="${hostport#*:}" ;;
        *) host="$hostport" ;;
    esac
    if [ -z "$host" ]; then
        echo "--lead-grafana: $v names no host." >&2; return 2
    fi
    if [ -n "$port" ] && ! [[ "$port" =~ ^[0-9]{1,5}$ ]]; then
        echo "--lead-grafana: $v has a port that is not a number." >&2; return 2
    fi
    if [ "$host" = localhost ] || [ "$host" = "[::1]" ] || [ "$host" = 0.0.0.0 ] \
            || [[ "$host" =~ ^127\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        echo "$v only opens on this machine; the lead's Grafana is on the lead, and a link in an alert is read on a phone." >&2; return 2
    fi
    echo "$v"
}

# The lead's host as this probe knows it (the first lead URL), for a hint
# only: the fleet port's URL is not Grafana's, so nothing is written from it.
role_lead_host() {
    local first; first="$(env_get FLEET_LEAD_URLS)"; first="${first%%,*}"
    first="${first#*://}"; first="${first%%/*}"
    case "$first" in
        \[*\]*) echo "${first%%]*}]" ;;
        *) echo "${first%%:*}" ;;
    esac
}

# Pause the measurement writers and wait, at most $1 s, for everything they
# wrote to reach the lead: the replication queue on a store, the spool with
# none (the running agent sends either; fleet/drain.py). 0: all of it is
# there, writers stay paused for the switch that follows (its `up` starts
# them again). 1: not all of it, or it could not be checked; said, and the
# writers run again: nothing was changed.
# The switch's pause, in the measurements, as an upgrade's window is
# (cli/lib/lifecycle.sh, #398): measurement `upgrade`, phase=start before the
# writers stop, phase=end (result=ok|failed) once the switch is applied or
# given up, with tag change=no_store|store. Whatever reads upgrade windows
# reads this one: the alerter's episodes take it as a blind span, not as
# loss (alerter/episodes.py), inference leaves it out, Grafana draws it.
# Written where this host's points go at that moment, so it reaches the
# lead with them: InfluxDB (replicated) with a store, the spool (shipped)
# with none. Best effort, like the upgrade's: a mark not taken is one line.
ROLE_MARK=""
role_mark_write() { mark_write_line "$1"; }

role_mark_start() {
    # $1: no_store | store.
    local v; v="$(mark_tag "${SMOKING_PI_VERSION:-dev}")"
    ROLE_MARK=""
    if role_mark_write "upgrade,phase=start,change=$1,from_version=$v,to_version=$v value=1 $(mark_now)"; then
        ROLE_MARK="$1 $v"
    else
        echo "The pause was not marked in the measurements (where it starts could not be written); charts show it as a gap." >&2
    fi
}

role_mark_end() {
    # $1: ok | failed. Retried for up to a minute while what takes it
    # (InfluxDB, or the agent over the spool) comes back.
    [ -n "$ROLE_MARK" ] || return 0
    local change="${ROLE_MARK% *}" v="${ROLE_MARK#* }" line try=1 deadline=$((SECONDS + UPGRADE_MARK_WAIT))
    ROLE_MARK=""
    line="upgrade,phase=end,change=$change,from_version=$v,to_version=$v,result=$1 value=1 $(mark_now)"
    until role_mark_write "$line"; do
        if [ "$try" -ge "$UPGRADE_MARK_TRIES" ] || [ "$SECONDS" -ge "$deadline" ]; then
            echo "The pause's end was not marked in the measurements within a minute; its window shows no end." >&2
            return 0
        fi
        try=$((try + 1)); sleep 3
    done
}

# Whether this probe's lead alerts for the probes that keep no store, as
# its last heartbeat answer said (fleet agent status `lead_alerts`): yes,
# no (said no, or a lead too old to say), or unknown (no answer yet).
role_lead_alerts() {
    ROLE_AGENT="$(fleet_agent_status)" python3 -c '
import json, os
try:
    v = json.loads(os.environ.get("ROLE_AGENT") or "{}").get("lead_alerts")
except (ValueError, AttributeError):
    v = None
print("yes" if v is True else "no" if v is False else "unknown")' 2>/dev/null || echo unknown
}

ROLE_PAUSED=()
role_flush_measured() {
    local wait="$1" running s out drained
    ROLE_PAUSED=()
    if [ -z "$(compose ps -q --status running fleet-agent 2>/dev/null)" ]; then
        echo "The fleet agent is not running, and it is what sends this host's measurements to the lead. Nothing was changed." >&2
        echo "Start it ($(cli_name) up), check '$(cli_name) fleet status', then try again." >&2
        return 1
    fi
    running=" $(compose ps --status running --services 2>/dev/null | paste -sd' ' -) "
    # The alerter writes to the store too (its incident history): going to
    # no store, it stops with the writers, so the queue it drains is all.
    local writers="$ROLE_WRITERS"
    [ "${2:-store}" != no_store ] || writers="$writers alerter"
    for s in $writers; do
        case "$running" in *" $s "*) ROLE_PAUSED+=("$s") ;; esac
    done
    echo "Measuring pauses (${ROLE_PAUSED[*]:-nothing was running}) while what this host already measured reaches the lead (at most ${wait} s; Ctrl-C measures again and changes nothing)."
    role_mark_start "${2:-store}"
    # Interrupted (Ctrl-C, a dropped SSH session) while it waits: measuring
    # starts again and nothing was changed, as when the wait runs out.
    trap 'echo; echo "Interrupted: measuring again; nothing was changed." >&2; role_resume_writers; role_mark_end failed; exit 130' INT
    trap 'role_resume_writers; role_mark_end failed; exit 143' TERM HUP
    if [ "${#ROLE_PAUSED[@]}" -gt 0 ] && ! compose stop "${ROLE_PAUSED[@]}" >/dev/null 2>&1; then
        echo "The writers could not be paused. Nothing was changed." >&2
        role_resume_writers
        role_mark_end failed
        return 1
    fi
    out="$(compose exec -T fleet-agent python -m fleet.drain --timeout "$wait")" || true
    drained="$(FLEET_OUT="$out" python3 -c '
import json, os
try:
    d = json.loads(os.environ["FLEET_OUT"])
except ValueError:
    d = {}
r = d.get("remaining_bytes")
if d.get("drained") is True:
    print("yes")
elif isinstance(r, int) and not isinstance(r, bool):
    print(r)
' 2>/dev/null)"
    trap - INT TERM HUP
    if [ "$drained" = yes ]; then
        echo "Everything it measured is on the lead."
        return 0
    fi
    if [ -n "$drained" ]; then
        echo "$drained bytes of measurements had not reached the lead after ${wait} s. Nothing was changed: measuring again." >&2
    else
        echo "Whether everything reached the lead could not be checked. Nothing was changed: measuring again." >&2
    fi
    echo "'$(cli_name) fleet status' says why the lead is not taking them; then try again (--wait SECONDS waits longer)." >&2
    role_resume_writers
    role_mark_end failed
    return 1
}

# The switch is written but the stack did not apply it: the writers paused
# for it run again (their containers as they were) until `up` applies it.
role_apply_failed() {
    [ "${#ROLE_PAUSED[@]}" -eq 0 ] || echo "Measuring again meanwhile, as before the switch: ${ROLE_PAUSED[*]}." >&2
    role_resume_writers
    role_mark_end failed
}

# `--leave-unsent`: back to a store without waiting for the spool, for a
# lead that is gone or down for good (a no-store probe could not otherwise
# leave the mode: its way out waits for the lead, and `fleet leave` asks for
# `role all` first). Nothing is deleted: what was not sent stays in the
# spool volume (backup and purge include it), and is sent if this host
# keeps no store again under a lead that takes it.
role_leave_unsent() {
    local out left=""
    if [ -n "$(compose ps -q --status running fleet-agent 2>/dev/null)" ]; then
        out="$(compose exec -T fleet-agent python -m fleet.drain --timeout 0 2>/dev/null)" || true
        left="$(FLEET_OUT="$out" python3 -c '
import json, os
try:
    r = json.loads(os.environ["FLEET_OUT"]).get("remaining_bytes")
except (ValueError, AttributeError):
    r = None
print(r if isinstance(r, int) and not isinstance(r, bool) else "")' 2>/dev/null)"
    fi
    if [ "$left" = 0 ]; then
        echo "The spool is empty: everything this host measured is on the lead."
    else
        echo "Not waiting for the lead (--leave-unsent): ${left:+$left bytes of }what this host measured and did not send stays in its spool volume, kept (backup and purge include it)."
        echo "It is sent if this host keeps no store again under a lead that takes it ($(cli_name) role probe --no-store); until then the lead lacks it."
    fi
}

role_resume_writers() {
    [ "${#ROLE_PAUSED[@]}" -eq 0 ] || compose start "${ROLE_PAUSED[@]}" >/dev/null 2>&1 || true
}

# A light probe keeps no store from now on: checked, flushed, written,
# applied. Called with the role already probe, or by role_to_probe before it
# writes the role. $1: the wait.
# The no-store mode's own refusals on top of a light probe's (said,
# return 0): only on InfluxDB (a ClickHouse host has no data plane), never
# on a lead, and only an enrolled probe whose data reaches its lead.
role_no_store_refused() {
    local cli p verdict
    cli="$(cli_name)"
    p="$(profiles)"
    case ",$p," in
        *,fleet-lead,*)
            echo "This host leads a fleet (the active lead or a standby): a lead keeps the fleet's store, so it cannot keep none. Nothing was changed." >&2
            return 0 ;;
        *,clickhouse,*)
            echo "This host runs ClickHouse, which has no spool or data plane to send with (docs/fleet-reference.md): no store is a mode of InfluxDB hosts. Nothing was changed." >&2
            return 0 ;;
    esac
    case ",$p," in
        *,fleet,*) ;;
        *)
            echo "This host is no probe of a fleet (its fleet agent is off): with no store, its measurements exist only on its lead. Nothing was changed." >&2
            echo "Join a fleet first ($cli fleet join), check that it sends ($cli fleet status), then: $cli role probe --no-store" >&2
            return 0 ;;
    esac
    verdict="$(role_probe_verdict)"
    if [ "$verdict" != ok ]; then
        echo "${verdict:-Whether this host is an enrolled probe could not be checked.} Nothing was changed." >&2
        echo "With no store, its measurements exist only on its lead. '$cli fleet status' says where it stands." >&2
        return 0
    fi
    # With no store this host's alerter goes, and its lead is what alerts
    # for it -- if it does. A loss of alerting is accepted knowingly.
    if [ "${ROLE_WITHOUT_ALERTS:-0}" != 1 ] && case ",$p," in *,alerts,*) true ;; *) false ;; esac && [ "$(role_lead_alerts)" != yes ]; then
        if [ "$(role_lead_alerts)" = unknown ]; then
            echo "Whether this probe's lead alerts for its probes is not known yet (its fleet agent has had no answer from it). This host's alerts are on, and with no store they go: nothing might alert for it. Nothing was changed." >&2
        else
            echo "This probe's lead does not alert for its probes. This host's alerts are on, and with no store they go: nothing would alert for it. Nothing was changed." >&2
            echo "If the lead also measures, turn its alerts on there ($cli enable alerts), upgrade it if it is older than this host, and try again after the next heartbeat." >&2
            echo "A dedicated lead runs no alerter, so it never alerts for a probe: under one, keep this probe's store. $cli role probe, without --no-store, keeps the store and the alerts." >&2
        fi
        echo "To go anyway, knowing it: $cli role probe --no-store --without-alerts" >&2
        return 0
    fi
    return 1
}

role_store_off() {
    local wait="$1" cli p next
    cli="$(cli_name)"
    role_flush_measured "$wait" no_store || return 1
    p="$(profiles)"
    next="$(profiles_from "$p" remove alerts)"
    env_set MEASUREMENT_SINK spool
    if [ "$next" = "$p" ]; then
        env_set "$ROLE_ALERTS_KEY" ""
    else
        env_set COMPOSE_PROFILES "$next"
        env_set "$ROLE_ALERTS_KEY" true
    fi
    echo "MEASUREMENT_SINK=spool${next:+, COMPOSE_PROFILES=$next}"
    if [ "$next" != "$p" ]; then
        echo "Turned off (no database here to read): alerts. They come back with the store ($cli role probe --store)."
    fi
    if [ "$(role_lead_alerts)" = yes ]; then
        echo "Its lead alerts for this probe."
    else
        echo "Its lead does not say it alerts for its probes: nothing alerts for this host while it keeps no store."
    fi
    return 0
}

# Back to a store: what the spool holds reaches the lead first, then
# InfluxDB runs again over its kept volume.
role_store_on() {
    local wait="$1" p
    if [ "${ROLE_LEAVE_UNSENT:-0}" = 1 ]; then
        role_leave_unsent
    else
        role_flush_measured "$wait" store || return 1
    fi
    env_set MEASUREMENT_SINK influxdb
    echo "MEASUREMENT_SINK=influxdb"
    # Back as it was before no store: alerts, if no store turned them off.
    if [ "$(env_get "$ROLE_ALERTS_KEY")" = true ]; then
        p="$(profiles)"
        env_set COMPOSE_PROFILES "$(profiles_from "$p" add alerts)"
        echo "Turned on again (no store had turned them off): alerts. COMPOSE_PROFILES=$(profiles)"
    fi
    env_set "$ROLE_ALERTS_KEY" ""
    return 0
}

# --lead-grafana with --no-store / --store: written with the switch, which
# recreates the services that read it. $1: given (0|1), $2: checked URL or off.
role_set_lead_grafana() {
    [ "$1" = 1 ] || return 0
    if [ "$2" = off ]; then env_set FLEET_LEAD_GRAFANA_URL ""; else env_set FLEET_LEAD_GRAFANA_URL "$2"; fi
    echo "FLEET_LEAD_GRAFANA_URL=$([ "$2" = off ] || echo "$2")"
}

role_store_back_said() {
    local cli; cli="$(cli_name)"
    echo
    echo "This host is a light probe with its store again: InfluxDB runs over its kept volume, with what it"
    echo "stored before; from now on it stores and sends again. While it kept no store, its measurements went"
    echo "to the lead only: here, that period is a gap marked as this switch, not as loss."
    if profile_on alerts; then
        echo "Its own alerts are on, as they were before no store."
    else
        echo "Its own alerts are off, as they were before no store: $cli enable alerts turns them on."
    fi
}

role_probe_no_store_said() {
    local cli; cli="$(cli_name)"
    echo
    echo "This host is a light probe with no store: it measures and sends everything to its lead through a"
    echo "spool, which keeps every point until the lead has it. InfluxDB and the alerter are removed from it;"
    echo "InfluxDB's volume is kept, with everything stored here before."
    if [ "$(role_lead_alerts)" = yes ]; then
        echo "Its lead alerts for this probe."
    else
        echo "Nothing alerts for this host now: its lead does not say it alerts for its probes."
    fi
    echo "Still here: SmokePing and its graphs on port 80, the web admin, the traffic and path meters."
    echo "Dashboards: $(role_probe_dashboards_line)"
    echo "'$cli fleet status' shows the spool. Back: $cli role probe --store"
}

role_to_probe() {
    local lead_grafana="$1" no_store="${2:-0}" wait="${3:-$ROLE_DRAIN_WAIT}" cli p next name off=() verdict host
    cli="$(cli_name)"
    if [ "$(host_role)" = lead ]; then
        echo "This host is a dedicated lead: it leads and shows a fleet, and measures nothing; a light probe measures and shows nothing of its own. Nothing was changed." >&2
        echo "To measure here again: $cli role all." >&2
        return 1
    fi
    p="$(profiles)"
    # A lead, active or standby, shows its fleet: in Grafana, which the
    # light probe removes. Checked first: a lead may well be enrolled too.
    case ",$p," in
        *,fleet-lead,*)
            echo "This host leads a fleet (its fleet-lead service is on: the active lead, or a standby): a lead shows its fleet in Grafana's Fleet views, which a light probe removes. Nothing was changed." >&2
            echo "A light probe only sends. Hand the lead over first (docs/fleet.md, \"A second lead\"), then $cli disable fleet-lead." >&2
            return 1 ;;
    esac
    case ",$p," in
        *,clickhouse,*)
            echo "A light probe's dashboards are its lead's, fed by what it sends; this host runs ClickHouse, which has no data plane to send with (docs/fleet-reference.md). Nothing was changed." >&2
            return 1 ;;
        *,influxdb,*) ;;
        *)
            echo "COMPOSE_PROFILES ('$p') names no measurement backend, so this host would store nothing to send. Put it back first: $cli config set COMPOSE_PROFILES influxdb${p:+,$p}. Nothing was changed." >&2
            return 1 ;;
    esac
    case ",$p," in
        *,fleet,*) ;;
        *)
            echo "This host is no probe of a fleet (its fleet agent is off): a light probe's dashboards are its lead's, and only an enrolled probe's data gets there. Nothing was changed." >&2
            echo "Join a fleet first ($cli fleet join), check that it sends ($cli fleet status), then: $cli role probe" >&2
            return 1 ;;
    esac
    # OpenClaw's automations call this host's MCP server, which goes.
    if [ "$(env_get OPENCLAW_PUSH)" = agent ] || [ "$(env_get OPENCLAW_WEEKLY)" = agent ]; then
        echo "OpenClaw's automations (the agent push and its weekly) call this host's MCP server, which a light probe removes: they would stop. Nothing was changed." >&2
        echo "Switch alerts back to messages first ($cli openclaw --push message), then: $cli role probe" >&2
        return 1
    fi
    # `off` here is "no link" (as `links --lead-grafana off`): nothing to write.
    if [ "$lead_grafana" = off ]; then
        lead_grafana=""
    elif [ -n "$lead_grafana" ]; then
        lead_grafana="$(lead_grafana_url_check "$lead_grafana")" || return 2
    fi
    verdict="$(role_probe_verdict)"
    if [ "$verdict" != ok ]; then
        echo "${verdict:-Whether this host is an enrolled probe could not be checked.} Nothing was changed." >&2
        echo "A light probe's data is seen only on its lead. '$cli fleet status' says where it stands; then $cli role probe again." >&2
        return 1
    fi
    next="$p"
    for name in $ROLE_PROBE_EXCLUDED_PROFILES; do
        case ",$next," in *",$name,"*) off+=("$name"); next="$(profiles_from "$next" remove "$name")" ;; esac
    done
    # The node's view on the lead is named by its id (fleet/store.py).
    fleet_ensure_node_id || return 1
    if [ "$no_store" = 1 ]; then
        role_store_off "$wait" || return 1
        next="$(profiles_from "$next" remove alerts)"
    fi
    env_set SMOKING_PI_ROLE probe
    [ -z "$lead_grafana" ] || env_set FLEET_LEAD_GRAFANA_URL "$lead_grafana"
    env_set COMPOSE_PROFILES "$next"
    echo "SMOKING_PI_ROLE=probe, COMPOSE_PROFILES=$next${lead_grafana:+, FLEET_LEAD_GRAFANA_URL=$lead_grafana}"
    [ "${#off[@]}" -eq 0 ] || echo "Turned off (a light probe does not run them): ${off[*]}"
    case " ${off[*]} " in
        *" mcp "*) echo "Assistants connected to this host's MCP server (OpenClaw, Claude, ...) lose it here; the lead has none of this probe's tools." ;;
    esac
    if ! config_apply COMPOSE_PROFILES; then
        echo "The role is written, but the stack did not apply it (see above): $cli up" >&2
        role_apply_failed
        return 3
    fi
    role_mark_end ok
    if [ "$no_store" = 1 ]; then
        role_probe_no_store_said
        return 0
    fi
    echo
    echo "This host is a light probe: it measures, stores and sends to its lead. Grafana, the MCP server"
    echo "and inference are removed from it; their volumes are kept (Grafana's holds any dashboard of yours)."
    echo "Still here: every measurement (InfluxDB, and the lead's copy), SmokePing's own graphs on port 80,"
    echo "the web admin, '$cli status' and alerts."
    echo "Dashboards: $(role_probe_dashboards_line)"
    if [ -z "$(env_get FLEET_LEAD_GRAFANA_URL)" ]; then
        host="$(role_lead_host)"
        echo "Until the lead's Grafana address is set, alerts carry no Grafana link (a guess would be a dead one)."
        if [ -n "$host" ]; then
            echo "If it is at http://$host:3000: $cli links --lead-grafana http://$host:3000"
            echo "(Not when that lead listens with 'fleet lead listen public': its Grafana is on its own loopback, where no link opens it.)"
        else
            echo "Give its address (port 3000 on the lead): $cli links --lead-grafana http://LEAD:3000"
        fi
    fi
    echo "Back: $cli role all"
}

role_to_all() {
    local wait="${1:-$ROLE_DRAIN_WAIT}" cli was no_store=0
    cli="$(cli_name)"
    was="$(host_role)"
    # With no store, the spool reaches the lead before InfluxDB is back.
    if [ "$(probe_sink)" = spool ]; then
        role_store_on "$wait" || return 1
        no_store=1
    fi
    env_set SMOKING_PI_ROLE all
    echo "SMOKING_PI_ROLE=all"
    if ! config_apply COMPOSE_PROFILES; then
        echo "The role is written, but the stack did not apply it (see above): $cli up" >&2
        role_apply_failed
        return 3
    fi
    role_mark_end ok
    echo
    if [ "$was" = probe ] && [ "$no_store" = 1 ]; then
        echo "This host shows again: Grafana and its own dashboards are back, over Grafana's kept volume, and InfluxDB"
        echo "over its own. While it kept no store, its measurements went to the lead only: here, that period is a"
        echo "gap marked as this switch, not as loss; the lead has all of it. It still sends to its lead."
        echo "The MCP server and inference stay off; turn on what you had: $cli enable mcp, $cli enable inference"
        return 0
    fi
    if [ "$was" = probe ]; then
        echo "This host shows again: Grafana and its own dashboards are back, over Grafana's kept volume, with every"
        echo "measurement this host took meanwhile (it never stopped measuring). It still sends to its lead."
        echo "The MCP server and inference stay off; turn on what you had: $cli enable mcp, $cli enable inference"
        return 0
    fi
    echo "This host measures again: SmokePing, the web admin and Grafana's own dashboards are back, over the data it kept."
    echo "Optional services stay as they are ('$cli enable' lists them). It still leads its fleet (fleet-lead is on)."
    if [ "$(env_get FLEET_LEAD_MODE)" = dedicated ]; then
        echo "FLEET_LEAD_MODE stays dedicated: this host's measurements stay out of the Fleet views. To put them in:"
        echo "  $cli config set FLEET_LEAD_MODE node, then $cli fleet join --self"
    fi
}

cmd_role() {
    need_edition
    local want="" stop=0 lead_grafana="" lg_given=0 store="" wait="$ROLE_DRAIN_WAIT"
    while [ $# -gt 0 ]; do
        case "$1" in
            --stop-measuring) stop=1; shift ;;
            --no-store) store=off; shift ;;
            --store) store=on; shift ;;
            --without-alerts) ROLE_WITHOUT_ALERTS=1; shift ;;
            --leave-unsent) ROLE_LEAVE_UNSENT=1; shift ;;
            --wait)
                [[ "${2:-}" =~ ^[0-9]+$ ]] || { echo "--wait takes whole seconds" >&2; return 2; }
                wait="$2"; shift 2 ;;
            --lead-grafana)
                case "${2:-}" in ""|-*) echo "--lead-grafana needs the lead's Grafana URL (http(s)://host:3000)" >&2; return 2 ;; esac
                lead_grafana="$2"; lg_given=1; shift 2 ;;
            -h|--help) command_help role; return 0 ;;
            -*) echo "unknown option $1" >&2; return 2 ;;
            *)
                [ -z "$want" ] || { echo "one role only: all, lead or probe" >&2; return 2; }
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
        all|lead|probe) ;;
        *) echo "unknown role: $want (all, lead or probe)" >&2; return 2 ;;
    esac
    if [ "$want" != lead ] && [ "$stop" = 1 ]; then
        echo "--stop-measuring goes with 'role lead'; 'role $want' does not stop measuring." >&2
        return 2
    fi
    if [ "$want" != probe ] && [ "$lg_given" = 1 ]; then
        echo "--lead-grafana goes with 'role probe' (or 'links --lead-grafana')." >&2
        return 2
    fi
    if [ "${ROLE_WITHOUT_ALERTS:-0}" = 1 ] && [ "$store" != off ]; then
        echo "--without-alerts goes with 'role probe --no-store'." >&2
        return 2
    fi
    if [ "${ROLE_LEAVE_UNSENT:-0}" = 1 ] && [ "$store" != on ] && [ "$want" != all ]; then
        echo "--leave-unsent goes with 'role probe --store' or 'role all', on a probe with no store." >&2
        return 2
    fi
    if [ "$want" = lead ] && [ "$wait" != "$ROLE_DRAIN_WAIT" ]; then
        echo "--wait goes with 'role probe' and 'role all': a lead waits for no spool." >&2
        return 2
    fi
    if [ "$want" != probe ] && [ -n "$store" ]; then
        echo "--no-store and --store go with 'role probe': only a light probe can keep no database." >&2
        return 2
    fi
    if [ "$want" = probe ] && [ "$now" = probe ] && [ -n "$store" ]; then
        local sink; sink="$(probe_sink)"
        # Checked before anything pauses: a bad address changes nothing.
        if [ "$lg_given" = 1 ] && [ "$lead_grafana" != off ]; then
            lead_grafana="$(lead_grafana_url_check "$lead_grafana")" || return 2
        fi
        if [ "$store" = off ] && [ "$sink" = influxdb ]; then
            role_no_store_refused && return 1
            role_store_off "$wait" || return 1
            role_set_lead_grafana "$lg_given" "$lead_grafana"
            if ! config_apply COMPOSE_PROFILES; then
                echo "No store is written, but the stack did not apply it (see above): $(cli_name) up" >&2
                role_apply_failed
                return 3
            fi
            role_mark_end ok
            role_probe_no_store_said
            return 0
        fi
        if [ "$store" = on ] && [ "$sink" = spool ]; then
            role_store_on "$wait" || return 1
            role_set_lead_grafana "$lg_given" "$lead_grafana"
            if ! config_apply COMPOSE_PROFILES; then
                echo "The store is written, but the stack did not apply it (see above): $(cli_name) up" >&2
                role_apply_failed
                return 3
            fi
            role_mark_end ok
            role_store_back_said
            return 0
        fi
    fi
    if [ "$want" = probe ] && [ "$now" != probe ] && [ "$store" = off ]; then
        role_no_store_refused && return 1
    fi
    if [ "$want" = "$now" ]; then
        # A probe that is one already may still be told where its lead's
        # Grafana is: that changes no service but the links' readers.
        if [ "$want" = probe ] && [ "$lg_given" = 1 ]; then
            cmd_links --lead-grafana "$lead_grafana"
            return
        fi
        echo "This host's role is already $now: nothing changed."
        return 0
    fi
    case "$want" in
        lead) role_to_lead "$stop" ;;
        probe) role_to_probe "$lead_grafana" "$([ "$store" = off ] && echo 1 || echo 0)" "$wait" ;;
        all) role_to_all "$wait" ;;
    esac
}
