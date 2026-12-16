"""DDL constraint negatives: every CHECK / FK / UNIQUE / trigger rule rejects bad rows on a real v1 schema."""

# Static, test-local SQL vectors (no external input): string-built SQL is intentional here.
# ruff: noqa: S608

from __future__ import annotations

import sqlite3

import pytest

H = "a" * 64
DOM = "'SB','GW','qpx-t'"

SEED = [
    "INSERT INTO exec_meta VALUES ('k', 'v')",
    f"INSERT INTO config_blobs VALUES ('PARAMS', '{H}', '{{}}', 1), ('BOOK_CONFIG', '{H}', '{{}}', 1)",
    "INSERT INTO strategies(strategy_id, desired_state, created_us, updated_us) VALUES ('s1', 'STOPPED', 1, 1)",
    "INSERT INTO strategy_generations(strategy_id, generation, entry_point, wheel_sha256, env_id, params_hash,"
    f" book_cfg_hash, spec_hash, state, registered_us) VALUES ('s1', 1, 'ep', '{H}', '{H}', '{H}', '{H}', '{H}',"
    " 'ACTIVE', 1)",
    "INSERT INTO strategy_active_gen VALUES ('s1', 1, 1)",
    "INSERT INTO book_versions(strategy_id, book_id, updated_us) VALUES ('s1', 'b1', 1)",
    "INSERT INTO strategy_targets(strategy_id, book_id, generation, target_id, mode, payload, payload_sha256,"
    " resolved_exec, asof_us, recv_us, ttl_ms, abs_deadline_us, state, orig_ack, created_us, updated_us)"
    f" VALUES ('s1', 'b1', 1, 1, 'FULL', '{{}}', '{H}', 'X', 1, 1, 1000, 5, 'ACCEPTED', '{{}}', 1, 1)",
    "INSERT INTO actor_registry VALUES ('A1', 1)",
    f"INSERT INTO cid_counters VALUES ({DOM}, 'A1', 0)",
    "INSERT INTO reservations(account_id, account_type, strategy_id, book_id, biz, obs_freshness, state, created_us,"
    " updated_us) VALUES ('A1', 'STOCK', 's1', 'b1', 'BUY', 'FRESH', 'HELD', 1, 1)",
    "INSERT INTO parent_orders VALUES ('p1', 'A1', 's1', 'b1', 'd', NULL, 'BUY', 'pf', '{}', 'mk', 'X', NULL, NULL,"
    " 9, 'ACTIVE', 1, 1)",
    "INSERT INTO outbound_orders(parent_id, slice_idx, exec_identity, cid, broker_id, gateway_id, broker_session_gen,"
    " conn_gen, account_id, account_type, strategy_id, book_id, generation, target_id, profile_id, algo_name,"
    " trading_day, biz_group, biz, price_type, canonical_params_json, req_fingerprint, abs_deadline_us,"
    " reservation_id, dispatch_state, created_us, updated_us) VALUES ('p1', 1, 'qpx-t', 'c1', 'SB', 'GW', '1:x',"
    " '1:1', 'A1', 'STOCK', 's1', 'b1', 1, 1, 'pf', 'IMM', 'd', 'CASH', 'BUY', 'LIMIT', '{}', 'f', 9, 1,"
    " 'PREPARED', 1, 1)",
    "INSERT INTO resync_barriers(broker_id, gateway_id, exec_identity, account_id, reason, state, created_us,"
    " updated_us) VALUES ('SB', 'GW', 'qpx-t', 'A1', 'manual', 'OPEN', 1, 1)",
    "INSERT INTO audit_log(request_key, action, scope_key, params_canonical, digest, os_user, result_code,"
    f" result_json, ts_us) VALUES ('k1', 'a', 'GLOBAL', '{{}}', '{H}', 'u', 'OK', '{{}}', 1)",
    "INSERT INTO pauses(pause_id, scope_type, scope_key, kind, state, reason, created_audit_id, created_us)"
    " VALUES ('pz1', 'GLOBAL', 'GLOBAL', 'MANUAL', 'ACTIVE', 'r', 1, 1)",
    f"INSERT INTO stream_watermarks(broker_id, gateway_id, exec_identity, account_id, segment, observe_all,"
    f" verified_by, updated_us) VALUES ({DOM}, 'A1', 0, 0, 'EVENT', 1)",
    "INSERT INTO long_operations(operation_id, request_key, action, strategy_id, scope_key, boot_seq, phase, state,"
    " accept_audit_id, created_us, updated_us) VALUES ('op1', 'k1', 'strat_switch', 's1', 'STRATEGY:s1', 1, 'FENCE',"
    " 'ACCEPTED', 1, 1, 1)",
    "INSERT INTO event_inbox VALUES ('SB', 'GW', 'qpx-t', 'A1', 0, 1, NULL, '1:x', NULL, 'OrderFact', NULL, NULL,"
    " NULL, NULL, 1, '{}', 1)",
    "INSERT INTO applied_trades(broker_id, gateway_id, exec_identity, segment, account_id, trading_day, exchange,"
    " broker_trade_id, broker_order_id, symbol, price_e4, qty, amount_e4, bucket, alloc_json, applied_us)"
    " VALUES ('SB', 'GW', 'qpx-t', 0, 'A1', 'd', 'SH', 't1', 'o1', 'X', 1, 1, 1, 'BOOK_LEDGER', '{}', 1)",
    "INSERT INTO outbound_cancels(local_order_id, broker_id, gateway_id, exec_identity, account_id, cancel_key,"
    " attempt_no, priority_tier, state, created_us, updated_us) VALUES (1, 'SB', 'GW', 'qpx-t', 'A1', 'c:c1', 1, 1,"
    " 'QUEUED', 1, 1)",
]

