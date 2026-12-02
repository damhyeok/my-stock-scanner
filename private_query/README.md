# Private SQLite snapshot prototype

Current stage: a separate synthetic SQLite copy, protected by a dedicated
256-bit random token. No production DB has been copied or exposed.

- Initialize with `python -m private_query.snapshot --directory DIR`.
- The directory is private (0700), and DB/token/config files are 0600.
- `private.env` stores only a SHA-256 token hash, expiry, and private DB path.
- The raw test token stays in the owner-only `access-token` file, outside Git.
- The test token expires after 24 hours. Initialization refuses to overwrite
  existing data or silently rotate credentials. Reinitialization/rotation needs
  an explicit, separate operation; expired tokens fail closed.
- Run the deployment script to install a separate loopback-only service at
  port 8767, without changing analysis services or dependencies.
- GET `/health` exposes only readiness. `/data` (HTML) and `/api/quotes` (JSON)
  require `Authorization: Bearer TOKEN` or a single `key=TOKEN` query parameter.
- Authenticated query limits: limit 1..3, offset 0..3, optional 6-digit ticker.
- Missing/wrong keys return 401; absent/expired configuration returns 503.
- Responses never echo the token. Access logs are disabled, caching forbidden,
  and referrer policy is no-referrer. Query-key authentication still has inherent
  bearer-link leakage risk; no claim is made that it identifies a ChatGPT account.
- The gateway uses SQLite `mode=ro` and `query_only=ON`; no arbitrary SQL or
  file path input is accepted. Non-synthetic snapshots are rejected in this stage.
- systemd blocks access to production DBs, the production .env, the broker
  token cache and even the raw test token file. It is not enabled at boot.
- Requests are globally limited to 30/minute and HTTP concurrency to eight.

Validation:
`python -m unittest discover -s tests -p test_private_query.py -v`
After starting, run `python -m private_query.check_local` on Oracle. It prints
only status codes and synthetic metadata, never the credential or secret URL.

## Initial local-only prototype

GitHub Pages cannot run this authentication check. The fixed public Pages
control contains only fictional static data. No secret or private snapshot is
published there. The existing temporary tunnel is not a proven ChatGPT access
path and remains stopped.

This local prototype initially lacked a fixed authenticated HTTPS endpoint.
It must not be presented as proof of external ChatGPT access.

## Cloudflare synthetic D1 test — deployed 2026-12-02 KST

After the user created and verified their Cloudflare account, a dedicated
Worker and D1 database were deployed without purchasing a domain or upgrading
a plan. Code and fictional schema are in `cloudflare/worker.mjs` and
`cloudflare/demo.sql`. The stable base URL is:
https://stock-scanner-private-test.idhish1.workers.dev

- `/health` has only non-sensitive status; `/data` and `/api/quotes` require
  a dedicated random 256-bit test key. No token or secret URL is in this repo.
- Only its SHA-256 hash is saved as a Cloudflare Worker secret. Expiry is a
  separate runtime variable; the initial test key expires at
  2026-12-03 23:45:53 KST (24 hours from creation).
- The D1 database contains only 3 fictional rows, not a production DB copy.
  The marker is `SCANNER-PRIVATE-D1-V1`. Public endpoints perform SELECTs only;
  writes and arbitrary SQL are not provided. Non-synthetic metadata is rejected.
- Worker invocation-log capture was explicitly disabled before secret-link
  testing. No console logging is present. Response cache is no-store and
  referrer policy is no-referrer. URL bearer-link risks still exist outside
  this app and must not be described as device/account authentication.
- Module-local 60/minute limiter is best effort per Worker isolate, **not** a
  guaranteed global/per-account limit. Query responses are capped at 3 rows.
- Local Worker logic: 6 Node tests passed. Separate FastAPI synthetic tests:
  14 passed across private/public prototype tests.
- Browser: no-key request displayed unauthorized; valid-key request displayed
  all 3 rows including 0 versus null. External HTTP: no/wrong key 401, valid
  HTML and JSON 200, excess limit 422. Key not reflected in response body;
  no-store and no-referrer headers verified.
- General ChatGPT Plus mobile and PC authenticated-link reading are **not yet
  verified**; the user must test in those actual clients. A previous public
  GitHub Pages static control succeeded in the user's mobile ChatGPT, not here.
- No original DB, broker key, account data, or private watchlist was sent to
  Cloudflare. Existing production timers and Streamlit code were not changed.
- The old Oracle loopback-only synthetic service may be stopped independently;
  it is not the backend of this Cloudflare D1 test.

Only after the authentication/access test succeeds should we implement an
allowlisted, atomic, read-only copy/export of the real analysis tables,
automatic refresh, schema and units, version/freshness metadata, backup and
revocation procedures, retention and query budgets, plus a data-rights review.
