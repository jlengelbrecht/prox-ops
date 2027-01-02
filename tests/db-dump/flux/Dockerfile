# Local fixture only. Inputs are the repository's Renovate-managed image pins.
ARG PY
ARG RESTIC
ARG PG
FROM ${PY} AS python
FROM ${RESTIC} AS restic
FROM ${PG}
COPY --from=python /usr/local /usr/local
COPY --from=restic /usr/bin/restic /usr/local/bin/
ENV LD_LIBRARY_PATH=/usr/local/lib PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
ENTRYPOINT ["python3"]
