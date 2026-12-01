# Workday relay on Cloudflare Workers (free, nothing to keep running)

Workday answers `429 Too Many Requests` to GitHub's shared runner IPs, so about 55 Workday
companies fail each scan. `cloudflare/worker.js` relays only Workday's public careers API
through Cloudflare's network instead. Without the settings below the scanner works as before.

## One-time setup (about 10 minutes, all free)

1. Create a free account at <https://dash.cloudflare.com/sign-up>. No card needed.
2. **Workers address**: Workers & Pages → Create → Start with Hello World → name it `workday-relay` → Deploy.
   If asked, pick a workers.dev subdomain. Note the address it shows.
   **Account ID**: Workers & Pages page, right-hand side (or the long string in the browser address after `dash.cloudflare.com/`).
3. **API token**: My Profile → API Tokens → Create Token → template **Edit Cloudflare Workers** →
   Continue → Create. Copy it (shown once).
4. Make up a long random **proxy key** (for example 40 random letters and digits). It stops
   anyone else from using your relay.
5. In this repo: Settings → Secrets and variables → Actions → New repository secret, four times:
   - `CLOUDFLARE_API_TOKEN`: the token from step 3
   - `CLOUDFLARE_ACCOUNT_ID`: the id from step 2
   - `WORKDAY_PROXY_KEY`: the key from step 4
   - `WORKDAY_PROXY_URL`: `https://workday-relay.<your-subdomain>.workers.dev`. Your subdomain is
     shown on the Workers & Pages page after the first deploy (step 6); add this secret then.
6. Actions tab → **deploy-workday-relay** → Run workflow. It deploys the Worker and checks that
   it reaches Workday (the "Check the relay" step prints the HTTP status for Citi).
7. Actions tab → **daily-job-scan** → Run workflow. In the log, Workday companies should now show
   `ok` instead of `RateLimited`.

## Limits and checks

- Free plan: 100,000 requests a day. A scan uses roughly 1,000-3,000.
- If the check step prints 429 as well, Cloudflare's addresses are also throttled; use the
  fallback of splitting the Workday companies over several parallel GitHub jobs.
- To stop using the relay, delete the `WORKDAY_PROXY_URL` secret.
