# Local artifact boundary

Raw measurements of the Decision API load experiments are not committed.
The experiment runners write them to:

```text
artifacts/decision-api/<experiment-id>/<variant>-<repetition>/
```

Each run directory holds the k6 raw points (`points.json`), the k6 console
log, the API container log, the seed log and `run.json` (variant, commit,
image id, audience size, database row counts after the run).

The committed evidence under `../evidence/` is derived from these files by the
analysis scripts in `../tools/`. Each experiment's `summary.json` records the
byte length and SHA-256 of every raw file it was derived from, so a local copy
can be checked with `tools/validate_evidence.py --verify-local-artifacts`.

Do not commit raw k6 points, container logs or database dumps.
