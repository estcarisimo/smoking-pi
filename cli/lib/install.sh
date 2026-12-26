# shellcheck shell=bash
# smoking-pi install: `install`, and `link` (a clone's command on the PATH).
# Sourced by cli/smoking-pi, never run on its own.

cli_name() {
    if [ "${SMOKING_PI_PACKAGED:-0}" = 1 ]; then echo "sudo smoking-pi"; else echo smoking-pi; fi
}

# Each optional Pro service needs one more thing from the person installing:
# where alerts go, an API key, a router setting. Interactive, it is asked
# now, through the command that owns it and its checks; with --yes (or no
# terminal), the command is named instead. What is left goes to stdout,
# one line each, for the caller's "Still to do"; everything else, prompts
# included, goes to stderr, so the caller's $( ) captures only that list.
# (An install run with 2>file therefore asks in that file: run it plainly.)
install_followups() {
    local profiles="$1" yes="$2" interactive=0 cli
    cli="$(cli_name)"
    [ "$yes" = 0 ] && [ -t 0 ] && interactive=1
    if [[ ",$profiles," == *,alerts,* ]]; then
        if [ "$interactive" = 1 ]; then
            echo >&2
            cmd_alerts >&2 || echo "  alerts: $cli alerts   (until then they are evaluated and only logged)"
        else
            echo "  alerts: $cli alerts   (until then they are evaluated and only logged)"
        fi
    fi
    if [[ ",$profiles," == *,dns,* ]]; then
        # No question to ask: enable waits until the observer answers and
        # prints the router setting, which only the person can change.
        echo >&2
        if cmd_dns enable >&2; then
            echo "  DNS observer: set the router's DNS as shown above, then $cli dns test"
        else
            echo "  DNS observer: $cli dns status   (it did not answer yet)"
        fi
    fi
}

# The Fleet answer, applied once the stack runs (cmd_install's locals:
# fleet, fleet_urls, fleet_name, node_name, site, fleet_js), by the same
# functions a person runs later. Run in a subshell: an interruption (Ctrl-C
# at the join string's prompt) ends it, never the install. Everything goes
# to stderr. 0: done; 3: created or joined, but its service did not start;
# anything else: not done (install_fleet_settle puts things back).
install_fleet() {
    local u urls=() args=(--yes)
    echo >&2
    [ -z "$node_name" ] || env_set FLEET_NODE_NAME "$node_name" || return 1
    [ -z "$site" ] || env_set FLEET_SITE_NAME "$site" || return 1
    if [ "$fleet" = lead ]; then
        echo "Creating the fleet, with this Pi as its lead (it keeps measuring too):" >&2
        IFS=, read -ra urls <<< "$fleet_urls"
        for u in "${urls[@]}"; do args+=(--url "$u"); done
        [ -z "$fleet_name" ] || args+=(--name "$fleet_name")
        fleet_init "${args[@]}" >&2
        return
    fi
    echo "Joining the fleet:" >&2
    if [ -n "$fleet_js" ]; then
        printf '%s\n' "$fleet_js" | fleet_join --yes >&2
    else
        # On the terminal: fleet join's own prompt, nothing echoed.
        fleet_join --yes >&2
    fi
}

# After install_fleet with status $1: the line for "Still to do" on stdout,
# the explanation on stderr. A create or a join that did not complete, an
# interruption included, leaves the env file exactly as before it ($2, a
# copy taken then: a standalone's), its profiles applied; what may remain
# in a volume is named with the command that finishes or clears it.
install_fleet_settle() {
    local rc="$1" snap="$2" cli id before first
    cli="$(cli_name)"
    if [ "$rc" -eq 0 ] || [ "$rc" -eq 3 ]; then
        rm -f "$snap"
        if [ "$rc" -eq 3 ]; then
            echo "The fleet is $([ "$fleet" = lead ] && echo created || echo joined), but its service did not start (see above): $cli up" >&2
            echo "  fleet: $([ "$fleet" = lead ] && echo created || echo joined), but its service did not start: $cli up"
        elif [ "$fleet" = lead ]; then
            echo "  fleet: $cli fleet token --name NAME for each probe, then $cli fleet join on it; port $(fleet_lead_port) must be reachable from them"
        fi
        return 0
    fi
    id="$(env_get FLEET_NODE_ID)"
    before="$(profiles)"
    mv -f "$snap" "$ENV_FILE"
    [ "$(profiles)" = "$before" ] || config_apply COMPOSE_PROFILES >/dev/null 2>&1 || true
    first="${fleet_urls%%,*}"
    if [ "$fleet" = lead ]; then
        if fleet_admin ca status >/dev/null 2>&1; then
            # The fleet exists in the lead's volume (`fleet init` would say
            # "already initialized"): finishing it is two settings away.
            {
                echo "The fleet was created, but this Pi was not set up to serve it: it is installed and"
                echo "measuring on its own, with a standalone's settings. To finish the lead:"
                echo "  $cli config set FLEET_LEAD_URLS $fleet_urls"
                echo "  $cli enable fleet-lead"
            } >&2
            echo "  fleet: created, not serving. Finish it: $cli config set FLEET_LEAD_URLS $fleet_urls, then $cli enable fleet-lead"
        else
            echo "The fleet was not created (see above). Smoking Pi is installed and measuring on its own, as a standalone Pi." >&2
            echo "  fleet: not created, this Pi runs on its own. Try again: $cli fleet init --url $first"
        fi
        return 0
    fi
    if [ -n "$id" ] && fleet_enrolled; then
        # Enrolled before it stopped: the id stays (the enrollment is under
        # it), the agent stays off, and leaving clears it.
        env_set FLEET_NODE_ID "$id"
        {
            echo "This Pi enrolled with the lead before the join stopped, but nothing of the fleet is"
            echo "turned on: it is installed and measuring on its own. Clear the enrollment, then join"
            echo "again with a new join string: $cli fleet leave --force, then $cli fleet join"
        } >&2
        echo "  fleet: not joined, an enrollment is left. Clear it: $cli fleet leave --force, then $cli fleet join"
        return 0
    fi
    # The agent's volume the attempt created (its one-off containers make
    # it): not kept, as the sentence below says. Never one that was there
    # before, or that holds an enrollment (fleet_drop_agent_volume).
    [ -n "${fleet_vol_before:-}" ] || fleet_drop_agent_volume
    {
        echo "The join did not complete (see above). Smoking Pi is installed and measuring on its"
        echo "own, as a standalone Pi: nothing of the fleet is turned on or kept. To join later (with"
        echo "a new join string from the lead if this one was used or has expired): $cli fleet join"
    } >&2
    echo "  fleet: not joined, this Pi runs on its own. Try again: $cli fleet join"
}

