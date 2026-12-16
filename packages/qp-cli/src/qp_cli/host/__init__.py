"""qp_cli.host — lightweight L3 strategy host (doc/02 §5, §8; doc/01 §4.2).

Import-light by contract (import-linter R6): only stdlib, `qp_contracts` and `qp_data.client`. The package
`__init__` imports nothing so `python -m qp_cli.host` can isolate the inherited stdio before any dependency
(or strategy package) is loaded.
"""
