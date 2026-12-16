"""Registry of the GET-able qp-ctl read views and the canonical viewKey syntax.

viewKey = ``name`` or ``name?k1=v1&k2=v2``: parameter names ascending, default values omitted, values percent-encoded
except RFC 3986 unreserved characters (upper-case hex, ``%20`` for space, never ``+``). Requests are compared byte
for byte against the canonical form, so front end and back end can never drift silently.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, Literal
from urllib.parse import quote

import msgspec

from qp_contracts.ctl.actions import ACTIONS, CtlTopic

Priority = Literal["P0", "P1", "P2"]

_UNRESERVED: Final[str] = "-._~"
_CURSOR_PARAMS: Final[frozenset[str]] = frozenset({"before", "after"})


@dataclass(frozen=True, slots=True)
class ViewSpec:
    name: str
    params_type: type[msgspec.Struct]
    result_type: type[msgspec.Struct]
    topics: frozenset[CtlTopic]
    timer_s: float | None
    priority: Priority
    subscribable: bool = True

    def __post_init__(self) -> None:
        if self.subscribable and not self.topics and self.timer_s is None:
            raise ValueError(f"subscribable view {self.name} needs topics or a timer")


def _spec(
    name: str,
    topics: tuple[CtlTopic, ...] = (),
    *,
    timer_s: float | None = None,
    priority: Priority = "P2",
    subscribable: bool = True,
) -> ViewSpec:
    act = ACTIONS[name]
    return ViewSpec(name, act.params_type, act.result_type, frozenset(topics), timer_s, priority, subscribable)


VIEWS: Final = MappingProxyType(
    {
        v.name: v
        for v in (
            _spec("runtime_info", ("lifecycle_changed", "module_changed"), timer_s=2.0, priority="P0"),
            _spec(
                "account_gates",
                ("gate_changed", "barrier_updated", "unknown_detected", "pause_changed"),
                timer_s=2.0,
                priority="P1",
            ),
            _spec("book_ledger", ("ledger_changed",)),
            _spec("open_intents", ("ledger_changed", "unknown_detected", "gate_changed"), timer_s=2.0),
            _spec("barriers", ("barrier_updated",), priority="P1"),
            _spec("baselines", ("barrier_updated", "anomaly_logged")),
            _spec("ledger_detail", ("ledger_changed",)),
            _spec("risk_and_queues", ("pause_changed", "gate_changed"), timer_s=2.0, priority="P1"),
            _spec("strategy_sessions", ("strategy_changed",), timer_s=2.0, priority="P1"),
            _spec("strategy_catalog", ("strategy_changed",)),
            _spec("strategy_generations", subscribable=False),
            _spec("config_blob", subscribable=False),
            _spec("platform_config", timer_s=60.0),
            _spec("target_detail", ("strategy_changed", "ledger_changed"), timer_s=2.0),
            _spec("activity", ("ledger_changed", "strategy_changed")),
            _spec("audit_tail", ("audit_appended",)),
            _spec("data_subscribers", ("module_changed",), timer_s=2.0),
            _spec("operation", ("operation_changed",), priority="P1"),
            _spec("operations", ("operation_changed",), priority="P1"),
            _spec("env_refs", ("strategy_changed",)),
            _spec(
                "resume_preview",
                (
                    "pause_changed",
                    "gate_changed",
                    "barrier_updated",
                    "unknown_detected",
                    "strategy_changed",
                    "lifecycle_changed",
                ),
                timer_s=2.0,
                priority="P1",
            ),
        )
    }
)


class BadKey(ValueError):
    """The request is not a canonical viewKey (HTTP 400 E_BAD_KEY)."""


def _enc(value: str) -> str:
    return quote(value, safe=_UNRESERVED)


def _value_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value
    raise BadKey(f"unsupported parameter value type {type(value).__name__}")


def _field_types(params_type: type[msgspec.Struct]) -> dict[str, Any]:
    info = msgspec.inspect.type_info(params_type)
    assert isinstance(info, msgspec.inspect.StructType)  # noqa: S101 - params types are Structs by construction
    return {f.encode_name: f for f in info.fields}


def canonical_key(name: str, params: msgspec.Struct) -> str:
    spec = VIEWS[name]
    parts: list[str] = []
    for fname, field in sorted(_field_types(spec.params_type).items()):
        value = getattr(params, fname)
        if not field.required and value == field.default:
            continue
        if value is None:
            continue
        parts.append(f"{_enc(fname)}={_enc(_value_text(value))}")
    return name if not parts else f"{name}?{'&'.join(parts)}"


def _decode_component(raw: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == "%":
            hexpart = raw[i + 1 : i + 3]
            if len(hexpart) != 2 or any(c not in "0123456789ABCDEF" for c in hexpart):
                raise BadKey("percent escapes must use two upper-case hex digits")
            out.append(chr(int(hexpart, 16)))
            i += 3
            continue
        if not (ch.isascii() and (ch.isalnum() or ch in _UNRESERVED)):
            raise BadKey(f"character {ch!r} must be percent-encoded")
        out.append(ch)
        i += 1
    text = "".join(out)
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError) as exc:
        raise BadKey("invalid UTF-8 in escape sequence") from exc


def _coerce(field: Any, text: str) -> Any:
    t = field.type
    kinds = t.types if isinstance(t, msgspec.inspect.UnionType) else (t,)
    if any(isinstance(k, msgspec.inspect.BoolType) for k in kinds):
        if text not in ("true", "false"):
            raise BadKey(f"{field.encode_name} must be true or false")
        return text == "true"
    if any(isinstance(k, msgspec.inspect.IntType) for k in kinds) and not any(
        isinstance(k, msgspec.inspect.StrType | msgspec.inspect.LiteralType) for k in kinds
    ):
        if not text or not (text.isdigit() or (text[0] == "-" and text[1:].isdigit())):
            raise BadKey(f"{field.encode_name} must be a decimal integer")
        return int(text)
    return text


# audit_tail scopes longer than this need the long_scope capability.
SHORT_SCOPE_MAX: Final = 64


@dataclass(frozen=True, slots=True)
class ParsedKey:
    spec: ViewSpec
    params: msgspec.Struct
    key: str

    @property
    def is_cursor_page(self) -> bool:
        return any(getattr(self.params, n, None) is not None for n in _CURSOR_PARAMS)

    @property
    def subscribable(self) -> bool:
        return self.spec.subscribable and not self.is_cursor_page

    @property
    def required_capability(self) -> str | None:
        """Capability the qp-exec must have negotiated before this read may be forwarded."""
        if self.spec.name == "resume_preview":
            return "resume_preview"
        scope = getattr(self.params, "scope", None)
        if self.spec.name == "audit_tail" and isinstance(scope, str) and len(scope) > SHORT_SCOPE_MAX:
            return "long_scope"
        return None


def parse_view_key(name: str, raw_query: str) -> ParsedKey:
    """Parse and validate `name` + raw query string; raise BadKey unless it is exactly the canonical form."""
    spec = VIEWS.get(name)
    if spec is None:
        raise KeyError(name)
    fields = _field_types(spec.params_type)
    values: dict[str, Any] = {}
    if raw_query:
        for pair in raw_query.split("&"):
            if "=" not in pair:
                raise BadKey("every parameter needs a value")
            rk, rv = pair.split("=", 1)
            k = _decode_component(rk)
            if k in values:
                raise BadKey(f"duplicate parameter {k}")
            if k not in fields:
                raise BadKey(f"unknown parameter {k}")
            values[k] = _coerce(fields[k], _decode_component(rv))
    try:
        params = msgspec.convert(values, spec.params_type, strict=True)
    except msgspec.ValidationError as exc:
        raise BadKey(str(exc)) from exc
    key = canonical_key(name, params)
    raw_key = name if not raw_query else f"{name}?{raw_query}"
    if raw_key != key:
        raise BadKey(f"non-canonical key; expected {key}")
    return ParsedKey(spec, params, key)


def parse_full_key(key: str) -> ParsedKey:
    name, _, query = key.partition("?")
    return parse_view_key(name, query)
