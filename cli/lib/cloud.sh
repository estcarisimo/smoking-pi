# shellcheck shell=bash
# smoking-pi cloud: a dedicated lead on Hetzner Cloud: `plan`, `apply`,
# `status` and `destroy` (docs/lead-on-hetzner.md).
# Sourced by cli/smoking-pi, never run on its own.
#
# It runs on the operator's machine, as `fleet lead install` does: no env
# file, no sudo. This file reads what a person typed, asks for the token,
# finds OpenTofu and does what goes over SSH. cloud_hetzner.py does what goes
# to Hetzner, over the modules in shared/cloud/hetzner.
#
# `apply` looks at what exists before every step, so the same command goes on
# after a cut. What a person chose is in CLOUD_DIR/NAME/lead.json.
#
# Two secrets: the project's token goes to Hetzner and to OpenTofu, and a
# Tailscale auth key goes to the server on SSH's standard input. Neither is in
# an argument, a file here, a state or cloud-init.

# The release that CI runs the modules with, and the SHA-256 of its archives
# (tofu_VERSION_SHA256SUMS, signed by OpenTofu's key E3E6E43D84CB852EADB0051D0C0AF313E5FD9F80).
CLOUD_TOFU_VERSION=1.13.13
CLOUD_TOFU_SHA256="
linux_amd64 a3abfbe70027d0fe860b3c47d8fb4cdc7c306a74cc7ffaf1761cd7a99234088f
linux_arm64 379df860e3b0961bb78d25762a6ef2b670a461cf40df4da9684221b4d9625a8e
darwin_amd64 a6af28fad7da89039391e2b5f9b1fc98ea022c974f839f00b12caee41a102530
darwin_arm64 adc367bc4250e6654d937750c45c9d07eab312ada42dabbb9c5d52faaa0e1268"

# cloud_py COMMAND [ARGS]: cloud_hetzner.py. Its files are for this user only.
cloud_py() {
    local command="$1"; shift
    (
        umask 077
        export HCLOUD_TOKEN="$CLOUD_TOKEN" PYTHONDONTWRITEBYTECODE=1 TF_PLUGIN_CACHE_DIR="${TF_PLUGIN_CACHE_DIR:-$CLOUD_CACHE/plugins}"
        mkdir -p "$TF_PLUGIN_CACHE_DIR" || exit 1
        exec python3 "$CLI_DIR/lib/cloud_hetzner.py" "$command" --dir "$CLOUD_DIR" \
            --modules "$SMOKING_PI_HOME/shared/cloud/hetzner" --tofu "$CLOUD_TOFU" "$@"
    )
}

# Whether this machine's states of lead $1 hold anything.
cloud_has_state() {
    grep -qs '"type": "hcloud_' "$CLOUD_DIR/$1/keep/terraform.tfstate" "$CLOUD_DIR/$1/host/terraform.tfstate"
}

# cloud_chosen NAME KEY...: what a person chose for lead NAME before. It fails
# when that cannot be read, which is not the same as nothing.
cloud_chosen() {
    local name="$1"; shift
    [ ! -e "$CLOUD_DIR/$name/lead.json" ] || cloud_py chosen --name "$name" --keys "$@"
}

