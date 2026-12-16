"""Immutable in-memory table of the packaged static assets.

The whole ``static/`` tree is read once at start-up. Requests are answered by
exact key lookup, so no request path ever reaches the filesystem, and the
Content-Type comes from a fixed extension table instead of the platform
``mimetypes`` registry (on Windows it may map ``.js`` to ``text/plain``, which
breaks module scripts under ``nosniff``).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final

STATIC_DIR: Final[Path] = Path(__file__).resolve().parent / "static"

MIME_TYPES: Final = MappingProxyType(
    {
        ".html": "text/html; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".svg": "image/svg+xml",
        ".json": "application/json",
        ".txt": "text/plain; charset=utf-8",
        ".md": "text/markdown; charset=utf-8",
    }
)

INDEX_KEY: Final[str] = "index.html"


@dataclass(frozen=True, slots=True)
class Asset:
    key: str
    body: bytes
    content_type: str
    sha256: str

    @property
    def etag(self) -> str:
        return f'"{self.sha256}"'


@dataclass(frozen=True, slots=True)
class AssetTable:
    assets: MappingProxyType[str, Asset]
    build_id: str

    def get(self, key: str) -> Asset | None:
        return self.assets.get(key)

    @property
    def index(self) -> Asset:
        return self.assets[INDEX_KEY]


def _is_servable(rel: Path) -> bool:
    return rel.suffix in MIME_TYPES and not any(part.startswith(".") for part in rel.parts)


def load_assets(root: Path = STATIC_DIR) -> AssetTable:
    """Read every servable file under ``root``; ``build_id`` hashes the sorted (path, sha256) list."""
    table: dict[str, Asset] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if not _is_servable(rel):
            continue
        body = path.read_bytes()
        key = rel.as_posix()
        table[key] = Asset(key, body, MIME_TYPES[rel.suffix], hashlib.sha256(body).hexdigest())
    if INDEX_KEY not in table:
        raise FileNotFoundError(f"static asset {INDEX_KEY!r} missing under {root}")
    listing = "".join(f"{a.key}\0{a.sha256}\n" for a in table.values())
    build_id = hashlib.sha256(listing.encode("utf-8")).hexdigest()
    return AssetTable(MappingProxyType(table), build_id)
