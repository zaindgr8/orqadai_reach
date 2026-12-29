// Sign in, sign up, and choosing a new password (behind `sellbird accounts`).
const $ = id => document.getElementById(id);
const MODES = {
  'sign-in': {title: 'Sign in', button: 'Sign in', path: '/account/sign-in'},
  'sign-up': {title: 'Create your account', button: 'Create account', path: '/account/sign-up',
              note: 'You get your own private workspace: your own leads, emails and inbox.'},
  'forgot': {title: 'Forgot your password?', button: 'Email me a link', path: '/account/forgot',
             note: 'We will email you a link to choose a new one.'},
  'new-password': {title: 'Choose a new password', button: 'Save password', path: '/account/new-password'},
};
let mode = 'sign-in', recovery = '';

function show(next, note) {
  mode = MODES[next] ? next : 'sign-in';
  const m = MODES[mode];
  $('title').textContent = m.title;
  $('submit').textContent = m.button;
  $('note').textContent = note || m.note || '';
  $('email-row').hidden = mode === 'new-password';
  $('email').required = mode !== 'new-password';
  $('password-row').hidden = mode === 'forgot';
  $('password').required = mode !== 'forgot';
  $('password').autocomplete = mode === 'sign-in' ? 'current-password' : 'new-password';
  $('password').minLength = mode === 'sign-up' || mode === 'new-password' ? 8 : 0;
  $('link-a').textContent = mode === 'sign-in' ? 'Create an account' : 'Back to sign in';
  $('link-a').href = mode === 'sign-in' ? '#sign-up' : '#sign-in';
  $('link-b').hidden = mode !== 'sign-in';
}

// The links Supabase emails come back here with the answer in the fragment.
// It holds a sign-in token: take it out of the address bar at once.
function readFragment() {
  const raw = location.hash.slice(1);
  if (!raw.includes('=')) return show(raw || 'sign-in');
  const p = new URLSearchParams(raw);
  history.replaceState(null, '', '/account');
  if (p.get('type') === 'recovery' && p.get('access_token')) {
    recovery = p.get('access_token');
    return show('new-password');
  }
  if (p.get('error') || p.get('error_code')) return show('sign-in', 'That link has expired or was already used. Try signing in, or ask for a new one.');
  show('sign-in', 'Your email is confirmed. Sign in to continue.');
}

$('form').addEventListener('submit', async e => {
  e.preventDefault();
  const body = {};
  if (mode !== 'new-password') body.email = $('email').value;
  if (mode !== 'forgot') body.password = $('password').value;
  if (mode === 'new-password') body.access_token = recovery;
  $('submit').disabled = true;
  $('note').textContent = 'One moment…';
  try {
    const r = await fetch(MODES[mode].path, {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body), credentials: 'same-origin', cache: 'no-store'});
    const d = await r.json();
    if (!d.success) { $('note').textContent = d.message || 'That did not work. Try again.'; return; }
    $('password').value = '';
    if (mode === 'sign-in') { location.replace('/'); return; }
    recovery = '';
    history.replaceState(null, '', '/account');
    show('sign-in', d.message);
  } catch {
    $('note').textContent = 'Orqad Reach is not answering. Check that it is running and try again.';
  } finally { $('submit').disabled = false; }
});
window.addEventListener('hashchange', readFragment);
readFragment();