# The OpenTofu to run, into CLOUD_TOFU: the one in the PATH when the modules
# take it, else the one downloaded before, else a download if $1 is 1.
cloud_find_tofu() {
    local oldest have="" pinned="$CLOUD_CACHE/tofu-$CLOUD_TOFU_VERSION"
    oldest="$(sed -n 's/.*required_version = ">= \(.*\)".*/\1/p' "$SMOKING_PI_HOME/shared/cloud/hetzner/keep/versions.tf")"
    if CLOUD_TOFU="$(command -v tofu)"; then
        have="$("$CLOUD_TOFU" version -json | sed -n 's/.*"terraform_version": *"\([^"]*\)".*/\1/p')" || have=""
        if [ -n "$have" ] && [ "$(printf '%s\n' "$oldest" "$have" | sort -V | head -n 1)" = "$oldest" ]; then return 0; fi
    fi
    CLOUD_TOFU="$pinned"
    [ ! -x "$pinned" ] || return 0
    if [ "$1" = 1 ]; then cloud_get_tofu; return; fi
    echo "This command needs OpenTofu $oldest or later, and this machine has ${have:-none that runs}." >&2
    echo "Install it (https://opentofu.org/docs/intro/install/), or run this again with --get-tofu:" >&2
    echo "it downloads OpenTofu $CLOUD_TOFU_VERSION (35 MB) from its GitHub release into $CLOUD_CACHE," >&2
    echo "for this command only, and checks its SHA-256 first." >&2
    return 1
}

cloud_get_tofu() {
    local platform want got part rc=0
    if [ "$(id -u)" = 0 ]; then
        echo "--get-tofu does not run as root. Run it as your own user, or install OpenTofu: https://opentofu.org/docs/intro/install/" >&2
        return 1
    fi
    platform="$(uname -s | tr '[:upper:]' '[:lower:]')_$(uname -m | sed 's/x86_64/amd64/; s/aarch64/arm64/')"
    want="$(awk -v p="$platform" '$1 == p { print $2 }' <<< "$CLOUD_TOFU_SHA256")"
    if [ -z "$want" ]; then
        echo "--get-tofu has no build for this machine ($platform). Install OpenTofu: https://opentofu.org/docs/intro/install/" >&2
        return 1
    fi
    ( umask 077 && mkdir -p "$CLOUD_CACHE" ) || return 1
    part="$(mktemp -d "$CLOUD_CACHE/get-tofu.XXXXXX")" || return 1
    echo "Downloading OpenTofu $CLOUD_TOFU_VERSION for $platform..." >&2
    curl -fsSL --proto '=https' -o "$part/archive" \
        "https://github.com/opentofu/opentofu/releases/download/v$CLOUD_TOFU_VERSION/tofu_${CLOUD_TOFU_VERSION}_$platform.tar.gz" || rc=1
    if [ "$rc" = 0 ]; then
        # (Python's: macOS has had no sha256sum.)
        got="$(python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$part/archive")" || got=""
        if [ "$got" != "$want" ]; then
            echo "The download does not have the SHA-256 this release expects. It was deleted and not run." >&2
            rc=1
        fi
    fi
    # In its place only when it is whole: a file there counts as checked.
    if [ "$rc" = 0 ]; then
        tar -xzf "$part/archive" -C "$part" tofu && mv "$part/tofu" "$CLOUD_TOFU" || rc=1
    fi
    rm -rf "$part"
    return "$rc"
}

# One run at a time for each lead, from what it shows a person to the end of
# what it does. This shell keeps the file open until the command ends, and so
# do its children: Python goes on with OpenTofu when the terminal closes.
cloud_lock() {
    local file="$CLOUD_DIR/${CLOUD[name]}.lock" fd
    ( umask 077 && mkdir -p "$CLOUD_DIR" && : >> "$file" ) || return 1
    exec {fd}>> "$file"
    cloud_py lock --name "${CLOUD[name]}" --fd "$fd"
}

# The project's API token, into CLOUD_TOKEN: HCLOUD_TOKEN, or typed unseen.
# $1: which kind the command needs.
cloud_ask_token() {
    CLOUD_TOKEN="${HCLOUD_TOKEN:-}"
    if [ -z "$CLOUD_TOKEN" ] && [ -t 0 ]; then
        printf 'Hetzner Cloud API token (%s; it is not shown or kept): ' "$1" >&2
        IFS= read -rs CLOUD_TOKEN || true
        echo >&2
    fi
    CLOUD_TOKEN="${CLOUD_TOKEN//[[:space:]]/}"
    if [ -z "$CLOUD_TOKEN" ]; then
        echo "No Hetzner Cloud API token: set HCLOUD_TOKEN, or run this on a terminal and paste it when asked. Hetzner was not asked anything." >&2
        return 2
    fi
    [[ "$CLOUD_TOKEN" =~ ^[A-Za-z0-9]{64}$ ]] \
        || { echo "That is not a Hetzner Cloud API token: one is 64 letters and digits. Hetzner was not asked anything." >&2; return 2; }
}

# Whether CLOUD_TS_KEY is an auth key. An API token or an OAuth client's secret
# opens more than one machine's sign-in, and no such thing goes to a server.
cloud_ts_key_valid() {
    [[ "$CLOUD_TS_KEY" =~ ^tskey-auth-[A-Za-z0-9_-]+$ ]] && return 0
    echo "That is not a Tailscale auth key: one starts with tskey-auth-. (An API access token and an OAuth client secret do more, and are not taken.)" >&2
    return 2
}

# The public IPv4 address this machine leaves from, as Cloudflare's resolver
# address sees it, or nothing.
cloud_own_v4() {
    curl -4 -fsS --max-time 10 https://1.1.1.1/cdn-cgi/trace 2>/dev/null | sed -n 's/^ip=//p' || true
}

# The first line of the operator's public key: the ones ssh tries by itself,
# else the agent's first.
cloud_public_key() {
    local file
    for file in "$HOME/.ssh/id_ed25519.pub" "$HOME/.ssh/id_ecdsa.pub" "$HOME/.ssh/id_rsa.pub"; do
        if [ -r "$file" ]; then head -n 1 "$file"; return; fi
    done
    ssh-add -L 2>/dev/null | head -n 1 || true
}

# As the module takes it (shared/cloud/hetzner/host/variables.tf).
cloud_key_valid() {
    [[ "$1" =~ ^(ssh-|ecdsa-sha2-|sk-)[a-z0-9@.-]+\ [A-Za-z0-9+/]+=*(\ .*)?$ ]]
}

cloud_name_valid() {
    [[ "$1" =~ ^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$ ]] && return 0
    # (Not shown: it may be a secret that is in the wrong place.)
    echo "That is not a lead's name: 1 to 40 lowercase letters, digits and hyphens, and no hyphen at either end." >&2
    return 2
}

# Whether ssh logs in with the public key $1 and asks nothing, as every step
# here needs: an agent has it, or a file that ssh tries by itself does, with no
# passphrase.
cloud_key_usable() {
    local want config agent file keys
    want="$(cut -d' ' -f1,2 <<< "$1")"
    config="$(ssh -G -- smokingpi@192.0.2.1 2>/dev/null)" || config=""
    # (A password manager's agent may be named in ~/.ssh/config only.)
    agent="$(sed -n 's/^identityagent //p' <<< "$config")"
    case "$agent" in ""|none|SSH_AUTH_SOCK) agent="${SSH_AUTH_SOCK:-}" ;; esac
    keys="$(SSH_AUTH_SOCK="${agent/#\~/$HOME}" ssh-add -L 2>/dev/null | cut -d' ' -f1,2)" || keys=""
    if grep -qxF -- "$want" <<< "$keys"; then return 0; fi
    while read -r file; do
        [ "$(ssh-keygen -y -P '' -f "${file/#\~/$HOME}" 2>/dev/null </dev/null | cut -d' ' -f1,2)" != "$want" ] || return 0
    done <<< "$(sed -n 's/^identityfile //p' <<< "$config")"
    return 1
}

# cloud_read plan|apply|destroy|status [ARGS]: what a person typed, checked as
# far as this machine can, into the caller's CLOUD, CLOUD_ARGS (what
# cloud_hetzner.py takes) and CLOUD_GIVEN (as typed, to repeat it). For apply
# and destroy, with the lead's lock.
cloud_read() {
    local sub="$1" takes=" --get-tofu " networks
    shift
    case "$sub" in
        plan|apply) takes+="--type --location --volume-gb --listen --ssh-from --ssh-key --version --url --name --init --join --replace " ;;
        destroy) takes+="--with-data " ;;
    esac
    case "$sub" in apply|destroy) takes+="--confirm --server-gone --yes -y " ;; esac
    while [ $# -gt 0 ]; do
        case "$1" in
            -*) [[ "$takes" == *" $1 "* ]] || { echo "unknown option ${1%%=*}" >&2; return 2; } ;;
            *) [ -z "${CLOUD[name]:-}" ] || { echo "one NAME only" >&2; return 2; }
               cloud_name_valid "$1" || return
               CLOUD[name]="$1"; shift; continue ;;
        esac
        case "$1" in
            --get-tofu) CLOUD[get]=1; shift; continue ;;
            --server-gone) CLOUD[gone]=1; shift; continue ;;
            --with-data) CLOUD_ARGS+=("$1"); shift; continue ;;
            --replace) CLOUD_ARGS+=("$1"); CLOUD_GIVEN+=("$1"); shift; continue ;;
            --init|--join)
                [ -z "${CLOUD[mode]:-}" ] || [ "${CLOUD[mode]}" = "${1#--}" ] \
                    || { echo "--init creates a fleet and --join joins one: only one of them." >&2; return 2; }
                CLOUD[mode]="${1#--}"; CLOUD_GIVEN+=("$1"); shift; continue ;;
            --yes|-y)
                echo "--yes answers nothing here: this command spends money or deletes a server. Type the lead's name when it asks, or give --confirm NAME." >&2
                return 2 ;;
        esac
        [ $# -ge 2 ] && [ -n "$2" ] || { echo "$1 needs a value" >&2; return 2; }
        case "$1" in
            --confirm) CLOUD[confirm]="$2"; shift 2; continue ;;
            --ssh-from)
                networks="$(cloud_py networks --ssh-from "$2")" || return 2
                CLOUD_ARGS+=("$1" "$networks"); CLOUD[ssh_from]=1 ;;
            --ssh-key)
                [ -r "$2" ] || { echo "--ssh-key $2: no such file here." >&2; return 2; }
                CLOUD[key]="$(head -n 1 "$2")"
                cloud_key_valid "${CLOUD[key]}" || { echo "The first line of $2 is not an SSH public key. Give the .pub file, never the private key." >&2; return 2; } ;;
            --version) CLOUD[version]="$2" ;;
            --url) CLOUD[urls]="${CLOUD[urls]:+${CLOUD[urls]},}$2" ;;
            --name) lead_host_name_valid "$2" || return; CLOUD_ARGS+=(--lead-name "$2") ;;
            --volume-gb)
                { [[ "$2" =~ ^[1-9][0-9]{1,4}$ ]] && [ "$2" -le 10240 ]; } \
                    || { echo "--volume-gb $2: a whole number from 10 to 10240." >&2; return 2; }
                CLOUD_ARGS+=("$1" "$2") ;;
            --listen)
                [[ "$2" =~ ^(tailscale|public)$ ]] \
                    || { echo "--listen $2: tailscale, or public (the lead's port 8443 open to every address)." >&2; return 2; }
                CLOUD_ARGS+=("$1" "$2"); CLOUD[listen]="$2" ;;
            *) CLOUD_ARGS+=("$1" "$2") ;;
        esac
        CLOUD_GIVEN+=("$1" "$2"); shift 2
    done
    if [ -z "${CLOUD[name]:-}" ]; then
        [ "$sub" != status ] || return 0
        echo "Usage: smoking-pi cloud $sub NAME   (NAME: what to call the lead, such as office)" >&2; return 2
    fi
    if [ -n "${CLOUD[confirm]:-}" ] && [ "${CLOUD[confirm]}" != "${CLOUD[name]}" ]; then
        echo "--confirm ${CLOUD[confirm]} is not the name of this lead, ${CLOUD[name]}. Nothing was changed." >&2; return 2
    fi
    case "$sub" in apply|destroy) cloud_lock ;; esac
}

