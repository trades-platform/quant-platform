import { OctagonAlert } from 'lucide-react';

import { UiIcon } from '@/components/ui/UiIcon';

/**
 * Full-screen banner for a fatal host rejection (HTTP 421): the console was opened through an address the server
 * does not accept, so every request is refused and the realtime engine has stopped. Nothing else stays usable.
 */
export function FatalHostScreen({ message }: { message: string }) {
  return (
    <div className="qp-fatal" role="alert" aria-live="assertive" data-testid="fatal-host">
      <div className="qp-fatal-card">
        <h1 className="qp-fatal-title">
          <UiIcon icon={OctagonAlert} size={18} />
          <span>控制台访问地址不受信任</span>
        </h1>
        <p className="qp-fatal-msg">{message}</p>
        <p className="qp-fatal-hint">服务端已拒绝本页的全部请求（421），实时连接已停止，写操作全部禁用。改用本机回环地址重新打开控制台。</p>
      </div>
    </div>
  );
}
