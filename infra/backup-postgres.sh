#!/bin/sh
# An encrypted copy of the database in a file on this machine. Nothing is sent anywhere.
#
#     BACKUP_KEY_FILE=/etc/codesage/backup.key sh infra/backup-postgres.sh
#
# BACKUP_KEY_FILE   a file with a passphrase (gpg, AES-256). Keep the passphrase somewhere
#                   else as well: without it the copy is worth nothing.
# BACKUP_PLAIN=yes  only without a key file: a copy that is not encrypted.
# BACKUP_DIR        where to (/var/backups/codesage). Made for this user only.
# BACKUP_KEEP       how many stay (14). Older ones are deleted, never the new one.
# BACKUP_CONTAINER  codesage_postgres
# BACKUP_DATABASE   another database than the one of CodeSage (docs/runbook.md).
#
# The copy holds the tokens of the users (encrypted with TOKEN_ENCRYPTION_KEYS) and code
# snippets. It is as secret as the database. It does NOT help if the disk is lost: take
# one away from time to time. How to restore one is in docs/runbook.md.
#
# One at a time: what an earlier run left unfinished is deleted at the start.
set -eu
umask 077

DIR=${BACKUP_DIR:-/var/backups/codesage}
KEEP=${BACKUP_KEEP:-14}
KEY=${BACKUP_KEY_FILE:-}
PLAIN=${BACKUP_PLAIN:-}
CONTAINER=${BACKUP_CONTAINER:-codesage_postgres}

fail() {
    echo "backup: $1" >&2
    exit 1
}

case "$KEEP" in "" | *[!0-9]* | 0*) fail "BACKUP_KEEP must be a number from 1 on" ;; esac
if [ -n "$KEY" ]; then
    [ -z "$PLAIN" ] || fail "BACKUP_KEY_FILE and BACKUP_PLAIN: only one of them"
    [ -s "$KEY" ] || fail "BACKUP_KEY_FILE is not there or empty"
    command -v gpg >/dev/null || fail "gpg is not installed"
elif [ "$PLAIN" != yes ]; then
    fail "set BACKUP_KEY_FILE, or BACKUP_PLAIN=yes for a copy that is not encrypted"
fi

mkdir -p "$DIR"
rm -f "${DIR:?}"/.part-codesage-*
NAME=codesage-$(date -u +%Y%m%dT%H%M%SZ).dump
[ -z "$KEY" ] || NAME=$NAME.gpg
PART=$DIR/.part-$NAME
# For gpg, which wants a folder of its own, and for a note if the first half of a pipe
# failed: sh itself only looks at the last one.
WORK=$(mktemp -d)
trap 'rm -f "${PART:?}"; rm -rf "${WORK:?}"' EXIT
trap 'exit 1' HUP INT TERM

# User and database are those of the container. Inside of it no password is needed.
dump() {
    docker exec -e BACKUP_DATABASE="${BACKUP_DATABASE:-}" "$CONTAINER" sh -c \
        'exec pg_dump -Fc -U "$POSTGRES_USER" -d "${BACKUP_DATABASE:-$POSTGRES_DB}"' ||
        : >"$WORK/failed"
}
# Can it be read from beginning to end? A copy that was cut off is found here.
readable() { docker exec -i "$CONTAINER" pg_restore -f /dev/null; }
crypt() {
    gpg --homedir "$WORK" --batch --quiet --pinentry-mode loopback --passphrase-file "$KEY" "$@"
}

if [ -n "$KEY" ]; then
    # Through a pipe: what is not encrypted never touches the disk.
    dump | crypt --symmetric --cipher-algo AES256 --output "$PART" || fail "gpg did not work"
    [ ! -e "$WORK/failed" ] || fail "pg_dump did not work"
    { crypt --decrypt "$PART" || : >"$WORK/failed"; } | readable ||
        fail "the copy is not readable"
    [ ! -e "$WORK/failed" ] || fail "the copy cannot be decrypted"
else
    dump >"$PART"
    [ ! -e "$WORK/failed" ] || fail "pg_dump did not work"
    readable <"$PART" || fail "the copy is not readable"
fi
mv "$PART" "$DIR/$NAME"
echo "backup: $DIR/$NAME"

# The names sort by time. Only files with exactly our names.
ls -1 "$DIR" | grep -Ex 'codesage-[0-9]{8}T[0-9]{6}Z\.dump(\.gpg)?' | sort -r |
    tail -n +"$((KEEP + 1))" | while read -r old; do
    rm -f "${DIR:?}/${old:?}"
done
