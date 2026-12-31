# Dinkster-Environments

This repository builds and verifies Python base bundles for Dinkster hardware
variants. Each bundle is identified by its content hash. To install or update
Dinkster, follow the [Dinkster guide](https://github.com/Kosinkadink/Dinkster).
You do not need to build a base or clone this repository to run the app.

## Run locally

For contributors, the project requires Python 3.12 or newer. CI uses Python
3.12 and uv 0.11.29. From the repository root, sync the locked development
environment, inspect the bundle commands and run a mocked cleanup test:

```sh
uv sync --locked
uv run --locked python bundles.py --help
uv run --locked python -m pytest -q tests/test_pypi_cleanup.py
```

To build a base, use a Dinkster source checkout at the intended commit and the
[local build procedure](docs/development.md). A full base build downloads the
interpreter and variant wheels; it is not needed to run the mocked tests.

## Reference and operations

- [Development and reconstruction](docs/development.md)
- [Publication setup and approval](docs/publication.md)
- [Retention and PyPI cleanup](docs/maintenance.md)
- [Variant and interpreter pins](variants.toml)
- [Bundle planner, archive builder and verifier](bundles.py)
- [Publication implementation](publication.py) and [contract tests](tests/test_bundles.py)
- [Retention policy](retention.json) and [tests](tests/test_retention.py)

CLI reference is available through `--help` on `bundles.py`, `publication.py`,
`signed_retention.py`, `pypi_inventory.py` and `pypi_cleanup.py`.