# cloud_read_lead plan|apply [ARGS]: what both check of the lead asked for, on
# this machine and at the apt repository, before Hetzner is asked anything.
cloud_read_lead() {
    local sub="$1" name own ssh_from rc=0
    cloud_read "$@" || return
    name="${CLOUD[name]}"
    CLOUD[mode]="${CLOUD[mode]:-$(cloud_chosen "$name" install mode)}" || return
    if [ "$sub" = apply ] && [ -z "${CLOUD[mode]}" ]; then
        echo "Say which lead this is: --init creates a fleet, --join makes it a standby lead of the one you have." >&2; return 2
    fi
    [ -z "${CLOUD[mode]}" ] || CLOUD_ARGS+=(--mode "${CLOUD[mode]}")
    if [ -n "${CLOUD[urls]:-}" ]; then
        CLOUD[urls]="$(ENV_FILE=/dev/null; fleet_urls_checked "${CLOUD[urls]}" --url)" || return 2
        CLOUD_ARGS+=(--urls "${CLOUD[urls]}")
    fi
    if [ -z "${CLOUD[key]:-}" ]; then
        CLOUD[key]="$(cloud_chosen "$name" settings ssh_public_key)" || return
        CLOUD[key]="${CLOUD[key]:-$(cloud_public_key)}"
        cloud_key_valid "${CLOUD[key]}" || { echo "No SSH key of yours in ~/.ssh or in the SSH agent. Say which public key logs in to the server: --ssh-key FILE.pub" >&2; return 2; }
    fi
    CLOUD_ARGS+=(--ssh-public-key "${CLOUD[key]}")
    if [ "$sub" = apply ] && ! cloud_key_usable "${CLOUD[key]}"; then
        echo "ssh on this machine cannot use the key '$(cut -c1-24 <<< "${CLOUD[key]}")... $(cut -d' ' -f3- <<< "${CLOUD[key]}")' without asking, and this command has to log in to the server with it. Add its private key to your SSH agent (ssh-add FILE), or give another key: --ssh-key FILE.pub. Nothing was changed." >&2
        return 1
    fi
    own="$(lead_host_own_version)"; own="${own/-rc./\~rc.}"
    CLOUD[version]="${CLOUD[version]:-$(cloud_chosen "$name" install version)}" || return
    CLOUD[version]="${CLOUD[version]/-rc./\~rc.}"
    [ -z "${CLOUD[version]}" ] || CLOUD_ARGS+=(--version "${CLOUD[version]}")
    CLOUD[version]="${CLOUD[version]:-$own}"
    if [ -z "${CLOUD[version]}" ]; then
        echo "This checkout is not on a release, so say which one the server would install: --version X.Y.Z" >&2; return 2
    fi
    [[ "${CLOUD[version]}" =~ ^[0-9]+\.[0-9]+\.[0-9]+(~rc\.[0-9]+)?$ ]] || { echo "--version ${CLOUD[version]}: X.Y.Z, a published release." >&2; return 2; }
    CLOUD_ARGS+=(--version-text "smoking-pi ${CLOUD[version]}$([ "${CLOUD[version]}" != "$own" ] || echo ", the same as this command")")
    if [ "$sub" = apply ] && [ -n "$CLOUD_TS_KEY" ] && [ "${CLOUD[listen]:-}" != public ] \
        && [ "$(cloud_chosen "$name" settings public)" != True ]; then
        cloud_ts_key_valid || { echo "It came from TS_AUTHKEY. Nothing was changed." >&2; return 2; }
    fi
    cloud_find_tofu "${CLOUD[get]:-0}" || return
    if [ "$sub" = plan ]; then cloud_ask_token "a read-only one is enough"
    else cloud_ask_token "with read and write permission"
    fi || return

    lead_host_published "${CLOUD[version]}" || rc=$?
    case "$rc" in
        0) ;;
        2) echo "The apt repository that the server installs from did not answer: $LEAD_HOST_APT" >&2; return 1 ;;
        *) echo "smoking-pi ${CLOUD[version]} is not in the apt repository that the server installs from: --version with a published release." >&2; return 1 ;;
    esac
    ssh_from="${CLOUD[ssh_from]:-$(cloud_chosen "$name" settings ssh_from)}" || return
    if [ -z "$ssh_from" ]; then
        own="$(cloud_own_v4)"
        if ! ipv4_valid "$own" || ! v4_is_public "$own"; then
            echo "The public IPv4 address of this machine is not known, and SSH is never open to the whole Internet. Say where you connect from: --ssh-from ADDRESS" >&2
            return 1
        fi
        CLOUD_ARGS+=(--ssh-from "$own/32")
    fi
    CLOUD_ARGS+=(--installs "${CLOUD[version]}" --apply "$(cloud_this_apply)")
}

