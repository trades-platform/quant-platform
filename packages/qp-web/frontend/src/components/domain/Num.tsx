import { fmtInt, fmtMoneyE4, fmtPriceE4, fmtShareE8, type DecStr, type E4Str, type E8Str } from '@/lib/num';

interface NumCommon {
  readonly signed?: boolean;
  readonly dir?: 'up' | 'down';
  /** Minimum fraction digits, for decimal alignment within a column (see columnFracDigits). */
  readonly frac?: number;
}

/** Discriminated by unit so a value of the wrong scale fails to compile. */
export type NumProps =
  | (NumCommon & { readonly kind?: 'int'; readonly value: DecStr | string | null | undefined })
  | (NumCommon & { readonly kind: 'e4'; readonly value: E4Str | string | null | undefined })
  | (NumCommon & { readonly kind: 'price'; readonly value: E4Str | string | null | undefined })
  | (NumCommon & { readonly kind: 'e8'; readonly value: E8Str | string | null | undefined });

function format(props: NumProps): string {
  const opts = { signed: props.signed ?? false, ...(props.frac !== undefined ? { minFrac: props.frac } : {}) };
  switch (props.kind) {
    case 'e4':
      return fmtMoneyE4(props.value, opts);
    case 'price':
      return fmtPriceE4(props.value, opts);
    case 'e8':
      return fmtShareE8(props.value, opts);
    default:
      return fmtInt(props.value, opts);
  }
}

export function Num(props: NumProps) {
  const { value, dir } = props;
  const nullish = value === null || value === undefined;
  return (
    <span
      className="qp-num"
      data-raw={nullish ? '' : value}
      data-null={nullish ? 'true' : undefined}
      data-dir={nullish ? undefined : dir}
    >
      {format(props)}
    </span>
  );
}