_GEN = (
    "INSERT INTO strategy_generations(strategy_id, generation, entry_point, wheel_sha256, env_id, params_hash,"
    " book_cfg_hash, spec_hash, state, registered_us) VALUES "
)
_TGT = (
    "INSERT INTO strategy_targets(strategy_id, book_id, generation, target_id, mode, payload, payload_sha256,"
    " resolved_exec, asof_us, recv_us, ttl_ms, abs_deadline_us, state, orig_ack, created_us, updated_us) VALUES "
)
_RES = (
    "INSERT INTO reservations(account_id, account_type, strategy_id, book_id, biz, obs_freshness, state, created_us,"
    " updated_us, reserved_cash_e4, credit_debt_kind) VALUES "
)
_OUT = (
    "INSERT INTO outbound_orders(parent_id, slice_idx, exec_identity, cid, broker_id, gateway_id, broker_session_gen,"
    " conn_gen, account_id, account_type, strategy_id, book_id, generation, target_id, profile_id, algo_name,"
    " trading_day, biz_group, biz, price_type, canonical_params_json, req_fingerprint, abs_deadline_us,"
    " reservation_id, dispatch_state, created_us, updated_us, gateway_state_source) VALUES "
)
_BAR = (
    "INSERT INTO resync_barriers(broker_id, gateway_id, exec_identity, account_id, scope_level, symbol, reason,"
    " next_seq, state, created_us, updated_us) VALUES "
)
_MB = (
    "INSERT INTO manual_baselines(baseline_id, barrier_id, broker_id, gateway_id, exec_identity, account_id,"
    " scope_level, symbol, segment, t_e, p_e, covered_seq, evidence_sha256, evidence_ref, operator, approved_us)"
    " VALUES "
)
_PZ = (
    "INSERT INTO pauses(pause_id, scope_type, scope_key, kind, state, reason, created_audit_id, created_us,"
    " released_us) VALUES "
)
_LOP = (
    "INSERT INTO long_operations(operation_id, request_key, action, strategy_id, scope_key, boot_seq, phase, state,"
    " accept_audit_id, created_us, updated_us, finished_us) VALUES "
)
_AUD = (
    "INSERT INTO audit_log(request_key, action, scope_key, params_canonical, digest, os_user, result_code,"
    " result_json, ts_us) VALUES "
)
_K2 = f"{_AUD}('k2', 'a', 'GLOBAL', '{{}}', '{H}', 'u', 'OK', '{{}}', 1)"
_OUT_ROW = "'p1', {idx}, 'qpx-t', '{cid}', 'SB', 'GW', '1:x', '1:1', 'A1', 'STOCK', 's1', 'b1', 1, 1, 'pf', 'IMM', 'd',"


def _out(idx: int, cid: str, tail: str) -> str:
    return _OUT + "(" + _OUT_ROW.format(idx=idx, cid=cid) + " 'CASH', 'BUY', 'LIMIT', '{}', 'f', 9, " + tail + ")"