# A package install is started at boot by its unit. Enabled here, not left
# as a step of the guide: nobody wants an install that is gone after a
# reboot. Started without waiting (--no-block): its ExecStart is
# `smoking-pi up`, which takes the stack lock this install holds until it
# exits -- `enable --now` would wait for a unit that waits for us.
# --enable-only: at boot, not now (a restore told --no-start).
enable_unit() {
    [ "${SMOKING_PI_PACKAGED:-0}" = 1 ] || return 0
    command -v systemctl >/dev/null 2>&1 || return 0
    systemctl cat smoking-pi >/dev/null 2>&1 || return 0
    if ! systemctl enable smoking-pi >/dev/null 2>&1; then
        echo "Could not enable the smoking-pi service. To start it at boot:" >&2
        echo "  sudo systemctl enable --now smoking-pi" >&2
    elif [ "${1:-}" = --enable-only ]; then
        echo "Starts at boot: the smoking-pi service is enabled."
    elif ! systemctl start --no-block smoking-pi >/dev/null 2>&1; then
        echo "Starts at boot: the smoking-pi service is enabled (systemd did not start it now;"
        echo "the stack is running without it)."
    else
        echo "Starts at boot: the smoking-pi service is enabled."
    fi
}

# The join string an unattended install was given: from the file named by
# --fleet-join-file, else stdin. Never an argument or a setting (it holds a
# single-use token: docs/fleet.md, "Joining a fleet"). The file must be the
# caller's (or root's) and nobody else's to read, as an SSH key.
install_fleet_join_string() {
    local file="$1" js=""
    if [ -n "$file" ]; then
        # The person's own file: under sudo, the user who ran sudo (or root).
        local owner="${SUDO_UID:-$(id -u)}" dir
        dir="$(dirname "$file")"
        if [ -L "$file" ]; then
            echo "--fleet-join-file: $file is a symbolic link; give the file itself." >&2; return 2
        fi
        if [ ! -f "$file" ] || [ ! -r "$file" ]; then
            echo "--fleet-join-file: cannot read $file." >&2; return 2
        fi
        if [ -z "$(find "$file" -maxdepth 0 \( -user "$owner" -o -user 0 \) 2>/dev/null)" ]; then
            echo "--fleet-join-file: $file belongs to another user; use your own copy (chmod 600)." >&2
            return 2
        fi
        if [ -n "$(find "$file" -maxdepth 0 -perm /077 2>/dev/null)" ]; then
            echo "--fleet-join-file: $file can be read by others, and it holds a token: chmod 600 $file" >&2
            return 2
        fi
        # In a directory anyone can write to without the sticky bit (/tmp
        # has it), anyone could have swapped the file: refused.
        if [ -n "$(find "$dir" -maxdepth 0 -perm -0002 ! -perm -1000 2>/dev/null)" ]; then
            echo "--fleet-join-file: $dir can be written by anyone; keep the file in your home directory." >&2
            return 2
        fi
        IFS= read -r js < "$file" || true
    else
        IFS= read -r js || true
    fi
    js="${js//[[:space:]]/}"
    case "$js" in
        spfleet1_*) printf '%s\n' "$js" ;;
        "") echo "--fleet-join: no join string on stdin; pipe it in, or give --fleet-join-file FILE." >&2; return 2 ;;
        *) echo "--fleet-join: that is not a join string (it starts with spfleet1_); copy it again from '$(cli_name) fleet token' on the lead." >&2; return 2 ;;
    esac
}

# A step of the install that failed: say that the install stopped, and what
# is already in place, after the step's own error (Docker's last line read
# as the whole story). $2: the command that goes on from here (default up).
install_failed() {
    echo >&2
    echo "The install did not finish: $1 (the error is above)." >&2
    echo "Once it is fixed, '$(cli_name) ${2:-up}' starts the stack; the settings and passwords" >&2
    echo "are already written." >&2
    # `up` does not enable the unit (a person may have disabled it on
    # purpose), so an install that stopped here must say how.
    if [ "${SMOKING_PI_PACKAGED:-0}" = 1 ]; then
        echo "Nothing was enabled at boot: after that, sudo systemctl enable smoking-pi" >&2
    fi
    exit 1
}