# `cloud apply` with what a person typed, for a message that repeats it.
cloud_this_apply() {
    printf 'smoking-pi cloud apply %s' "${CLOUD[name]}"
    [ "${#CLOUD_GIVEN[@]}" = 0 ] || printf ' %q' "${CLOUD_GIVEN[@]}"
    [ -z "${CLOUD[gone]:-}" ] || printf ' --server-gone'
}

cloud_plan() {
    cloud_read_lead plan "$@" || return
    cloud_py plan --name "${CLOUD[name]}" "${CLOUD_ARGS[@]}"
}

# The lead's server as this machine's state has it, into LEAD_HOST_SSH and
# LEAD_HOST_DEVICE. Both are empty without a server, or without its address.
cloud_server() {
    local id="" found pinned="$CLOUD_DIR/${CLOUD[name]}/pinned"
    found="$(cloud_py where --name "${CLOUD[name]}")" || return
    read -r id LEAD_HOST_SSH LEAD_HOST_DEVICE <<< "$found"
    [ -n "$LEAD_HOST_SSH" ] || return 0
    LEAD_HOST_KNOWN="${CLOUD_DIR%/cloud}/known_hosts"
    ( umask 077 && touch "$LEAD_HOST_KNOWN" ) || return 1
    [ "$(cat "$pinned" 2>/dev/null)" != "$id" ] || return 0
    # Another server than the last one this command logged in to, so another
    # host key, and in public mode at the same address.
    ssh-keygen -R "${LEAD_HOST_SSH#*@}" -f "$LEAD_HOST_KNOWN" >/dev/null 2>&1 || true
    ( umask 077 && echo "$id" > "$pinned" )
}

