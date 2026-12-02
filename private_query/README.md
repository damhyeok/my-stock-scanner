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

## External connection is not implemented yet

GitHub Pages cannot run this authentication check. The fixed public Pages
control contains only fictional static data. No secret or private snapshot is
published there. The existing temporary tunnel is not a proven ChatGPT access
path and remains stopped.

The user has no domain or Cloudflare account. A fixed authenticated HTTPS
deployment needs a suitable hosting account or domain configuration before a
mobile/PC ChatGPT test can be performed. A Cloudflare Workers `workers.dev`
endpoint can be prototyped without buying a domain after account setup; the
actual deployment and data synchronization design must be validated then.
Do not claim external access success based on localhost tests.

Only after the authentication/access test succeeds should we implement an
allowlisted, atomic, read-only copy/export of the real analysis tables,
automatic refresh, schema and units, version/freshness metadata, backup and
revocation procedures, retention and query budgets, plus a data-rights review.
