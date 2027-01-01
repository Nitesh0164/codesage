# The digest is the one of the list for all processors (amd64 and arm64 among them),
# read from Docker Hub on 2027-01-01 for alpine:3.23.
FROM alpine:3.23@sha256:469c9ea410b9215eaee7976ba6c0639039b444be8e5d638f7abbada189971eb2

# The version of Squid is the newest one of Alpine 3.23. It gets security fixes that way;
# an exact version would vanish from their server with the next one.
RUN apk add --no-cache squid

COPY squid.conf /etc/squid/squid.conf

# A mistake in the rules ends the build here, and not in production.
RUN squid -k parse -f /etc/squid/squid.conf

# Not root, and port 3128 does not need it. -N: no second process, no root at all.
USER squid
EXPOSE 3128
CMD ["squid", "-N", "-f", "/etc/squid/squid.conf"]