# cloud_check_release WROTE: remember which release wrote the data on the volume,
# and refuse to put the one of this run on a new server when it is older.
cloud_check_release() {
    cloud_py data-release --name "${CLOUD[name]}" --wrote "$1" --installs "${CLOUD[version]}" --apply "$(cloud_this_apply)"
}

# cloud_confirm name|shown: the lead's name, typed or in --confirm. For what
# is only `shown`, a terminal is enough.
cloud_confirm() {
    local typed="${CLOUD[confirm]:-}"
    if [ -z "$typed" ]; then
        if [ ! -t 0 ]; then
            echo "Nobody is here to confirm that. Run it on a terminal, or add --confirm ${CLOUD[name]}. Nothing was changed." >&2
            return 2
        fi
        [ "$1" != shown ] || return 0
        printf "Type the lead's name (%s) to go on: " "${CLOUD[name]}" >&2
        IFS= read -r typed || true
    fi
    [ "$typed" = "${CLOUD[name]}" ] || { echo "That is not ${CLOUD[name]}. Nothing was changed." >&2; return 2; }
}

# cloud_propose COMMAND [ARGS]: a command of cloud_hetzner.py that shows what
# it would do, and the same for cloud_carry_out, into CLOUD[proposed]. No other
# run can read or write it there, as it could in a file.
cloud_propose() {
    { CLOUD[proposed]="$(cloud_py "$@" 3>&1 >&4)"; } 4>&1
}

