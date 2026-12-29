// The owner's Users page. Text goes in with textContent only: an email
// address is something a stranger typed.
const $ = id => document.getElementById(id);
const STATUS = {active: 'Active', pending: 'Waiting for you', blocked: 'Blocked'};

async function call(path, body) {
  const o = {credentials: 'same-origin', cache: 'no-store'};
  if (body) Object.assign(o, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  const r = await fetch(path, o);
  if (r.status === 401) location.replace('/account');
  const d = await r.json();
  if (!r.ok) throw new Error(d.message || 'That did not work.');
  return d;
}

function row(email, status, ...buttons) {
  const div = document.createElement('div');
  div.style.cssText = 'display:flex;align-items:center;gap:12px;padding:12px 0;flex-wrap:wrap';
  const name = document.createElement('strong');
  name.style.cssText = 'flex:1;min-width:200px;overflow-wrap:anywhere';
  name.textContent = email;
  const state = document.createElement('span');
  state.textContent = status;
  div.append(name, state);
  for (const [label, act] of buttons) {
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'btn btn-sm'; b.textContent = label;
    b.setAttribute('aria-label', label + ' ' + email);
    b.onclick = async () => {
      b.disabled = true;
      try { const d = await act(); await load(); $('note').textContent = (d && d.message) || ''; }
      catch (e) { $('note').textContent = e.message; b.disabled = false; }
    };
    div.append(b);
  }
  return div;
}

// Easy to read out: no 0/O or 1/l/I. 16 characters from 32 is 80 random bits.
function suggest() {
  const from = 'abcdefghjkmnpqrstuvwxyz23456789X';
  const text = [...crypto.getRandomValues(new Uint8Array(16))].map(n => from[n % 32]).join('');
  return text.match(/.{4}/g).join('-');
}

let signInUrl = '';
function showDetails(title, email, password) {
  $('made-title').textContent = title;
  $('details').textContent = 'Sign in: ' + signInUrl + '\nEmail: ' + email + '\nPassword: ' + password;
  $('made').hidden = false;
  $('copy').textContent = 'Copy details';
  $('made-title').focus();
}

async function newPassword(u) {
  if (!confirm('Give ' + u.email + ' a new password? Their old one stops working and they are signed out.')) return null;
  const password = suggest();
  await call('/account/api/users/' + u.id + '/password', {password});
  showDetails('New password for ' + u.email, u.email, password);
  return null;
}

async function load() {
  const d = await call('/account/api/users');
  signInUrl = d.sign_up_url;
  $('how').textContent = d.sign_up_ready
    ? 'Then send them this link to create their account: ' + d.sign_up_url + '#sign-up'
    : 'New accounts are not set up yet: SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY are missing from .env.';
  const act = (id, what) => () => call('/account/api/users/' + id + '/' + what, {});
  $('list').replaceChildren(
    row(d.owner, 'Admin (you)'),
    ...d.users.map(u => row(u.email, STATUS[u.status],
      ...(u.status === 'active' ? [['New password', () => newPassword(u)]] : []),
      ...(u.status === 'active' ? [] : [[u.status === 'pending' ? 'Approve' : 'Unblock', act(u.id, 'approve')]]),
      ...(u.status === 'blocked' ? [] : [['Block', () => confirm('Block ' + u.email + '? They are signed out and their sending stops. Their data is kept.')
        ? act(u.id, 'block')() : null]]))),
    ...d.invites.map(e => row(e, 'Added, not signed up yet',
      ['Remove', () => call('/account/api/invites/remove', {email: e})])));
}

$('create').addEventListener('submit', async e => {
  e.preventDefault();
  const email = $('new-email').value.trim(), password = $('new-password').value;
  const button = $('create').querySelector('[type=submit]');
  button.disabled = true;
  $('note').textContent = '';
  try {
    await call('/account/api/users', {email, password});
    await load();
    showDetails(email + ' can sign in now', email, password);
    $('new-email').value = '';
    $('new-password').value = suggest();
  } catch (err) { $('note').textContent = err.message; }
  finally { button.disabled = false; }
});
$('suggest').onclick = () => { $('new-password').value = suggest(); };
$('copy').onclick = async () => {
  try { await navigator.clipboard.writeText($('details').textContent); $('copy').textContent = 'Copied'; }
  catch { $('note').textContent = 'Copying is blocked here. Select the text and copy it.'; }
};
$('invite').addEventListener('submit', async e => {
  e.preventDefault();
  try {
    const d = await call('/account/api/users', {email: $('invite-email').value});
    await load();
    $('note').textContent = d.status === 'active' ? 'They can sign in now.' : 'Added. Send them the sign-up link.';
    $('invite-email').value = '';
  } catch (err) { $('note').textContent = err.message; }
});
$('new-password').value = suggest();
load().catch(e => { $('note').textContent = e.message; });
