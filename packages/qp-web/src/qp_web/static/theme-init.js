// Runs synchronously before first paint (classic script; CSP forbids inline scripts).
// Never follows the OS colour scheme: the light theme is the default unless the operator chose otherwise.
(function () {
  var root = document.documentElement;
  var theme = 'warm-paper';
  var density = 'standard';
  try {
    if (window.localStorage.getItem('qp.web.theme') === 'warm-charcoal') theme = 'warm-charcoal';
    if (window.localStorage.getItem('qp.web.density') === 'compact') density = 'compact';
  } catch (e) {
    // storage unavailable: keep defaults
  }
  root.setAttribute('data-theme', theme);
  root.setAttribute('data-density', density);
})();