# cloud_carry_out apply|destroy [ARGS]: what was just proposed. A person
# confirms it, the lead is stopped and its volume unmounted when the server goes
# or stops, and only then Hetzner is asked to change anything.
cloud_carry_out() {
    local proposed="${CLOUD[proposed]}" becomes confirm cost answers="" wrote="" server rc=0
    # Its first line is for this shell (propose, in cloud_hetzner.py). What is
    # not one of these is no permission to go on.
    read -r becomes confirm cost <<< "$proposed"
    case "$becomes $confirm" in
        "goes name"|"stops name"|"stays name"|"stays shown"|"stays no") ;;
        *) echo "What this would do could not be read. Nothing was changed." >&2; return 1 ;;
    esac
    cloud_server || return
    if [ "$becomes" != stays ]; then
        server="${LEAD_HOST_SSH:-The server}"
        # Before the question: whoever answers it knows what comes first.
        if [ -z "$LEAD_HOST_SSH" ]; then
            echo "The address of the server is not in this machine's state." >&2
        elif lead_ssh "sudo -n true" </dev/null; then
            answers=1
        fi
        if [ -z "$answers" ] && [ -n "${CLOUD[gone]:-}" ]; then
            echo "$server does not answer over SSH (above): this goes on without stopping its lead or unmounting the volume."
        elif [ -z "$answers" ]; then
            {
                echo "$server does not answer over SSH (above), so its lead cannot be stopped and its volume unmounted first. Nothing was changed."
                echo "The firewall lets SSH in only from $(cloud_chosen "${CLOUD[name]}" settings ssh_from). If this machine has another address now: smoking-pi cloud apply ${CLOUD[name]} --ssh-from ADDRESS"
                echo "If the server is broken or gone, add --server-gone: this goes on without it, and what it has not written to the volume is lost."
            } >&2
            return 1
        fi
    fi
    if [ "$becomes" = goes ]; then
        # The newest release that ran on the data (data_release_record,
        # cli/lib/core.sh), while there is a server to ask.
        if [ -n "$answers" ]; then
            # (tail: some login shells print a line first.)
            wrote="$(lead_ssh "sudo -n cat /var/lib/smoking-pi-data/release" </dev/null 2>/dev/null | tail -n 1)" || wrote=""
        fi
        if [ "$1" = destroy ]; then cloud_py data-release --name "${CLOUD[name]}" --wrote "$wrote" || return
        else cloud_check_release "$wrote" || { echo "Nothing was changed." >&2; return 1; }
        fi
    fi
    [ "$confirm" != name ] || [ -z "$cost" ] \
        || echo "Hetzner bills $cost for it, without VAT, until it is deleted, whether the lead is used or not."
    [ "$confirm" = no ] || cloud_confirm "$confirm" || return
    if [ -n "$answers" ]; then
        # The question may have waited for hours.
        cloud_py "$@" --check --name "${CLOUD[name]}" <<< "$proposed" || return
        echo; echo "== Stopping the lead on $LEAD_HOST_SSH, and unmounting its volume"
        if ! lead_host_release_script | lead_ssh "sudo -n bash -s"; then
            echo "That failed, so nothing was changed at Hetzner. To start the lead again: ssh $LEAD_HOST_SSH sudo systemctl start docker smoking-pi" >&2
            return 1
        fi
    fi
    cloud_py "$@" --name "${CLOUD[name]}" <<< "$proposed" || rc=$?
    [ "$rc" = 0 ] || [ -z "$answers" ] || cloud_py stopped --name "${CLOUD[name]}" >&2
    return "$rc"
}

# Until the server lets this machine in, SMOKING_PI_CLOUD_WAIT seconds at most
# (300). A new one takes about a minute.
cloud_wait() {
    local deadline=$((SECONDS + ${SMOKING_PI_CLOUD_WAIT:-300})) pins why
    pins="$(wc -l < "$LEAD_HOST_KNOWN")"
    echo; echo "== Waiting for $LEAD_HOST_SSH to take SSH"
    until why="$(lead_ssh true </dev/null 2>&1)"; do
        if [ "$SECONDS" -ge "$deadline" ] || [[ "$why" == *"Host key verification failed"* ]]; then
            printf '%s\n' "$why" >&2
            echo "The server is there, and Hetzner bills it, but this machine cannot log in to it. The firewall lets SSH in only from $(cloud_chosen "${CLOUD[name]}" settings ssh_from): with another address now, add --ssh-from ADDRESS. The same command again goes on from here." >&2
            return 1
        fi
        sleep 5
    done
    lead_host_key_shown "$pins"
    # The first boot installs packages, and this command would too.
    lead_ssh "timeout 600 cloud-init status --wait" </dev/null >/dev/null 2>&1 \
        || echo "The server's first boot reports a problem: ssh $LEAD_HOST_SSH cloud-init status --long. Going on."
    lead_host_read || { lead_ssh_failed 255 "looking at the server"; return 1; }
}

