"""Single-load-root boot entry (doc/01 §4.2): `<base python> -I -S qp_boot.py --root app:<dir>|env:<dir>
[--crash-log <file>] <entry> [args...]`.

Pure stdlib, typed, runs before anything from site-packages:
0. qp_boot's own options are scanned strictly *before* `<entry>`; everything after it is passed through verbatim
   (so `qp_cli.deploy.describe --root <env>` keeps its own `--root`). Bad usage exits 2.
1. Requires `-I -S` (isolated, no site): otherwise 73.
2. Entry allowlist: `app:` roots run `qp_cli`, `qp_web`, `qp_cli.winsvc`; `env:` roots run `qp_cli.host` and
   `qp_cli.deploy.describe`. Anything else exits 2.
3. `--crash-log`: fd 2 goes to that file (append, 0600) and faulthandler is enabled -- before step 4.
4. Strategy host: stdin/stdout are moved to private non-inheritable descriptors, fd 0 <- devnull, fd 1 <- the
   host's `--log-file` (peeked from its args) or fd 2, before any site work.
5. The root's `manifest.json` (`qp-app-manifest/1` / `qp-env-manifest/1`) is checked against the dist-info
   inventory recomputed with file reads only; only then is the root's site-packages mounted (`site.addsitedir`),
   so no `.pth` or import side effect of an unverified root ever runs. Mismatch or missing manifest: 73.
6. After mounting, the entry, `qp_contracts` and `qp_cli` must resolve inside that site-packages: otherwise 73.
7. The host gets its descriptors via `qp_cli.host.stdio.adopt`; `qp_cli.bootctx._set` is called only for `app:`
   roots running `qp_cli` / `qp_cli.winsvc`; then the entry's `main(args)` runs and its result is the exit code.
Every refusal is one stderr line (code and reason, never environment values).
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import os
import sys
from email.parser import HeaderParser
from pathlib import Path
from typing import NoReturn

EXIT_USAGE = 2
EXIT_MISMATCH = 73
APP_MANIFEST_SCHEMA = "qp-app-manifest/1"
ENV_MANIFEST_SCHEMA = "qp-env-manifest/1"
MANIFEST_SCHEMAS: dict[str, str] = {"app": APP_MANIFEST_SCHEMA, "env": ENV_MANIFEST_SCHEMA}
# entry -> (module, function) per root kind; the allowlist is the single-load-root rule.
ENTRIES: dict[str, dict[str, tuple[str, str]]] = {
    "app": {
        "qp_cli": ("qp_cli.main", "main"),
        "qp_web": ("qp_web.main", "main"),
        "qp_cli.winsvc": ("qp_cli.winsvc", "main"),
    },
    "env": {
        "qp_cli.host": ("qp_cli.host.entry", "main"),
        "qp_cli.deploy.describe": ("qp_cli.deploy.describe", "main"),
    },
}
BOOTCTX_ENTRIES: frozenset[str] = frozenset({"qp_cli", "qp_cli.winsvc"})
HOST_ENTRY = "qp_cli.host"


class BootRefused(Exception):
    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


class BootArgs:
    __slots__ = ("crash_log", "entry", "entry_args", "kind", "root")

    def __init__(self, kind: str, root: Path, crash_log: Path | None, entry: str, entry_args: list[str]) -> None:
        self.kind = kind
        self.root = root
        self.crash_log = crash_log
        self.entry = entry
        self.entry_args = entry_args


def parse_args(argv: list[str]) -> BootArgs:
    """Strict prefix scan: options only before the first non-option token (the entry)."""
    root_spec: str | None = None
    crash_log: str | None = None
    i = 0
    while i < len(argv):
        tok = argv[i]
        if not tok.startswith("-"):
            break
        name, eq, value = tok.partition("=")
        if name not in ("--root", "--crash-log"):
            raise BootRefused(EXIT_USAGE, f"unknown qp_boot option {name!r}")
        if not eq:
            if i + 1 >= len(argv):
                raise BootRefused(EXIT_USAGE, f"{name} needs a value")
            value = argv[i + 1]
            i += 1
        if name == "--root":
            root_spec = value
        elif not value:
            raise BootRefused(EXIT_USAGE, "--crash-log needs a non-empty path")
        else:
            crash_log = value
        i += 1
    if root_spec is None:
        raise BootRefused(EXIT_USAGE, "--root app:<dir>|env:<dir> is required")
    if i >= len(argv):
        raise BootRefused(EXIT_USAGE, "missing <entry>")
    kind, sep, root = root_spec.partition(":")
    if not sep or kind not in ENTRIES or not root:
        raise BootRefused(EXIT_USAGE, "--root must be app:<dir> or env:<dir>")
    entry = argv[i]
    if entry not in ENTRIES[kind]:
        raise BootRefused(EXIT_USAGE, f"entry {entry!r} is not allowed for a {kind}: root")
    return BootArgs(kind, Path(root), None if crash_log is None else Path(crash_log), entry, list(argv[i + 1 :]))


# ------------------------------------------------------------------------------------------------ manifest


def site_packages(root: Path) -> Path:
    win = root / "Lib" / "site-packages"
    if win.is_dir():
        return win
    found = sorted(root.glob("lib/python*/site-packages"))
    if not found:
        raise BootRefused(EXIT_MISMATCH, "root has no site-packages directory")
    return found[0]


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def installed_distributions(root: Path) -> list[dict[str, str]]:
    """Same inventory as `qp_cli.deploy.builder.installed_distributions`, with file reads only."""
    out: list[dict[str, str]] = []
    for info in sorted(site_packages(root).glob("*.dist-info")):
        meta_path = info / "METADATA"
        if not meta_path.is_file():
            continue
        meta = HeaderParser().parsestr(meta_path.read_text(encoding="utf-8"))
        record = info / "RECORD"
        out.append(
            {
                "name": str(meta.get("Name", "")),
                "version": str(meta.get("Version", "")),
                "record_sha256": _file_sha256(record) if record.is_file() else "",
            }
        )
    return out


def verify_root(root: Path, kind: str) -> list[str]:
    """Problems with `root` against its manifest (empty when it may be mounted)."""
    try:
        manifest = json.loads((root / "manifest.json").read_bytes())
    except (OSError, ValueError):
        return ["manifest.json missing or unreadable"]
    if not isinstance(manifest, dict) or manifest.get("schema") != MANIFEST_SCHEMAS[kind]:
        return ["manifest schema mismatch"]
    try:
        actual = installed_distributions(root)
    except BootRefused as exc:
        return [exc.reason]
    except (OSError, UnicodeDecodeError):
        return ["installed distributions unreadable"]
    if actual != manifest.get("distributions"):
        return ["installed distributions differ from manifest"]
    if kind == "app":
        boot_copy = root / "qp_boot.py"
        if not boot_copy.is_file():
            return ["qp_boot.py missing from root"]
        try:
            boot_sha = _file_sha256(boot_copy)
        except OSError:
            return ["qp_boot.py unreadable"]
        if boot_sha != manifest.get("qp_boot_sha256"):
            return ["qp_boot.py differs from manifest qp_boot_sha256"]
    return []


# ------------------------------------------------------------------------------------------------ boot steps


def _open_crash_log(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
    try:
        if sys.stderr is not None:
            sys.stderr.flush()
        os.dup2(fd, 2)
    finally:
        os.close(fd)
    if sys.stderr is None:  # no console (Windows service / pythonw): give fd 2 a text stream
        sys.stderr = open(2, "w", encoding="utf-8", errors="backslashreplace", closefd=False)  # noqa: SIM115
    import faulthandler

    faulthandler.enable(sys.stderr)


def _peek_log_file(args: list[str]) -> Path | None:
    for i, arg in enumerate(args):
        if arg == "--log-file" and i + 1 < len(args):
            return Path(args[i + 1])
        if arg.startswith("--log-file="):
            return Path(arg.split("=", 1)[1])
    return None


def isolate_host_stdio(log_path: Path | None) -> tuple[int, int]:
    """`qp_cli.host.stdio.isolate_stdio`, in stdlib: private protocol fds, 0 <- devnull, 1 <- log or fd 2."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.flush()
    rx = os.dup(0)
    tx = os.dup(1)
    os.set_inheritable(rx, False)
    os.set_inheritable(tx, False)
    if sys.platform == "win32":
        import msvcrt

        msvcrt.setmode(rx, os.O_BINARY)
        msvcrt.setmode(tx, os.O_BINARY)
    null = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(null, 0)
    finally:
        os.close(null)
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        out = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
    else:
        out = os.dup(2)
    try:
        os.dup2(out, 1)
    finally:
        os.close(out)
    return rx, tx


