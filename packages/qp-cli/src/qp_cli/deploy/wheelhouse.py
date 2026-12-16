"""Static strategy wheelhouse: wheel metadata (zip only, no code execution) and mandatory hashed lock files.

Every `<wheel>.whl` must sit next to `<wheel>.whl.lock.txt` (also accepted: `<wheel-stem>.lock.txt`): a
complete pip-style requirement list where *every* requirement is pinned (`==` or a direct `@` reference) and
carries at least one `--hash=sha256:`. Missing lock files, hash-less lines, editable installs and option lines
(`-r`, `-e`, `--index-url`, ...) are rejected; the tool never generates or repairs a lock (doc/06 §5.2).
"""

from __future__ import annotations

import configparser
import hashlib
import re
import zipfile
from dataclasses import dataclass
from email.parser import HeaderParser
from pathlib import Path

from qp_contracts.strategy_api import STRATEGY_ENTRY_POINT_GROUP

_NAME_RE = re.compile(r"^(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(?:\[[^\]]*\])?\s*(?P<rest>.*)$")
_HASH_RE = re.compile(r"--hash=sha256:(?P<h>[0-9a-fA-F]{64})(?![0-9a-fA-F])")
_WHEEL_RE = re.compile(r"^(?P<dist>[^-]+)-(?P<ver>[^-]+)(?:-\d[^-]*)?-[^-]+-[^-]+-[^-]+\.whl$")
MAX_LOCK_BYTES = 4 * 1024 * 1024


class LockError(ValueError):
    pass


class WheelError(ValueError):
    pass


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass(frozen=True, slots=True)
class LockedRequirement:
    name: str
    line: str
    hashes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LockFile:
    path: Path
    sha256: str
    requirements: tuple[LockedRequirement, ...]

    def by_name(self) -> dict[str, LockedRequirement]:
        return {normalize_name(r.name): r for r in self.requirements}