CASES: list[tuple[str, list[str], str]] = [
    # config_blobs
    ("blob_kind", [], f"INSERT INTO config_blobs VALUES ('OTHER', '{H}', '{{}}', 1)"),
    ("blob_sha_len", [], "INSERT INTO config_blobs VALUES ('PARAMS', 'abc', '{}', 1)"),
    ("blob_pk_dup", [], f"INSERT INTO config_blobs VALUES ('PARAMS', '{H}', '{{}}', 2)"),
    # strategies
    (
        "strat_desired_state",
        [],
        "INSERT INTO strategies(strategy_id, desired_state, created_us, updated_us) VALUES ('s2', 'PAUSED', 1, 1)",
    ),
    ("strat_desired_ver_0", [], "UPDATE strategies SET desired_ver = 0"),
    ("strat_cleared_2", [], "UPDATE strategies SET cleared = 2"),
    ("strat_last_run_boot_0", [], "UPDATE strategies SET last_run_boot_seq = 0"),
    ("strat_last_run_gen_0", [], "UPDATE strategies SET last_run_generation = 0"),
    ("strat_prev_exit", [], "UPDATE strategies SET last_run_prev_exit = 'MAYBE'"),
    # generations / activation / books
    ("gen_zero", [], _GEN + f"('s1', 0, 'ep', '{H}', '{H}', '{H}', '{H}', '{H}', 'REGISTERED', 1)"),
    ("gen_strategy_fk", [], _GEN + f"('nope', 2, 'ep', '{H}', '{H}', '{H}', '{H}', '{H}', 'REGISTERED', 1)"),
    ("gen_params_blob_fk", [], _GEN + f"('s1', 2, 'ep', '{H}', '{H}', '{'b' * 64}', '{H}', '{H}', 'REGISTERED', 1)"),
    ("gen_book_blob_fk", [], _GEN + f"('s1', 2, 'ep', '{H}', '{H}', '{H}', '{'c' * 64}', '{H}', 'REGISTERED', 1)"),
    ("gen_state", [], _GEN + f"('s1', 2, 'ep', '{H}', '{H}', '{H}', '{H}', '{H}', 'DRAFT', 1)"),
    ("gen_wheel_len", [], _GEN + f"('s1', 2, 'ep', 'short', '{H}', '{H}', '{H}', '{H}', 'REGISTERED', 1)"),
    ("active_gen_fk", [], "UPDATE strategy_active_gen SET active_generation = 2"),
    ("book_ver_negative", [], "UPDATE book_versions SET book_ver = -1"),
    ("book_generation_zero", [], "UPDATE book_versions SET generation = 0"),
    ("book_strategy_fk", [], "INSERT INTO book_versions(strategy_id, book_id, updated_us) VALUES ('nope', 'b', 1)"),
    # targets
    (
        "target_id_zero",
        [],
        _TGT + f"('s1', 'b2', 1, 0, 'FULL', '{{}}', '{H}', 'X', 1, 1, 1000, 5, 'DONE', '{{}}', 1, 1)",
    ),
    (
        "target_ttl_short",
        [],
        _TGT + f"('s1', 'b2', 1, 1, 'FULL', '{{}}', '{H}', 'X', 1, 1, 999, 5, 'DONE', '{{}}', 1, 1)",
    ),
    (
        "target_no_deadline",
        [],
        _TGT + f"('s1', 'b2', 1, 1, 'FULL', '{{}}', '{H}', 'X', 1, 1, 1000, NULL, 'DONE', '{{}}', 1, 1)",
    ),
    (
        "target_mode",
        [],
        _TGT + f"('s1', 'b2', 1, 1, 'PARTIAL', '{{}}', '{H}', 'X', 1, 1, 1000, 5, 'DONE', '{{}}', 1, 1)",
    ),
    (
        "target_no_resolved",
        [],
        _TGT + f"('s1', 'b2', 1, 1, 'FULL', '{{}}', '{H}', NULL, 1, 1, 1000, 5, 'DONE', '{{}}', 1, 1)",
    ),
    (
        "target_two_active",
        [],
        _TGT + f"('s1', 'b1', 1, 2, 'FULL', '{{}}', '{H}', 'X', 1, 1, 1000, 5, 'WORKING', '{{}}', 1, 1)",
    ),
    (
        "target_state",
        [],
        _TGT + f"('s1', 'b2', 1, 1, 'FULL', '{{}}', '{H}', 'X', 1, 1, 1000, 5, 'PENDING', '{{}}', 1, 1)",
    ),
    # actors / cid
    ("actor_no_zero", [], "INSERT INTO actor_registry VALUES ('A2', 0)"),
    ("actor_no_reused", [], "INSERT INTO actor_registry VALUES ('A2', 1)"),
    ("cid_account_fk", [], f"INSERT INTO cid_counters VALUES ({DOM}, 'A9', 0)"),
    ("cid_negative", [], "UPDATE cid_counters SET last_seq = -1"),
    # reservations
    ("res_cash_negative", [], _RES + "('A1', 'STOCK', 's1', 'b1', 'BUY', 'FRESH', 'HELD', 1, 1, -1, NULL)"),
    ("res_account_type", [], _RES + "('A1', 'FUTURES', 's1', 'b1', 'BUY', 'FRESH', 'HELD', 1, 1, 0, NULL)"),
    ("res_freshness", [], _RES + "('A1', 'STOCK', 's1', 'b1', 'BUY', 'STALE', 'HELD', 1, 1, 0, NULL)"),
    ("res_state", [], _RES + "('A1', 'STOCK', 's1', 'b1', 'BUY', 'FRESH', 'LOCKED', 1, 1, 0, NULL)"),
    ("res_debt_kind", [], _RES + "('A1', 'CREDIT', 's1', 'b1', 'BUY', 'FRESH', 'HELD', 1, 1, 0, 'XYZ')"),
    # parent / outbound
    ("parent_qty_zero", [], "UPDATE parent_orders SET total_qty = 0"),
    ("parent_state", [], "UPDATE parent_orders SET state = 'PAUSED'"),
    ("outbound_cid_dup", [], _out(2, "c1", "1, 'PREPARED', 1, 1, NULL")),
    ("outbound_slice_dup", [], _out(1, "c2", "1, 'PREPARED', 1, 1, NULL")),
    ("outbound_dispatch_state", [], _out(2, "c2", "1, 'SENT', 1, 1, NULL")),
    ("outbound_reservation_fk", [], _out(2, "c2", "99, 'PREPARED', 1, 1, NULL")),
    ("outbound_slice_zero", [], _out(0, "c2", "1, 'PREPARED', 1, 1, NULL")),
    ("outbound_state_source", [], _out(2, "c2", "1, 'PREPARED', 1, 1, 'GUESS'")),
    ("outbound_parent_fk", [], "UPDATE outbound_orders SET parent_id = 'nope'"),
    ("outbound_is_closed", [], "UPDATE outbound_orders SET is_closed = 2"),
    (
        "outbound_gw_uid_epoch_dup",
        [
            _out(2, "c2", "1, 'ACKED', 1, 1, NULL"),
            "UPDATE outbound_orders SET epoch = 'e', gateway_order_uid = 'u1'",
        ],
        "SELECT 1",
    ),
    # interlock / allocations
    ("lock_side", [], "INSERT INTO symbol_direction_locks VALUES ('E', 'X', 'HOLD', 'A1', 1, 1)"),
    ("lock_order_fk", [], "INSERT INTO symbol_direction_locks VALUES ('E', 'X', 'BUY', 'A1', 99, 1)"),
    (
        "lock_order_unique",
        ["INSERT INTO symbol_direction_locks VALUES ('E', 'X', 'BUY', 'A1', 1, 1)"],
        "INSERT INTO symbol_direction_locks VALUES ('E', 'Y', 'BUY', 'A1', 1, 1)",
    ),
    (
        "alloc_over_max",
        [],
        "INSERT INTO slice_allocations(local_order_id, strategy_id, book_id, generation, target_id,"
        " priority_rank, max_qty, allocated_qty) VALUES (1, 's1', 'b1', 1, 1, 1, 10, 11)",
    ),
    (
        "alloc_target_fk",
        [],
        "INSERT INTO slice_allocations(local_order_id, strategy_id, book_id, generation, target_id,"
        " priority_rank, max_qty) VALUES (1, 's1', 'b1', 1, 7, 1, 10)",
    ),
    # cancels
    ("cancel_tier", [], "UPDATE outbound_cancels SET priority_tier = 4"),
    ("cancel_attempt_zero", [], "UPDATE outbound_cancels SET attempt_no = 0"),
    (
        "cancel_two_active",
        [],
        "INSERT INTO outbound_cancels(local_order_id, broker_id, gateway_id, exec_identity,"
        " account_id, cancel_key, attempt_no, priority_tier, state, created_us, updated_us) VALUES (1, 'SB', 'GW',"
        " 'qpx-t', 'A1', 'c:c1:2', 2, 1, 'SENT', 1, 1)",
    ),
    (
        "cancel_key_dup",
        ["UPDATE outbound_cancels SET state = 'DONE'"],
        "INSERT INTO outbound_cancels(local_order_id,"
        " broker_id, gateway_id, exec_identity, account_id, cancel_key, attempt_no, priority_tier, state, created_us,"
        " updated_us) VALUES (1, 'SB', 'GW', 'qpx-t', 'A1', 'c:c1', 2, 1, 'QUEUED', 1, 1)",
    ),
    (
        "pending_cancel_accepted",
        [],
        f"INSERT INTO pending_cancel_results VALUES ({DOM}, 'A1', 0, 1, NULL, NULL, 2, 'DONE', NULL, 1)",
    ),
    # streams
    ("wm_verified_by", [], "UPDATE stream_watermarks SET verified_by = 'GUESS'"),
    ("wm_observe_all", [], "UPDATE stream_watermarks SET observe_all = 2"),
    ("wm_negative_seq", [], "UPDATE stream_watermarks SET verified_seq = -1"),
    ("replay_trusted", [], f"INSERT INTO replay_done_marks VALUES ({DOM}, 'A1', 0, '1:x', NULL, 0, 0, 2, 1)"),
    (
        "replay_pk_dup",
        [f"INSERT INTO replay_done_marks VALUES ({DOM}, 'A1', 0, '1:x', NULL, 0, 0, 1, 1)"],
        f"INSERT INTO replay_done_marks VALUES ({DOM}, 'A1', 0, '1:x', NULL, 0, 5, 1, 1)",
    ),
    (
        "inbox_fact_type",
        [],
        "INSERT INTO event_inbox VALUES ('SB', 'GW', 'qpx-t', 'A1', 0, 2, NULL, '1:x', NULL,"
        " 'Heartbeat', NULL, NULL, NULL, NULL, 1, '{}', 1)",
    ),
    (
        "inbox_pk_dup",
        [],
        "INSERT INTO event_inbox VALUES ('SB', 'GW', 'qpx-t', 'A1', 0, 1, NULL, '1:x', NULL,"
        " 'TradeFact', NULL, NULL, NULL, NULL, 1, '{}', 1)",
    ),
    (
        "trade_natural_dup",
        [],
        "INSERT INTO applied_trades(broker_id, gateway_id, exec_identity, segment, account_id,"
        " trading_day, exchange, broker_trade_id, broker_order_id, symbol, price_e4, qty, amount_e4, bucket,"
        " alloc_json, applied_us) VALUES ('SB', 'GW', 'qpx-t', 1, 'A1', 'd', 'SH', 't1', 'o1', 'X', 2, 2, 2,"
        " 'UNALLOCATED', '{}', 2)",
    ),
    ("trade_bucket", [], "UPDATE applied_trades SET bucket = 'ELSEWHERE'"),
    # barriers / baselines
    (
        "barrier_account_with_symbol",
        [],
        _BAR + "('SB', 'GW', 'qpx-t', 'A1', 'ACCOUNT', 'X', 'manual', NULL, 'OPEN', 1, 1)",
    ),
    (
        "barrier_symbol_without_symbol",
        [],
        _BAR + "('SB', 'GW', 'qpx-t', 'A1', 'SYMBOL', NULL, 'manual', NULL, 'OPEN', 1, 1)",
    ),
    (
        "barrier_resync_no_next_seq",
        [],
        _BAR + "('SB', 'GW', 'qpx-t', 'A1', 'ACCOUNT', NULL, 'SERVER_RESYNC', NULL, 'OPEN', 1, 1)",
    ),
    (
        "barrier_visibility_no_next_seq",
        [],
        _BAR + "('SB', 'GW', 'qpx-t', 'A1', 'ACCOUNT', NULL, 'VISIBILITY_CHANGED', NULL, 'OPEN', 1, 1)",
    ),
    ("barrier_reason", [], _BAR + "('SB', 'GW', 'qpx-t', 'A1', 'ACCOUNT', NULL, 'whatever', NULL, 'OPEN', 1, 1)"),
    ("barrier_state", [], "UPDATE resync_barriers SET state = 'CLOSED'"),
    ("barrier_state_ver_zero", [], "UPDATE resync_barriers SET state_ver = 0"),
    (
        "baseline_scope_fk_mismatch",
        [],
        _MB + "('mb1', 1, 'SB', 'GW', 'qpx-t', 'A1', 'SYMBOL', 'X', 0, 1, 1, NULL, 'h', 'r', 'op', 1)",
    ),
    (
        "baseline_account_fk_mismatch",
        [],
        _MB + "('mb1', 1, 'SB', 'GW', 'qpx-t', 'A2', 'ACCOUNT', NULL, 0, 1, 1, 1, 'h', 'r', 'op', 1)",
    ),
    (
        "baseline_covered_below_pe",
        [],
        _MB + "('mb1', 1, 'SB', 'GW', 'qpx-t', 'A1', 'ACCOUNT', NULL, 0, 1, 5, 4, 'h', 'r', 'op', 1)",
    ),
    (
        "baseline_account_no_covered",
        [],
        _MB + "('mb1', 1, 'SB', 'GW', 'qpx-t', 'A1', 'ACCOUNT', NULL, 0, 1, 5, NULL, 'h', 'r', 'op', 1)",
    ),
    (
        "baseline_symbol_with_covered",
        [_BAR + "('SB', 'GW', 'qpx-t', 'A1', 'SYMBOL', 'X', 'manual', NULL, 'OPEN', 1, 1)"],
        _MB + "('mb1', 2, 'SB', 'GW', 'qpx-t', 'A1', 'SYMBOL', 'X', 0, 1, 1, 1, 'h', 'r', 'op', 1)",
    ),
    # ledger tables
    (
        "anomaly_kind",
        [],
        "INSERT INTO external_anomaly_audit(account_id, trading_day, kind, detail_json, detected_us)"
        " VALUES ('A1', 'd', 'WEIRD', '{}', 1)",
    ),
    (
        "opening_debt_kind",
        [],
        "INSERT INTO ledger_opening_baselines(trading_day, account_id, bucket_type, debt_kind,"
        " approved_by, approved_us) VALUES ('d', 'A1', 'BOOK', 'LOAN', 'op', 1)",
    ),
    (
        "opening_bucket",
        [],
        "INSERT INTO ledger_opening_baselines(trading_day, account_id, bucket_type, approved_by,"
        " approved_us) VALUES ('d', 'A1', 'OTHER', 'op', 1)",
    ),
    (
        "fee_kind",
        [],
        "INSERT INTO fee_settlement_entries(trading_day, account_id, strategy_id, book_id, kind,"
        " amount_e4, recorded_by, recorded_us) VALUES ('d', 'A1', 's1', 'b1', 'GUESS', 1, 'op', 1)",
    ),
    (
        "fee_trade_fk",
        [],
        "INSERT INTO fee_settlement_entries(trading_day, account_id, strategy_id, book_id,"
        " trade_ref_id, kind, amount_e4, recorded_by, recorded_us) VALUES ('d', 'A1', 's1', 'b1', 99, 'MANUAL_ADJ', 1,"
        " 'op', 1)",
    ),
    (
        "credit_contract_kind",
        [],
        "INSERT INTO book_ledger_credit_contracts(account_id, strategy_id, book_id,"
        " compact_id, debt_kind, symbol, updated_us) VALUES ('A1', 's1', 'b1', 'k', 'BOND', 'X', 1)",
    ),
    (
        "unalloc_debt_kind",
        [],
        "INSERT INTO unallocated_credit_debts(account_id, compact_id, debt_kind, symbol,"
        " updated_us) VALUES ('A1', 'k', 'BOND', 'X', 1)",
    ),
    # audit_log
    ("audit_request_key_dup", [], f"{_AUD}('k1', 'b', 'GLOBAL', '{{}}', '{H}', 'u', 'OK', '{{}}', 2)"),
    ("audit_digest_len", [], f"{_AUD}('k3', 'b', 'GLOBAL', '{{}}', 'short', 'u', 'OK', '{{}}', 2)"),
    ("audit_no_update", [], "UPDATE audit_log SET result_code = 'TAMPERED'"),
    ("audit_no_delete", [], "DELETE FROM audit_log"),
    # pauses
    ("pause_global_key", [_K2], _PZ + "('pz2', 'GLOBAL', 'ALL', 'EMERGENCY', 'ACTIVE', 'r', 2, 1, NULL)"),
    ("pause_account_key_colon", [], _PZ + "('pz2', 'ACCOUNT', 'ACCOUNT:a:b', 'MANUAL', 'ACTIVE', 'r', 1, 1, NULL)"),
    ("pause_account_key_empty", [], _PZ + "('pz2', 'ACCOUNT', 'ACCOUNT:', 'MANUAL', 'ACTIVE', 'r', 1, 1, NULL)"),
    ("pause_strategy_key", [], _PZ + "('pz2', 'STRATEGY', 'STRAT:s1', 'MANUAL', 'ACTIVE', 'r', 1, 1, NULL)"),
    ("pause_book_key_missing_book", [], _PZ + "('pz2', 'BOOK', 'BOOK:s1', 'MANUAL', 'ACTIVE', 'r', 1, 1, NULL)"),
    ("pause_book_key_extra", [], _PZ + "('pz2', 'BOOK', 'BOOK:s1:b1:x', 'MANUAL', 'ACTIVE', 'r', 1, 1, NULL)"),
    ("pause_scope_type", [], _PZ + "('pz2', 'SYMBOL', 'SYMBOL:x', 'MANUAL', 'ACTIVE', 'r', 1, 1, NULL)"),
    ("pause_kind", [], _PZ + "('pz2', 'ACCOUNT', 'ACCOUNT:a', 'SOFT', 'ACTIVE', 'r', 1, 1, NULL)"),
    ("pause_dup_active", [], _PZ + "('pz2', 'GLOBAL', 'GLOBAL', 'MANUAL', 'ACTIVE', 'r2', 1, 2, NULL)"),
    ("pause_blank_reason", [], _PZ + "('pz2', 'ACCOUNT', 'ACCOUNT:a', 'MANUAL', 'ACTIVE', '   ', 1, 1, NULL)"),
    ("pause_audit_fk", [], _PZ + "('pz2', 'ACCOUNT', 'ACCOUNT:a', 'MANUAL', 'ACTIVE', 'r', 99, 1, NULL)"),
    ("pause_released_needs_ts", [], _PZ + "('pz2', 'ACCOUNT', 'ACCOUNT:a', 'MANUAL', 'RELEASED', 'r', 1, 1, NULL)"),
    ("pause_active_with_ts", [], _PZ + "('pz2', 'ACCOUNT', 'ACCOUNT:a', 'MANUAL', 'ACTIVE', 'r', 1, 1, 5)"),
    (
        "pause_released_terminal",
        ["UPDATE pauses SET state = 'RELEASED', pause_ver = 2, released_us = 2"],
        "UPDATE pauses SET pause_ver = 3, reason = 'again'",
    ),
    ("pause_immutable_kind", [], "UPDATE pauses SET kind = 'EMERGENCY', pause_ver = 2"),
    ("pause_immutable_scope", [], "UPDATE pauses SET scope_key = 'GLOBAL2', pause_ver = 2"),
    ("pause_immutable_audit", [_K2], "UPDATE pauses SET created_audit_id = 2, pause_ver = 2"),
    ("pause_ver_must_increase", [], "UPDATE pauses SET verify_audit_id = 1"),
    ("pause_ver_decrease", [], "UPDATE pauses SET pause_ver = 0"),
    # long operations
    (
        "longop_one_active_per_strategy",
        [_K2],
        _LOP + "('op2', 'k2', 'strat_stop', 's1', 'STRATEGY:s1', 1, 'FENCE', 'RUNNING', 2, 1, 1, NULL)",
    ),
    (
        "longop_one_active_shutdown",
        [
            _K2,
            f"{_AUD}('k3', 'a', 'GLOBAL', '{{}}', '{H}', 'u', 'OK', '{{}}', 1)",
            _LOP + "('op2', 'k2', 'shutdown', NULL, 'GLOBAL', 1, 'CANCELLING', 'ACCEPTED', 2, 1, 1, NULL)",
        ],
        _LOP + "('op3', 'k3', 'shutdown', NULL, 'GLOBAL', 1, 'CANCELLING', 'RUNNING', 3, 1, 1, NULL)",
    ),
    ("longop_terminal_needs_finished", [], "UPDATE long_operations SET state = 'SUCCEEDED'"),
    ("longop_active_with_finished", [], "UPDATE long_operations SET finished_us = 5"),
    ("longop_finished_before_created", [], "UPDATE long_operations SET state = 'FAILED', finished_us = 0"),
    (
        "longop_request_key_fk",
        [],
        _LOP + "('op2', 'missing', 'shutdown', NULL, 'GLOBAL', 1, 'C', 'ACCEPTED', 1, 1, 1, NULL)",
    ),
    (
        "longop_request_key_unique",
        [],
        _LOP + "('op2', 'k1', 'shutdown', NULL, 'GLOBAL', 1, 'C', 'ACCEPTED', 1, 1, 1, NULL)",
    ),
    (
        "longop_boot_seq_zero",
        [_K2],
        _LOP + "('op2', 'k2', 'shutdown', NULL, 'GLOBAL', 0, 'C', 'ACCEPTED', 2, 1, 1, NULL)",
    ),
    ("longop_state", [_K2], _LOP + "('op2', 'k2', 'shutdown', NULL, 'GLOBAL', 1, 'C', 'PAUSED', 2, 1, 1, NULL)"),
    (
        "longop_strategy_fk",
        [_K2],
        _LOP + "('op2', 'k2', 'strat_stop', 'nope', 'STRATEGY:nope', 1, 'C', 'ACCEPTED', 2, 1, 1, NULL)",
    ),
]


