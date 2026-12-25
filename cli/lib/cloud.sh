# shellcheck shell=bash
# smoking-pi cloud: `cloud plan` and `cloud status`: what a dedicated lead on
# Hetzner Cloud would create and cost, and what exists
# (docs/plan-lead-on-hetzner.md).
# Sourced by cli/smoking-pi, never run on its own.
#
# It runs on the operator's machine, as `fleet lead install` does: no env
# file, no sudo. This file reads what a person typed, asks for the token and
# finds OpenTofu. cloud_hetzner.py does the rest, over the modules in
# shared/cloud/hetzner. Neither command changes anything at Hetzner.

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
        export HCLOUD_TOKEN="$CLOUD_TOKEN" TF_PLUGIN_CACHE_DIR="${TF_PLUGIN_CACHE_DIR:-$CLOUD_CACHE/plugins}"
        mkdir -p "$TF_PLUGIN_CACHE_DIR" || exit 1
        exec python3 "$CLI_DIR/lib/cloud_hetzner.py" "$command" --dir "$CLOUD_DIR" \
            --modules "$SMOKING_PI_HOME/shared/cloud/hetzner" --tofu "$CLOUD_TOFU" "$@"
    )
}

# Whether this machine's states of lead $1 hold a resource of type $2 (any,
# without $2).
cloud_state_has() {
    grep -qs "\"type\": \"${2:-hcloud_}" "$CLOUD_DIR/$1/keep/terraform.tfstate" "$CLOUD_DIR/$1/host/terraform.tfstate"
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

# The project's API token, into CLOUD_TOKEN: HCLOUD_TOKEN, or typed unseen.
cloud_ask_token() {
    CLOUD_TOKEN="${HCLOUD_TOKEN:-}"
    if [ -z "$CLOUD_TOKEN" ] && [ -t 0 ]; then
        printf 'Hetzner Cloud API token (a read-only one is enough; it is not shown or kept): ' >&2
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
    echo "'$1' is not a lead's name: 1 to 40 lowercase letters, digits and hyphens, and no hyphen at either end." >&2
    return 2
}

cloud_plan() {
    local name="" version="" key="" get=0 own networks="" network rc=0
    local given=() args=() from=()
    while [ $# -gt 0 ]; do
        case "$1" in
            --type|--location|--volume-gb|--listen|--ssh-from|--ssh-key|--version)
                [ $# -ge 2 ] && [ -n "$2" ] || { echo "$1 needs a value" >&2; return 2; }
                given+=("$1" "$2")
                case "$1" in
                    --ssh-from) from+=("$1" "$2") ;;
                    --ssh-key)
                        [ -r "$2" ] || { echo "--ssh-key $2: no such file here." >&2; return 2; }
                        key="$(head -n 1 "$2")"
                        cloud_key_valid "$key" || { echo "The first line of $2 is not an SSH public key. Give the .pub file, never the private key." >&2; return 2; } ;;
                    --version) version="$2" ;;
                    --volume-gb)
                        { [[ "$2" =~ ^[1-9][0-9]{1,4}$ ]] && [ "$2" -le 10240 ]; } \
                            || { echo "--volume-gb $2: a whole number from 10 to 10240." >&2; return 2; }
                        args+=("$1" "$2") ;;
                    --listen)
                        [[ "$2" =~ ^(tailscale|public)$ ]] \
                            || { echo "--listen $2: tailscale, or public (the lead's port 8443 open to every address)." >&2; return 2; }
                        args+=("$1" "$2") ;;
                    *) args+=("$1" "$2") ;;
                esac
                shift 2 ;;
            --get-tofu) get=1; shift ;;
            -h|--help) command_help cloud; return 0 ;;
            -*) echo "unknown option $1" >&2; return 2 ;;
            *) [ -z "$name" ] || { echo "one NAME only" >&2; return 2; }
               name="$1"; shift ;;
        esac
    done
    [ -n "$name" ] || { echo "Usage: smoking-pi cloud plan NAME   (NAME: what to call the lead, such as office)" >&2; return 2; }
    cloud_name_valid "$name" || return
    [ "${#from[@]}" = 0 ] || networks="$(cloud_py networks "${from[@]}")" || return 2
    if [ -z "$key" ] && ! cloud_state_has "$name" hcloud_ssh_key; then
        key="$(cloud_public_key)"
        cloud_key_valid "$key" || { echo "No SSH key of yours in ~/.ssh or in the SSH agent. Say which public key logs in to the server: --ssh-key FILE.pub" >&2; return 2; }
    fi
    [ -z "$key" ] || args+=(--ssh-public-key "$key")
    own="$(lead_host_own_version)"; own="${own/-rc./\~rc.}"
    version="${version:-$own}"; version="${version/-rc./\~rc.}"
    if [ -z "$version" ]; then
        echo "This checkout is not on a release, so say which one the server would install: --version X.Y.Z" >&2; return 2
    fi
    [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+(~rc\.[0-9]+)?$ ]] || { echo "--version $version: X.Y.Z, a published release." >&2; return 2; }
    args+=(--version-text "smoking-pi $version$([ "$version" != "$own" ] || echo ", the same as this command")")
    cloud_find_tofu "$get" || return
    cloud_ask_token || return

    lead_host_published "$version" || rc=$?
    case "$rc" in
        0) ;;
        2) echo "The apt repository that the server installs from did not answer: $LEAD_HOST_APT" >&2; return 1 ;;
        *) echo "smoking-pi $version is not in the apt repository that the server installs from: --version with a published release." >&2; return 1 ;;
    esac
    if [ -z "$networks" ] && ! cloud_state_has "$name" hcloud_firewall; then
        own="$(cloud_own_v4)"
        if ! ipv4_valid "$own" || ! v4_is_public "$own"; then
            echo "The public IPv4 address of this machine is not known, and SSH is never open to the whole Internet. Say where you connect from: --ssh-from ADDRESS" >&2
            return 1
        fi
        networks="$own/32"
    fi
    for network in $networks; do args+=(--ssh-from "$network"); done
    cloud_py plan --name "$name" "${args[@]}" \
        --apply "smoking-pi cloud apply $name$([ "${#given[@]}" = 0 ] || printf ' %q' "${given[@]}")"
}

