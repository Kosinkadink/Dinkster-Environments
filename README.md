# Dinkster-Environments

This repository builds and verifies Python base bundles for Dinkster hardware
variants. Each bundle is identified by its content hash. To install or update
Dinkster, follow the [Dinkster guide](https://github.com/Kosinkadink/Dinkster).
You do not need to build a base or clone this repository to run the app.

The NVIDIA CUDA bases are `win-nvidia` and `linux-nvidia`. Apple Silicon
uses `mac-arm64` with MPS. See [variants.toml](variants.toml) for hardware
requirements, the Windows CUDA 12.6 alternative and exact package versions.

## Run locally

For contributors, the project requires Python 3.12 or newer. CI uses Python
3.12 and uv 0.11.29. From the repository root, sync the locked development
environment, inspect the bundle commands and run a mocked cleanup test:

```sh
uv sync --locked
uv run --locked python bundles.py --help
uv run --locked python -m pytest -q tests/test_pypi_cleanup.py
uv run --locked python -m pytest -q tests/test_bundles.py::test_linux_nvidia_manifest_keeps_complete_cuda_closure
```

The last test checks a Linux NVIDIA manifest against a recorded dependency
set. It does not build a base or verify a live engine lock. Before building,
check the [source and lock requirements](docs/development.md). A full build
downloads the interpreter and variant wheels.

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

## Acknowledgements

The bases use CPython builds from [Astral's python-build-standalone](https://github.com/astral-sh/python-build-standalone),
PyTorch and torchvision for tensor and vision operations, NumPy for arrays
and OpenCV for image processing. Windows builds include SQLite 3.53.1 with
the [SQLite team's mapped-memory recovery fix](https://sqlite.org/src/info/7c103a0b7d509dce58aa87518e13213451e5f70938ff08aa55accd645e3b2ff3).
Send bundle fixes and variant proposals to this repository.
