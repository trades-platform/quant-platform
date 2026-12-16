"""`python -m qp_cli ...` == `qp ...` (used by detached launches that must not go through console shims)."""

import sys

from qp_cli.main import main

sys.exit(main())
