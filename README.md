# quant-platform

## 开发入口

开发环境（Python 3.11 / 3.12，`uv >= 0.13.7, < 0.14`）：

```bash
uv sync --locked --all-packages
```

> 全量安装仅供开发与 CI；生产由 M0-04 显式分装清单按服务/宿主隔离安装。

```bash
# G1 静态门禁（与 CI 一致）
uv run ruff check .
uv run ruff check --ignore-noqa packages/qp-strategies
uv run mypy
uv run lint-imports
uv run python tools/ci_gates.py --all

# G2 单元 / 属性 / 契约测试
uv run pytest
```

### 发布策略 wheelhouse

```bash
# 宿主运行时 wheel -> host/，策略 wheel + 带哈希锁文件 -> 顶层，离线三方 wheel -> deps/（doc/06 §5.1）
uv run python tools/release_wheelhouse.py --out <qp_home>/wheelhouse \
    --platform win_amd64 --platform manylinux_2_17_x86_64 --python-version 3.12
# 无网络时可跳过三方 wheel 下载（之后只能联网构建环境）
uv run python tools/release_wheelhouse.py --out <qp_home>/wheelhouse --no-deps-download
```

### 构建服务环境 `app/<ver>` 与 `qp_boot.py` 启动

```bash
# 构建不可变服务 venv（默认版本 <qp-cli 版本>+g<HEAD sha12>），并原子切换 app/CURRENT（doc/01 §4.2）
uv run python tools/build_venvs.py --home <qp_home> --activate
# 离线：先联网把锁内三方 wheel 拉到 wheelhouse/deps，再在目标机只用本地 wheel 构建
uv run python tools/build_venvs.py --home <qp_home> --wheelhouse <qp_home>/wheelhouse --fetch-deps \
    --platform win_amd64 --python-version 3.12
uv run python tools/build_venvs.py --home <qp_home> --wheelhouse <qp_home>/wheelhouse --offline --activate
# 仿真/测试构建可加 --include-sim；需要 zmq 行情通道时加 --with-split

# 以基础解释器经 qp_boot.py 启动（单一加载根，先核对 manifest.json 再挂载）
<基础 python> -I -S <qp_home>/app/<ver>/qp_boot.py --root app:<qp_home>/app/<ver> \
    [--crash-log <文件>] qp_cli up --config <qp_home>/qp.toml
```

升级 = 构建新的 `app/<new_ver>` 后 `--activate`；旧版本目录保持不变，可直接回切 `CURRENT`。

### `qmt-gateway-sdk` 本地叠加联调

禁止提交 `.vendor/` 或本地 `path` 源（`ci_gates --check lock` 强制拦截），采用零改动叠加模式：

```bash
# 1. 在 qmt-gateway 仓构建可复现 wheel
uv run python tools/package_sdk.py -o ../quant-platform/.vendor/
# 2. 在本仓叠加安装（阶段 A 可省 --no-install-package）
uv sync --locked --all-packages --no-install-package qmt-gateway-sdk
uv pip install --no-deps --reinstall .vendor/qmt_gateway_sdk-<ver>-py3-none-any.whl
export UV_NO_SYNC=1            # PowerShell: $env:UV_NO_SYNC = "1"
uv run pytest
# 3. 退出联调并恢复锁定环境
unset UV_NO_SYNC && uv sync --locked --all-packages
```
