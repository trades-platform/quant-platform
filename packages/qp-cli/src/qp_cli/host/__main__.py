"""`<env python> -I -m qp_cli.host ...` — L3 strategy host entry (stdio is isolated before anything else)."""

import sys

from qp_cli.host.entry import main

sys.exit(main())
