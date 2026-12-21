FROM node:24-bookworm-slim
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY index.html tsconfig.json vite.config.ts ./
COPY src/ src/
RUN npm run build && mkdir -p node_modules/.vite-temp && chown node:node node_modules/.vite-temp
USER node
# The first start can precede the seed command.
CMD if [ -s /demo/baseline.json ]; then export PLANNING_VERSIONS_FILE=/demo/baseline.json; fi; \
    exec ./node_modules/.bin/vite preview --host 0.0.0.0 --port 5173
