# shellcheck shell=bash
# smoking-pi cloud access: Grafana at a public name, behind Cloudflare Access:
# `plan`, `apply` and `destroy` (docs/cloudflare-tunnel-setup.md).
# Sourced by cli/smoking-pi, never run on its own.
#
# It runs on the operator's machine, as the rest of `cloud` does, and makes the
# side of `tunnel enable` that is at Cloudflare. cloud_access.py does what goes to
# Cloudflare, over the module in shared/cloud/cloudflare. The lead's side stays
# `tunnel enable` and `tunnel sso`, with their own checks: with --lead this runs
# them over SSH, and without it this prints them.
#
# Not under CLOUD_DIR: `cloud destroy --with-data` deletes a lead's directory
# there, and this state would go with it.
#
# Two secrets: the API token goes to Cloudflare and to OpenTofu, and the tunnel's
# token goes to the lead on SSH's standard input. Neither is in an argument, a
# file here or a state.

# access_py COMMAND [ARGS]: cloud_access.py. Its files are for this user only.
access_py() {
    local command="$1"; shift
    (
        umask 077
        export CLOUDFLARE_API_TOKEN="$CLOUD_TOKEN" PYTHONDONTWRITEBYTECODE=1 TF_PLUGIN_CACHE_DIR="${TF_PLUGIN_CACHE_DIR:-$CLOUD_CACHE/plugins}"
        mkdir -p "$TF_PLUGIN_CACHE_DIR" || exit 1
        exec python3 "$CLI_DIR/lib/cloud_access.py" "$command" --dir "$CLOUD_DIR-access" \
            --modules "$SMOKING_PI_HOME/shared/cloud" --tofu "$CLOUD_TOFU" --host "${ACCESS[host]}" "$@"
    )
}

# The API token, into CLOUD_TOKEN: CLOUDFLARE_API_TOKEN, or typed unseen.
access_ask_token() {
    CLOUD_TOKEN="${CLOUDFLARE_API_TOKEN:-}"
    if [ -z "$CLOUD_TOKEN" ] && [ -t 0 ]; then
        printf 'Cloudflare API token (it is not shown or kept): ' >&2
        IFS= read -rs CLOUD_TOKEN || true
        echo >&2
    fi
    CLOUD_TOKEN="${CLOUD_TOKEN//[[:space:]]/}"
    # Not for ssh, which may send its environment.
    unset CLOUDFLARE_API_TOKEN
    if [ -z "$CLOUD_TOKEN" ]; then
        echo "No Cloudflare API token: set CLOUDFLARE_API_TOKEN, or run this on a terminal and paste it when asked. Cloudflare was not asked anything." >&2
        return 2
    fi
    # As the provider takes one. A global API key is shorter.
    [[ "$CLOUD_TOKEN" =~ ^[A-Za-z0-9_-]{40,80}$ ]] \
        || { echo "That is not a Cloudflare API token: one has 40 characters or more. (The global API key can do everything in your account, and is not taken.) Cloudflare was not asked anything." >&2; return 2; }
}

# access_read plan|apply|destroy [ARGS]: what a person typed, into the caller's
# ACCESS, ACCESS_ARGS (what cloud_access.py takes) and ACCESS_GIVEN (as typed, to
# repeat it).
access_read() {
    local sub="$1" takes=" --get-tofu "
    shift
    case "$sub" in plan|apply) takes+="--team --email --account-id --zone-id --lead " ;; esac
    case "$sub" in apply|destroy) takes+="--confirm --yes -y " ;; esac
    while [ $# -gt 0 ]; do
        case "$1" in
            *eyJ*) echo "Not as an argument: a tunnel token shows in 'ps' and the shell's history. This command asks Cloudflare for it." >&2; return 2 ;;
            -*) [[ "$takes" == *" $1 "* ]] || { echo "unknown option ${1%%=*}" >&2; return 2; } ;;
            *) [ -z "${ACCESS[host]:-}" ] || { echo "one HOSTNAME only" >&2; return 2; }
               ACCESS[host]="$1"; shift; continue ;;
        esac
        case "$1" in
            --get-tofu) ACCESS[get]=1; shift; continue ;;
            --yes|-y) echo "--yes answers nothing here: this command puts a name on the Internet or takes it off. Type the name when it asks, or give --confirm HOSTNAME." >&2; return 2 ;;
        esac
        [ $# -ge 2 ] && [ -n "$2" ] || { echo "$1 needs a value" >&2; return 2; }
        case "$1" in
            --lead) LEAD_HOST_SSH="$2"; lead_host_ssh_valid || return ;;
            *) ACCESS_ARGS+=("$1" "$2") ;;
        esac
        [ "$1" = --confirm ] || ACCESS_GIVEN+=("$1" "$2")
        shift 2
    done
    [ -n "${ACCESS[host]:-}" ] \
        || { echo "Usage: smoking-pi cloud access $sub HOSTNAME   (such as grafana.example.com)" >&2; return 2; }
    access_py "check-$sub" "${ACCESS_ARGS[@]}"
}

