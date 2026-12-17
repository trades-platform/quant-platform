// Placeholder application shell: the real AppShell, routes and live views replace it.
export function BootShell() {
  return (
    <main className="qp-boot" aria-live="polite">
      <span className="qp-boot-seal">QP</span>
      <span className="qp-boot-text">平台控制台正在升级。交易不受影响：qp-exec 独立运行，可使用本机 CLI。</span>
    </main>
  );
}
