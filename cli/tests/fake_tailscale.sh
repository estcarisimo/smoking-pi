#!/bin/sh
# A simulated `tailscale` on the simulated host of fake_ssh.sh, for cloud.bats.
# Its sign-in is in $SIM/tailnet, on the volume. $TAILNET is the tailnet: the
# auth keys that it takes (`keys`, each for one use) and what it was asked (`log`).
state() {
    if [ -f "$SIM/approve" ]; then echo NeedsMachineAuth
    elif [ -f "$SIM/tailnet" ]; then echo Running
    else echo NeedsLogin
    fi
}
case "$1" in
    state) state ;;
    ip) [ "$(state)" != Running ] || cat "$SIM/tailnet" ;;
    up)
        echo "$*" >> "$TAILNET/log"
        for arg; do case "$arg" in --auth-key=file:*) file="${arg#--auth-key=file:}" ;; esac; done
        ls -l "$file" | cut -c1-10 >> "$TAILNET/log"
        grep -qxF -- "$(cat "$file")" "$TAILNET/keys" || { echo "backend error: invalid key: API key does not exist" >&2; exit 1; }
        grep -vxF -- "$(cat "$file")" "$TAILNET/keys" > "$TAILNET/left"; mv "$TAILNET/left" "$TAILNET/keys"
        echo x >> "$TAILNET/machines"
        echo "100.64.0.$((6 + $(wc -l < "$TAILNET/machines")))" > "$SIM/tailnet"
        [ ! -f "$TAILNET/approval" ] || { touch "$SIM/approve"; echo "timeout waiting for Tailscale service to enter a Running state" >&2; exit 1; } ;;
    *) echo "the simulated tailscale does not know: $*" >&2; exit 97 ;;
esac
