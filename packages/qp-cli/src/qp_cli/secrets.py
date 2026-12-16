"""Sectioned `secrets.toml` loader and `SecretResolver` (doc/01 §6.1).

One file outside the repository, `<qp_home>/secrets.toml`, holds broker passwords and data-source tokens in
per-process sections:

    [exec]   # decrypted only by qp-exec
    qpx_password_dpapi = "<base64(CryptProtectData(utf8, entropy='qp/exec/qpx'))>"
    [data]   # decrypted only by qp-data
    tickflow_token_dpapi = "<base64(CryptProtectData(utf8, entropy='qp/data/tickflow'))>"

Configuration files only carry `secret://<section>/<name>` references. A resolver is bound to the sections
its process may read; every other section is dropped unparsed (never base64-decoded, never decrypted).

Backends:
- Windows: `<name>_dpapi` values are current-user DPAPI blobs (entropy `qp/<section>/<first name token>`).
  Plaintext values are refused on Windows; a failed decryption is a boot refusal, never a plaintext fallback.
- POSIX: plaintext `<name>` values are accepted only from a regular file owned by the current user with no
  group/other permission bits (0400 or 0600). DPAPI values are refused (no backend).

Hygiene: secret material is never placed in exceptions, `repr`, logs, argv, environment or IPC. Errors name
only the section/key.
"""

from __future__ import annotations

import base64
import binascii
import ctypes
import os
import re
import stat
import sys
import tomllib
from collections.abc import Callable, Iterable, Mapping
from ctypes import wintypes
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, Protocol, TypeVar

from qp_cli.procs import bind_signatures

if TYPE_CHECKING:
    from typing_extensions import override
else:
    _F = TypeVar("_F")

    def override(fn: _F) -> _F:
        return fn

SECTIONS: frozenset[str] = frozenset({"exec", "data"})
DPAPI_SUFFIX = "_dpapi"
SECRET_REF_RE = re.compile(r"^secret://(?P<section>[a-z][a-z0-9_]{0,31})/(?P<name>[a-z][a-z0-9_]{0,63})$")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
MAX_SECRETS_FILE_BYTES = 256 * 1024


class SecretError(Exception):
    """Secret loading/resolution failure; `str()` never contains secret material."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class SecretValue:
    """Opaque holder: masked in `repr`/`str`/formatting, unpicklable; `reveal()` is the only accessor."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    @override
    def __repr__(self) -> str:
        return "SecretValue(***)"

    @override
    def __str__(self) -> str:
        return "SecretValue(***)"

    @override
    def __format__(self, spec: str) -> str:
        return "***"

    @override
    def __reduce__(self) -> NoReturn:
        raise TypeError("SecretValue cannot be pickled")

    @override
    def __eq__(self, other: object) -> bool:
        return isinstance(other, SecretValue) and other._value == self._value

    @override
    def __hash__(self) -> int:
        return hash(("SecretValue", len(self._value)))


class SecretResolver(Protocol):
    def resolve(self, ref: str) -> SecretValue: ...


class Decryptor(Protocol):
    def unprotect(self, blob: bytes, entropy: bytes) -> bytes: ...


def is_secret_ref(value: object) -> bool:
    return isinstance(value, str) and SECRET_REF_RE.match(value) is not None


def parse_secret_ref(ref: str) -> tuple[str, str]:
    m = SECRET_REF_RE.match(ref)
    if m is None:
        raise SecretError("E_SECRET_REF", "malformed secret reference (expected secret://<section>/<name>)")
    return m.group("section"), m.group("name")


def dpapi_entropy(section: str, name: str) -> bytes:
    """`qp/<section>/<first '_' token of name>` (e.g. exec/qpx_password -> b'qp/exec/qpx')."""
    return f"qp/{section}/{name.split('_', 1)[0]}".encode("ascii")


def check_posix_permissions(path: Path) -> None:
    """Regular file, owned by the current user, no group/other bits (0400/0600)."""
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise SecretError("E_SECRET_FILE", f"cannot stat {path.name}: {type(exc).__name__}") from None
    if not stat.S_ISREG(st.st_mode):
        raise SecretError("E_SECRET_FILE", f"{path.name} must be a regular file (no symlinks)")
    getuid = getattr(os, "getuid", None)
    if getuid is not None and st.st_uid != getuid():
        raise SecretError("E_SECRET_PERMS", f"{path.name} must be owned by the current user")
    if st.st_mode & 0o077:
        raise SecretError("E_SECRET_PERMS", f"{path.name} must not be group/other accessible (chmod 0400)")


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def dpapi_signatures() -> dict[str, dict[str, tuple[tuple[Any, ...], Any]]]:
    """Exact DPAPI prototypes per DLL: ctypes defaults to 32-bit `int`, truncating 64-bit pointers/HLOCALs."""
    pblob = ctypes.POINTER(_DataBlob)
    protect = ((pblob, wintypes.LPCWSTR, pblob, wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, pblob), wintypes.BOOL)
    unprotect = (
        (pblob, ctypes.POINTER(wintypes.LPWSTR), pblob, wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, pblob),
        wintypes.BOOL,
    )
    return {
        "crypt32": {"CryptProtectData": protect, "CryptUnprotectData": unprotect},
        "kernel32": {"LocalFree": ((wintypes.HLOCAL,), wintypes.HLOCAL)},
    }