cloud_apply() {
    local js="" listen=tailscale public name urls url us=() rc=0 LEAD_HOST_IN_FLEET=""
    # Shared with cloud_server and leadhost.sh, for this command only.
    local LEAD_HOST_SSH="" LEAD_HOST_KNOWN="" LEAD_HOST_SUDO="" LEAD_HOST_AT="" LEAD_HOST_DEVICE="" LEAD_HOST_REFUSED=0
    local -A LEAD_HOST=()
    cloud_read_lead apply "$@" || return
    # Piped in, a join string is checked before anything costs money. On a
    # terminal it is asked for when it is needed: it lasts an hour.
    if [ "${CLOUD[mode]}" = join ] && [[ " ${CLOUD_GIVEN[*]} " == *" --join "* ]] && [ ! -t 0 ]; then
        js="$(fleet_lead_string_read "")"
        fleet_lead_string_check "$js" || return
    fi
    cloud_propose plan --propose --name "${CLOUD[name]}" "${CLOUD_ARGS[@]}" || return
    cloud_carry_out apply || return
    cloud_server || return
    cloud_wait || return
    # Without an old server to ask, the volume says it only now.
    if lead_host_needs_package && [ -n "${LEAD_HOST[data_release]:-}" ]; then
        cloud_check_release "${LEAD_HOST[data_release]}" || return
    fi

    # The lead that is on the volume says what it is, whatever it was created as.
    case "$(fleet_json_get "${LEAD_HOST[fleet]:-}" lead role)" in
        active) CLOUD[mode]=init; LEAD_HOST_IN_FLEET=1 ;;
        standby) CLOUD[mode]=join; LEAD_HOST_IN_FLEET=1 ;;
        *) ! lead_host_returns || LEAD_HOST_IN_FLEET=1 ;;
    esac
    public="$(cloud_chosen "${CLOUD[name]}" settings public)" || return
    [ "$public" != True ] || listen=public
    name="$(cloud_chosen "${CLOUD[name]}" install name)" || return
    urls="$(cloud_chosen "${CLOUD[name]}" install urls)" || return
    set -- "$LEAD_HOST_SSH" --listen "$listen" "--${CLOUD[mode]}" --data-device "$LEAD_HOST_DEVICE" --version "${CLOUD[version]}"
    [ -z "$name" ] || set -- "$@" --name "$name"
    IFS=, read -ra us <<< "$urls"
    for url in "${us[@]}"; do set -- "$@" --url "$url"; done
    [ "$listen" != tailscale ] || cloud_tailnet || return

    echo; echo "== Installing the lead on it: smoking-pi fleet lead install$(printf ' %q' "$@")"
    if [ -n "$js" ]; then fleet_lead_install "$@" < <(printf '%s\n' "$js") || rc=$?
    else fleet_lead_install "$@" || rc=$?
    fi
    js=""
    # 3: the lead runs, and does not answer at its public address yet.
    case "$rc" in 0|3) ;; *) return 1 ;; esac
    # A volume that grew: its filesystem does not, by itself.
    lead_ssh "sudo -n resize2fs '$LEAD_HOST_DEVICE'" </dev/null >/dev/null 2>&1 \
        || echo "The volume's filesystem could not be checked for its size: ssh $LEAD_HOST_SSH sudo resize2fs $LEAD_HOST_DEVICE" >&2
    ! lead_host_needs_package || LEAD_HOST[data_release]="${CLOUD[version]}"
    cloud_py data-release --name "${CLOUD[name]}" --wrote "${LEAD_HOST[data_release]:-}"
    cloud_py finished --name "${CLOUD[name]}"
    echo
    cloud_show "${CLOUD[name]}" || [ "$rc" != 0 ] || rc=1
    LEAD_HOST_AT="${LEAD_HOST[tailnet]:-}"
    echo "Grafana: $(lead_host_grafana "$listen")"
    [ "$listen" != tailscale ] || [ -z "${LEAD_HOST[tailnet_expires]:-}" ] \
        || echo "The server's sign-in to Tailscale ends on ${LEAD_HOST[tailnet_expires]%%T*}, and then no probe reaches the lead. In Tailscale's admin console, turn off key expiry for it."
    return "$rc"
}

# The server in the tailnet, before anything there listens: Tailscale installed,
# its sign-in on the volume, and an auth key only when that signs in to nothing.
# Status 4: it is not in the tailnet yet.
cloud_tailnet() {
    local rc=0 used=""
    if [ "${LEAD_HOST[tailnet_kept]:-}" != yes ] || ! lead_host_in_tailnet; then
        if [ "${LEAD_HOST[data_ready]:-}" != yes ]; then
            lead_host_check_data > /dev/null
            [ "$LEAD_HOST_REFUSED" = 0 ] || { lead_host_check_data >&2; return 1; }
            lead_host_prepare_data || return
        fi
        echo; echo "== Installing Tailscale on $LEAD_HOST_SSH"
        lead_host_tailscale_script | lead_ssh "${LEAD_HOST_SUDO}bash -s -- tailscale" || rc=$?
        [ "$rc" = 0 ] || { lead_ssh_failed "$rc" "installing Tailscale"; return 1; }
        lead_host_read || { lead_ssh_failed 255 "looking at the server again"; return 1; }
    fi
    # (NoState: also what a refused key leaves after a sign-in that ended.)
    if [[ "${LEAD_HOST[tailscale]:-}" =~ ^(NeedsLogin|NoState)$ ]]; then
        if [ -z "$CLOUD_TS_KEY" ] && [ -t 0 ]; then
            printf "A Tailscale auth key, for one use and with a tag (Tailscale's admin console, Settings, Keys; it is not shown or kept; none: sign the server in by hand): " >&2
            IFS= read -rs CLOUD_TS_KEY || true
            echo >&2
            CLOUD_TS_KEY="${CLOUD_TS_KEY//[[:space:]]/}"
        fi
        if [ -n "$CLOUD_TS_KEY" ] && cloud_ts_key_valid; then
            echo; echo "== Signing $LEAD_HOST_SSH in to your tailnet"
            { lead_host_tailnet_script; printf '%s\n' "$CLOUD_TS_KEY"; } | lead_ssh "${LEAD_HOST_SUDO}bash -s -- tailnet" || rc=$?
            used=1
            [ "$rc" != 255 ] || { lead_ssh_failed "$rc" "signing the server in to Tailscale"; return 1; }
            lead_host_read || { lead_ssh_failed 255 "looking at the server again"; return 1; }
        fi
    fi
    [ -z "$CLOUD_TS_KEY" ] || [ -n "$used" ] || echo "The Tailscale auth key was not used."
    CLOUD_TS_KEY=""
    if ! lead_host_in_tailnet; then cloud_tailnet_next; return 4; fi
    echo "The server is in your tailnet, at ${LEAD_HOST[tailnet]}."
}

