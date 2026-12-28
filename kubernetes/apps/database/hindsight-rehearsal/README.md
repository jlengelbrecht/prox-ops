# Hindsight 1.2.1 and 1.4.1 search speed

Runs once: restores the 2026-12-28 `hindsight` dump into a throwaway PostgreSQL and times the same
eight searches on 1.2.1, then on 1.4.1. The upgrade rehearsal (#2552) passed, but a search in the
largest bank took 38 seconds, with nothing to compare it to.

Production is not touched. The pod has no network access, reads the backup repository read-only,
and keeps everything on one Ceph volume that is deleted with the pod. It holds no database
password and no model credential: the server is a private one, and the model is Hindsight's
built-in mock.

The logs of `search-1-2-1` and `search-1-4-1` show bank sizes, times and result counts, nothing
else. Compare the second runs: by then both versions read from memory.

## Afterwards

Remove this directory and its entry in `../kustomization.yaml` in a pull request, also after a
failure. The Job has no TTL because Flux would create it again.
