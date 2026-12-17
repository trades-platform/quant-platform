import { useId, useState } from 'react';

import { Input } from '@/components/ui/Input';
import { parseFixed, type DecStr, type ParseFixedErr } from '@/lib/num';

const ERR_TEXT: Record<ParseFixedErr, string> = {
  FORMAT: '格式不正确：只接受普通十进制数（不支持科学计数法、全角数字或 +）',
  PRECISION: '小数位超出该字段精度（不会自动舍入）',
  RANGE: '超出允许范围',
};

export interface FixedInputProps {
  readonly label: string;
  readonly scale: 0 | 4 | 8;
  readonly defaultText?: string;
  readonly min?: DecStr | string;
  readonly max?: DecStr | string;
  readonly placeholder?: string;
  /** Receives the scaled canonical integer string, or null while the text is invalid or empty. */
  readonly onValue: (value: DecStr | null) => void;
}

/** Decimal text input: never type="number"; emits branded scaled strings, never JS numbers. */
export function FixedInput({ label, scale, defaultText = '', min, max, placeholder, onValue }: FixedInputProps) {
  const id = useId();
  const errId = useId();
  const [text, setText] = useState(defaultText);
  const bounds = { ...(min !== undefined ? { min } : {}), ...(max !== undefined ? { max } : {}) };
  const parse = (t: string) => (t.trim() === '' ? null : parseFixed(t.trim(), scale, bounds));
  const parsed = parse(text);
  const err = parsed && !parsed.ok ? ERR_TEXT[parsed.err] : null;
  return (
    <span className="qp-field">
      <label htmlFor={id} className="qp-label">
        {label}
      </label>
      <Input
        id={id}
        type="text"
        inputMode="decimal"
        autoComplete="off"
        spellCheck={false}
        className="qp-fixed-input"
        value={text}
        placeholder={placeholder}
        aria-invalid={err ? true : undefined}
        aria-describedby={err ? errId : undefined}
        onChange={(e) => {
          const next = e.currentTarget.value;
          setText(next);
          const r = parse(next);
          onValue(r && r.ok ? r.v : null);
        }}
      />
      {err ? (
        <span id={errId} className="qp-field-err">
          {err}
        </span>
      ) : null}
    </span>
  );
}
