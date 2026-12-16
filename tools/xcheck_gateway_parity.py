"""Offline parity cross-checker between qp-contracts and a local qmt-gateway checkout.

Runs Gateway imports inside an isolated child subprocess so `tools/` never directly imports
`qmt_gateway` (preserving G1 ci_gates closure rule C006).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from qp_contracts.enums import (
    AccountType,
    BizGroup,
    CancelState,
    InstrumentClass,
    OrderBiz,
    OrderState,
    PriceType,
    Readiness,
    RiskClass,
    Side,
    StateSource,
)
from qp_contracts.money import (
    E4,
    E8,
    MAX_VALID_LIMIT_PRICE_E4,
    MoneyError,
    apply_slippage_buy_e4,
    apply_slippage_sell_e4,
    avg_price_e4,
    notional_e4,
    ratio_bp,
    to_e4,
)
from qp_contracts.rules import (
    BIZ_GROUPS,
    PriceCheck,
    RuleError,
    biz_risk_class,
    biz_side,
    check_buy_qty,
    classify_symbol,
    limits_valid,
    resolve_biz,
    validate_price_fields,
)

_CHILD_SCRIPT = r"""
import json, sys
from decimal import Decimal
import importlib

mod_enums = importlib.import_module("qmt_gateway.domain.enums")
mod_money = importlib.import_module("qmt_gateway.domain.money")
mod_sym = importlib.import_module("qmt_gateway.domain.symbols")
mod_map = importlib.import_module("qmt_gateway.domain.mapping")
mod_err = importlib.import_module("qmt_gateway.errors")
GatewayError = mod_err.GatewayError

req = json.loads(sys.stdin.read())
out = {}

out["constants"] = {
    "E4": mod_money.E4,
    "E8": mod_money.E8,
    "MAX_VALID_LIMIT_PRICE_E4": mod_money.MAX_VALID_LIMIT_PRICE_E4,
}

out["enums"] = {
    name: [m.value for m in getattr(mod_enums, name)]
    for name in req["enum_names"]
}

to_e4_res = []
for item in req["to_e4_inputs"]:
    val = Decimal(item["v"]) if item["is_dec"] else item["v"]
    try:
        to_e4_res.append({"ok": mod_money.to_e4(val)})
    except GatewayError:
        to_e4_res.append({"err": True})
out["to_e4"] = to_e4_res

out["notional_e4"] = [mod_money.notional_e4(p, q) for p, q in req["notional"]]
out["avg_price_e4"] = [mod_money.avg_price_e4(a, q) for a, q in req["avg"]]
out["slippage"] = [
    [mod_money.apply_slippage_buy_e4(p, bp), mod_money.apply_slippage_sell_e4(p, bp)]
    for p, bp in req["slippage"]
]
out["ratio_bp"] = [mod_money.ratio_bp(d, b) for d, b in req["ratio_bp"]]
out["classify"] = [mod_sym.classify_symbol(s).value for s in req["symbols"]]

buy_qty_res = []
for ic_name, qty in req["buy_qty"]:
    ic = mod_enums.InstrumentClass(ic_name)
    try:
        mod_sym.validate_buy_qty(ic, qty)
        buy_qty_res.append(True)
    except GatewayError:
        buy_qty_res.append(False)
out["buy_qty"] = buy_qty_res

out["limits"] = [
    mod_sym.sanitize_limit_prices(dn, up) != (None, None)
    for dn, up in req["limits"]
]

out["biz_meta"] = {
    b.value: [sp.side.value, sp.risk_class.value]
    for b, sp in mod_map.BIZ_SPECS.items()
}

pf_res = []
for item in req["price_fields"]:
    pt = mod_enums.PriceType(item["pt"])
    ic = mod_enums.InstrumentClass(item["ic"])
    try:
        px, prot = mod_map.validate_price_type_matrix(
            pt,
            item["ex"],
            ic,
            price_e4=item["px"],
            protect_price_e4=item["prot"],
            tick_e4=item["tick"],
        )
        pf_res.append({"ok": [None if pt != mod_enums.PriceType.LIMIT else px, prot]})
    except GatewayError:
        pf_res.append({"err": True})
