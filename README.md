# ExpiredDomains FR Watcher

This repo watches the ExpiredDomains.net `.fr` deleted list, then validates candidates with live DNS and AFNIC RDAP before sending a daily CSV by email.

## Flow

Every day the workflow:

1. opens `https://member.expireddomains.net/domains/expiredfr/?flast24=1`
2. reuses a persisted logged-in Playwright session
3. scrapes `Domain`, `DP`, and source availability status
4. checks live DNS
5. checks AFNIC RDAP only for domains with no DNS response
6. keeps only domains confirmed available
7. deduplicates against already-sent domains
8. sends the daily CSV by email
9. commits updated state and reports

## Files

```text
.github/workflows/main.yaml
scripts/check_domains.py
scripts/capture_storage_state.py
data/sent_domains.json
reports/daily/
reports/history/
```

## Secrets

Add these GitHub Actions secrets:

- `GMAIL_ADDRESS`
- `GMAIL_APP_PASSWORD`
- `RECIPIENT_EMAIL`
- `EXPIREDDOMAINS_STORAGE_STATE_B64`

## Generate the ExpiredDomains session

Run locally:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m playwright install chromium
python scripts/capture_storage_state.py
```

Then:

1. log in manually in the opened browser
2. tick `Remember Me`
3. validate the email code if requested
4. once redirected to the member area, return to the terminal and press Enter
5. a `storage_state.json` file will be created at the repo root

Convert it to base64 for GitHub:

```powershell
[Convert]::ToBase64String([IO.File]::ReadAllBytes("storage_state.json")) | Set-Clipboard
```

Paste that value into the GitHub secret `EXPIREDDOMAINS_STORAGE_STATE_B64`.

## Notes

- If the persisted session expires, the workflow fails explicitly.
- In that case, regenerate `storage_state.json` locally and update the secret.
- The script uses AFNIC RDAP as the final source of truth for `.fr` availability.