# Once, at the end of a Pro install: where --listen put the ports, or
# without it the same warning as the doctor's public-address check. At home the router's NAT keeps the published ports
# in the house; a host whose uplink holds a public IPv4 address (a hosting
# provider, a network without NAT) publishes them to the Internet. Nothing is
# changed: which address the ports listen on is `fleet lead listen`'s, the
# firewall the operator's. Advisory: it never fails the install (no route,
# no `ip`: the warning is simply not printed).
install_exposure() {
    local a listen lead
    a="$(public_uplink_v4)"
    listen="$(listen_address)"
    lead="$(env_value FLEET_LEAD_LISTEN_ADDRESS)"
    if [ -n "$listen" ]; then
        echo
        if [ -n "$lead" ]; then
            if profile_on fleet-lead; then
                echo "Published on $(fleet_listen_described "$lead"): the fleet lead $(fleet_lead_port), and no other port."
            else
                echo "Nothing is published on $(fleet_listen_described "$lead"). The fleet lead's port $(fleet_lead_port) will listen there once this host leads a fleet ($(cli_name) fleet init)."
            fi
            echo "On this host's loopback only: $(fleet_published_ports --but-lead)."
        else
            echo "Published on $(fleet_listen_described "$listen"), and on this host's loopback, only:"
            echo "$(fleet_published_ports)."
        fi
        fleet_listen_caveats "$listen" "$lead"
        return 0
    fi
    [ -n "$a" ] || return 0
    if [ "$(host_role)" = lead ]; then
        echo
        echo "Warning: this host's uplink holds the public address $a, and its ports are open"
        echo "to the Internet, as --listen all asks: $(fleet_published_ports)."
        echo "To publish them on its tailnet address only: $(cli_name) fleet lead listen tailscale"
        return 0
    fi
    echo
    echo "Warning: this host's uplink holds the public address $a, so ports 3000"
    echo "(Grafana), 8080 (the web admin) and 8086 (InfluxDB) are open to the Internet,"
    echo "not only to your network. To publish them on this host's tailnet address"
    echo "only: $(cli_name) fleet lead listen tailscale. Or restrict them: Docker"
    echo "publishes them past ufw and firewalld, so in the host's DOCKER-USER chain or"
    echo "in the provider's firewall or security group, allowing only your own"
    echo "addresses. '$(cli_name) doctor --live' repeats this (public-address);"
    echo "docs/doctor.md says more."
}

# --role lead and --listen are Pro's (what `--edition` or the guided screens chose).
install_check_edition() {
    local edition="$1" role="$2" listen_given="$3"
    [ "$edition" != pro ] || return 0
    [ "$role" = lead ] || [ "$listen_given" = 1 ] || return 0
    echo "--role lead and --listen are for the Pro edition; this install is $edition." >&2
    return 2
}

# What `install --role lead` cannot be combined with, before anything is
# asked or changed. A dedicated lead creates or joins a fleet once it runs:
# both commands need its lead service.
install_check_lead() {
    local database="$1" profiles="$2" fleet_flags="$3"
    if [ "$fleet_flags" = 1 ]; then
        echo "--role lead makes a dedicated lead, and the --fleet-* flags set up a host that measures. Install the lead, then: $(cli_name) fleet init, or $(cli_name) fleet lead join." >&2
        return 2
    fi
    if [ -n "$profiles" ]; then
        echo "--profiles: a dedicated lead measures nothing, so it runs none of them ($profiles)." >&2; return 2
    fi
    if [ "$database" = clickhouse ]; then
        echo "A dedicated lead keeps its fleet's data in InfluxDB: --role lead goes without --database clickhouse." >&2; return 2
    fi
}

# Whether nothing of this installation has ever run: no container and no
# volume of its project. Status 1 too when Docker does not say. The project
# is not asked of Compose: a settings file cut half-way does not render.
install_never_started() {
    local proj ids vols
    proj="${COMPOSE_PROJECT_NAME:-$(env_value COMPOSE_PROJECT_NAME)}"
    proj="${proj:-$SMOKING_PI_EDITION}"
    ids="$(docker ps -aq --filter "label=com.docker.compose.project=$proj")" || return 1
    vols="$(docker volume ls -q --filter "label=com.docker.compose.project=$proj")" || return 1
    [ -z "$ids$vols" ]
}

# `install --role lead` over a data device from another server: the settings are
# there, and the containers are not. Before every other check of the install,
# because one that refuses (a new address, no tailnet yet) leaves a host where
# `up` starts what the settings say. A subshell: cmd_install sets these later.
install_lead_disk() (
    SMOKING_PI_EDITION=pro; EDITION_DIR="$SMOKING_PI_HOME/editions/pro"
    [ -n "${SMOKING_PI_ENV_FILE_SET:-}" ] || ENV_FILE="$EDITION_DIR/.env"
    if [ ! -f "$ENV_FILE" ] || [ "$(tunnel_connector)" = yes ]; then return 0; fi
    tunnel_unchecked "this server has no connector yet, and the one that had it may still run"
)

