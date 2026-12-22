---
paths:
  - "deploy/**"
  - "deploy.sh"
---

# Deployment

Production runs on a **shared Debian VPS** (other apps coexist on the same host). Ansible playbook in `deploy/`; the standard entry point is `./deploy.sh` at the repo root — the same script shape used by the other Axiolo deploys (`sitechecker`, `octoping`). It reads the vault password from `deploy/vault_secret`, prompts for the VPS sudo password (or takes `BECOME_PASSWORD`), warns if the local branch differs from origin, and supports `--check` / `--branch` / `--tags` / `--limit` (`--help` for the full list). `make deploy-check` / `make deploy-apply` delegate to it. See `deploy/README.md` for the full runbook.

**Builds happen on the server**: the playbook pulls the repo to `/opt/pulse/source`, then runs `uv sync` (backend) and `npm ci && npm run build` (frontend) there. Don't reintroduce building locally and copying with rsync.

**Critical constraint, baked into every role:** Ansible only performs narrow shared-host setup: install missing apt packages with `state: present` (no upgrades, no third-party repositories — `nodejs` + `npm` come from Debian apt, not NodeSource), and start/enable Postgres + nginx. The other roles (`postgres-pulse`, `backend`, `frontend`, `nginx-site`, `tls`) are scoped to their own paths/units/DB/roles only. First-run command is always `./deploy.sh --check` (wraps `ansible-playbook … --check --diff`) so the operator can read every diff before applying.

If you're editing Ansible: anything outside prerequisite package installation/service start and Pulse's owned paths (`/opt/pulse/`, `/etc/pulse/`, `/var/www/pulse/`, `/var/lib/pulse/`, `/etc/nginx/sites-available/pulse`, `pulse-api.service`, `pulse_*` DB roles, the `pulse` database) is a bug — even if the playbook syntax-checks clean. Pre-existing other apps depend on the rest of the box being untouched.

The repo is cloned on the VPS via the operator's `~/.ssh/github_deploy_key` — the same SSH key already used by `image-compressor`, `sitechecker`, and `octoping`. It has access to all Axiolo-Marketing repos, so no per-repo Deploy Key is needed. The preflight role copies it to `/etc/pulse/deploy_key` (0600, pulse-owned), and the backend role's `ansible.builtin.git` task uses `key_file:` against that path.
