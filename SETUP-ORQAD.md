# Orqad Reach — OrqadAI Emails install

Fresh copy of https://github.com/ethanplusai/sellbird.git (commit 6b118c6, 4 Dec 2026), placed here 10 Dec 2026.
This is separate from the existing ~/sellbird install (DevMate / USA setup, dashboard port 5555).
Use port 5556 for this Orqad instance so both can run.

## Install (run in Terminal)

cd "/Users/zainulabideen/Downloads/Software/OPENSOURCE/OrqadAI Emails"
python3.15 -m venv .venv && source .venv/bin/activate && pip install -e .

## Then

cp -n .env.example .env   # already done; add keys to .env, never paste secrets in chat
sellbird train https://orqadcrm.devmatesolutions.com
sellbird signals --confirm free
sellbird dashboard --port 5556

Notes:
- Python 3.11+ required; python3.15 is at /opt/homebrew/bin/python3.15 on this Mac. Do not use bare python3 (macOS 3.9).
- Needs Claude Pro/Max CLI signed in, or Codex CLI, a sending mailbox with warmup, and an address checker (Reoon free 600/mo recommended) — without a verifier, found addresses are guesses and are never sent.
- Nothing sends by default without approval.
