import { RoutePlaceholder } from '@/components/domain/RoutePlaceholder';

export function ModulesPage() {
  return (
    <RoutePlaceholder
      eyebrow="内部模块"
      title="内部模块"
      sub="执行根进程、事件循环、Journal、券商会话与行情订阅。"
      views={['runtime_info', 'data_subscribers', 'platform_config']}
    />
  );
}
