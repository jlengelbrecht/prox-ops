FROM ghcr.io/oomol-lab/open-connector:v1.13.0@sha256:169643bed6fd3f78830ef649cec04dd20d29a9ad72b86e8b834739f32acd554b AS runtime
FROM docker.io/library/node:24.24.0-alpine@sha256:0b019592717d952c939500c73f855a8441f7b6d0b9ad4b4cdcaf086c7de477c4 AS build
RUN apk add --no-cache git
WORKDIR /src
COPY open-connector.patch /tmp/open-connector.patch
RUN git init --quiet \
    && git fetch --quiet --depth 1 https://github.com/oomol-lab/open-connector.git 3d673b103d5c14b4ade6b8fc4802fcbdafe62091 \
    && git checkout --quiet --detach FETCH_HEAD \
    && git apply --check --unidiff-zero /tmp/open-connector.patch \
    && git apply --unidiff-zero /tmp/open-connector.patch
RUN npm ci --ignore-scripts \
    && npm run generate:catalog \
    && npm run build \
    && npm run build --workspace web \
    && npx vitest run src/core/provider-http-dispatch.test.ts src/server/actions/n8n-vault-approval.test.ts src/server/actions/action-runner.test.ts src/server/proxy/proxy-runner.test.ts

FROM runtime
COPY --from=build /src/src /app/src
COPY --from=build /src/catalog /app/catalog
COPY --from=build /src/dist /app/dist
COPY --from=build /src/package.json /src/package-lock.json /app/
COPY --from=build /src/web/package.json /app/web/package.json
RUN npm ci --omit=dev --ignore-scripts \
    && npm audit --omit=dev --audit-level=high
