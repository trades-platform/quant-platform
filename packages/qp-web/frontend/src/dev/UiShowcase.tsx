// Dev-only (import.meta.env.DEV) primitive gallery for keyboard checks and S-UI screenshots.
// Sample strings here are labelled fixtures and never ship: the route is compiled out of production builds.

import type { ColumnDef } from '@tanstack/react-table';
import { CirclePause, Ellipsis, Info, Play, Snowflake } from 'lucide-react';
import { useState, type ReactNode } from 'react';

import { CliCommandCard } from '@/components/domain/CliCommandCard';
import { ConfirmWrite, type ConfirmTier } from '@/components/domain/ConfirmWrite';
import { DataTable } from '@/components/domain/DataTable';
import { DirectionMark } from '@/components/domain/DirectionMark';
import { FixedInput } from '@/components/domain/FixedInput';
import { IdentityChip } from '@/components/domain/IdentityChip';
import { Num } from '@/components/domain/Num';
import { PageMasthead } from '@/components/domain/PageMasthead';
import { ScopeBadge } from '@/components/domain/ScopeBadge';
import { StatusDot, StatusPill, type PillKind } from '@/components/domain/StatusPill';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Checkbox } from '@/components/ui/Checkbox';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/Collapsible';
import { Dialog } from '@/components/ui/Dialog';
import { Input } from '@/components/ui/Input';
import { Label } from '@/components/ui/Label';
import { Menu, type MenuItemDef } from '@/components/ui/Menu';
import { NativeSelect } from '@/components/ui/NativeSelect';
import { Notice } from '@/components/ui/Notice';
import { Popover } from '@/components/ui/Popover';
import { Progress } from '@/components/ui/Progress';
import { RadioGroup, RadioGroupItem } from '@/components/ui/RadioGroup';
import { Separator } from '@/components/ui/Separator';
import { Skeleton } from '@/components/ui/Skeleton';
import { Switch } from '@/components/ui/Switch';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/Tabs';
import { Textarea } from '@/components/ui/Textarea';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/ToggleGroup';
import { Tooltip } from '@/components/ui/Tooltip';
import { UiIcon } from '@/components/ui/UiIcon';
import { decSortingFn } from '@/lib/num';

interface FixtureRow {
  readonly id: string;
  readonly side: 'BUY' | 'SELL';
  readonly qty: string;
  readonly price: string | null;
}

const FIXTURE_ROWS: readonly FixtureRow[] = [
  { id: 'acc1:101', side: 'BUY', qty: '9007199254740993', price: '123450' },
  { id: 'acc1:102', side: 'SELL', qty: '200', price: '98700' },
  { id: 'acc2:7', side: 'BUY', qty: '1500', price: null },
];

const FIXTURE_COLUMNS: ColumnDef<FixtureRow, string | null>[] = [
  { accessorKey: 'id', header: '账户:cid', cell: (c) => <code>{c.getValue()}</code> },
  { accessorKey: 'side', header: '方向', cell: (c) => <DirectionMark side={c.row.original.side} /> },
  {
    accessorKey: 'qty',
    header: '数量',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.qty} />,
  },
  {
    accessorKey: 'price',
    header: '价格',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num kind="price" value={c.row.original.price} />,
  },
];

const PILLS: readonly PillKind[] = ['OK', 'WARN', 'DANGER', 'UNKNOWN', 'MANUAL_HOLD', 'STALE', 'DISABLED', 'UNOBSERVED'];

const MENU_ITEMS: readonly MenuItemDef[] = [
  { key: 'pause', label: '暂停账户 acc1…', icon: CirclePause, onSelect: () => undefined },
  { key: 'freeze', label: '冻结账户 acc1…', icon: Snowflake, onSelect: () => undefined },
  { key: 'resume', label: '解除 MANUAL 暂停…', icon: Play, disabled: true, disabledReason: '当前无可预览的 MANUAL 暂停' },
];

const LONG_LINES = Array.from({ length: 40 }, (_, i) => `影响路径 #${i + 1} · strategy_${i % 7} / book_main / acc${i % 3}`);

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="qp-dev-section">
      <h2 className="qp-section-title">{title}</h2>
      <div className="qp-dev-row">{children}</div>
    </section>
  );
}