# The server is there, with Tailscale on it, and is not in the tailnet.
cloud_tailnet_next() {
    echo
    echo "The server runs, and it is not a lead yet: it is not in your tailnet. What is left:"
    case "${LEAD_HOST[tailscale]:-}" in
        NeedsMachineAuth) echo "  1. Approve it in Tailscale's admin console." ;;
        NeedsLogin|NoState)
            cat <<NEXT
  1. Create an auth key in Tailscale's admin console, under Settings, Keys: for
     one use, with a tag, and not ephemeral. The command in step 2 asks for it on
     a terminal, and takes it from TS_AUTHKEY.
     Or sign the server in yourself, and turn off key expiry for it there:
       ssh -t $LEAD_HOST_SSH sudo tailscale up --accept-dns=false
NEXT
            ;;
        *) echo "  1. See why Tailscale does not connect (it says: ${LEAD_HOST[tailscale]:-nothing}): ssh $LEAD_HOST_SSH sudo tailscale status" ;;
    esac
    [ -z "$LEAD_HOST_IN_FLEET" ] || printf '     The volume holds a lead whose probes look for it at %s.\n     If the server gets another address, give it that one in the admin console.\n' "${LEAD_HOST[urls]:-its old address}"
    echo "  2. Run the same command again: smoking-pi cloud apply ${CLOUD[name]}"
}

cloud_destroy() {
    local LEAD_HOST_SSH="" LEAD_HOST_KNOWN="" LEAD_HOST_DEVICE=""
    cloud_read destroy "$@" || return
    cloud_find_tofu "${CLOUD[get]:-0}" || return
    cloud_ask_token "with read and write permission" || return
    cloud_propose plan-destroy --name "${CLOUD[name]}" "${CLOUD_ARGS[@]}" || return
    cloud_carry_out destroy "${CLOUD_ARGS[@]}"
}

cloud_status() {
    cloud_read status "$@" || return
    # The list asks for no token: this machine's states name the leads.
    if [ -z "${CLOUD[name]:-}" ]; then
        [ -z "${HCLOUD_TOKEN:-}" ] || cloud_ask_token "" || return
        cloud_py leads
        return
    fi
    # Without a state there is nothing to compare, so no OpenTofu.
    ! cloud_has_state "${CLOUD[name]}" || cloud_find_tofu "${CLOUD[get]:-0}" || return
    cloud_ask_token "a read-only one is enough" || return
    cloud_show "${CLOUD[name]}"
}

# What lead $1 has at Hetzner, and which ports of it answer from here. Status
# 1: something is not as it should be.
cloud_show() {
    local at port answered="" tried="22 $LEAD_HOST_PORTS"
    at="$(cloud_py address --name "$1")" || return
    if [ -n "$at" ]; then
        # All at once: a port that a firewall drops takes three seconds.
        answered="$(for port in $tried; do ( ! tcp_open "$at" "$port" || echo "$port" ) & done; wait)"
    fi
    answered="$(sort -n <<< "$answered")"
    # shellcheck disable=SC2086
    cloud_py status --name "$1" --tried $tried --answered $answered
}

cmd_cloud() {
    local sub="${1:-}" needs="python3 curl" arg
    # Shared with the functions above, for this command only.
    local CLOUD_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/smoking-pi/cloud"
    local CLOUD_CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/smoking-pi/tofu"
    local CLOUD_TOFU="" CLOUD_TOKEN="" CLOUD_TS_KEY="${TS_AUTHKEY:-}" CLOUD_ARGS=() CLOUD_GIVEN=()
    local -A CLOUD=()
    # Not for the programs that this one runs.
    unset TS_AUTHKEY
    CLOUD_TS_KEY="${CLOUD_TS_KEY//[[:space:]]/}"
    case "$sub" in
        plan) shift ;;
        status) shift; needs+=" timeout" ;;
        apply|destroy) shift; needs+=" timeout ssh ssh-keygen" ;;
        access) shift; needs=python3 ;;
        *) command_help cloud >&2; return 2 ;;
    esac
    for arg in "$@"; do
        case "$arg" in
            -h|--help) command_help cloud; return 0 ;;
            spfleet*|-*=spfleet*) lead_string_refused; return ;;
            *tskey-*) echo "Not as an argument: a Tailscale key shows in 'ps' and the shell's history. Paste it when asked, or set TS_AUTHKEY." >&2; return 2 ;;
        esac
    done
    if [ "$(id -u)" = 0 ] && [ -n "${SUDO_USER:-}" ]; then
        echo "Run it without sudo: it uses your own SSH key and keeps its states in your home." >&2
        return 2
    fi
    for arg in $needs; do
        command -v "$arg" >/dev/null 2>&1 || { echo "This command needs $arg on this machine." >&2; return 1; }
    done
    "cloud_$sub" "$@"
}
