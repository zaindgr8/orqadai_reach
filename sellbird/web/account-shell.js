// Loaded only behind `sellbird accounts`: the sign-in is a cookie this script
// can't read, so API calls must carry it, and a lost session goes to sign-in.
(function () {
  const plainFetch = window.fetch.bind(window);
  window.fetch = function (url, opts) {
    const target = new URL(typeof url === 'string' ? url : url.url || String(url), window.location.href);
    if (target.origin !== window.location.origin) return plainFetch(url, opts);
    return plainFetch(url, Object.assign({}, opts, {credentials: 'same-origin'})).then(r => {
      if (r.status === 401) window.location.replace('/account');
      return r;
    });
  };
  function post(path) {
    return window.fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
  }
  window.addEventListener('DOMContentLoaded', async () => {
    window.signOut = async () => { await post('/account/sign-out'); window.location.replace('/account'); };
    const r = await window.fetch('/account/me');
    if (!r.ok) return;
    const me = await r.json();
    const tools = document.querySelector('.brand-tools');
    if (!tools) return;
    const button = tools.querySelector('[aria-label="Sign out"]');
    if (button) button.title = 'Sign out ' + me.email;
    if (!me.owner) return;
    const a = document.createElement('a');
    a.className = 'btn btn-secondary btn-sm';
    a.href = '/account/users';
    a.textContent = me.waiting ? 'Users (' + me.waiting + ' waiting)' : 'Users';
    tools.prepend(a);
  });
})();
