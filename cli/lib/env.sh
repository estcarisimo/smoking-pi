# shellcheck shell=bash
# smoking-pi env: reading and writing the env file. The only code that edits it.
# Sourced by cli/smoking-pi, never run on its own.

env_get() {
    # A value env_set had to quote comes back without its single quotes.
    [ -f "$ENV_FILE" ] && sed -n "s/^$1=//p" "$ENV_FILE" | tail -1 | sed "s/^'\\(.*\\)'\$/\\1/" || true
}

# How a value is written into the env file. Two readers interpolate `$` in
# it -- Compose (.env files, since 2.24) and bash (show-passwords.sh and
# sync-influx-token.sh source the file) -- and both leave a single-quoted value
# alone: an unquoted `pbkdf2:sha256:260000$salt$hash` reached the container
# as `pbkdf2:sha256:260000` (seen with Compose 2.38). Plain values are
# written as they always were. A value holding `'` cannot be quoted for
# either reader and is refused by the caller.
env_quote() {
    case "$1" in
        *[!A-Za-z0-9_.,:/@%+=~*-]*) printf "'%s'" "$1" ;;
        *) printf '%s' "$1" ;;
    esac
}

# Escape a value for curl's config-file syntax, which is what -K - reads.
# Inside quotes curl honors \\ and \", so both have to be escaped; the same
# helper lives in shared/scripts/show-passwords.sh for the same reason.
curl_cfg_quote() { printf '%s' "$1" | sed 's/[\\"]/\\&/g'; }

env_set() {
    # Add or replace VAR=value, keeping the rest of the file and its mode:
    # this file holds every secret, so a widened mode here undoes what
    # `passwords` checks for.
    # Each write is checked here, because a caller in an `if` or a `||` runs
    # without errexit: with a full disk, a file cut short or empty would
    # replace the one with every password.
    local k="$1" v tmp sso
    sso="$(env_sso "$k")"
    v="$(env_quote "$2")"
    tmp="$(mktemp "$(dirname "$ENV_FILE")/.env.XXXXXX")" || return 1
    if ! env_written "$k" "$v" > "$tmp" \
            || ! { chmod --reference="$ENV_FILE" "$tmp" 2>/dev/null || chmod 600 "$tmp"; } \
            || ! mv "$tmp" "$ENV_FILE"; then
        rm -f "$tmp"
        echo "$k could not be written: $ENV_FILE is as it was." >&2
        return 1
    fi
    env_changed "$k" "$sso"
}

# File $1 as the env file, whole.
env_replace() {
    local sso
    sso="$(env_sso COMPOSE_PROFILES)"
    mv -f "$1" "$ENV_FILE" || return
    env_changed COMPOSE_PROFILES "$sso"
}

# Whether setting $1 is one that decides how Grafana signs people in, on a host
# where that is not only its own login: yes, or nothing. ENV_STAGED: a file that
# is not in place yet.
env_sso() {
    case "${ENV_STAGED:-}$1" in
        COMPOSE_PROFILES|CLOUDFLARE_ACCESS_*) ! tunnel_sso_set || echo yes ;;
    esac
}

# After setting $1 changed; $2 is what env_sso said before. The command writes an
# installed env file only with env_set and env_replace, so a Grafana that takes
# Access's tokens never outlives the settings that said so.
env_changed() {
    [ -n "$2$(env_sso "$1")" ] || return 0
    tunnel_sso_apply "$2" || true
}

# The env file with VAR=value in it, on standard output.
env_written() {
    local k="$1" v="$2"
    if grep -q "^$k=" "$ENV_FILE" 2>/dev/null; then
        # awk, not sed: the value is substituted literally, so a `&` or a
        # `/` in it cannot turn into a regex replacement. In its environment,
        # not its arguments, which `ps` shows to every user. One line stays:
        # every reader takes the last, so a second one would hide this value.
        SETTING="$v" awk -v k="$k" \
            'index($0, k "=") == 1 { if (!done++) print k "=" ENVIRON["SETTING"]; next } { print }' \
            "$ENV_FILE"
    elif [ -f "$ENV_FILE" ]; then
        # Not `|| true`: swallowing a read error here would write a file
        # holding only this one line and then rename it over every secret
        # in the deployment.
        # Its last line may have no newline, after an edit by hand.
        cat "$ENV_FILE" && { [ -z "$(tail -c 1 "$ENV_FILE")" ] || echo; } && printf '%s=%s\n' "$k" "$v"
    else
        printf '%s=%s\n' "$k" "$v"
    fi
}
