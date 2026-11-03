# Self-hosting the recall server on Cloudflare

Run your own recall server — your transcripts go to **your** Cloudflare account,
nobody else's. The stack: a Worker routes each bearer token to its own container
(FastAPI app), R2 is the durable store, the container disk is just a cache.

Cost ballpark: Workers Paid plan ($5/mo, required for Containers) + container
compute while awake (sleeps after 15 min idle, but not mid-build) + R2 storage
(cents) + the summary LLM (your Claude subscription, or Anthropic API usage).

## Prerequisites

- Cloudflare account on the **Workers Paid** plan (Containers requirement)
- `node`/`npm`, Docker (builds the container image locally), Python 3.9+
- For summaries, one of: a Claude subscription plus Claude Code on your
  machine (to run `claude setup-token`), or an Anthropic API key

## 1. Create the R2 bucket and credentials

In the Cloudflare dashboard: **R2 → Create bucket** (e.g. `recall-data`), then
**Manage R2 API Tokens → Create API Token** (Object Read & Write, scoped to the
bucket). Note the Access Key ID, Secret Access Key, and your account's S3
endpoint (`https://<account_id>.r2.cloudflarestorage.com`).

## 2. Pick a tenant id and token

The server seeds one tenant from an env var on every cold start (the container
disk is ephemeral, so the tenant DB is rebuilt from this seed):

```
RECALL_SEED_TENANT="<tenant_id>:<timezone>:<summary_language>:<token>"
# example: junha:Asia/Seoul:Korean:rcl_<48 hex chars>
```

Generate a token with `python3 -c "import secrets; print('rcl_' + secrets.token_hex(24))"`.
Timezone must be an IANA name (`Asia/Seoul`, `America/New_York`, …).

## 3. Get an LLM credential

The container image ships Claude Code. When `CLAUDE_CODE_OAUTH_TOKEN` is set,
the server summarizes with `claude -p`; otherwise it uses the Anthropic SDK
with `ANTHROPIC_API_KEY`. With neither, builds fail and leave existing outputs
untouched.

To use your Claude subscription, run this on your machine and keep the token it
prints for the next step:

```bash
claude setup-token    # browser login; prints a token valid for one year
```