cloud_status() {
    local name="" get=0 at port answered="" tried="22 $LEAD_HOST_PORTS"
    while [ $# -gt 0 ]; do
        case "$1" in
            --get-tofu) get=1; shift ;;
            -h|--help) command_help cloud; return 0 ;;
            -*) echo "unknown option $1" >&2; return 2 ;;
            *) [ -z "$name" ] || { echo "one NAME only" >&2; return 2; }
               name="$1"; shift ;;
        esac
    done
    # The list asks for no token: this machine's states name the leads.
    if [ -z "$name" ]; then
        [ -z "${HCLOUD_TOKEN:-}" ] || cloud_ask_token || return
        cloud_py leads
        return
    fi
    cloud_name_valid "$name" || return
    # Without a state there is nothing to compare, so no OpenTofu.
    ! cloud_state_has "$name" || cloud_find_tofu "$get" || return
    cloud_ask_token || return
    at="$(cloud_py address --name "$name")" || return
    if [ -n "$at" ]; then
        # All at once: a port that a firewall drops takes three seconds.
        answered="$(for port in $tried; do ( ! tcp_open "$at" "$port" || echo "$port" ) & done; wait)"
    fi
    answered="$(sort -n <<< "$answered")"
    # shellcheck disable=SC2086
    cloud_py status --name "$name" --tried $tried --answered $answered
}

cmd_cloud() {
    local sub="${1:-}" needs="python3 curl" arg
    # Shared with the functions above, for this command only.
    local CLOUD_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/smoking-pi/cloud"
    local CLOUD_CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/smoking-pi/tofu"
    local CLOUD_TOFU="" CLOUD_TOKEN=""
    case "$sub" in
        plan) shift ;;
        status) shift; needs+=" timeout" ;;
        apply|destroy)
            echo "'smoking-pi cloud $sub' is not in this release. 'cloud plan' and 'cloud status' only look (docs/plan-lead-on-hetzner.md)." >&2
            return 2 ;;
        *) command_help cloud >&2; return 2 ;;
    esac
    if [ "$(id -u)" = 0 ] && [ -n "${SUDO_USER:-}" ]; then
        echo "Run it without sudo: it uses your own SSH key and keeps its states in your home." >&2
        return 2
    fi
    for arg in $needs; do
        command -v "$arg" >/dev/null 2>&1 || { echo "This command needs $arg on this machine." >&2; return 1; }
    done
    "cloud_$sub" "$@"
}
