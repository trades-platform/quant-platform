"""qp_cli — composition root, `qp` console entry point, L3 strategy host and deploy tooling.

This package root stays import-light: the strategy host (`qp_cli.host`) and the in-environment describe
runner (`qp_cli.deploy.describe`) run inside sealed strategy environments where `qp-cli` is installed with
`--no-deps`, so nothing here may pull in qp_exec, broker adapters or data services at import time.
"""
