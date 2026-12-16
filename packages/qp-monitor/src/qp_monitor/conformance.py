"""Static protocol conformance for qp_monitor against qp_contracts.ports.monitor."""

from __future__ import annotations

from qp_contracts.ports.monitor import MonitorSink
from qp_monitor.reconciler import MonitorReconciler


def as_monitor_sink(reconciler: MonitorReconciler) -> MonitorSink:
    return reconciler