def _seed(conn: sqlite3.Connection, extra: list[str]) -> None:
    for sql in SEED + extra:
        conn.execute(sql)


def test_seed_is_valid(raw_conn: sqlite3.Connection) -> None:
    _seed(raw_conn, [])
    assert raw_conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_case_inventory_is_large_and_unique() -> None:
    names = [c[0] for c in CASES]
    assert len(names) == len(set(names))
    assert len(names) >= 38


@pytest.mark.parametrize(("name", "setup", "bad"), CASES, ids=[c[0] for c in CASES])
def test_constraint_rejects(raw_conn: sqlite3.Connection, name: str, setup: list[str], bad: str) -> None:
    if name == "outbound_gw_uid_epoch_dup":
        _seed(raw_conn, setup[:1])
        raw_conn.execute("UPDATE outbound_orders SET epoch = 'e', gateway_order_uid = 'u1' WHERE local_order_id = 1")
        with pytest.raises(sqlite3.IntegrityError):
            raw_conn.execute(
                "UPDATE outbound_orders SET epoch = 'e', gateway_order_uid = 'u1' WHERE local_order_id = 2"
            )
        return
    _seed(raw_conn, setup)
    with pytest.raises(sqlite3.IntegrityError) as info:
        raw_conn.execute(bad)
    is_fk = "FOREIGN KEY" in str(info.value)
    assert is_fk == ("fk" in name or "mismatch" in name), str(info.value)


