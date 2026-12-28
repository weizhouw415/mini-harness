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
COPY harness/api/web ./harness/api/web
COPY package.json ./
RUN useradd --system --uid 10001 harness \
    && install -d -m 0700 -o harness -g harness /data /skills
ENV NODE_ENV=production HARNESS_DATA_DIR=/data HARNESS_SKILLS_DIR=/skills
USER harness
CMD ["node", "dist/cli.js", "serve", "--host", "0.0.0.0"]
