"""Sectioned secrets.toml: per-process section isolation, DPAPI/POSIX backends, zero secret leakage."""

from __future__ import annotations

import base64
import os
import pickle
import sys
from pathlib import Path

import pytest

from qp_cli.config import ConfigError, load_config
from qp_cli.secrets import SecretError, SectionedSecrets, dpapi_entropy, put_secret

PW = "synthetic-pw-exec"
TOK = "synthetic-tok-data"


class FakeDpapi:
    """XOR 'encryption' bound to the entropy; records every decryption request."""

    def __init__(self) -> None:
        self.calls: list[bytes] = []

    @staticmethod
    def _xor(data: bytes, entropy: bytes) -> bytes:
        return bytes(b ^ entropy[i % len(entropy)] for i, b in enumerate(data))

    def protect(self, plain: bytes, entropy: bytes) -> bytes:
        return self._xor(plain, entropy)

    def unprotect(self, blob: bytes, entropy: bytes) -> bytes:
        self.calls.append(entropy)
        return self._xor(blob, entropy)


def _blob(dp: FakeDpapi, value: str, section: str, name: str) -> str:
    return base64.b64encode(dp.protect(value.encode(), dpapi_entropy(section, name))).decode()


def _write(path: Path, text: str, mode: int = 0o600) -> Path:
    path.write_text(text, encoding="utf-8")
    os.chmod(path, mode)
    return path


def test_dpapi_sections_decrypt_only_the_allowed_section(tmp_path: Path) -> None:
    dp = FakeDpapi()
    a, b = _blob(dp, PW, "exec", "qpx_password"), _blob(dp, TOK, "data", "tickflow_token")
    text = f'[exec]\nqpx_password_dpapi = "{a}"\n[data]\ntickflow_token_dpapi = "{b}"\n'
    path = _write(tmp_path / "secrets.toml", text)
    exec_store = SectionedSecrets(path, sections={"exec"}, decryptor=dp, platform="win32")
    assert dp.calls == [b"qp/exec/qpx"]
    assert exec_store.resolve("secret://exec/qpx_password").reveal() == PW
    with pytest.raises(SecretError) as err:
        exec_store.resolve("secret://data/tickflow_token")
    assert err.value.code == "E_SECRET_SECTION"
    data = SectionedSecrets(path, sections={"data"}, decryptor=dp, platform="win32")
    assert dp.calls[-1] == b"qp/data/tickflow" and data.resolve("secret://data/tickflow_token").reveal() == TOK


def test_windows_refuses_plaintext_and_failed_decryption_never_falls_back(tmp_path: Path) -> None:
    path = _write(tmp_path / "secrets.toml", f'[exec]\nqpx_password = "{PW}"\n')
    with pytest.raises(SecretError) as err:
        SectionedSecrets(path, sections={"exec"}, decryptor=FakeDpapi(), platform="win32")
    assert err.value.code == "E_SECRET_PLAINTEXT" and PW not in str(err.value)

    class Broken:
        def unprotect(self, blob: bytes, entropy: bytes) -> bytes:
            raise OSError("bad key")

    bad = _write(tmp_path / "s2.toml", '[exec]\nqpx_password_dpapi = "AAAA"\n')
    with pytest.raises(SecretError) as err2:
        SectionedSecrets(bad, sections={"exec"}, decryptor=Broken(), platform="win32")
    assert err2.value.code == "E_SECRET_DECRYPT"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission guard")
def test_posix_plaintext_requires_owner_only_permissions(tmp_path: Path) -> None:
    path = _write(tmp_path / "secrets.toml", f'[exec]\nqpx_password = "{PW}"\n', mode=0o644)
    with pytest.raises(SecretError) as err:
        SectionedSecrets(path, sections={"exec"})
    assert err.value.code == "E_SECRET_PERMS"
    os.chmod(path, 0o400)
    assert SectionedSecrets(path, sections={"exec"}).resolve("secret://exec/qpx_password").reveal() == PW
    dp_only = _write(tmp_path / "d.toml", '[exec]\nqpx_password_dpapi = "AAAA"\n', mode=0o600)
    with pytest.raises(SecretError) as err2:
        SectionedSecrets(dp_only, sections={"exec"})
    assert err2.value.code == "E_SECRET_BACKEND"


def test_secret_values_never_leak_through_repr_format_errors_or_pickle(tmp_path: Path) -> None:
    path = _write(tmp_path / "secrets.toml", f'[exec]\nqpx_password = "{PW}"\n')
    value = SectionedSecrets(path, sections={"exec"}, check_permissions=lambda p: None, platform="linux").resolve(
        "secret://exec/qpx_password"
    )
    assert PW not in repr(value) and PW not in str(value) and PW not in f"{value}" and PW not in f"{value!r}"
    with pytest.raises(TypeError):
        pickle.dumps(value)
    broken = _write(tmp_path / "broken.toml", f'[exec]\nqpx_password = "{PW}\n')
    with pytest.raises(SecretError) as err:
        SectionedSecrets(broken, sections={"exec"}, check_permissions=lambda p: None, platform="linux")
    assert PW not in str(err.value)


def test_put_secret_round_trips_per_platform(tmp_path: Path) -> None:
    dp = FakeDpapi()
    win = tmp_path / "win.toml"
    put_secret(win, "exec", "qpx_password", PW, platform="win32", protector=dp.protect)
    put_secret(win, "data", "tickflow_token", TOK, platform="win32", protector=dp.protect)
    raw = win.read_text(encoding="utf-8")
    assert PW not in raw and TOK not in raw and "qpx_password_dpapi" in raw
    assert SectionedSecrets(win, sections={"exec"}, decryptor=dp, platform="win32").resolve(
        "secret://exec/qpx_password"
    ).reveal() == PW
    posix = tmp_path / "posix.toml"
    put_secret(posix, "data", "tickflow_token", TOK, platform="linux")
    if sys.platform != "win32":
        assert posix.stat().st_mode & 0o077 == 0
    got = SectionedSecrets(posix, sections={"data"}, platform="linux", check_permissions=lambda p: None)
    assert got.resolve("secret://data/tickflow_token").reveal() == TOK


def test_config_refuses_plaintext_credentials(tmp_path: Path, write_sim_config: object) -> None:
    cfg = write_sim_config(tmp_path)  # type: ignore[operator]
    text = cfg.read_text(encoding="utf-8")
    cfg.write_text(text + f'\n[data]\nsource = "tickflow"\n[data.tickflow]\ntoken = "{TOK}"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="secret://"):
        load_config(cfg)
    cfg.write_text(text + '\n[data]\nsource = "tickflow"\n[data.tickflow]\ntoken = "secret://data/tickflow_token"\n')
    ref = "secret://data/" + "tickflow_token"
    assert load_config(cfg).data.tickflow_token == ref
