/**
 * URL base support + login-expiry handling. Loaded first, before every
 * other script on every page (see base.html) — everything below depends
 * on window.APP_URL_BASE being set before any other script runs.
 *
 * URL base (see app/config.py's `url_base` setting — the same idea as
 * Sonarr/Radarr/Lidarr's "URL Base": the whole app can be served under a
 * path prefix, e.g. /music-helper/*, for reverse-proxy subpath deployment
 * with no path-rewriting needed):
 *
 * `fetch()` is patched here so the ~20+ `fetch('/api/v1/...')` calls
 * scattered across every page's JS don't each need to remember to
 * prepend the prefix by hand — one bug-prone thing to get right in one
 * place, instead of N places. Anything NOT going through fetch()
 * (hardcoded <a href> in templates, dynamically-built href/src strings
 * in JS for things like the Library page's album links or cover art
 * <img> src) still needs — and has — `${window.APP_URL_BASE}` prepended
 * explicitly at each call site, since there's no equivalent hook for
 * "every string that looks like a URL." Prefixing is skipped entirely
 * when URL_BASE isn't set (the default).
 *
 * Login expiry (see app/ui/auth.py): the protected APIs answer a
 * logged-out request with 401 + `X-Login-Required: 1`. When any fetch()
 * sees that header, the browser is sent to the login page, with `next`
 * set so signing back in lands on the page that was open. Other 401s
 * (e.g. an upstream service rejecting an API key) are left alone.
 */

(function () {
  const BASE = document.documentElement.dataset.urlBase || '';
  window.APP_URL_BASE = BASE;

  let redirecting = false;
  function toLogin() {
    if (redirecting) return;
    redirecting = true;
    let here = window.location.pathname;
    if (BASE && here.startsWith(BASE)) here = here.slice(BASE.length) || '/';
    const next = here + window.location.search;
    window.location.assign(
      BASE + '/login?expired=1' + (next !== '/' ? '&next=' + encodeURIComponent(next) : ''),
    );
  }

  const nativeFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    if (BASE && typeof input === 'string' && input.startsWith('/') && !input.startsWith(BASE + '/')) {
      input = BASE + input;
    }
    return nativeFetch(input, init).then(function (res) {
      if (res.status === 401 && res.headers.get('X-Login-Required') === '1') toLogin();
      return res;
    });
  };
})();
