#!/bin/sh
# A simulated `tailscale` on the simulated host of fake_ssh.sh, for cloud.bats.
# Its sign-in is in $SIM/tailnet, on the volume. $TAILNET is the tailnet: the
# auth keys that it takes (`keys`, each for one use) and what it was asked (`log`).
# Beside the sign-in: `approve`, no administrator approved the machine; `expired`,
# the sign-in ended ("restarted" in it: and tailscaled started since); `stuck`,
# what a refused key leaves after that. 1.106.6 has the address in the first two.
state() {
    if [ -f "$SIM/approve" ]; then echo NeedsMachineAuth
    elif [ -f "$SIM/stuck" ]; then echo NoState
    elif [ -f "$SIM/expired" ]; then echo NeedsLogin
    elif [ -f "$SIM/tailnet" ]; then echo Running
    else echo NeedsLogin
    fi
}
case "$1" in
    state) state ;;
    ip) [ ! -f "$SIM/tailnet" ] || [ -s "$SIM/expired" ] || cat "$SIM/tailnet" ;;
    up)
        echo "$*" >> "$TAILNET/log"
        for arg; do case "$arg" in --auth-key=file:*) file="${arg#--auth-key=file:}" ;; esac; done
        ls -l "$file" | cut -c1-10 >> "$TAILNET/log"
        grep -qxF -- "$(cat "$file")" "$TAILNET/keys" || {
            [ ! -s "$SIM/expired" ] || touch "$SIM/stuck"
            echo "backend error: invalid key: API key does not exist" >&2; exit 1
        }
        grep -vxF -- "$(cat "$file")" "$TAILNET/keys" > "$TAILNET/left"; mv "$TAILNET/left" "$TAILNET/keys"
        # An ended sign-in is renewed: the same machine, at the same address.
        [ -f "$SIM/expired" ] || { echo x >> "$TAILNET/machines"; echo "100.64.0.$((6 + $(wc -l < "$TAILNET/machines")))" > "$SIM/tailnet"; }
        rm -f "$SIM/expired" "$SIM/stuck"
        [ ! -f "$TAILNET/approval" ] || { touch "$SIM/approve"; echo "timeout waiting for Tailscale service to enter a Running state" >&2; exit 1; } ;;
    *) echo "the simulated tailscale does not know: $*" >&2; exit 97 ;;
esac
