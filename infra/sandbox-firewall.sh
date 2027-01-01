#!/bin/sh
# The second wall around the sandbox, for the production machine (Linux, as root).
# The first one is Docker: an internal network in which this machine has no address.
#
#     sudo sh infra/sandbox-firewall.sh          sets the rules, unless --check finds
#                                                them: then there is no moment without
#     sudo sh infra/sandbox-firewall.sh --check  says if they are there, in the right
#                                                order and before all others; changes nothing
#
# A restart of the machine takes them away, and codesage-firewall.service sets them again.
# The two addresses of the sandbox are those of docker-compose.yml (a test compares them).
set -eu

SUBNET=172.30.240.0/28
PROXY=172.30.240.2
# Where a cloud machine asks who it is. Whoever can ask may get credentials of it.
METADATA=169.254.169.254

# The first line stands first. Written exactly as `iptables -S` prints them: --check
# compares the text.
rules() {
    case "$1" in
    # Whatever wants to go to this machine itself: that never passes DOCKER-USER.
    INPUT) echo "-s $SUBNET -j DROP" ;;
    # 1. No container asks for the metadata. Only port 80: on port 53 the same address is
    #    the DNS server of Oracle, and without it no container finds a name.
    # 2. The answers of the proxy. Without this line the next one would drop them.
    # 3. Everything from the sandbox that does not go to the proxy.
    DOCKER-USER)
        echo "-d $METADATA/32 -p tcp -m tcp --dport 80 -j DROP"
        echo "-s $PROXY/32 -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN"
        echo "-s $SUBNET ! -d $PROXY/32 -j DROP"
        ;;
    esac
}

# $rule without quotes on purpose: it is a list of words.
put() {
    rules "$1" | while read -r rule; do
        while iptables -w -D "$1" $rule 2>/dev/null; do :; done
    done
    place=0
    rules "$1" | while read -r rule; do
        place=$((place + 1))
        iptables -w -I "$1" "$place" $rule
    done
}

check() {
    wanted=$(rules "$1" | sed "s/^/-A $1 /")
    there=$(iptables -w -S "$1" | grep '^-A ' | head -n "$(rules "$1" | wc -l)") || there=
    [ "$there" = "$wanted" ] && return
    echo "$1 does not begin with these rules, in this order:" >&2
    echo "$wanted" >&2
    return 1
}

if [ "${1:-}" = "--check" ]; then
    result=0
    check INPUT || result=1
    check DOCKER-USER || result=1
    [ "$result" = 0 ] && echo "all rules are there, in the right order"
    exit "$result"
fi
if check INPUT 2>/dev/null && check DOCKER-USER 2>/dev/null; then
    echo "all rules are there already"
    exit 0
fi
put INPUT
put DOCKER-USER
echo "rules are set"