# `install --role lead` on a host that is a dedicated lead already: what a run
# that was cut may have left, each step nothing to do when it is done. $1:
# what --listen was given, or nothing.
install_lead_settle() {
    echo "This host is already a dedicated lead: its settings and passwords stay as they are."
    [ -z "$1" ] || fleet_lead_listen "$1" || return
    if ! compose up -d; then
        echo "The lead did not start (see above). Once it is fixed: $(cli_name) up" >&2
        return 1
    fi
    fleet_lead_credential_ensure || true
    enable_unit
    install_exposure || true
}

cmd_install() {
    local edition="$SMOKING_PI_EDITION" database=influxdb profiles="" yes=0
    # What this host is for and where its ports listen, from the first start
    # on (docs/fleet.md, "A lead outside your home"). Pro only.
    local role=all listen="" listen_want="" lead_listen="" listen_given=0 setup_args=()
    # Fleet (docs/fleet.md): "" (standalone, the default), lead or join, and
    # what each needs. The join string stays in this shell's memory only.
    local fleet="" fleet_flags=0 fleet_urls="" fleet_name="" node_name="" site="" \
        join_file="" fleet_js="" fleet_init_flag=0 fleet_join_flag=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --edition) edition="$2"; shift 2 ;;
            --database) database="$2"; shift 2 ;;
            --profiles) profiles="$2"; shift 2 ;;
            --yes|-y) yes=1; shift ;;
            --role|--listen)
                [ $# -ge 2 ] && [ -n "$2" ] || { echo "$1 needs a value" >&2; exit 2; }
                case "$1" in
                    --role) role="$2" ;;
                    --listen) listen="$2"; listen_given=1 ;;
                esac
                shift 2 ;;
            --fleet-init) fleet_init_flag=1; fleet_flags=1; shift ;;
            --fleet-join) fleet_join_flag=1; fleet_flags=1; shift ;;
            --fleet-url|--fleet-name|--fleet-node-name|--fleet-site|--fleet-join-file)
                [ $# -ge 2 ] && [ -n "$2" ] || { echo "$1 needs a value" >&2; exit 2; }
                case "$1" in
                    --fleet-url) fleet_urls="${fleet_urls:+$fleet_urls,}$2" ;;
                    --fleet-name) fleet_name="$2" ;;
                    --fleet-node-name) node_name="$2" ;;
                    --fleet-site) site="$2" ;;
                    --fleet-join-file) join_file="$2"; fleet_join_flag=1 ;;
                esac
                fleet_flags=1; shift 2 ;;
            spfleet*)
                echo "Not as an argument: the join string holds a token, and arguments show in 'ps' and the shell's history." >&2
                echo "Pipe it in with --fleet-join, or give --fleet-join-file FILE." >&2
                exit 2 ;;
            *) echo "unknown option $1" >&2; exit 2 ;;
        esac
    done
    # Contradictions, before anything is asked or changed. The edition
    # first: what the others advise is Pro's.
    install_check_edition "$edition" "$role" "$listen_given" || exit 2
    case "$role" in
        all) ;;
        lead) install_lead_disk || exit
              install_check_lead "$database" "$profiles" "$fleet_flags" || exit 2 ;;
        probe) echo "A light probe is a probe of a fleet first: install, then $(cli_name) fleet join, then $(cli_name) role probe." >&2; exit 2 ;;
        *) echo "--role takes all (it measures; the default) or lead (a dedicated lead, which measures nothing)." >&2; exit 2 ;;
    esac
    if [ "$listen_given" = 1 ]; then
        listen_want="$listen"
        listen="$(fleet_listen_resolve "$listen" "$(cli_name) install --listen")" || exit
        read -r listen lead_listen <<< "$listen"
    elif [ "$role" = lead ] && [ -n "$(public_uplink_v4)" ]; then
        echo "This host's uplink holds the public address $(public_uplink_v4): say where the lead's ports listen, before they do." >&2
        echo "  --listen tailscale   this host's tailnet address only (recommended)" >&2
        echo "  --listen public      the lead's port on the public address, the rest on loopback" >&2
        echo "  --listen ADDRESS     one IPv4 address this host holds" >&2
        echo "  --listen all         every address: open to the Internet" >&2
        echo "Nothing was changed." >&2
        exit 2
    fi
    if [ "$fleet_init_flag" = 1 ] && [ "$fleet_join_flag" = 1 ]; then
        echo "--fleet-init and --fleet-join: this Pi either creates a fleet or joins one, not both." >&2; exit 2
    fi
    if [ "$fleet_init_flag" = 0 ] && { [ -n "$fleet_urls" ] || [ -n "$fleet_name" ]; }; then
        echo "--fleet-url and --fleet-name describe a new fleet: they go with --fleet-init." >&2; exit 2
    fi
    if [ "$fleet_flags" = 1 ] && [ "$fleet_init_flag" = 0 ] && [ "$fleet_join_flag" = 0 ]; then
        echo "--fleet-node-name and --fleet-site go with --fleet-init or --fleet-join." >&2; exit 2
    fi
    [ "$fleet_init_flag" = 0 ] || fleet=lead
    [ "$fleet_join_flag" = 0 ] || fleet=join
    local fleet_ask=0
    [ "$yes" = 0 ] && [ -t 0 ] && fleet_ask=1
    if [ "$fleet" = lead ] && [ -z "$fleet_urls" ] && [ "$fleet_ask" = 0 ]; then
        echo "--fleet-init needs --fleet-url: where the other probes reach this lead (docs/fleet.md, \"Reaching the lead\")." >&2; exit 2
    fi
    # A join string piped in leaves no terminal for the guided screens.
    if [ "$fleet" = join ] && [ -z "$join_file" ] && [ ! -t 0 ] && [ "$yes" = 0 ]; then
        echo "--fleet-join reads the join string from stdin: with a pipe, add --yes (the guided screens need the terminal), or give --fleet-join-file FILE." >&2; exit 2
    fi
    local fleet_u fleet_v fleet_given=() fleet_why
    IFS=, read -ra fleet_given <<< "$fleet_urls"
    fleet_urls=""
    for fleet_u in "${fleet_given[@]}"; do
        fleet_v="$(fleet_url_from "$fleet_u")"
        { [ -n "$fleet_v" ] && fleet_valid url "$fleet_v"; } || { echo "--fleet-url $(fleet_url_shown "$fleet_u"): not an address other probes can use (https://HOST:PORT, a name or an IP address, without a path or credentials)." >&2; exit 2; }
        if fleet_why="$(fleet_lead_url_problem "$fleet_v")"; then
            echo "--fleet-url $fleet_u: $fleet_why" >&2; exit 2
        fi
        fleet_urls="${fleet_urls:+$fleet_urls,}$fleet_v"
    done
    for fleet_v in "$fleet_name" "$node_name" "$site"; do
        [ -z "$fleet_v" ] || fleet_valid name "$fleet_v" \
            || { echo "Fleet names: 1 to 64 letters, digits, spaces and . _ - ( ), no quotes or other signs." >&2; exit 2; }
    done
    case "$edition" in basic|standard|pro) ;; *) echo "unknown edition: $edition" >&2; exit 2 ;; esac
    case "$database" in influxdb|clickhouse) ;; *) echo "unknown database: $database" >&2; exit 2 ;; esac
    local pr
    for pr in ${profiles//,/ }; do
        case "$pr" in mcp|alerts|dns) ;; *) echo "unknown profile: $pr (mcp, alerts, dns)" >&2; exit 2 ;; esac
    done
    # A dedicated lead has nothing to choose: Pro, InfluxDB, no service.
    if [ "$yes" = 0 ] && [ "$role" = all ] && command -v whiptail >/dev/null; then
        # Pro preselected: the guide recommends it, and Enter should agree.
        edition=$(whiptail --title "Smoking Pi" --default-item pro --menu "Which edition?" 15 70 3 \
            basic "SmokePing only" standard "+ web admin and PostgreSQL" \
            pro "+ Grafana, InfluxDB, alerts, MCP (recommended)" 3>&1 1>&2 2>&3) || exit 1
        if [ "$edition" = pro ]; then
            database=$(whiptail --title "Smoking Pi" --menu "Time-series backend?" 12 60 2 \
                influxdb "InfluxDB 2 (recommended)" clickhouse "ClickHouse (experimental)" 3>&1 1>&2 2>&3) || exit 1
            # Optional services are Compose profiles; the choice is written
            # into the env file so a plain `up` keeps it (setup.sh explains).
            # Each one chosen is set up after the stack starts, by the
            # command that owns it (install_followups): no env file to edit.
            profiles=$(whiptail --title "Smoking Pi" --checklist \
                "Optional services. Space toggles; each one you pick is set up after the stack starts." 15 78 3 \
                mcp "Assistant: a chat assistant can read your history" OFF \
                alerts "Alerts: outages, microcuts, Wi-Fi (asks where to send)" ON \
                dns "DNS observer: what this house uses (router change)" OFF 3>&1 1>&2 2>&3) || exit 1
            profiles=$(echo "$profiles" | tr -d '"' | tr ' ' ',')
        fi
    fi
    if [ "$fleet_flags" = 1 ] && [ "$edition" != pro ]; then
        echo "Fleet is part of the Pro edition; this install is $edition (docs/fleet.md)." >&2
        exit 2
    fi
    # Again: the guided screens may have chosen another edition.
    install_check_edition "$edition" "$role" "$listen_given" || exit 2
    if [ "$edition" != pro ] && [ -n "$profiles" ]; then
        echo "note: --profiles applies to the pro edition only; ignored for $edition" >&2; profiles=""
    fi
    SMOKING_PI_EDITION="$edition"; EDITION_DIR="$SMOKING_PI_HOME/editions/$edition"
    # An explicit SMOKING_PI_ENV_FILE wins; otherwise the env file follows
    # the edition chosen here, not the default edition computed at the top.
    [ -n "${SMOKING_PI_ENV_FILE_SET:-}" ] || ENV_FILE="$EDITION_DIR/.env"
    export SMOKING_PI_ENV_FILE="$ENV_FILE"
    need_edition
    # Asked again for a dedicated lead, after a run that was cut: it goes on
    # from what that run left, or waits for it when it still runs.
    [ "$role" != lead ] || stack_lock
    if [ -f "$ENV_FILE" ] && [ "$role" = lead ]; then
        if [ "$(host_role)" = lead ]; then
            install_lead_settle "$listen_want"
            return
        fi
        if install_never_started; then
            # Its passwords open nothing yet, and it may be half-written.
            local aside; aside="$ENV_FILE.backup.$(date +%s)"
            mv "$ENV_FILE" "$aside"
            echo "An earlier install stopped before it started anything: its settings file is now $aside, and this one begins again."
        fi
    fi
    if [ -f "$ENV_FILE" ]; then
        # setup.sh regenerates every secret. Against volumes that already
        # hold the old PostgreSQL/InfluxDB credentials that is a broken
        # stack, not a reinstall -- so an existing install is never re-run
        # by accident. (Backlog #4 in docs/packaging.md gives upgrade its
        # own command.) Before any Fleet question, and before a join
        # string is read: a re-run asks and takes nothing.
        echo "$ENV_FILE exists: this edition is already installed." >&2
        echo "Use '$(cli_name) up' to start it. To start over, '$(cli_name) purge --config'" >&2
        echo "deletes its measurements, settings and env file ('$(cli_name) backup' first);" >&2
        echo "then run install again." >&2
        exit 1
    fi
    # Fleet: one question, "no" by default, and then nothing else is asked
    # or changed (docs/fleet.md, "At install"). Pro only: Basic and
    # Standard have no fleet agent.
    if [ "$yes" = 0 ] && [ "$edition" = pro ] && [ "$role" = all ] && [ "$fleet_flags" = 0 ] && command -v whiptail >/dev/null; then
        fleet=$(whiptail --title "Smoking Pi" --default-item standalone --menu \
            "Is this Pi part of a fleet?\n\nA fleet is several Smoking Pis, in one place or many, shown together on one of them, the lead. You can create or join one later just as well." 16 76 3 \
            standalone "No, it runs on its own" \
            lead       "Create a fleet: this Pi is the lead" \
            join       "Join an existing fleet" 3>&1 1>&2 2>&3) || fleet=standalone
        [ "$fleet" = lead ] || [ "$fleet" = join ] || fleet=""
    fi
    # What the answer needs, asked now, before anything is applied. The join
    # string itself is asked at the end, once the stack runs: it expires 15
    # minutes after the lead issued it, and an install can take longer.
    # Ctrl-C at any of these questions means "no fleet": the install goes on.
    local fleet_later fleet_interrupted=0
    [ -z "$fleet" ] || trap 'fleet_interrupted=1' INT
    case "$fleet" in
        lead)
            if [ "$fleet_ask" = 1 ]; then
                echo
                [ -n "$fleet_urls" ] || fleet_urls="$(fleet_ask_lead_url)" || fleet_urls=""
                if [ -n "$fleet_urls" ] && [ -z "$node_name" ]; then
                    node_name="$(fleet_ask_node_name "node-<the first 8 characters of its id>")" || fleet_urls=""
                fi
                if [ -n "$fleet_urls" ] && [ -z "$site" ]; then
                    site="$(fleet_ask_site)" || fleet_urls=""
                fi
            elif [ -z "$fleet_urls" ]; then
                # The guided screen without a terminal: this host's address.
                fleet_urls="$(fleet_url_from "$(lead_host_address)")"
                [[ "$fleet_urls" != *//localhost:* ]] || fleet_urls=""
            fi
            if [ -z "$fleet_urls" ]; then
                echo "No address for the lead: no fleet is created, and this Pi runs on its own." >&2
                echo "Create one later: $(cli_name) fleet init" >&2
                fleet=""
            fi ;;
        join)
            fleet_later="This Pi will run on its own. Join later: $(cli_name) fleet join"
            if [ "$fleet_ask" = 1 ]; then
                echo
                if [ -z "$node_name" ]; then
                    node_name="$(fleet_ask_node_name "node-<the first 8 characters of its id>")" || { fleet=""; }
                fi
                if [ -n "$fleet" ] && [ -z "$site" ]; then
                    site="$(fleet_ask_site)" || fleet=""
                fi
                if [ -n "$fleet" ] && ! fleet_confirm_join; then
                    echo "Not joining. $fleet_later" >&2
                    fleet=""
                fi
            elif [ "$fleet_flags" = 0 ]; then
                # The guided screen without a terminal: nothing to paste into,
                # and nobody to agree to what is shared.
                echo "Not on a terminal, so not joining a fleet. $fleet_later" >&2
                fleet=""
            fi ;;
    esac
    trap - INT
    if [ "$fleet_interrupted" = 1 ]; then
        [ ! -t 0 ] || stty echo 2>/dev/null || true
        echo >&2
        echo "Interrupted: no fleet. This Pi will run on its own; '$(cli_name) fleet init' or '$(cli_name) fleet join' later." >&2
        fleet=""
    fi
    # Not on a terminal (or from a file), the join string is read now, before
    # anything changes: stdin is read once, and setup.sh comes later.
    if [ "$fleet" = join ] && { [ -n "$join_file" ] || [ ! -t 0 ]; }; then
        fleet_js="$(install_fleet_join_string "$join_file")" || exit 2
    fi
    echo "Installing the $edition edition from $SMOKING_PI_HOME (env file: $ENV_FILE)"
    # Packaged: the unit and every later command take the edition from the
    # state file beside the env file (see EDITION_FILE at the top). Without
    # it a packaged Basic install was started as Pro by `systemctl start
    # smoking-pi`, against Basic's env file. A clone needs none: its env
    # file lives beside the edition it belongs to.
    if [ "${SMOKING_PI_PACKAGED:-}" = 1 ] && [ -n "$EDITION_FILE" ]; then
        mkdir -p "$(dirname "$EDITION_FILE")"
        printf '%s\n' "$edition" > "$EDITION_FILE"
    fi
    # Before setup.sh's own `docker compose up`, which does not go through
    # compose_up: a host without /etc/localtime stops here, not halfway.
    host_ready || install_failed "this host is not ready"
    if [ "$edition" = pro ]; then
        [ -z "$listen" ] || setup_args+=(--listen-address "$listen")
        [ -z "$lead_listen" ] || setup_args+=(--lead-listen-address "$lead_listen")
        [ "$role" != lead ] || setup_args+=(--no-start)
        ( cd "$EDITION_DIR" && SMOKING_PI_INSTALL=1 ./setup.sh --database "$database" --env-file "$ENV_FILE" "${setup_args[@]}" ) \
            || install_failed "setting up the $edition edition failed"
        # A dedicated lead's first start is `role lead`'s, over settings no
        # service has started on: nothing that measures ever runs here.
        if [ "$role" = lead ]; then
            if ! role_to_lead 1; then
                # Without the role written, `up` would start measuring.
                [ "$(host_role)" = lead ] || install_failed "making this host a lead failed" "role lead"
                install_failed "starting the lead failed"
            fi
        fi
        if [ -n "$profiles" ]; then
            # setup.sh records the backend profile; append the optional ones
            # and start them. `alerts` needs settings the env file does not
            # have yet. It does not crash-loop without them -- NOTIFY_MODE
            # defaults to `off` -- which is worse to leave unsaid, not
            # better: the container stays up and healthy while nothing is
            # ever delivered. So install_followups asks below, or lists them.
            sed -i "s/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=$database,$profiles/" "$ENV_FILE"
            compose up -d || install_failed "starting the optional services failed"
        fi
    else
        ( cd "$EDITION_DIR" && SMOKING_PI_INSTALL=1 ./setup.sh ) \
            || install_failed "setting up the $edition edition failed"
    fi
    # Fleet, as answered: the same commands a person runs later (fleet init,
    # fleet join), in a subshell so that whatever they do, an interruption
    # included, the install goes on: the stack is measuring either way. A
    # fleet that could not be created or joined leaves a standalone's env
    # file (the copy taken here), and says so.
    local fleet_todo="" fleet_rc=0 fleet_snap fleet_vol_before=""
    if [ -n "$fleet" ]; then
        fleet_snap="$(mktemp "$(dirname "$ENV_FILE")/.env.fleet.XXXXXX")"
        cp -p "$ENV_FILE" "$fleet_snap"
        # Read by install_fleet_settle: a join that does not complete
        # removes the agent's volume only when it was not there before.
        fleet_vol_before=""
        [ "$fleet" != join ] || fleet_vol_before="$(fleet_agent_volume)"
        fleet_interrupted=0
        trap 'fleet_interrupted=1' INT
        ( install_fleet ) || fleet_rc=$?
        trap - INT
        fleet_js=""
        if [ "$fleet_interrupted" = 1 ]; then
            [ ! -t 0 ] || stty echo 2>/dev/null || true
            echo >&2
            echo "Interrupted." >&2
            fleet_rc=130
        fi
        fleet_todo="$(install_fleet_settle "$fleet_rc" "$fleet_snap")"
    fi
    # The assistant is optional and stays optional: the stack is already
    # measuring by this point, so every branch here ends with a working
    # install. Asked only when the MCP server was chosen -- without it
    # there is nothing to connect to -- and in the words of `connect`, the
    # one command for every assistant. A question skipped (or --yes) is a
    # line under "Still to do", like the other services'.
    local assistant_todo=""
    if [ "$edition" = pro ] && [[ ",$profiles," == *,mcp,* ]]; then
        assistant_todo="  assistant: $(cli_name) connect openclaw (OpenClaw on this Pi), or $(cli_name) connect NAME (claude, chatgpt, grok...)"
        if [ "$yes" = 0 ] && command -v whiptail >/dev/null; then
            local answer
            answer=$(whiptail --title "Smoking Pi" --menu \
                "Connect a chat assistant? (optional)\n\nIt can answer \"how is my internet?\" from this Pi's recorded history instead of a fresh speed test. Smoking Pi is fully working without it." 17 76 4 \
                here   "OpenClaw runs on this Pi - set it up now" \
                remote "Claude, ChatGPT, Grok... (an assistant on the Internet)" \
                other  "OpenClaw runs on another machine" \
                later  "Not now" 3>&1 1>&2 2>&3) || answer=later
            echo
            case "$answer" in
                here)   if cmd_connect openclaw; then assistant_todo=""; fi ;;
                remote) echo "An assistant on the Internet reaches this Pi through a tunnel, then signs in"
                        echo "with a one-time pairing code:"
                        echo "  $(cli_name) connect --tailscale   (the tunnel; or any other: docs/remote-connector.md)"
                        echo "  $(cli_name) connect NAME          (claude, chatgpt, grok...: its URL, code and steps)"
                        assistant_todo="  assistant: $(cli_name) connect --tailscale, then $(cli_name) connect NAME" ;;
                other)  echo "OpenClaw on another machine needs a tunnel between the two loopbacks"
                        echo "before anything else works:"
                        echo "  $SMOKING_PI_HOME/docs/remote-openclaw.md"
                        assistant_todo="  assistant: the tunnel in docs/remote-openclaw.md, then $(cli_name) connect openclaw on the gateway's machine" ;;
            esac
        fi
    fi
    local todo=""
    [ "$edition" != pro ] || todo="$(install_followups "$profiles" "$yes")"
    [ -z "$fleet_todo" ] || todo="${todo:+$todo$'\n'}$fleet_todo"
    [ -z "$assistant_todo" ] || todo="${todo:+$todo$'\n'}$assistant_todo"
    enable_unit
    # Short on purpose: the full banner (`passwords`) is a reference, and
    # at the end of an install it buried the one line that matters, the
    # address, under a hundred lines of troubleshooting.
    echo
    if [ "$role" = lead ]; then
        echo "Installed: the $edition edition, as a dedicated lead. It measures nothing."
        echo "'$(cli_name) doctor --live' checks it."
    else
        echo "Installed: the $edition edition. The first measurements arrive after one"
        echo "300-second step; then '$(cli_name) doctor --live' checks that they do."
    fi
    if [ -n "$todo" ]; then
        echo "Still to do:"
        printf '%s\n' "$todo"
    fi
    [ "$edition" != pro ] || install_exposure || true
    # From a clone, the command those lines name must exist by name
    # (setup.sh links it too; this one is for whoever skipped it).
    link_cli --quiet
    publish_avahi
    echo
    # Last, so it is what is on screen when the install finishes. An install
    # whose web page is still starting is not a failed install.
    cmd_url --wait 120 || true
}

