import { html } from '../lib/preact.js';
import { NAV, sectionOf } from '../lib/router.js';

export function SkipLink() {
  return html`<a class="qp-skip" href="#qp-main">跳到主内容</a>`;
}

export function SideNav({ route, onNavigate }) {
  const active = sectionOf(route.name);
  return html`<nav class="qp-nav" aria-label="主导航">
    <ul>
      ${NAV.map(
        (item) => html`<li>
          <a href=${item.href} title=${item.label} aria-current=${item.route === active ? 'page' : undefined} onClick=${onNavigate}>
            <span class="qp-nav-glyph" aria-hidden="true">${item.glyph}</span>
            <span class="qp-nav-label">${item.label}</span>
          </a>
        </li>`,
      )}
    </ul>
  </nav>`;
}