def _mount(site_dir: Path) -> None:
    import site

    site.addsitedir(str(site_dir))


def _check_origins(site_dir: Path, modules: tuple[str, ...]) -> None:
    base = site_dir.resolve()
    for name in modules:
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError):
            spec = None
        origin = None if spec is None else spec.origin
        if origin is None:
            raise BootRefused(EXIT_MISMATCH, f"{name} not found in the load root")
        try:
            Path(origin).resolve().relative_to(base)
        except ValueError:
            raise BootRefused(EXIT_MISMATCH, f"{name} resolves outside the load root") from None


def boot(argv: list[str]) -> int:
    args = parse_args(argv)
    if not (sys.flags.isolated and sys.flags.no_site):
        raise BootRefused(EXIT_MISMATCH, "qp_boot must run under -I -S")
    if args.crash_log is not None:
        _open_crash_log(args.crash_log)
    pipes = isolate_host_stdio(_peek_log_file(args.entry_args)) if args.entry == HOST_ENTRY else None
    root = args.root.resolve()
    problems = verify_root(root, args.kind)
    if problems:
        raise BootRefused(EXIT_MISMATCH, f"{args.kind}: root verification failed: {problems[0]}")
    site_dir = site_packages(root)
    _mount(site_dir)
    module_name, func_name = ENTRIES[args.kind][args.entry]
    _check_origins(site_dir, (args.entry, "qp_contracts", "qp_cli"))
    if pipes is not None:
        importlib.import_module("qp_cli.host.stdio").adopt(*pipes)
    if args.kind == "app" and args.entry in BOOTCTX_ENTRIES:
        importlib.import_module("qp_cli.bootctx")._set(sys.executable, str(Path(__file__).resolve()), str(root))
    entry = getattr(importlib.import_module(module_name), func_name)
    rc = entry(args.entry_args)
    return int(rc) if isinstance(rc, int) else 0


def main(argv: list[str] | None = None) -> NoReturn:
    try:
        rc = boot(list(sys.argv[1:] if argv is None else argv))
    except BootRefused as exc:
        if sys.stderr is not None:
            sys.stderr.write(f"qp_boot: refused ({exc.code}): {exc.reason}\n")
            sys.stderr.flush()
        rc = exc.code
    sys.exit(rc)


if __name__ == "__main__":
    main()
