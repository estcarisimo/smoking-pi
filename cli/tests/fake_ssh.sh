#!/bin/sh
# A simulated host behind `ssh`: a test fixture of cli.bats (lead_host_setup
# says what is in $SIM), cloud.bats and access.bats. It answers what `smoking-pi
# fleet lead install` and `smoking-pi cloud` run there, and keeps what that changed.
printf '%s\n' "$*" >> "$SSH_LOG"
env >> "$SSH_LOG.env"
case "$1" in -G) echo "user admin"; echo "hostname $SIM_ADDR"; echo "identityfile ~/.ssh/id_ed25519"; exit 0 ;; esac
known=""; for a; do case "$a" in UserKnownHostsFile=*) known="${a#*=}"; known="${known#\"}"; known="${known%\"}" ;; esac; done
for cmd; do :; done
n=$(cat "$SSH_LOG.n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$SSH_LOG.n"
cat > "$SSH_LOG.stdin.$n"
key="$SIM_ADDR $(cut -d' ' -f1,2 "$SIM/${SIM_HOSTKEY:-hostkey}.pub")"
grep -q "^$SIM_ADDR " "$known" || echo "$key" >> "$known"
grep -qxF "$key" "$known" || { echo "Host key verification failed." >&2; exit 255; }
[ ! -f "$SIM/down" ] || { echo "admin@$SIM_ADDR: Permission denied (publickey)." >&2; exit 255; }
cut_here() { [ "${SIM_CUT:-}" = "$1" ] && [ ! -f "$SIM/was_cut" ] && touch "$SIM/was_cut"; }
urls_of() { echo "$cmd" | sed "s/.*--url '\([^']*\)'.*/\1/"; }
case "$cmd" in
    "sh -s"|"sh -s -- '/dev/"*)
        echo "a line some login shell prints"
        cat "$SIM/base"
        [ ! -f "$SIM/disk" ] || printf 'data %s\ndata_size 10G\n' "$(cat "$SIM/disk")"
        [ ! -f "$SIM/mounted" ] || echo "data_ready yes"
        [ ! -f "$SIM/package" ] || echo "package $(cat "$SIM/package")"
        [ ! -f "$SIM/package" ] || [ -f "$SIM/older" ] || echo "settles yes"
        [ ! -f "$SIM/tailnet_kept" ] || [ ! -f "$SIM/mounted" ] || echo "tailnet_kept yes"
        PATH="$SIM/bin:$PATH"
        if [ -f "$SIM/bin/tailscale" ]; then
            printf 'tailscale %s\ntailnet %s\n' "$(tailscale state)" "$(tailscale ip -4)"
            [ ! -f "$SIM/expires" ] || echo "tailnet_expires $(cat "$SIM/expires")"
        fi
        [ ! -f "$SIM/volumes" ] || echo "traces $(cat "$SIM/volumes")"
        if [ -f "$SIM/role" ]; then
            echo "env yes"; echo "edition $(cat "$SIM/edition" 2>/dev/null || echo pro)"; echo "role $(cat "$SIM/role")"
            [ ! -f "$SIM/urls" ] || echo "urls $(cat "$SIM/urls")"
            [ ! -f "$SIM/release" ] || echo "data_release $(cat "$SIM/release")"
            [ ! -f "$SIM/fleet" ] || [ ! -f "$SIM/up" ] || echo "fleet {\"lead\": {\"role\": \"$(cat "$SIM/fleet")\", \"state\": \"serving\", \"fleet_id\": \"0b1e2f3a-0000-4000-8000-000000000001\"}}"
        fi ;;
    "sudo -n cat /var/lib/smoking-pi-data/release") [ -f "$SIM/mounted" ] && cat "$SIM/release"; exit ;;
    true|"sudo -n true"|"timeout 600 cloud-init status --wait"|"sudo -n resize2fs '/dev/"*) ;;
    "sudo -n bash -s")
        [ ! -f "$SIM/busy" ] || { echo "/var/lib/docker/volumes is in use there, and could not be unmounted." >&2; exit 1; }
        rm -f "$SIM/up" "$SIM/mounted"
        cut_here release && exit 255 ;;
    "sudo -n bash -s -- tailscale")
        [ -f "$SIM/mounted" ] || { echo "The data device is not mounted" >&2; exit 1; }
        mkdir -p "$SIM/bin"; cp "$FAKE_TAILSCALE" "$SIM/bin/tailscale"; touch "$SIM/tailnet_kept"
        cut_here tailscale && exit 255 ;;
    "sudo -n bash -s -- tailnet")
        # The script itself, from a pipe as over SSH, with a /run of this host.
        cut_here tailnet && exit 255
        cat "$SSH_LOG.stdin.$n" | sed "s#/run/#$SIM/run-#" | PATH="$SIM/bin:$PATH" bash -s -- tailnet
        rc=$?; cut_here signed && exit 255; exit "$rc" ;;
    *"bash -s -- '/dev/"*)
        [ "$(cat "$SIM/disk")" != blank ] || echo "$n" >> "$SIM/formatted"
        echo ours > "$SIM/disk"
        cut_here format && exit 255
        touch "$SIM/mounted"
        cut_here mount && exit 255 ;;
    *"bash -s -- '"*)
        cut_here package && exit 255
        echo "$cmd" | sed "s/.*bash -s -- '\([^']*\)'.*/\1/" > "$SIM/package"
        [ ! -f "$SIM/older" ] || { echo "smoking-pi $(cat "$SIM/package") is too old" >&2; exit 1; } ;;
    *"smoking-pi install --role lead "*)
        if [ ! -f "$SIM/role" ] || [ "$(cat "$SIM/role")" != lead ]; then echo "$n" >> "$SIM/generated"; fi
        if cut_here install; then echo all > "$SIM/role"; exit 255; fi
        echo lead > "$SIM/role"; echo pro_influxdb-data > "$SIM/volumes"; touch "$SIM/up"
        [ ! -f "$SIM/disk" ] || cp "$SIM/package" "$SIM/release"
        cut_here start && exit 255 ;;
    *"smoking-pi fleet lead listen "*) ;;
    *"smoking-pi fleet init "*)
        [ -f "$SIM/fleet" ] || echo "$n" >> "$SIM/created"
        echo active > "$SIM/fleet"; urls_of > "$SIM/urls"
        cut_here fleet && exit 255 ;;
    *"smoking-pi fleet lead join "*)
        cut_here fleet && exit 255
        echo standby > "$SIM/fleet"; urls_of > "$SIM/urls" ;;
    "smoking-pi --help") [ -f "$SIM/no_tunnel_sso" ] || echo "  tunnel sso [TAG | off]" ;;
    # $CONNECTOR: a connector runs the tunnel (fake_cloudflare.py).
    *"smoking-pi tunnel enable "*) [ -z "${SIM_ENABLE:-}" ] || exit "$SIM_ENABLE"; touch "$CONNECTOR" ;;
    *"smoking-pi tunnel sso "*) ;;
    *) echo "the simulated host does not know: $cmd" >&2; exit 97 ;;
esac
exit 0