def test_rejected_target_may_omit_execution_fields(raw_conn: sqlite3.Connection) -> None:
    _seed(raw_conn, [])
    raw_conn.execute(
        _TGT + f"('s1', 'b2', 1, 1, 'GARBAGE', '{{}}', '{H}', NULL, 1, 1, 5, NULL, 'REJECTED', '{{}}', 1, 1)"
    )


def test_pause_trigger_accepts_valid_scopes_and_increasing_version(raw_conn: sqlite3.Connection) -> None:
    _seed(raw_conn, [])
    raw_conn.execute(_PZ + "('pa', 'ACCOUNT', 'ACCOUNT:A1', 'MANUAL', 'ACTIVE', 'r', 1, 1, NULL)")
    raw_conn.execute(_PZ + "('ps', 'STRATEGY', 'STRATEGY:s1', 'MANUAL', 'ACTIVE', 'r', 1, 1, NULL)")
    raw_conn.execute(_PZ + "('pb', 'BOOK', 'BOOK:s1:b1', 'MANUAL', 'ACTIVE', 'r', 1, 1, NULL)")
    raw_conn.execute("UPDATE pauses SET pause_ver = 2, state = 'RELEASED', released_us = 3 WHERE pause_id = 'pa'")
    raw_conn.execute(_PZ + "('pa2', 'ACCOUNT', 'ACCOUNT:A1', 'MANUAL', 'ACTIVE', 'r', 1, 4, NULL)")


def test_terminal_long_op_frees_strategy_slot(raw_conn: sqlite3.Connection) -> None:
    _seed(raw_conn, [_K2])
    raw_conn.execute("UPDATE long_operations SET state = 'SUCCEEDED', finished_us = 2")
    raw_conn.execute(_LOP + "('op2', 'k2', 'strat_stop', 's1', 'STRATEGY:s1', 1, 'FENCE', 'RUNNING', 2, 1, 1, NULL)")
