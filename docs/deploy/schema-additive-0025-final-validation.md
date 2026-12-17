# schema-additive-0025 final validation

Validation was run locally in the isolated worktree on 2026-12-16. No SSH,
sudo, service control, deployment, migration against a real Gateway, or Git
delivery was performed.

## Evidence

The canonical hermetic cycle passed **48 tests** in **20.38 s**:

```text
python3 -m pytest -q -p no:xonsh \
  tests/unit/test_canonical_gateway_deploy.py \
  tests/unit/test_gateway_new_file_release.py \
  tests/unit/test_apply_migrations.py \
  tests/unit/test_schema_preflight.py \
  tests/unit/test_unified_deploy.py \
  --junitxml=artifacts/schema-additive-0025/pytest.xml
```

Machine-readable result: `artifacts/schema-additive-0025/pytest.xml`.

The positive schema case uses the real manifest validation, real SQL `0025`,
the staged runner pinned by SHA, the real SQLite backup, the real selective
runner, the ledger, table and indexes, and runtime hash checks. Service
controls and health are the only controls simulated in that case.

## Operator validation command

After explicit approval for a real attempt, run the schema profile from the
operator's checkout with the published base pinned exactly:

```text
python3 scripts/codexbridge_deploy.py --target gateway --profile schema-additive-0025 --from-ref cc57e27e56573dd7945d839bb4251ecaac0e14c6 --ref <approved-release-ref> --check
```

Only after reviewing the check evidence and giving separate approval may the
operator change `--check` to `--apply`. This worktree contains no commit.
