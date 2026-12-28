# Hindsight 1.4.1 upgrade rehearsal

Runs once: restores last night's `hindsight` dump into a throwaway PostgreSQL, starts the real
1.4.1 image on it with the production settings, and checks the result. The upgrade's database
migrations cannot be undone, so they are tried on a copy first.

Production is not touched. The pod has no network access, reads the backup repository read-only,
and keeps everything on one Ceph volume that is deleted with the pod. It holds no database
password and no model credential: the server is a private one, and the model is Hindsight's
built-in mock.

The log shows table names, counts and timings. It never shows a row, a bank name or a server
message, so a failure names its stage and error class only.

## Passing

The `rehearse` container ends with `PASS`. That means:

- the migrations finished, and Hindsight became healthy inside the liveness budget
- every table that existed before has the same rows, compared over its old columns; tables that
  Hindsight itself writes to at start are reported instead
- no index or constraint is left invalid
- search answers for the largest banks
- the new backlog function applies, and the metrics role can read it
- a second start works

It does not test the real model, sign-in, or the control plane.

## Afterwards

Remove this directory, its entry in `../kustomization.yaml` and `REHEARSAL_REFERENCES` in
`tests/hindsight-observability/test_backlog_function.py` in a pull request, also after a failure. The Job has no TTL because Flux would create it again.
