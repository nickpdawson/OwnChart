# OwnChart web container — Next.js 15 standalone build
# All three stages use the same node image, pinned to an exact tag plus the
# multi-arch index digest (linux/amd64 + linux/arm64), ownchart#47. Bump the
# tag and digest together in all three FROM lines.
FROM node:22.23.5-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS deps
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1
# Require package-lock.json explicitly (no glob) and use `npm ci`, which
# installs strictly from the lockfile and fails if it is missing or out of
# sync with package.json — no silent `npm install` fallback.
COPY package.json package-lock.json ./
RUN npm ci

FROM node:22.23.5-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS builder
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1
COPY --from=deps /app/node_modules ./node_modules
COPY . .
RUN npm run build

FROM node:22.23.5-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS runtime
WORKDIR /app

# Next's standalone server.js listens on $HOSTNAME:$PORT. Docker sets
# HOSTNAME to the container id unless the image sets it, and that name
# resolves only to the container's network IP, so the HEALTHCHECK's
# localhost fetch below would never connect. Bind all interfaces here so
# the image is healthy with or without compose.
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    HOSTNAME=0.0.0.0 \
    PORT=3000

# The runtime runs `node server.js` only. The base image bundles npm,
# npx and corepack with their own dependency tree (pacote, sigstore,
# ip-address, brace-expansion …) that the release scan flags as HIGH
# and that nothing here uses. Drop them: smaller image, fewer findings
# that are not ours to fix.
RUN rm -rf /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/corepack \
    /usr/local/bin/npm /usr/local/bin/npx /usr/local/bin/corepack

# node:22 base image already has user `node` at uid 1000.
# We reuse it so files written into the bind-mounted /data are owned by
# the deploy user on the host (also uid 1000) — no chown dance needed.
USER node

COPY --from=builder --chown=node:node /app/.next/standalone ./
COPY --from=builder --chown=node:node /app/.next/static ./.next/static
COPY --from=builder --chown=node:node /app/public ./public

EXPOSE 3000
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
    CMD node -e "fetch('http://localhost:3000/login').then(r=>{if(r.status>=500)process.exit(1)}).catch(()=>process.exit(1))"

CMD ["node", "server.js"]
