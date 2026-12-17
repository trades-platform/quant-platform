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
];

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
      'no-restricted-syntax': ['error', ...CSP_SYNTAX],
      'no-restricted-imports': ['error', { paths: [
        { name: 'radix-ui', message: 'Use the individual @radix-ui/react-* packages (see the allowed list).' },
        { name: 'lightweight-charts', message: 'No time-series view exists yet; charts are out of scope.' },
      ], patterns: [{ group: ['@radix-ui/react-{dialog,alert-dialog,popover,select,dropdown-menu,menu,context-menu,menubar,navigation-menu,scroll-area}'], message: 'Injects <style> via react-remove-scroll; use native <dialog>/<select>/popover.' }] }],
    },
  },
  {
    files: ['src/**/*.test.{ts,tsx}', 'vite.config.ts'],
    languageOptions: { globals: { ...globals.node } },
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