export function UiShowcase() {
  const [dialogOpen, setDialogOpen] = useState(false);
  const [confirmTier, setConfirmTier] = useState<ConfirmTier | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  return (
    <section aria-label="UI 原语（开发）" data-dev-page="ui">
      <PageMasthead
        eyebrow="开发 · 仅 DEV 构建"
        title="UI 原语"
        sub="原生 dialog / select / popover + Radix 原语；样例数据仅用于开发检查。"
      />

      <Section title="按钮与徽章">
        <Button variant="primary">主操作</Button>
        <Button>次操作</Button>
        <Button variant="danger-outline">危险描边</Button>
        <Button variant="ghost">幽灵</Button>
        <Button disabled>已禁用</Button>
        <Button size="sm">小号</Button>
        <Badge>中性</Badge>
        <Badge tone="danger">开门</Badge>
        <Badge tone="warn">警告</Badge>
        <Badge tone="unknown">UNKNOWN</Badge>
      </Section>

      <Section title="状态胶囊 / 状态点 / 数值">
        {PILLS.map((k) => (
          <StatusPill key={k} kind={k} />
        ))}
        <StatusDot tone="ok" text="LIVE" />
        <StatusDot tone="muted" text="IDLE" />
        <Num value="9007199254740993" />
        <Num kind="e4" value="-1234500" signed />
        <Num kind="price" value="123450" dir="up" />
        <Num kind="e8" value="12500000" />
        <Num value={null} />
        <DirectionMark side="BUY" />
        <DirectionMark side="SELL" />
        <ScopeBadge scopeKey="ACCOUNT:acc1" />
        <ScopeBadge scopeKey="GLOBAL" />
        <IdentityChip env="sim" group="cn_a" dbId="0123456789abcdef8f2c1a" bootSeq="105" />
      </Section>

      <Section title="表单控件">
        <span className="qp-field">
          <Label htmlFor="dev-input">账户</Label>
          <Input id="dev-input" placeholder="例如 acc1" />
        </span>
        <FixedInput label="价格（元）" scale={4} placeholder="12.34" onValue={() => undefined} />
        <span className="qp-field">
          <Label htmlFor="dev-select">范围</Label>
          <NativeSelect id="dev-select" defaultValue="ACCOUNT">
            <option value="ACCOUNT">ACCOUNT</option>
            <option value="STRATEGY">STRATEGY</option>
            <option value="BOOK">BOOK</option>
          </NativeSelect>
        </span>
        <span className="qp-field qp-field-wide">
          <Label htmlFor="dev-ta">参数 JSON</Label>
          <Textarea id="dev-ta" rows={3} defaultValue={'{"window": 20}'} />
        </span>
        <span className="qp-inline-field">
          <Checkbox id="dev-cb" />
          <Label htmlFor="dev-cb">风险知情</Label>
        </span>
        <span className="qp-inline-field">
          <Switch id="dev-sw" />
          <Label htmlFor="dev-sw">紧凑密度</Label>
        </span>
        <RadioGroup defaultValue="paper" aria-label="主题">
          <span className="qp-inline-field">
            <RadioGroupItem id="dev-r1" value="paper" />
            <Label htmlFor="dev-r1">暖纸</Label>
          </span>
          <span className="qp-inline-field">
            <RadioGroupItem id="dev-r2" value="charcoal" />
            <Label htmlFor="dev-r2">暖炭</Label>
          </span>
        </RadioGroup>
        <ToggleGroup type="single" defaultValue="all" aria-label="筛选">
          <ToggleGroupItem value="all">全部</ToggleGroupItem>
          <ToggleGroupItem value="open">活动</ToggleGroupItem>
          <ToggleGroupItem value="unknown">未知</ToggleGroupItem>
        </ToggleGroup>
      </Section>

      <Section title="选项卡 / 折叠 / 分隔 / 进度 / 提示">
        <Tabs defaultValue="a" className="qp-dev-tabs">
          <TabsList aria-label="示例选项卡">
            <TabsTrigger value="a">进程</TabsTrigger>
            <TabsTrigger value="b">代次</TabsTrigger>
          </TabsList>
          <TabsContent value="a">进程区内容</TabsContent>
          <TabsContent value="b">代次区内容</TabsContent>
        </Tabs>
        <Collapsible>
          <CollapsibleTrigger className="qp-btn" data-size="sm">
            展开审计详情
          </CollapsibleTrigger>
          <CollapsibleContent className="qp-dev-collapse">折叠内容</CollapsibleContent>
        </Collapsible>
        <Separator orientation="vertical" decorative />
        <Progress value={3} max={6} label="构建阶段 3/6" />
        <Tooltip content="补充说明，不承载唯一事实">
          <button type="button" className="qp-btn" data-variant="ghost" aria-label="说明">
            <UiIcon icon={Info} size={16} />
          </button>
        </Tooltip>
      </Section>

      <Section title="浮层：Popover / Menu / Dialog">
        <Popover trigger="打开 Popover" label="示例浮层">
          <div className="qp-popover-body">
            <p className="m-0">Esc、点击外部或再次点击触发器关闭；焦点回到触发器。</p>
            <Button size="sm">浮层内按钮</Button>
          </div>
        </Popover>
        <Menu
          trigger={
            <>
              <UiIcon icon={Ellipsis} size={16} />
              <span>行操作</span>
            </>
          }
          items={MENU_ITEMS}
        />
        <Button onClick={() => setDialogOpen(true)} data-testid="dev-open-dialog">
          打开长内容对话框
        </Button>
        <Button onClick={() => setConfirmTier('A')}>Tier A 确认</Button>
        <Button onClick={() => setConfirmTier('B')}>Tier B 确认</Button>
        <Button onClick={() => setConfirmTier('C')}>Tier C 确认</Button>
      </Section>

      <Section title="表格 / 骨架 / 提示 / CLI">
        <div className="qp-dev-block">
          <DataTable data={FIXTURE_ROWS} columns={FIXTURE_COLUMNS} getRowId={(r) => r.id} label="示例活动单（开发样例）" />
        </div>
        <div className="qp-dev-block">
          <Skeleton rows={3} />
        </div>
        <Button onClick={() => setNotice('已复制 · 复制不等于执行')}>触发 Notice</Button>
        <Notice tone="ok" text={notice} />
        <div className="qp-dev-block">
          <CliCommandCard
            title="解除 SHUTDOWN 暂停 · CLI"
            command='qp admin resume --pause-id p-17 --pause-ver 3 --kind SHUTDOWN --scope GLOBAL --reason "<reason>"'
          />
        </div>
      </Section>

      <Section title="触底翻转">
        <p className="qp-dev-note">滚动到页面底部后打开：浮层在下方空间不足时翻转到触发器上方。</p>
        <Popover trigger="底部 Popover" label="翻转示例" placement="bottom-start">
          <ul className="qp-popover-body qp-dev-long">
            {LONG_LINES.slice(0, 12).map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>
        </Popover>
      </Section>

      <Dialog
        open={dialogOpen}
        onClose={() => setDialogOpen(false)}
        title="长内容对话框"
        description="正文在对话框内部滚动，页脚按钮始终可见；背景页面不滚动。"
        testId="dev-dialog"
        footer={
          <>
            <Button onClick={() => setDialogOpen(false)}>取消</Button>
            <Button variant="primary" onClick={() => setDialogOpen(false)}>
              完成
            </Button>
          </>
        }
      >
        <div className="qp-dev-row">
          <Menu trigger="对话框内菜单" items={MENU_ITEMS} />
          <Popover trigger="对话框内 Popover" label="嵌套浮层">
            <div className="qp-popover-body">Esc 只关闭本浮层，对话框保持打开。</div>
          </Popover>
          <NativeSelect aria-label="对话框内下拉" defaultValue="1">
            <option value="1">选项一</option>
            <option value="2">选项二</option>
          </NativeSelect>
        </div>
        <ul className="qp-dev-long">
          {LONG_LINES.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      </Dialog>

      <ConfirmWrite
        open={confirmTier !== null}
        tier={confirmTier ?? 'C'}
        title={confirmTier === 'A' ? '解除 MANUAL 暂停 p-17' : confirmTier === 'B' ? '全局暂停' : '暂停账户 acc1'}
        scopeKey={confirmTier === 'B' ? 'GLOBAL' : 'ACCOUNT:acc1'}
        summary="示例影响摘要（开发样例）。"
        confirmLabel={confirmTier === 'A' ? '确认解除' : '确认暂停'}
        reasonPresets={['operator-manual', 'risk-check']}
        onConfirm={() => setConfirmTier(null)}
        onCancel={() => setConfirmTier(null)}
        testId="dev-confirm"
      />
    </section>
  );
}
