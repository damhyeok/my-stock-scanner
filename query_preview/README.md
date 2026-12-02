# Public connectivity preview — synthetic data only

This is stage 1, not a gateway to the scanner database. No production DB,
environment file, broker token, account information, or analysis trigger is
read or exposed. All three records are fictional and explicitly labelled.

## Architecture

External GET → temporary Cloudflare HTTPS tunnel → 127.0.0.1:8766 → FastAPI
→ three in-memory fictional records. The Streamlit app, analysis virtualenv,
manual-trigger listener, timers, and production database are unchanged.

## Endpoints

- `/` or `/demo`: JavaScript-free HTML table; marker `SCANNER-DEMO-V1`.
- `/api/health`: synthetic mode and disconnected DB/broker flags.
- `/api/schema`: fields, units, timezone and missing-data semantics.
- `/api/dates`: the one fictional date, 2026-12-02.
- `/api/demo`: JSON, optional `ticker`, `date`, `limit` (1..3), `offset` (0..3).
- `/api/demo?format=csv`: the same data as UTF-8 CSV; empty cells mean missing.
- No production stock, minute, history, or flow endpoints exist in this stage.

Metadata distinguishes a fixed **fictional collection timestamp** from the
real response generation time (KST). Unknown dates return zero rows, never
current data relabelled as historical data.

## Safety and deployment

Run `bash deploy/oracle-cloud/install_query_preview.sh` on the existing Oracle
host. The installer uses a separate virtualenv and the host's existing Python
3.8 compatibility versions. It verifies the official Cloudflare binary hash,
installs two new systemd services, and does not modify the scanner's timers.
These compatibility pins are for this limited preview, not a recommendation
for a new production API. A real gateway needs a supported Python runtime
and a current dependency/security review first.

Only GET/HEAD are allowed. A single-worker shared rolling limit is 60 requests
per minute; maximum HTTP concurrency is 12, maximum query length 1024. Each
new service is capped at 120 MB RAM and 15% CPU. The API has no DB imports and
systemd blocks its access to `.env`, primary DBs and the KIS token cache.
No firewall port is opened; the local listener is loopback only.

Quick Tunnels are temporary: no uptime guarantee; URL changes on tunnel
recreation. Services are not enabled at boot. Recover the current URL with
`journalctl -u query-preview-tunnel.service --no-pager`.
Stop only the preview with
`sudo systemctl stop query-preview-tunnel.service query-preview.service`.

## Validation

`python -m unittest discover -s tests -p test_query_preview.py -v`
(requires `httpx==0.27.2` for the server's Python 3.8 test client).

Server tests and a request from a developer's web-fetch tool do **not** prove
that a particular ChatGPT Plus mobile session can access the endpoint. The
user must test the URL in the intended mobile chat, verify the marker, date,
all three fictional codes, B's zero volume and C's missing volume, and check
the real generation timestamp. No real dataset will be published until data
rights, authentication, resource budgets and this access path are resolved.

No new paid VM or domain is provisioned. The preview uses existing Oracle
resources and a temporary tunnel; cloud account billing/quota was not audited.

## Initial deployment result — 2026-12-02 KST

- Local API tests: 6 passed; Oracle Python 3.8 API tests: 6 passed.
- Existing web-export/bootstrap tests: 7 passed.
- External PC: health, demo JSON, HTML and CSV all HTTP 200; excess limit
  HTTP 422; `/.env` HTTP 404. Active API+tunnel RSS was about 51 MB.
- The current web-fetch tool could **not** access the tunnel URL. General
  ChatGPT mobile access is therefore unverified, not a claimed success.
- Current temporary base URL:
  https://instrumental-greater-lightning-somerset.trycloudflare.com
- Existing trigger service and foreign-broker/analysis timers remained active.
- No actual stock data was exposed. No Streamlit code or dependencies changed.
