# deploy/windows — hosting quant-platform on one Windows machine

There are two hosting modes. They never coexist (doc/00 §4.3):

- **H1** is the supported mode: a login item, plus `qp up` started by hand or from the web console.
- **H2** (`python -m qp_cli.winsvc`) is an opt-in, **not-for-production** scaffold.

## Files

| File | Purpose |
|---|---|
| `qp.cmd` | Operator shell. It runs `"%QP_BASE_PY%" -I -S <app>\qp_boot.py --root app:<app> qp_cli <args>` on the app version named by `%QP_HOME%\app\CURRENT`. It never kills processes, deletes locks or accepts config changes. |
| `install-login-item.ps1` | Registers (or with `-Uninstall`, removes) `HKCU\...\Run\QuantPlatformWeb` = `qp.cmd up --web-only --config <QpHome>\qp.toml`. It also writes `qp-env.cmd` (QP_HOME, QP_BASE_PY) next to `qp.cmd`. It supports `-WhatIf` and needs no admin rights. |

## Install (H1)

1. Install the PSF CPython 3.12 x64 base interpreter from python.org.
2. Build and activate the immutable app root:
   `uv run python tools/build_venvs.py --home D:\qp --base-python "C:\Program Files\Python312\python.exe" --activate`
3. Copy `deploy\windows\` to a fixed location, e.g. `D:\qp\bin\`.
4. Register the login item:
   `.\install-login-item.ps1 -QpHome D:\qp -BasePython "C:\Program Files\Python312\python.exe"`.
   At logon this only makes sure qp-web runs; **qp-exec is never started automatically**.
5. Start trading on purpose with `qp up`, or with "start platform" on the web console.

## Upgrade

- Build a new `app\<ver>` with `--activate`. This rewrites `app\CURRENT` atomically.
- Older versions stay untouched for a manual rollback: run `build_venvs.py --activate --version <old>`.
- Restart qp-web with `qp down --web-only` followed by `qp up --web-only`. qp-exec picks up the new version on its next `qp up`.

## Stop order

1. `qp down`: the drained, audited qp-exec shutdown. qp-web keeps running.
2. Only after that, stop the Gateway and QMT.

Never use `taskkill`. Never delete `exec.db.lock`: the lock is the only arbiter of whether qp-exec may start.

## Read-only checks

- `qp status` reports qp-exec, launch, boot-refusal, web and config state.
- `qp logs <name>` reads `logs\` only, within bounds.

Neither command writes anything, takes a lock or decrypts a secret.

## H2 scaffold (not for production)

```
python -m qp_cli.winsvc install --config D:\qp\qp.toml --base-python <python.exe> --boot D:\qp\app\<ver>\qp_boot.py --app D:\qp\app\<ver> --i-understand-scaffold
python -m qp_cli.winsvc query --config D:\qp\qp.toml
python -m qp_cli.winsvc uninstall --config D:\qp\qp.toml
```

- **Install rules:** demand start, no failure actions, and no STOP control (`sc stop` is refused). `install` refuses while the H1 login item exists (run `install-login-item.ps1 -Uninstall` first), while qp-exec runs, or when the service already exists.
- **Operation:** an OS shutdown only triggers the same audited `shutdown` as `qp down`. A boot refusal ends in STOPPED with its exit code as the service-specific error, and the service never restarts itself.
- **Before any production use**, the Windows field checks must pass:
  - the SCM PID equals the dispatcher PID;
  - the service process is not inside an outer Job;
  - DPAPI secrets are provisioned under the service identity;
  - the preshutdown order and time budget hold;
  - Defender loads `.pyd` files.
