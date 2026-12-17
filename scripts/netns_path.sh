#!/usr/bin/env bash
set -euo pipefail

sender_ns="pac-sender"
receiver_ns="pac-receiver"
sender_if="pac-s-veth"
receiver_if="pac-r-veth"
sender_ip="10.77.0.1/24"
receiver_ip="10.77.0.2/24"
receiver_addr="10.77.0.2"

mode="dry-run"
if [[ $# -gt 1 ]]; then
    echo "Usage: $0 [--dry-run|--apply|--cleanup]" >&2
    exit 2
fi
if [[ $# == 1 ]]; then
    case "$1" in
        --dry-run) mode="dry-run" ;;
        --apply) mode="apply" ;;
        --cleanup) mode="cleanup" ;;
        *) echo "Usage: $0 [--dry-run|--apply|--cleanup]" >&2; exit 2 ;;
    esac
fi

if [[ "$mode" != "dry-run" && "$EUID" -ne 0 ]]; then
    echo "$mode requires root; use sudo only after reviewing this script." >&2
    exit 1
fi

run() {
    if [[ "$mode" == "dry-run" ]]; then
        printf '+'
        printf ' %q' "$@"
        printf '\n'
    else
        "$@"
    fi
}

namespace_exists() {
    ip netns list | awk '{print $1}' | grep -Fxq "$1"
}

if [[ "$mode" == "cleanup" ]]; then
    if namespace_exists "$sender_ns"; then
        run ip netns delete "$sender_ns"
    fi
    if namespace_exists "$receiver_ns"; then
        run ip netns delete "$receiver_ns"
    fi
    exit 0
fi

if [[ "$mode" == "apply" ]]; then
    if namespace_exists "$sender_ns" || namespace_exists "$receiver_ns"; then
        echo "Refusing to reuse existing project namespace names." >&2
        echo "Review them with: ip netns list" >&2
        exit 1
    fi

    cleanup_on_error() {
        ip netns delete "$sender_ns" 2>/dev/null || true
        ip netns delete "$receiver_ns" 2>/dev/null || true
    }
    trap cleanup_on_error ERR
fi

run ip netns add "$sender_ns"
run ip netns add "$receiver_ns"
run ip link add "$sender_if" type veth peer name "$receiver_if"
run ip link set "$sender_if" netns "$sender_ns"
run ip link set "$receiver_if" netns "$receiver_ns"
run ip -n "$sender_ns" addr add "$sender_ip" dev "$sender_if"
run ip -n "$receiver_ns" addr add "$receiver_ip" dev "$receiver_if"
run ip -n "$sender_ns" link set lo up
run ip -n "$receiver_ns" link set lo up
run ip -n "$sender_ns" link set "$sender_if" up
run ip -n "$receiver_ns" link set "$receiver_if" up
trap - ERR

cat <<EOF

Topology:
  $sender_ns ($sender_ip) -- $sender_if <veth> $receiver_if -- $receiver_ns ($receiver_ip)

Sender target:
  $receiver_addr

Apply and verify connectivity:
  sudo $0 --apply
  sudo ip netns exec $sender_ns ping -c 3 $receiver_addr
  sudo ip netns exec $receiver_ns ip -brief addr

Cleanup only these named namespaces:
  sudo $0 --cleanup
EOF