out["price_fields"] = pf_res

sys.stdout.write(json.dumps(out))
"""


def _build_vectors() -> dict[str, Any]:
    symbols = [
        "600519.SH",
        "601318.SH",
        "688981.SH",
        "689009.SH",
        "510300.SH",
        "560050.SH",
        "588000.SH",
        "110059.SH",
        "111000.SH",
        "113050.SH",
        "118000.SH",
        "000001.SZ",
        "002594.SZ",
        "300750.SZ",
        "301001.SZ",
        "159915.SZ",
        "123001.SZ",
        "127001.SZ",
        "128001.SZ",
    ]
    price_fields = [
        {
            "pt": pt.value,
            "ex": ex,
            "ic": ic.value,
            "px": 100_000 if pt is PriceType.LIMIT else None,
            "prot": prot,
            "tick": 10 if ic in (InstrumentClass.ETF, InstrumentClass.CB) else 100,
        }
        for pt in PriceType
        for ex in ("SH", "SZ")
        for ic in InstrumentClass
        for prot in (None, 100_000, 100_005)
    ]
    return {
        "enum_names": [
            "AccountType",
            "Side",
            "OrderBiz",
            "RiskClass",
            "PriceType",
            "InstrumentClass",
            "OrderState",
            "StateSource",
            "CancelState",
            "AccountReadiness",
        ],
        "to_e4_inputs": [
            {"v": "0", "is_dec": False},
            {"v": "12.3456", "is_dec": False},
            {"v": "-0.0001", "is_dec": False},
            {"v": "0.00000", "is_dec": False},
            {"v": "12.34567", "is_dec": False},
            {"v": "NaN", "is_dec": False},
            {"v": "Infinity", "is_dec": False},
            {"v": "922337203685477.5807", "is_dec": False},
            {"v": "922337203685477.5808", "is_dec": False},
            {"v": "18.75", "is_dec": True},
            {"v": 12.34, "is_dec": False},
            {"v": True, "is_dec": False},
        ],
        "notional": [(100_000, 100), (123_456, 300), (10_000, -200)],
        "avg": [(100_000, 100), (100_001, 2), (-100_001, 2), (100_000, 0)],
        "slippage": [(100_000, 0), (100_000, 15), (123_456, 37)],
        "ratio_bp": [(100, 10_000), (1, 20_000), (-1, 20_000), (100, 0)],
        "symbols": symbols,
        "buy_qty": [(ic.value, q) for ic in InstrumentClass for q in (0, 1, 10, 15, 100, 150, 199, 200, 201)],
        "limits": [
            (90_000, 110_000),
            (0, 110_000),
            (110_000, 90_000),
            (90_000, MAX_VALID_LIMIT_PRICE_E4),
            (None, 110_000),
        ],
        "price_fields": price_fields,
    }


def _compute_local(req: dict[str, Any]) -> dict[str, Any]:
    local_enums = {
        "AccountType": AccountType,
        "Side": Side,
        "OrderBiz": OrderBiz,
        "RiskClass": RiskClass,
        "PriceType": PriceType,
        "InstrumentClass": InstrumentClass,
        "OrderState": OrderState,
        "StateSource": StateSource,
        "CancelState": CancelState,
        "AccountReadiness": Readiness,
    }
    from decimal import Decimal

    to_e4_res: list[dict[str, Any]] = []
    for item in req["to_e4_inputs"]:
        val: Any = Decimal(item["v"]) if item["is_dec"] else item["v"]
        try:
            to_e4_res.append({"ok": to_e4(val)})
        except MoneyError:
            to_e4_res.append({"err": True})

    buy_qty_res = [check_buy_qty(InstrumentClass(ic_name), qty) is None for ic_name, qty in req["buy_qty"]]
    for grp in BizGroup:
        if grp not in BIZ_GROUPS:
            raise RuntimeError(f"missing BizGroup {grp}")
        _ = resolve_biz(AccountType.CREDIT, grp)

    pf_res: list[dict[str, Any]] = []
    for item in req["price_fields"]:
        chk = PriceCheck(
            price_type=PriceType(item["pt"]),
            exchange=item["ex"],
            inst_class=InstrumentClass(item["ic"]),
            tick_e4=item["tick"],
            price_e4=item["px"],
            protect_price_e4=item["prot"],
        )
        res_p = validate_price_fields(chk)
        if isinstance(res_p, RuleError):
            pf_res.append({"err": True})
        else:
            pf_res.append({"ok": [res_p[0], res_p[1]]})

    return {
        "constants": {"E4": E4, "E8": E8, "MAX_VALID_LIMIT_PRICE_E4": MAX_VALID_LIMIT_PRICE_E4},
        "enums": {name: [m.value for m in local_enums[name]] for name in req["enum_names"]},
        "to_e4": to_e4_res,
        "notional_e4": [notional_e4(p, q) for p, q in req["notional"]],
        "avg_price_e4": [avg_price_e4(a, q) for a, q in req["avg"]],
        "slippage": [[apply_slippage_buy_e4(p, bp), apply_slippage_sell_e4(p, bp)] for p, bp in req["slippage"]],
        "ratio_bp": [ratio_bp(d, b) for d, b in req["ratio_bp"]],
        "classify": [classify_symbol(s).value for s in req["symbols"]],
        "buy_qty": buy_qty_res,
        "limits": [limits_valid(dn, up) for dn, up in req["limits"]],
        "biz_meta": {b.value: [biz_side(b).value, biz_risk_class(b).value] for b in OrderBiz},
        "price_fields": pf_res,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify bit-exact parity between qp-contracts and qmt-gateway")
    parser.add_argument("--gateway-src", type=Path, required=True, help="Path to qmt-gateway/src directory")
    args = parser.parse_args(argv)
    gw_src = args.gateway_src.resolve()
    if not (gw_src / "qmt_gateway").is_dir():
        sys.stderr.write(f"ERROR: {gw_src} does not contain qmt_gateway/\n")
        return 2

    req = _build_vectors()
    env = dict(os.environ)
    env["PYTHONPATH"] = str(gw_src) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _CHILD_SCRIPT],
        input=json.dumps(req),
        text=True,
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        sys.stderr.write(f"Gateway child failed (rc={proc.returncode}):\n{proc.stderr}\n")
        return 2

    gw_out: dict[str, Any] = json.loads(proc.stdout)
    qp_out = _compute_local(req)

    mismatches: list[str] = []
    for key in sorted(qp_out):
        if qp_out[key] != gw_out[key]:
            mismatches.append(f"MISMATCH in section '{key}'")
            if isinstance(qp_out[key], list) and isinstance(gw_out[key], list):
                for idx, (a, b) in enumerate(zip(qp_out[key], gw_out[key], strict=True)):
                    if a != b:
                        mismatches.append(f"  [{idx}] qp={a!r} != gw={b!r}")
                        if len(mismatches) > 20:
                            break
            else:
                mismatches.append(f"  qp={qp_out[key]!r} != gw={gw_out[key]!r}")

    if mismatches:
        sys.stderr.write("\n".join(mismatches) + "\n")
        return 1

    total = (
        len(req["enum_names"])
        + len(req["to_e4_inputs"])
        + len(req["notional"])
        + len(req["avg"])
        + len(req["slippage"])
        + len(req["ratio_bp"])
        + len(req["symbols"])
        + len(req["buy_qty"])
        + len(req["limits"])
        + len(OrderBiz)
        + len(req["price_fields"])
    )
    sys.stdout.write(f"PARITY PASS: {total} vectors matched bit-for-bit against {gw_src}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