# The lead that --lead names, before anything changes at Cloudflare.
access_read_lead() {
    local arg pins why="" rc=0
    for arg in ssh ssh-keygen; do
        command -v "$arg" >/dev/null 2>&1 || { echo "--lead needs $arg on this machine." >&2; return 1; }
    done
    LEAD_HOST_KNOWN="${CLOUD_DIR%/cloud}/known_hosts"
    ( umask 077 && mkdir -p "${CLOUD_DIR%/cloud}" && touch "$LEAD_HOST_KNOWN" ) || return 1
    pins="$(wc -l < "$LEAD_HOST_KNOWN")"
    lead_host_read || rc=$?
    lead_host_key_shown "$pins"
    if [ "$rc" != 0 ] || [ "${LEAD_HOST[sudo]:-no}" = no ]; then
        why="does not let this machine in and run sudo without a password, which --lead needs"
    # What `tunnel enable` asks for there. A lead that also measures has the role all.
    elif [ "${LEAD_HOST[env]:-no}" != yes ]; then why="has no Smoking Pi installed from the package"
    elif [ "${LEAD_HOST[edition]:-pro}" != pro ]; then why="runs the ${LEAD_HOST[edition]} edition, and this publishes Grafana, which only Pro has"
    elif [[ "${LEAD_HOST[role]:-all}" != @(all|lead) ]]; then why="has the role ${LEAD_HOST[role]}, which does not serve Grafana"
    elif [[ "$(lead_ssh "smoking-pi --help" </dev/null)" != *"tunnel sso"* ]]; then why="has a smoking-pi without 'tunnel sso': upgrade it first"
    fi
    [ -n "$why" ] || return 0
    echo "$LEAD_HOST_SSH $why. Nothing was changed at Cloudflare. Without --lead, this command says what to type on the lead." >&2
    return 1
}

# The lead's side: the connector, and then one login instead of two. $1 is the
# name, $2 the team and $3 the audience tag, as cloud_access.py checked them.
access_hand_over() {
    local token enable="smoking-pi tunnel enable $1 --team $2" sso="smoking-pi tunnel sso $3" rc=0
    echo
    if [ -z "$LEAD_HOST_SSH" ]; then
        cat <<NEXT
The lead connects its Grafana to the name. On the lead:
  1. sudo $enable
     It asks for the tunnel's token and does not show it. Copy that from
     Cloudflare's dashboard: Networking, Tunnels, "smoking-pi $1",
     Tunnel token.
  2. sudo $sso
With --lead USER@HOST, this command does both over SSH.
NEXT
        return 0
    fi
    # Read first: with nothing on its standard input, the lead would keep an old one.
    token="$(access_py token)" || return
    echo "== On $LEAD_HOST_SSH: $enable"
    printf '%s\n' "$token" | lead_ssh "$LEAD_HOST_SUDO$enable" || rc=$?
    token=""
    if [ "$rc" = 4 ]; then
        echo "The lead says above what it saw at the name. If that is the login of another team, run this again with the right --team. If it is no login, a new name may need some minutes: then the same command goes on from here." >&2
        return 4
    fi
    [ "$rc" = 0 ] || { lead_ssh_failed "$rc" "smoking-pi tunnel enable"; return 1; }
    echo; echo "== On $LEAD_HOST_SSH: $sso"
    lead_ssh "$LEAD_HOST_SUDO$sso" </dev/null || rc=$?
    [ "$rc" = 0 ] || { lead_ssh_failed "$rc" "smoking-pi tunnel sso"; return 1; }
}

cloud_access() {
    local sub="${1:-}" found name team aud
    # Shared with leadhost.sh and the functions above, for this command only.
    local LEAD_HOST_SSH="" LEAD_HOST_KNOWN="" LEAD_HOST_SUDO="" LEAD_HOST_DEVICE=""
    local ACCESS_ARGS=() ACCESS_GIVEN=()
    local -A ACCESS=() LEAD_HOST=()
    case "$sub" in
        plan|apply|destroy) shift ;;
        *) echo "Usage: smoking-pi cloud access plan | apply | destroy HOSTNAME   (smoking-pi cloud --help)" >&2; return 2 ;;
    esac
    access_read "$sub" "$@" || return
    cloud_find_tofu "${ACCESS[get]:-0}" || return
    access_ask_token || return
    if [ "$sub" = plan ]; then
        access_py plan "${ACCESS_ARGS[@]}" --apply "smoking-pi cloud access apply ${ACCESS[host]}$([ "${#ACCESS_GIVEN[@]}" = 0 ] || printf ' %q' "${ACCESS_GIVEN[@]}")"
        return
    fi
    [ -z "$LEAD_HOST_SSH" ] || access_read_lead || return
    access_py "$sub" "${ACCESS_ARGS[@]}" || return
    [ "$sub" = apply ] || return 0
    found="$(access_py handover)" || return
    read -r name team aud <<< "$found"
    access_hand_over "$name" "$team" "$aud" || return
    echo
    echo "Look at the name from outside: smoking-pi tunnel check $name --team $team --ip PUBLIC-ADDRESS-OF-THE-LEAD"
}
