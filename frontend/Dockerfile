# syntax=docker/dockerfile:1
#
# The public side of CodeSage: Caddy with the built frontend in it. The API is another
# container (backend/Dockerfile), and this one passes requests on to it (Caddyfile).
#
# Exact versions with the digest of the list for all processors, as in the backend.

# --- The frontend, as files ------------------------------------------------------------
# On the processor of the machine that builds: the result is the same for all of them.
FROM --platform=$BUILDPLATFORM node:24.24.0-trixie-slim@sha256:fc3d17e5f2086c620cceb5410af6a7b1e44e6e3079865fbd991101784c896fe6 AS frontend

WORKDIR /app
# In a layer of its own: only a change of these two files installs everything again.
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY . .
# Without the type check of `npm run build`: it includes the tests, and those read files
# of the backend that are not here. CI runs it before this image is built.
RUN npx vite build


# --- Caddy -----------------------------------------------------------------------------
FROM caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0

# The original may bind low ports because of a capability on the file, and a container
# without any capability cannot even start such a program. Docker lets every user of a
# container bind them, so the plain file is enough. `cp` leaves the capability behind.
RUN cp /usr/bin/caddy /usr/bin/caddy.plain \
    && mv /usr/bin/caddy.plain /usr/bin/caddy \
    && addgroup -S -g 10002 caddy \
    && adduser -S -D -H -u 10002 -G caddy caddy \
    && chown -R caddy:caddy /data /config

COPY Caddyfile /etc/caddy/Caddyfile
COPY --from=frontend /app/dist /srv

USER 10002:10002

# A mistake in the configuration ends the build here, and not on the server.
# What it writes while it checks does not get into the image.
RUN export APP_BASE_URL=https://codesage.example XDG_DATA_HOME=/tmp/check \
    && caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile \
    && rm -rf /tmp/check

EXPOSE 80 443
CMD ["caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"]
