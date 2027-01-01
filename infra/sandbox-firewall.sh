#!/bin/sh
# The second wall around the sandbox, for the production machine (Linux, as root).
# The first one is Docker: an internal network in which this machine has no address.
#
#     sudo sh infra/sandbox-firewall.sh          sets the rules, as often as you like
#     sudo sh infra/sandbox-firewall.sh --check  says if they are there, changes nothing
#
# Run it after every start of Docker: Docker keeps DOCKER-USER, a restart of the machine
# does not. The two addresses are those of docker-compose.yml (a test compares them).
set -eu

SUBNET=172.30.240.0/28
PROXY=172.30.240.2

# One rule each. The last one that is inserted stands first.
rules() {
    # Whatever wants to go to this machine itself: that never passes DOCKER-USER.
    "$1" INPUT -s "$SUBNET" -j DROP
    # Everything from the sandbox that does not go to the proxy.
    "$1" DOCKER-USER -s "$SUBNET" ! -d "$PROXY" -j DROP
    # The answers of the proxy. Without this line the one above would drop them.
    "$1" DOCKER-USER -s "$PROXY" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
}

there() { iptables -w -C "$@" 2>/dev/null; }
missing() { there "$@" || { echo "missing: $*"; touch "$FOUND"; }; }
put() {
    chain=$1
    shift
    # Away and in again: only then the order is right, whatever was there before.
    while there "$chain" "$@"; do iptables -w -D "$chain" "$@"; done
    iptables -w -I "$chain" 1 "$@"
}

if [ "${1:-}" = "--check" ]; then
    FOUND=$(mktemp -u)
    rules missing
    if [ -e "$FOUND" ]; then rm -f "$FOUND"; exit 1; fi
    echo "all rules are there"
else
    rules put
    echo "rules are set"
fi