if sys.platform == "win32":
    _sigs = dpapi_signatures()
    _crypt32 = bind_signatures(ctypes.WinDLL("crypt32", use_last_error=True), _sigs["crypt32"])
    _kernel32 = bind_signatures(ctypes.WinDLL("kernel32", use_last_error=True), _sigs["kernel32"])
    _CRYPTPROTECT_UI_FORBIDDEN = 0x1

    def _blob(data: bytes) -> tuple[_DataBlob, ctypes.Array[ctypes.c_char]]:
        buf = ctypes.create_string_buffer(data, len(data))
        return _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    def _take(out: _DataBlob) -> bytes:
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(out.pbData)

    class DpapiDecryptor:
        """Classic current-user DPAPI (`CryptUnprotectData`)."""

        def unprotect(self, blob: bytes, entropy: bytes) -> bytes:
            data_in, _keep1 = _blob(blob)
            ent, _keep2 = _blob(entropy)
            out = _DataBlob()
            ok = _crypt32.CryptUnprotectData(
                ctypes.byref(data_in), None, ctypes.byref(ent), None, None, _CRYPTPROTECT_UI_FORBIDDEN,
                ctypes.byref(out),
            )
            if not ok:
                raise SecretError("E_SECRET_DECRYPT", f"CryptUnprotectData failed (winerror {ctypes.get_last_error()})")
            return _take(out)

        def protect(self, plain: bytes, entropy: bytes) -> bytes:
            data_in, _keep1 = _blob(plain)
            ent, _keep2 = _blob(entropy)
            out = _DataBlob()
            ok = _crypt32.CryptProtectData(
                ctypes.byref(data_in), None, ctypes.byref(ent), None, None, _CRYPTPROTECT_UI_FORBIDDEN,
                ctypes.byref(out),
            )
            if not ok:
                raise SecretError("E_SECRET_ENCRYPT", f"CryptProtectData failed (winerror {ctypes.get_last_error()})")
            return _take(out)

    def default_decryptor() -> Decryptor | None:
        return DpapiDecryptor()

else:

    def default_decryptor() -> Decryptor | None:
        return None


