# Installation

## Requirements

- CPython 3.11 through 3.15
- grpcio 1.50.0 or higher

On Linux x86-64, Python 3.15 wheels are available starting with grpcio 1.84.0 and PyYAML 6.0.4.

## Install with pip

```bash
pip install grpcvcr
```

## Install with uv

```bash
uv add grpcvcr
```

## Development Installation

To contribute to grpcvcr or run the test suite:

```bash
git clone https://github.com/tboser/grpcvcr.git
cd grpcvcr
make install
```

This will:

1. Install all dependencies including dev tools
2. Set up pre-commit hooks
3. Generate proto files for tests

## Verify Installation

```python
import grpcvcr

print(grpcvcr.__version__)
```
