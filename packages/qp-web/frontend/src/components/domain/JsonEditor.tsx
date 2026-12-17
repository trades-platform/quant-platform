import { Braces, CircleAlert, CircleCheck } from 'lucide-react';
import { useId, useMemo } from 'react';

import { Textarea } from '@/components/ui/Textarea';
import { UiIcon } from '@/components/ui/UiIcon';
import { DEFAULT_MAX_LENGTH, JsonError, parseJson, type JsonValue } from '@/lib/json';

export type JsonCheck =
  | { readonly ok: true; readonly value: JsonValue }
  | {
      readonly ok: false;
      readonly code: string;
      readonly line: number;
      readonly col: number;
      readonly message: string;
    };

export interface CheckJsonOptions {
  /** Require the top-level value to be a JSON object (params / BookConfig). */
  readonly requireObject?: boolean;
  readonly maxLength?: number;
}

const CODE_TEXT: Readonly<Record<string, string>> = Object.freeze({
  DUPLICATE_KEY: '重复的键',
  TRAILING_DATA: '值之后还有多余内容',
  UNEXPECTED_TOKEN: '无法识别的记号（不允许 NaN/Infinity、单引号或未加引号的键）',
  BAD_NUMBER: '数字格式无效（不允许前导零或残缺小数/指数）',
  LONE_SURROGATE: '字符串含孤立代理项（无效 UTF-16）',
  CONTROL_CHAR: '字符串含未转义的控制字符',
  BAD_ESCAPE: '无效的转义序列',
  UNTERMINATED_STRING: '字符串未闭合',
  EXPECTED_KEY: '此处需要加引号的键',
  TOO_DEEP: '嵌套层级过深',
  TOO_LARGE: '文本过长',
  EMPTY: '内容为空',
  NOT_OBJECT: '顶层必须是 JSON 对象 {…}',
});

/** Explain a parse error position in operator terms (comments and trailing commas are the usual culprits). */
function hintAt(text: string, err: JsonError): string {
  const at = text.slice(err.pos);
  if (at.startsWith('//') || at.startsWith('/*')) return '不允许注释';
  if (/^[}\]]/.test(at) && /,\s*$/.test(text.slice(0, err.pos))) return '不允许尾逗号';
  if (err.code === 'EXPECTED_KEY' && /^\s*}/.test(at) && /,\s*$/.test(text.slice(0, err.pos))) return '不允许尾逗号';
  if (err.code === 'UNEXPECTED_TOKEN' && /^-?(?:NaN|Infinity)/.test(at)) return '不允许 NaN/Infinity';
  if (err.code === 'BAD_NUMBER' && /0$/.test(text.slice(0, err.pos))) return '不允许前导零';
  if (err.code.startsWith('EXPECTED_')) return `此处缺少 ${err.code.slice('EXPECTED_'.length)}`;
  return CODE_TEXT[err.code] ?? err.code;
}

/**
 * Strict lossless validation of operator JSON text (lib/json/lossless): duplicate keys, comments, trailing commas,
 * leading zeros, NaN/Infinity and lone surrogates are rejected. The text itself is never rewritten.
 */
export function checkJsonText(text: string, opts: CheckJsonOptions = {}): JsonCheck {
  if (text.trim() === '') return { ok: false, code: 'EMPTY', line: 1, col: 1, message: CODE_TEXT['EMPTY'] ?? 'EMPTY' };
  let value: JsonValue;
  try {
    value = parseJson(text, { maxLength: opts.maxLength ?? DEFAULT_MAX_LENGTH });
  } catch (err) {
    if (err instanceof JsonError) {
      return { ok: false, code: err.code, line: err.line, col: err.col, message: hintAt(text, err) };
    }
    return { ok: false, code: 'UNKNOWN', line: 1, col: 1, message: String(err) };
  }
  if (opts.requireObject && !(value instanceof Map)) {
    return { ok: false, code: 'NOT_OBJECT', line: 1, col: 1, message: CODE_TEXT['NOT_OBJECT'] ?? 'NOT_OBJECT' };
  }
  return { ok: true, value };
}

export interface JsonEditorProps {
  readonly label: string;
  /** Raw operator text; passed through verbatim (never JSON.parse/JSON.stringify round-tripped). */
  readonly value: string;
  readonly onChange?: (text: string) => void;
  readonly requireObject?: boolean;
  readonly readOnly?: boolean;
  readonly rows?: number;
  readonly hint?: string;
  readonly id?: string;
  readonly testId?: string;
}

/** Raw-text JSON editor with lossless strict validation and an exact line/column diagnosis. */
export function JsonEditor({
  label,
  value,
  onChange,
  requireObject = false,
  readOnly = false,
  rows = 12,
  hint = '原文直传：保存的就是此处文本，浏览器不重新序列化；整数精度不受影响。',
  id,
  testId,
}: JsonEditorProps) {
  const autoId = useId();
  const fieldId = id ?? autoId;
  const statusId = `${fieldId}-status`;
  const check = useMemo(() => checkJsonText(value, { requireObject }), [value, requireObject]);

  return (
    <div className="qp-field qp-field-wide" data-testid={testId} data-valid={check.ok ? 'true' : 'false'}>
      <label htmlFor={fieldId} className="qp-label inline-flex items-center gap-2">
        <UiIcon icon={Braces} size={16} />
        <span>{label}</span>
      </label>
      <Textarea
        id={fieldId}
        className="font-mono"
        value={value}
        rows={rows}
        readOnly={readOnly}
        spellCheck={false}
        autoComplete="off"
        autoCapitalize="off"
        wrap="off"
        aria-invalid={check.ok ? undefined : true}
        aria-describedby={statusId}
        onChange={(e) => onChange?.(e.currentTarget.value)}
      />
      {check.ok ? (
        <p id={statusId} className="m-0 inline-flex items-center gap-2 text-xs text-[var(--fg-2)]" role="status">
          <UiIcon icon={CircleCheck} size={14} />
          <span>JSON 有效 · {hint}</span>
        </p>
      ) : (
        <p id={statusId} className="qp-field-err m-0 inline-flex items-center gap-2" role="status" data-code={check.code}>
          <UiIcon icon={CircleAlert} size={14} />
          <span>
            第 {check.line} 行第 {check.col} 列 · {check.message}（<code>{check.code}</code>）
          </span>
        </p>
      )}
    </div>
  );
}
