"""qp_cli.deploy — static wheelhouse scanning and the immutable strategy environment builder (doc/06 §5).

`qp_cli.deploy.describe` runs *inside* a sealed environment (where qp-cli is installed with `--no-deps`), so
this package `__init__` imports nothing.
"""
