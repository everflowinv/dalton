# Multi-stage production image for @dalton/channel-gateway.
# Reuses the exact node:24-alpine digest pinned in deploy/standalone/Dockerfile.edge.
# Runtime stage ships only dist/, package.json, production node_modules/, and THIRD_PARTY_NOTICES.md
# (build.mjs marks @larksuiteoapi/node-sdk and undici as external).

FROM node:24-alpine@sha256:8a32c8cf649a49915a66e81e7a609223c708d0adabf288ee3f4077d765542f85 AS builder
WORKDIR /build

COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
RUN npm install -g "$(node -p 'require("./package.json").packageManager')"
RUN pnpm install --frozen-lockfile

COPY build.mjs tsconfig.json THIRD_PARTY_NOTICES.md ./
COPY src/ src/
RUN pnpm run build \
    && test -s dist/index.mjs \
    && test -s dist/native-commands.mjs \
    && pnpm prune --prod --ignore-scripts

FROM node:24-alpine@sha256:8a32c8cf649a49915a66e81e7a609223c708d0adabf288ee3f4077d765542f85 AS runtime
WORKDIR /app

COPY --from=builder --chown=node:node /build/package.json ./package.json
COPY --from=builder --chown=node:node /build/dist ./dist
COPY --from=builder --chown=node:node /build/node_modules ./node_modules
COPY --from=builder --chown=node:node /build/THIRD_PARTY_NOTICES.md ./THIRD_PARTY_NOTICES.md

# The Feishu doc registry lives at /var/dalton (resolved from /app as ../../var/dalton).
RUN mkdir -p /var/dalton && chown node:node /var/dalton

USER node
EXPOSE 8962

ENTRYPOINT ["node", "/app/dist/index.mjs", "--listen-all-interfaces"]