class SectionedSecrets:
    """`SecretResolver` over one `secrets.toml`, decrypting only `sections` (eagerly, fail-closed)."""

    def __init__(
        self,
        path: Path,
        *,
        sections: Iterable[str],
        decryptor: Decryptor | None = None,
        platform: str = sys.platform,
        check_permissions: Callable[[Path], None] | None = None,
    ) -> None:
        allowed = frozenset(sections)
        unknown = allowed - SECTIONS
        if not allowed or unknown:
            raise SecretError("E_SECRET_SECTION", f"invalid section set {sorted(allowed)}")
        self._path = path
        self._sections = allowed
        self._windows = platform == "win32"
        self._decryptor = decryptor if decryptor is not None else default_decryptor()
        checker = check_permissions if check_permissions is not None else check_posix_permissions
        if not self._windows:
            checker(path)
        self._values: dict[tuple[str, str], SecretValue] = {}
        self._load()

    @property
    def sections(self) -> frozenset[str]:
        return self._sections

    def _read(self) -> Mapping[str, object]:
        try:
            raw = self._path.read_bytes()
        except OSError as exc:
            raise SecretError("E_SECRET_FILE", f"cannot read {self._path.name}: {type(exc).__name__}") from None
        if len(raw) > MAX_SECRETS_FILE_BYTES:
            raise SecretError("E_SECRET_FILE", f"{self._path.name} exceeds {MAX_SECRETS_FILE_BYTES} bytes")
        try:
            return tomllib.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError):
            # Parser messages can quote file content; never surface them.
            raise SecretError("E_SECRET_FILE", f"{self._path.name} is not valid UTF-8 TOML") from None

    def _load(self) -> None:
        doc = self._read()
        for section in sorted(self._sections):
            table = doc.get(section)
            if table is None:
                continue
            if not isinstance(table, dict):
                raise SecretError("E_SECRET_FILE", f"[{section}] must be a table")
            for key, value in table.items():
                self._load_entry(section, str(key), value)

    def _load_entry(self, section: str, key: str, value: object) -> None:
        if not isinstance(value, str):
            raise SecretError("E_SECRET_FILE", f"{section}.{key} must be a string")
        if key.endswith(DPAPI_SUFFIX):
            name = key[: -len(DPAPI_SUFFIX)]
            self._check_name(section, name)
            self._store(section, name, self._decrypt(section, name, value))
            return
        self._check_name(section, key)
        if self._windows:
            raise SecretError("E_SECRET_PLAINTEXT", f"{section}.{key}: plaintext secrets are refused on Windows")
        self._store(section, key, value)

    @staticmethod
    def _check_name(section: str, name: str) -> None:
        if _NAME_RE.match(name) is None:
            raise SecretError("E_SECRET_FILE", f"[{section}] has an invalid key name")

    def _store(self, section: str, name: str, value: str) -> None:
        if (section, name) in self._values:
            raise SecretError("E_SECRET_FILE", f"{section}.{name} defined twice")
        if not value:
            raise SecretError("E_SECRET_EMPTY", f"{section}.{name} is empty")
        self._values[(section, name)] = SecretValue(value)

    def _decrypt(self, section: str, name: str, encoded: str) -> str:
        if self._decryptor is None:
            raise SecretError("E_SECRET_BACKEND", f"{section}.{name}{DPAPI_SUFFIX}: no DPAPI backend on this platform")
        try:
            blob = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise SecretError("E_SECRET_DECRYPT", f"{section}.{name}{DPAPI_SUFFIX} is not valid base64") from None
        try:
            plain = self._decryptor.unprotect(blob, dpapi_entropy(section, name))
        except SecretError:
            raise
        except Exception as exc:
            raise SecretError("E_SECRET_DECRYPT", f"{section}.{name}: {type(exc).__name__}") from None
        try:
            return plain.decode("utf-8")
        except UnicodeDecodeError:
            raise SecretError("E_SECRET_DECRYPT", f"{section}.{name} is not UTF-8 after decryption") from None

    def names(self, section: str) -> tuple[str, ...]:
        return tuple(sorted(n for s, n in self._values if s == section))

    def resolve(self, ref: str) -> SecretValue:
        section, name = parse_secret_ref(ref)
        if section not in self._sections:
            raise SecretError("E_SECRET_SECTION", f"section [{section}] is not readable by this process")
        value = self._values.get((section, name))
        if value is None:
            raise SecretError("E_SECRET_MISSING", f"{section}.{name} not found")
        return value


def _toml_escape(value: str) -> str:
    out = ['"']
    for ch in value:
        code = ord(ch)
        if ch in ('"', "\\"):
            out.append("\\" + ch)
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def put_secret(
    path: Path,
    section: str,
    name: str,
    value: str,
    *,
    platform: str = sys.platform,
    protector: Callable[[bytes, bytes], bytes] | None = None,
) -> None:
    """Add or replace one entry (DPAPI on Windows, owner-only plaintext on POSIX); rewrites the file atomically."""
    if section not in SECTIONS or _NAME_RE.match(name) is None:
        raise SecretError("E_SECRET_REF", "invalid section or name")
    if not value:
        raise SecretError("E_SECRET_EMPTY", f"{section}.{name} is empty")
    doc: dict[str, dict[str, str]] = {}
    if path.exists():
        try:
            loaded = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            raise SecretError("E_SECRET_FILE", f"{path.name} is not valid UTF-8 TOML") from None
        for sec, table in loaded.items():
            if isinstance(table, dict):
                doc[str(sec)] = {str(k): str(v) for k, v in table.items()}
    table = doc.setdefault(section, {})
    table.pop(name, None)
    table.pop(name + DPAPI_SUFFIX, None)
    if platform == "win32":
        if protector is None:
            dec = default_decryptor()
            protect = getattr(dec, "protect", None)
            if protect is None:
                raise SecretError("E_SECRET_BACKEND", "no DPAPI backend")
            protector = protect
        blob = protector(value.encode("utf-8"), dpapi_entropy(section, name))
        table[name + DPAPI_SUFFIX] = base64.b64encode(blob).decode("ascii")
    else:
        table[name] = value
    lines = ["# qp secrets (never commit). Config files reference entries as secret://<section>/<name>."]
    for sec in sorted(doc):
        lines.append(f"\n[{sec}]")
        lines.extend(f"{k} = {_toml_escape(v)}" for k, v in sorted(doc[sec].items()))
    body = ("\n".join(lines) + "\n").encode("utf-8")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    try:
        os.write(fd, body)
        os.fsync(fd)
    finally:
        os.close(fd)
    if platform != "win32":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)
