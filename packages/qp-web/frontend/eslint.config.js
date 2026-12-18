import js from '@eslint/js';
import reactHooks from 'eslint-plugin-react-hooks';
import globals from 'globals';
import tseslint from 'typescript-eslint';

// Source-level CSP fence: the built bundle is never scanned for these (React/router ship such strings),
// so the rules must hold for every file we author.
const CSP_SYNTAX = [
  { selector: 'ImportExpression', message: 'Dynamic import() is forbidden: the console ships as a single entry.' },
  { selector: "JSXAttribute[name.name='dangerouslySetInnerHTML']", message: 'Render platform text as text nodes.' },
  { selector: "MemberExpression[property.name=/^(innerHTML|outerHTML)$/]", message: 'HTML injection is forbidden.' },
  { selector: "CallExpression[callee.property.name='insertAdjacentHTML']", message: 'HTML injection is forbidden.' },
  { selector: "MemberExpression[object.name='document'][property.name=/^(cookie|write|writeln)$/]", message: 'No cookies, no document.write.' },
  { selector: "JSXOpeningElement[name.name=/^(style|script|link|iframe|object)$/]", message: 'CSP: no inline <style>/<script> or embedded documents.' },
  { selector: "CallExpression[callee.property.name='setAttribute'][arguments.0.value=/^(style|on.*)$/]", message: 'CSP: use CSSOM / React handlers.' },
  { selector: "CallExpression[callee.object.name='document'][callee.property.name='createElement'][arguments.0.value='style']", message: 'CSP: no <style> elements.' },
  { selector: "ImportDeclaration[source.value='lucide-react'] > ImportNamespaceSpecifier", message: 'Use named imports from lucide-react.' },
];

// §4.2 Numeric fence: only allowed in src/lib/{num,time,json}/** and src/lib/realtime/watchdog.ts.
// Global-object forms (globalThis/window/self.Number(), .parseFloat(), .Number.parseInt(), .Math.round(), ...) are
// fenced too, so the fence cannot be bypassed by qualifying the name.
const GLOBAL_OBJECT = '/^(globalThis|window|self)$/';
const NUMERIC_SYNTAX = [
  { selector: "CallExpression[callee.name='Number']", message: 'Numeric fence: Number() is only allowed in src/lib/{num,time,json} or watchdog.ts.' },
  { selector: "CallExpression[callee.name=/^(parseInt|parseFloat|BigInt)$/]", message: 'Numeric fence: parseInt/parseFloat/BigInt are only allowed in src/lib/{num,time,json} or watchdog.ts.' },
  { selector: "CallExpression[callee.object.name='Number'][callee.property.name=/^(parseInt|parseFloat)$/]", message: 'Numeric fence: Number.parseInt/parseFloat are only allowed in src/lib/{num,time,json} or watchdog.ts.' },
  { selector: "UnaryExpression[operator='+']", message: 'Numeric fence: unary + coercion is forbidden outside src/lib/{num,time,json} or watchdog.ts.' },
  { selector: "CallExpression[callee.object.name='Math'][callee.property.name=/^(round|floor|trunc|ceil)$/]", message: 'Numeric fence: Math.{round,floor,trunc,ceil} are only allowed in src/lib/{num,time,json} or watchdog.ts.' },
  { selector: `CallExpression[callee.object.name=${GLOBAL_OBJECT}][callee.property.name=/^(Number|parseInt|parseFloat|BigInt)$/]`, message: 'Numeric fence: globalThis/window Number()/parseInt/parseFloat/BigInt are only allowed in src/lib/{num,time,json} or watchdog.ts.' },
  { selector: `CallExpression[callee.object.object.name=${GLOBAL_OBJECT}][callee.object.property.name='Number'][callee.property.name=/^(parseInt|parseFloat)$/]`, message: 'Numeric fence: globalThis/window Number.parseInt/parseFloat are only allowed in src/lib/{num,time,json} or watchdog.ts.' },
  { selector: `CallExpression[callee.object.object.name=${GLOBAL_OBJECT}][callee.object.property.name='Math'][callee.property.name=/^(round|floor|trunc|ceil)$/]`, message: 'Numeric fence: globalThis/window Math.{round,floor,trunc,ceil} are only allowed in src/lib/{num,time,json} or watchdog.ts.' },
];

