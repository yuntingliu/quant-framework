# Historical migration fixture

`legacy_app.db` is the frozen database formerly shipped at
`data/app/alphalab.db` (SHA-256
`44a9aed4dbfd1d897cf5e71d173b9e43d858ce521cca8543c413d0446fced52e`).
Only migration tests use it, after copying it into a temporary directory.
Never open it as a writable application store or regenerate it during tests.

New installations initialize an empty, ignored `data/app/alphalab.db` from the
schema and built-in source templates on first use.

# Optimizer parity baseline

`optimizer_upstream_baseline.json` holds the weights and diagnostics that
upstream `main` (1925602, before issue #19) returns for the unconstrained
cases in `tests/strategy/test_optimizer_upstream_parity.py`. It was generated
under Python 3.14 / scipy 1.18 with the upstream package first on
`sys.path`; the module's `__main__` block shows the command. Regenerate it
only from an upstream checkout, never from the code under test.
