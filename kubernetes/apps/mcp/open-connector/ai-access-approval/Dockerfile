FROM ghcr.io/oomol-lab/open-connector:v1.11.0@sha256:6d19b9bd61cab8599415a3264e23b10051499d1822dcc590be1fe5255f07b751 AS runtime
FROM docker.io/library/node:24.22.1-alpine@sha256:06d7adf3e0ef61a13f1d28682726366f97a15aa1888c934d3ecec86c33918b53 AS build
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
