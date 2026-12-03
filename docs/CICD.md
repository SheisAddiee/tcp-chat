# CI/CD pipeline

File: `.github/workflows/pipeline.yml` (GitHub Actions).

```mermaid
flowchart LR
    P[git push] --> L[1. Lint<br/>pyflakes, bash -n]
    L --> T[2. Test<br/>68 tests on Linux 3.10, 3.12<br/>and Windows 3.12]
    T -->|branch main only| D[3. Deploy<br/>copy commit to VM<br/>update.sh restarts services]
    D -->|healthy| S[4. Smoke test<br/>HTTPS + TCP 5000<br/>from the internet]
    D -->|unhealthy| R[automatic rollback<br/>to previous version]
```

| Stage | What runs | Fails when |
|---|---|---|
| 1. Lint | `pyflakes` on all Python files, `bash -n` on the deploy scripts | syntax error, undefined or unused name |
| 2. Test | the full unit test suite on Ubuntu (Python 3.10 and 3.12) and Windows (3.12) | any test fails |
| 3. Deploy | copies the exact commit to the VM over SSH, runs `deploy/update.sh` | the new version doesn't pass its health check (it is then rolled back) |
| 4. Smoke test | `deploy/smoke_test.py` from GitHub's servers: `/healthz`, `/version.json` = the new commit, a real TCP request to port 5000, the chat page | the live site isn't serving the new version |

- **CI** (stages 1–2) runs on every push and pull request, on any branch.
- **CD** (stages 3–4) runs only for pushes to `main`, and only after CI passes.
- A pull request can never deploy.
- `release.yml` is separate: pushing a `v*` tag builds `tcp-chat.exe`.

### How a deploy works (`deploy/update.sh`)

1. Copies the running code to `/opt/tcp-chat/.previous` (the rollback point).
2. Installs the new code, writes the commit id to `/opt/tcp-chat/VERSION`, updates the Python packages.
3. Restarts `chat-server` and `chat-gateway`.
4. Health check for up to 20 s:
   - both services are running;
   - `/healthz` answers (the gateway reaches the TCP server);
   - `/version.json` shows the **new** commit id.
5. If the check fails, it restores `.previous`, restarts the services, and exits with an error, so the pipeline turns red.

`.env` (Giphy key, TURN secret) and `media/` are never touched. Secrets stay
on the VM and in GitHub's encrypted secrets, never in the repository.

## One-time setup

You need to do this once. Use PowerShell on your laptop.

### 1. Make a deploy-only SSH key

Don't give GitHub your `.pem`. Make a separate key that you can delete any time.

```powershell
ssh-keygen -t ed25519 -f "$HOME\.ssh\tcpchat_deploy" -C "github-actions-deploy"
```

Press **Enter** twice when asked for a passphrase (leave it empty; GitHub can't type one).

### 2. Let that key log in to the VM

```powershell
Get-Content "$HOME\.ssh\tcpchat_deploy.pub" | ssh tcpchat "cat >> ~/.ssh/authorized_keys"
ssh -i "$HOME\.ssh\tcpchat_deploy" azureuser@102.37.218.84 "sudo -n true && echo deploy-key-ok"
```

The second line must print `deploy-key-ok`.

### 3. Get the VM's fingerprint

```powershell
ssh-keyscan -H 102.37.218.84
```

Copy all the lines it prints. They let GitHub check it is talking to your real VM.

### 4. Add the secrets on GitHub

Open your repo → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**:

| Name | Value |
|---|---|
| `VM_HOST` | `102.37.218.84` |
| `VM_USER` | `azureuser` |
| `VM_SSH_KEY` | the whole private key. Copy it with `Get-Content -Raw "$HOME\.ssh\tcpchat_deploy" \| Set-Clipboard`, then paste |
| `VM_KNOWN_HOSTS` | the lines from step 3 |

Under the **Variables** tab, `CHAT_PUBLIC_HOST` should already be `dessy-tcpchat.duckdns.org` (it was added for the `.exe` release).

### 5. Make sure GitHub can reach port 22

GitHub's servers connect from changing addresses. If your Azure network rule for port 22 only allows **My IP**, the deploy stage can't connect.

In Azure: VM → **Networking** → the SSH (22) rule → set **Source** to **Any**. Password login is off on Azure Ubuntu VMs, so only someone holding one of your keys can get in.

### 6. Run it

```powershell
git add .
git commit -m "Add CI/CD pipeline"
git push
```

On GitHub, open **Actions** → **CI/CD pipeline** and watch the four stages go green. **Run workflow** on the same page re-deploys `main` without a new commit.

## Showing it to the lecturer

1. Make a visible change, e.g. the subtitle text in `web/static/index.html`, then commit and push.
2. Open the **Actions** tab and narrate: lint → tests on Linux and Windows → deploy → smoke test.
3. Open `https://dessy-tcpchat.duckdns.org/version.json` and show that it matches the commit id. Reload the site to show the change.
4. **Optional, rollback:** push a commit that breaks `server.py`. Stage 2 stops it before it reaches the server. That is CI doing its job.

## If a stage fails

| Stage | Look for | Usual fix |
|---|---|---|
| Deploy: "Deploy skipped" warning | secrets missing | step 4 |
| Deploy: `Connection timed out` | NSG blocks GitHub on port 22 | step 5 |
| Deploy: `Permission denied (publickey)` | key not on the VM, or wrong secret | redo steps 2 and 4 |
| Deploy: `sudo: a password is required` | user lacks passwordless sudo | use `azureuser` (Azure gives it passwordless sudo) |
| Deploy: "not set up yet" | `/opt/tcp-chat` missing | run `sudo bash deploy/publish_web.sh dessy-tcpchat.duckdns.org` once on the VM |
| Smoke test: version mismatch | an old process still serving | `sudo systemctl restart chat-gateway` on the VM, then **Run workflow** |