// §4.2 JSON.parse fence: only allowed in src/lib/{api,json}/**.
const JSON_PARSE_SYNTAX = [
  { selector: "CallExpression[callee.object.name='JSON'][callee.property.name='parse']", message: 'JSON fence: JSON.parse is only allowed in src/lib/{api,json}/**.' },
];

// §4.2 JSON.stringify fence: only allowed in src/lib/api/** and src/lib/json/wire.ts.
const JSON_STRINGIFY_SYNTAX = [
  { selector: "CallExpression[callee.object.name='JSON'][callee.property.name='stringify']", message: 'JSON fence: JSON.stringify is only allowed in src/lib/api/** or src/lib/json/wire.ts.' },
];

const BASE_RESTRICTED_PATHS = [
  { name: 'radix-ui', message: 'Use the individual @radix-ui/react-* packages (see the allowed list).' },
  { name: 'lightweight-charts', message: 'No time-series view exists yet; charts are out of scope.' },
];

const BASE_RESTRICTED_PATTERNS = [
  {
    group: ['@radix-ui/react-{dialog,alert-dialog,popover,select,dropdown-menu,menu,context-menu,menubar,navigation-menu,scroll-area}'],
    message: 'Injects <style> via react-remove-scroll; use native <dialog>/<select>/popover.',
  },
];

// The layer fences below match the `@/` alias. A parent-relative import ("../components/...", "../domain/...",
// "../other-feature/...") would bypass them, so outside src/lib every cross-directory import goes through `@/`.
const RELATIVE_PARENT_PATTERN = {
  regex: '^\\.\\./',
  message: 'Import across directories through the @/ alias so the layer fences apply (no ../ imports).',
};

// Inside src/lib, ../ stays allowed between lib modules (lib/time -> ../num) but may never climb out of the layer.
const LIB_RELATIVE_ESCAPE_PATTERN = {
  regex: '^(\\.\\./)+(components|features|hooks|app)(/|$)',
  message: 'Layer fence: src/lib cannot import components, hooks, features, or app (relative path).',
};

const LAYERED_PATTERNS = [...BASE_RESTRICTED_PATTERNS, RELATIVE_PARENT_PATTERN];