link_cli() {
    # A clone's command on PATH, so it is `smoking-pi passwords` from any
    # directory rather than ~/smoking-pi/cli/smoking-pi. The .deb
    # installs /usr/bin/smoking-pi and Homebrew its own wrapper; this is
    # only for a checkout. A symlink, not a copy: the command finds its home
    # through readlink -f, and an upgrade of the checkout upgrades it.
    # /usr/local/bin is on every PATH (sudo's secure_path included) but
    # needs root; ~/.local/bin does not, and Debian's ~/.profile adds it at
    # login. --quiet: only say something when it changed or could not.
    local quiet=0 self found dir target
    [ "${1:-}" = --quiet ] && quiet=1
    self="$SMOKING_PI_HOME/cli/smoking-pi"
    if [ ! -e "$SMOKING_PI_HOME/.git" ] || [ ! -x "$self" ] || [ "${SMOKING_PI_PACKAGED:-0}" = 1 ]; then
        [ "$quiet" = 1 ] || echo "$SMOKING_PI_HOME is not a clone: its package put smoking-pi on the PATH."
        return 0
    fi
    found="$(command -v smoking-pi 2>/dev/null || true)"
    if [ -n "$found" ] && [ "$(readlink -f "$found")" = "$(readlink -f "$self")" ]; then
        [ "$quiet" = 1 ] || echo "smoking-pi is a command already: $found -> $self"
        return 0
    fi
    # Another smoking-pi that is not a link to a checkout is the package's
    # (or Homebrew's): shadowing it from /usr/local/bin would run this
    # checkout's code against the package's state. Said even under
    # --quiet: it is a "could not", and `smoking-pi` there is not this one.
    # A link to */packaging/smoking-pi is a checkout's from before the
    # command moved to cli/ (v2.28.0): repointed here, so the forwarding
    # file there can go one day.
    if [ -n "$found" ] && ! { [ -L "$found" ] && [[ "$(readlink "$found")" == */cli/smoking-pi || "$(readlink "$found")" == */packaging/smoking-pi ]]; }; then
        echo "Not linking: 'smoking-pi' is already $found (installed by a package). This checkout runs as $self."
        return 0
    fi
    for dir in ${SMOKING_PI_BIN_DIRS:-/usr/local/bin $HOME/.local/bin}; do
        target="$dir/smoking-pi"
        # Never replace a real file there, only a link a checkout made.
        if [ -e "$target" ] && [ ! -L "$target" ]; then continue; fi
        # Ours to write, else root's through a sudo that asks no password
        # (setup.sh may run unattended); a prompt would be worse than
        # ~/.local/bin.
        if { mkdir -p "$dir" 2>/dev/null && [ -w "$dir" ] && ln -sfn "$self" "$target" 2>/dev/null; } \
            || { [ -d "$dir" ] && sudo -n ln -sfn "$self" "$target" 2>/dev/null; }; then
            echo "smoking-pi is now a command: $target -> $self"
            if [ "$(command -v smoking-pi 2>/dev/null)" != "$target" ]; then
                case ":$PATH:" in
                    *":$dir:"*) ;;
                    *) echo "  $dir is not on this shell's PATH yet: open a new terminal (or log in again)." ;;
                esac
            fi
            return 0
        fi
    done
    echo "Could not link smoking-pi into ${SMOKING_PI_BIN_DIRS:-/usr/local/bin or ~/.local/bin}; run it as $self," >&2
    echo "or: sudo ln -s $self /usr/local/bin/smoking-pi" >&2
    return 0
}
