# Self-review: VietLegalCorpus #14

Intended base: `main`.

Manifest pin was checked against a different read than the parsed manifest. Hash and parse one byte buffer; regression confirms one read. Reviewed schema/inventory, reference families, source evidence and readiness recomputation. Existing negative tests cover tampering, rehashed invalid references and require-ready.

Verification: `python -m pytest -q`, `python -m ruff check src tests`, `python -m ruff format --check src tests`, `python -m mypy src`, `git diff --check`. See final delivery ledger for actual outcomes and SHA.

Remote disposition: BLOCKED. Terminal git fetch and gh pr list fail to resolve/connect to GitHub. Current CI, required checks, PR identity and outstanding threads are unverified. No approval or merge claimed. Reconcile the existing PR head/base before pushing; do not force-push.

Reconciled concurrent a1b33c1: record, decoded evidence, review and readiness parsing now consumes the exact bytes whose hashes were checked, extending the manifest fix. Existing alternate branch retained.