When the token expires, builds stop until you put a new one (see "Change or
remove a secret" below); uploads keep working. Anthropic's Agent SDK docs
cover only API keys, so check that running a subscription token on your own
server fits the terms that apply to you.

## 4. Deploy

```bash
cd cloudflare
npm install
npx wrangler secret put RECALL_R2_BUCKET      # e.g. recall-data
npx wrangler secret put RECALL_R2_ENDPOINT    # https://<account_id>.r2.cloudflarestorage.com
npx wrangler secret put RECALL_R2_ACCESS_KEY
npx wrangler secret put RECALL_R2_SECRET_KEY
npx wrangler secret put RECALL_SEED_TENANT
npx wrangler secret put CLAUDE_CODE_OAUTH_TOKEN     # from step 3 (or ANTHROPIC_API_KEY instead)
npx wrangler secret put CCRECALL_TYPESAFE_API_KEY   # optional, see below
npx wrangler deploy
```

`wrangler deploy` builds the container image with your local Docker and pushes
it to Cloudflare's registry. The Worker URL it prints is your server.

The Worker forwards only these secrets into the container (`envVars` in
`cloudflare/src/index.js`):

| Secret | Needed | What it does |
| --- | --- | --- |
| `RECALL_R2_BUCKET`, `RECALL_R2_ENDPOINT`, `RECALL_R2_ACCESS_KEY`, `RECALL_R2_SECRET_KEY` | yes | Durable store. Without them nothing persists. |
| `RECALL_SEED_TENANT` | yes | Tenant and token, reseeded on every cold start |
| `CLAUDE_CODE_OAUTH_TOKEN` | one of these two | Summaries with `claude -p` |
| `ANTHROPIC_API_KEY` | | Summaries with the Anthropic SDK, used only when no OAuth token is set |
| `CCRECALL_TYPESAFE_API_KEY` | no | MCP `recall_search` keeps only results Jev scores at 0.3 or higher |

Verify:

```bash
TOKEN=rcl_...; URL=https://recall-server.<your-subdomain>.workers.dev
curl -s -H "Authorization: Bearer $TOKEN" "$URL/v1/ui/timeline"   # {"dates":[]}
curl -s -H "Authorization: Bearer $TOKEN" "$URL/v1/busy"          # {"busy":false}
```

`/v1/busy` needs no token inside the app, but the Worker still needs one to
pick your container.

### Change or remove a secret

```bash
npx wrangler secret list
npx wrangler secret put CLAUDE_CODE_OAUTH_TOKEN     # replace, e.g. a renewed setup-token
npx wrangler secret delete ANTHROPIC_API_KEY        # one you no longer use
npx wrangler secret delete ANTHROPIC_BASE_URL       # left over from older versions; no longer forwarded
curl -X POST -H "Authorization: Bearer $TOKEN" "$URL/admin/reset-container"
```

The container gets its env when it starts, so restart it after any change. The
reset destroys only your container; the next request starts it with the new
secrets.

## 5. Upload your transcripts

```bash
RECALL_SERVER_URL=$URL RECALL_TOKEN=$TOKEN python3 client/recall-upload.py
```

Uploads are incremental (per-file offsets) and capped at 256 MB/tenant/day, so
a large history may take a couple of daily runs. Each upload debounces a
server-side build: the timeline step runs every time, while threads,
consolidate and rollup run once per day (tenant timezone). Before sleeping, the
Worker asks the container `GET /v1/busy` and keeps it awake while a build runs.

If you already ran the local pipeline, push its finished outputs so the server
starts with history instead of re-summarizing everything:

```bash
RECALL_SERVER_URL=$URL RECALL_TOKEN=$TOKEN python3 client/recall-push-outputs.py --include-state --prune --verify
```

`--include-state` also uploads the timeline cursor and the threads cursor and
registry, so server builds continue where the local run stopped; leave it out
of any later push, or it rewinds the server's cursors. `--prune` deletes
`work-timeline/` files that exist only on the server (never `state.json`); if
there are any, it lists them and stops until you rerun with
`--confirm-delete N`, N being the count it printed. `--verify` exits non-zero
unless the server's `work-timeline/` files match yours, path for path and
sha256 for sha256. Run it while no local
build is running, right before you turn on remote mode, and from one machine
only: from a second machine `--prune` would delete the first machine's history.

To upload automatically, turn on the plugin's remote mode by writing the URL and
token to `${CLAUDE_CONFIG_DIR:-~/.claude}/recall-remote.json` (or by setting both
`RECALL_SERVER_URL` and `RECALL_TOKEN` in the environment):

```bash
(umask 077; printf '{"url": "%s", "token": "%s"}\n' "$URL" "$TOKEN" \
  > "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/recall-remote.json")
```

In remote mode, on `Stop` (at most once every 10 minutes) the plugin uploads
new transcripts and then downloads the server's outputs; on `SessionStart` it
downloads them. It no longer builds the timeline locally, so the server is the
only writer. See "Remote
mode" in README.md. If you added the manual `Stop` upload hook from an earlier
version of this guide, remove it from `settings.json`.

## 6. Use it

- **MCP** (from any machine):

  ```bash
  claude mcp add-json --scope user recall \
    "{\"type\":\"http\",\"url\":\"$URL/mcp/\",\"headers\":{\"Authorization\":\"Bearer $TOKEN\"},\"timeout\":240000}"
  ```

  `timeout` (milliseconds) caps each tool call at 240 s, the same time the
  bundled clients give a sleeping container to restore from R2. Note the
  **trailing slash** in the URL (`/mcp` redirects with the wrong scheme behind
  the Worker). Tools: `recall_search`, `recall_raw` (raw transcripts, including
  ones older than Claude Code's 30-day local retention).
- **Web UI**: open `$URL/ui`, paste the token (stored in localStorage).

## Troubleshooting

- **First request after idle is slow / times out.** The container sleeps after
  15 min without requests (never while a build runs); the next request
  restores the tenant from R2 (parallel, but still ~minutes for a large
  corpus). Use a generous client timeout and **do not poll with short
  timeouts** — one un-cancelled request is the right way to wait. Requests
  during the restore all join the same pull.
- **`The container is not running` 500s that survive redeploys.** The
  platform can wedge an instance while the Durable Object holds a stale
  'healthy' state (DO storage outlives deploys). Escape hatch:
  `curl -X POST -H "Authorization: Bearer $TOKEN" "$URL/admin/reset-container"`
  — destroys only *your* container; the next request restarts it.
- **403 on uploads from custom clients.** Cloudflare bot protection rejects
  default Python user agents. The bundled clients send `User-Agent:
  recall-upload/1.0`; do the same in anything you write.
- **Redeploys wipe the container disk.** That's by design — R2 is the store.
  Expect one cold restore after each deploy; nothing is lost.
- **429 daily ingest byte cap reached.** Per-tenant cost/abuse guard
  (256 MB/day; single request cap 8 MB, LLM calls 500/day). Resume tomorrow —
  the uploader continues where it stopped.

## Security notes

- Transcripts contain whatever your sessions contained — secrets, keys, PII.
  Self-hosting keeps them in your account, but treat the bearer token like a
  password: it grants read/write to everything, including tenant deletion.
- `CLAUDE_CODE_OAUTH_TOKEN` signs in as your Claude subscription: anyone
  holding it can spend your usage. Keep it only in Worker secrets.
- The Worker routes *any* bearer token to a container keyed by its hash; only
  the seeded token authenticates inside the app. Rotate by updating
  `RECALL_SEED_TENANT` and redeploying (old data migrates on the next cold
  pull only if the tenant_id stays the same).
