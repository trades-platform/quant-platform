import { fmtInt, fmtMoneyE4, type DecStr, type E4Str } from '@/lib/num';

type NumProps =
  | { kind?: 'int'; value: DecStr | string | null | undefined; signed?: boolean; dir?: 'up' | 'down' }
  | { kind: 'e4'; value: E4Str | string | null | undefined; signed?: boolean; dir?: 'up' | 'down' };

export function Num(props: NumProps) {
  const { value, signed = false, dir } = props;
  const nullish = value === null || value === undefined;
  const text = props.kind === 'e4' ? fmtMoneyE4(value, { signed }) : fmtInt(value, { signed });
  return (
    <span
      className="qp-num"
      data-raw={nullish ? '' : value}
      data-null={nullish ? 'true' : undefined}
      data-dir={nullish ? undefined : dir}
    >
      {text}
    </span>
  );
}