def _logical_lines(text: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    buf: list[str] = []
    start = 0
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.split(" #", 1)[0].rstrip() if not raw.lstrip().startswith("#") else ""
        if not buf:
            start = lineno
        if line.endswith("\\"):
            buf.append(line[:-1].strip())
            continue
        buf.append(line.strip())
        joined = " ".join(p for p in buf if p)
        buf = []
        if joined:
            out.append((start, joined))
    if buf and any(buf):
        out.append((start, " ".join(p for p in buf if p)))
    return out


def parse_lock_text(text: str) -> tuple[LockedRequirement, ...]:
    reqs: list[LockedRequirement] = []
    seen: set[str] = set()
    for lineno, line in _logical_lines(text):
        if line.startswith("-"):
            raise LockError(f"line {lineno}: option lines are not allowed in a strategy lock ({line.split()[0]})")
        m = _NAME_RE.match(line)
        if m is None:
            raise LockError(f"line {lineno}: unparsable requirement")
        name, rest = m.group("name"), m.group("rest")
        spec = _HASH_RE.sub("", rest).split(";", 1)[0].strip()
        if not (spec.startswith("==") or spec.startswith("@")):
            raise LockError(f"line {lineno}: {name} must be pinned with '==' or a direct '@' reference")
        if spec.startswith("==") and any(c in spec for c in "*,<>!~"):
            raise LockError(f"line {lineno}: {name} must be pinned to one exact version")
        hashes = tuple(h.lower() for h in _HASH_RE.findall(rest))
        if not hashes:
            raise LockError(f"line {lineno}: {name} has no --hash=sha256 entry")
        key = normalize_name(name)
        if key in seen:
            raise LockError(f"line {lineno}: {name} listed twice")
        seen.add(key)
        reqs.append(LockedRequirement(name=name, line=line, hashes=hashes))
    return tuple(reqs)


def lock_path_for(wheel: Path) -> Path | None:
    for cand in (wheel.with_name(wheel.name + ".lock.txt"), wheel.with_suffix(".lock.txt")):
        if cand.is_file():
            return cand
    return None


def load_lock(wheel: Path) -> LockFile:
    path = lock_path_for(wheel)
    if path is None:
        raise LockError(f"{wheel.name}: lock file {wheel.name}.lock.txt is missing")
    raw = path.read_bytes()
    if len(raw) > MAX_LOCK_BYTES:
        raise LockError(f"{path.name} exceeds {MAX_LOCK_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise LockError(f"{path.name} is not UTF-8") from None
    return LockFile(path=path, sha256=hashlib.sha256(raw).hexdigest(), requirements=parse_lock_text(text))


@dataclass(frozen=True, slots=True)
class EntryPointInfo:
    name: str
    value: str


@dataclass(frozen=True, slots=True)
class WheelMetadata:
    dist_name: str
    version: str
    entry_points: tuple[EntryPointInfo, ...]


def wheel_metadata(path: Path) -> WheelMetadata:
    """Read `METADATA` and `entry_points.txt` from the wheel zip (strategy code is never imported)."""
    if _WHEEL_RE.match(path.name) is None:
        raise WheelError(f"{path.name} is not a wheel filename")
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            infos = sorted({n.split("/", 1)[0] for n in names if n.split("/", 1)[0].endswith(".dist-info")})
            if len(infos) != 1:
                raise WheelError(f"{path.name}: expected exactly one .dist-info directory, found {len(infos)}")
            info = infos[0]
            meta = HeaderParser().parsestr(zf.read(f"{info}/METADATA").decode("utf-8"))
            eps_raw = zf.read(f"{info}/entry_points.txt").decode("utf-8") if f"{info}/entry_points.txt" in names else ""
    except (zipfile.BadZipFile, KeyError, UnicodeDecodeError) as exc:
        raise WheelError(f"{path.name}: unreadable wheel metadata ({type(exc).__name__})") from None
    name, version = meta.get("Name"), meta.get("Version")
    if not name or not version:
        raise WheelError(f"{path.name}: METADATA lacks Name/Version")
    parser = configparser.ConfigParser(interpolation=None, delimiters=("=",))
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    try:
        parser.read_string(eps_raw)
    except configparser.Error:
        raise WheelError(f"{path.name}: malformed entry_points.txt") from None
    eps: tuple[EntryPointInfo, ...] = ()
    if parser.has_section(STRATEGY_ENTRY_POINT_GROUP):
        eps = tuple(
            EntryPointInfo(k.strip(), v.strip()) for k, v in sorted(parser.items(STRATEGY_ENTRY_POINT_GROUP))
        )
    return WheelMetadata(dist_name=name, version=version, entry_points=eps)


@dataclass(frozen=True, slots=True)
class WheelInfo:
    path: Path
    sha256: str
    metadata: WheelMetadata | None
    lock_sha256: str | None
    error: str | None

    def to_json(self) -> dict[str, object]:
        meta = self.metadata
        return {
            "wheel": self.path.name,
            "sha256": self.sha256,
            "dist": None if meta is None else meta.dist_name,
            "version": None if meta is None else meta.version,
            "entry_points": [] if meta is None else [{"name": e.name, "value": e.value} for e in meta.entry_points],
            "lock_sha256": self.lock_sha256,
            "usable": self.error is None,
            "error": self.error,
        }


def inspect_wheel(path: Path) -> WheelInfo:
    sha = file_sha256(path)
    try:
        meta = wheel_metadata(path)
    except WheelError as exc:
        return WheelInfo(path, sha, None, None, str(exc))
    try:
        lock = load_lock(path)
    except LockError as exc:
        return WheelInfo(path, sha, meta, None, str(exc))
    if not meta.entry_points:
        return WheelInfo(path, sha, meta, lock.sha256, f"no {STRATEGY_ENTRY_POINT_GROUP} entry points")
    return WheelInfo(path, sha, meta, lock.sha256, None)


def scan_wheelhouse(wheelhouse: Path) -> list[WheelInfo]:
    if not wheelhouse.is_dir():
        return []
    return [inspect_wheel(p) for p in sorted(wheelhouse.glob("*.whl")) if p.is_file()]
