# Orqad Reach — setup

ORQAD AI (Reach): AI-Powered Outreach & Reactivation.
Repository: https://github.com/zaindgr8/orqadai_reach

## Install

```bash
git clone https://github.com/zaindgr8/orqadai_reach.git
cd orqadai_reach
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
cp -n .env.example .env   # add keys to .env; never paste secrets in chat
```

Python 3.11+ is required.

## Then

```bash
orqad-reach train https://orqadcrm.devmatesolutions.com
orqad-reach signals --confirm free
orqad-reach dashboard --port 5556
```

Use a port that does not clash with any other local instance.

Notes:
- Needs the Claude Pro/Max CLI signed in, or the Codex CLI, a sending
  mailbox with warmup, and an address checker (Reoon free 600/mo
  recommended) — without a verifier, found addresses are guesses and are
  never sent.
- Configuration lives in `orqad-reach.yaml` (your edits belong in
  `orqad-reach.local.yaml`); data lives in `data/orqad-reach.db`.
- Nothing sends by default without approval.
