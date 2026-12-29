FROM node:24-bookworm-slim AS build
WORKDIR /app
COPY package*.json tsconfig.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY src ./src
RUN npm run build && npm prune --omit=dev --ignore-scripts --no-audit --no-fund

FROM node:24-bookworm-slim
WORKDIR /app
COPY --from=build /app/dist ./dist
COPY --from=build /app/node_modules ./node_modules
COPY package.json ./
RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium-headless-shell fonts-liberation poppler-utils librsvg2-bin \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 worker \
    && install -d -m 0700 -o worker -g worker /skills /workspaces
ENV NODE_ENV=production \
    MINI_WORKER_WORKSPACE_ROOT=/workspaces \
    MINI_CLOUD_BROWSER_EXECUTABLE=/usr/bin/chromium-headless-shell \
    XDG_CACHE_HOME=/tmp/.cache \
    XDG_CONFIG_HOME=/tmp/.config
USER worker
CMD ["node", "dist/cli.js", "worker", "cloud"]