export default tseslint.config(
  { ignores: ['node_modules/**', 'coverage/**', 'test-results/**'] },
  {
    files: ['src/**/*.{ts,tsx}', 'vite.config.ts'],
    extends: [js.configs.recommended, ...tseslint.configs.strict],
    languageOptions: { ecmaVersion: 2022, globals: { ...globals.browser } },
    plugins: { 'react-hooks': reactHooks },
    rules: {
      ...reactHooks.configs.flat.recommended.rules,
      'no-eval': 'error',
      'no-implied-eval': 'error',
      'no-new-func': 'error',
      'no-restricted-syntax': [
        'error',
        ...CSP_SYNTAX,
        ...NUMERIC_SYNTAX,
        ...JSON_PARSE_SYNTAX,
        ...JSON_STRINGIFY_SYNTAX,
      ],
      'no-restricted-imports': [
        'error',
        { paths: BASE_RESTRICTED_PATHS, patterns: LAYERED_PATTERNS },
      ],
    },
  },
  // §4.2 Allow numeric primitives in src/lib/{num,time,json}/** and src/lib/realtime/watchdog.ts
  {
    files: ['src/lib/num/**/*.ts', 'src/lib/time/**/*.ts', 'src/lib/realtime/watchdog.ts'],
    rules: {
      'no-restricted-syntax': ['error', ...CSP_SYNTAX, ...JSON_PARSE_SYNTAX, ...JSON_STRINGIFY_SYNTAX],
    },
  },
  // §4.2 Allow numeric + JSON.parse in src/lib/json/** (JSON.stringify remains banned except wire.ts)
  {
    files: ['src/lib/json/**/*.ts'],
    rules: {
      'no-restricted-syntax': ['error', ...CSP_SYNTAX, ...JSON_STRINGIFY_SYNTAX],
    },
  },
  // §4.2 Allow numeric + JSON.parse + JSON.stringify in src/lib/json/wire.ts
  {
    files: ['src/lib/json/wire.ts'],
    rules: {
      'no-restricted-syntax': ['error', ...CSP_SYNTAX],
    },
  },
  // §4.2 Allow JSON.parse + JSON.stringify in src/lib/api/** (numeric remains banned)
  {
    files: ['src/lib/api/**/*.ts'],
    rules: {
      'no-restricted-syntax': ['error', ...CSP_SYNTAX, ...NUMERIC_SYNTAX],
    },
  },
  // §4.1 Layer fence: lib/** is pure logic (no React/components/hooks/features/app)
  {
    files: ['src/lib/**/*.ts'],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: [
            ...BASE_RESTRICTED_PATHS,
            { name: 'react', message: 'Layer fence: src/lib cannot import React.' },
            { name: 'react-dom', message: 'Layer fence: src/lib cannot import React DOM.' },
            { name: 'react-router', message: 'Layer fence: src/lib cannot import react-router.' },
          ],
          patterns: [
            ...BASE_RESTRICTED_PATTERNS,
            LIB_RELATIVE_ESCAPE_PATTERN,
            {
              group: ['@/components/**', '@/features/**', '@/hooks/**', '@/app/**'],
              message: 'Layer fence: src/lib cannot import components, hooks, features, or app.',
            },
          ],
        },
      ],
    },
  },
  // §4.1 Layer fence: hooks -> lib only
  {
    files: ['src/hooks/**/*.{ts,tsx}'],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: BASE_RESTRICTED_PATHS,
          patterns: [
            ...LAYERED_PATTERNS,
            {
              group: ['@/components/**', '@/features/**', '@/app/**'],
              message: 'Layer fence: src/hooks may only import from src/lib and src/types.',
            },
          ],
        },
      ],
    },
  },
  // §4.1 Layer fence: components/ui -> lib only
  {
    files: ['src/components/ui/**/*.{ts,tsx}'],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: BASE_RESTRICTED_PATHS,
          patterns: [
            ...LAYERED_PATTERNS,
            {
              group: ['@/components/domain/**', '@/features/**', '@/hooks/**', '@/app/**'],
              message: 'Layer fence: components/ui cannot import domain components, hooks, features, or app.',
            },
          ],
        },
      ],
    },
  },
  // §4.1 Layer fence: components/domain -> components/ui, hooks, lib
  {
    files: ['src/components/domain/**/*.{ts,tsx}'],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: BASE_RESTRICTED_PATHS,
          patterns: [
            ...LAYERED_PATTERNS,
            {
              group: ['@/features/**', '@/app/**'],
              message: 'Layer fence: components/domain cannot import features or app.',
            },
          ],
        },
      ],
    },
  },
  // §4.1 Layer fence: features/* cannot import sibling features (except shared resume-manual) or app
  {
    files: ['src/features/**/*.{ts,tsx}'],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: BASE_RESTRICTED_PATHS,
          patterns: [
            ...LAYERED_PATTERNS,
            {
              group: ['@/app/**'],
              message: 'Layer fence: features cannot import from app.',
            },
            {
              group: ['@/features/*', '@/features/*/**', '!@/features/resume-manual', '!@/features/resume-manual/**'],
              message: 'Layer fence: features/* cannot import sibling features (share via components/domain or features/resume-manual).',
            },
          ],
        },
      ],
    },
  },
  {
    files: ['src/**/*.test.{ts,tsx}', 'vite.config.ts'],
    languageOptions: { globals: { ...globals.node } },
    rules: {
      'no-restricted-syntax': ['error', ...CSP_SYNTAX],
    },
  },
  {
    files: ['public/**/*.js'],
    extends: [js.configs.recommended],
    languageOptions: { ecmaVersion: 5, sourceType: 'script', globals: { ...globals.browser } },
    rules: { 'no-eval': 'error', 'no-new-func': 'error', 'no-unused-vars': ['error', { caughtErrors: 'none' }] },
  },
  {
    files: ['scripts/**/*.mjs', 'eslint.config.js'],
    extends: [js.configs.recommended],
    languageOptions: { ecmaVersion: 2022, sourceType: 'module', globals: { ...globals.node } },
  },
);
