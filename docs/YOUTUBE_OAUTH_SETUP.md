# Connecting a Channel to YouTube (OAuth setup)

This runbook connects one channel to its own YouTube account through a local,
secure authorization flow. It never asks you to paste a token, client secret or
refresh token into a chat window, a GitHub issue or any other public place.

## What the flow does

1. You create a Google Cloud project and a **Desktop app** OAuth client.
2. You run `python -m shadow_platform connect youtube --channel <slug>` on your
   own machine.
3. Odessa opens Google's consent page. The redirect returns to a loopback
   listener (`http://127.0.0.1:<port>/oauth2/callback`) on that machine, not to a
   public URL.
4. Odessa uses PKCE (`S256`), requests `access_type=offline` with
   `prompt=consent`, and exchanges the one-time code for a refresh token.
5. The refresh token is written to `credentials/<slug>/youtube.json` with file
   mode `0600`. Nothing is written to SQLite, Git or the logs, and the command
   prints only safe status fields.
6. Odessa immediately refreshes an access token to prove the credential works,
   then reports the connected channel name when it can read it.

The `credentials/` directory is in `.gitignore`. Never remove that entry, and
never copy a credential file into the repository, an issue, a screenshot or a
chat.

## Prerequisites

- A Google account that owns, or can manage, the target YouTube channel.
- The channel must already exist on YouTube.
- Python environment installed (`python -m venv .venv && ./.venv/bin/pip install -r requirements.txt`).
- Outbound HTTPS access to `accounts.google.com`, `oauth2.googleapis.com` and
  `www.googleapis.com`.

## Step 1 — Create a Google Cloud project

1. Open <https://console.cloud.google.com/>.
2. Top bar → project selector → **New project**.
3. Name it for your operation (for example `odessa-publishing`) and create it.

## Step 2 — Enable the APIs

In **APIs & Services → Library**, enable:

| API | Why | Required? |
| --- | --- | --- |
| **YouTube Data API v3** | Upload videos and set thumbnails | Yes |
| **YouTube Analytics API** | Read views/watch-time metrics | Yes for analytics |

Wait a few minutes after enabling; a brand-new project can take a short while to
accept requests.

## Step 3 — Configure the OAuth consent screen

In **APIs & Services → OAuth consent screen**:

1. Choose **External** (or **Internal** if your account is a Workspace account
   and only your organisation will use it).
2. Fill in the app name, support email and developer contact.
3. **Scopes**: add the scopes in the table below. Add the monetary scope only if
   you have decided you want it.
4. **Test users**: while the app is in *Testing*, add the Google account that
   owns the channel. Otherwise Google refuses consent with `access_denied`.
5. Publishing status: keeping the app in **Testing** is fine for a private
   operation. Test-mode refresh tokens can expire after 7 days; publish the app
   or re-connect when that happens.

### Scopes requested by Odessa

| Scope | Requested | Purpose |
| --- | --- | --- |
| `https://www.googleapis.com/auth/youtube.upload` | Always | Upload videos (private/unlisted/public as you choose) |
| `https://www.googleapis.com/auth/yt-analytics.readonly` | Always | Read non-monetary channel analytics |
| `https://www.googleapis.com/auth/yt-analytics-monetary.readonly` | Only with `--monetary-analytics` | Read revenue metrics |
| `https://www.googleapis.com/auth/youtube.readonly` | Only with `--identity-scope` | Read the channel's own name/id for verification |

Why the identity scope is opt-in: YouTube's `channels.list?mine=true` does not
accept `youtube.upload` alone. Without `youtube.readonly`, Odessa can still
connect and publish, but it will report the connection as
`authorised, identity not verified` instead of pretending to know the channel
name. It does not request a broader scope silently.

## Step 4 — Create the OAuth client

1. **APIs & Services → Credentials → Create credentials → OAuth client ID**.
2. Application type: **Desktop app**.
3. Create, then **Download JSON**.
4. Keep that file outside the repository (for example `~/Downloads/client_secret_….json`)
   or delete it after connecting. It contains the client secret.

Do **not** choose "Web application". The desktop/loopback flow is what Odessa
implements; a web client requires a registered public redirect URI.

## Step 5 — Connect a channel

From the project directory:

```bash
# Recommended: hand Odessa the downloaded client JSON
python -m shadow_platform connect youtube \
    --channel shadow-files \
    --client-secrets ~/Downloads/client_secret_XXXX.json
```

If you prefer to paste the values once, omit `--client-secrets`; the command
prompts for the client id and reads the secret with hidden input (it is never
echoed, never stored in shell history and never written to a log):

```bash
python -m shadow_platform connect youtube --channel shadow-files
```

In both cases a URL is printed and a browser is opened. Sign in as the channel
owner, choose the correct **Brand Account** if you manage more than one channel,
and approve the listed scopes.

Useful options:

| Option | Effect |
| --- | --- |
| `--identity-scope` | Adds `youtube.readonly` so the channel name/id can be verified |
| `--monetary-analytics` | Adds the monetary analytics scope |
| `--no-browser` | Print the URL only (headless machines, remote shells) |
| `--port 8765` | Use a fixed loopback port instead of a random one |
| `--timeout 600` | Wait longer for the browser round trip |

For a remote/headless machine, use `--no-browser` and forward the printed
`127.0.0.1:<port>` URL through an SSH tunnel (`ssh -L <port>:127.0.0.1:<port>`).
Never replace the loopback redirect with a public URL.

## Step 6 — Verify the connection

```bash
python -m shadow_platform connect youtube --channel shadow-files --action status
```

Expected safe output (never a token):

```json
{
  "channel_slug": "shadow-files",
  "connected": true,
  "token_refresh_ok": true,
  "identity_verified": true,
  "channel_id": "UC…",
  "channel_title": "Shadow Files",
  "scopes": ["https://www.googleapis.com/auth/youtube.upload", "…"],
  "detail": "channel identity confirmed"
}
```

Exit code `0` means connected, `1` means not connected. A missing credential file
prints the exact command to run and does not touch the network.

## Connect each channel independently

Each channel has its own credential file and its own authorization:

```bash
python -m shadow_platform connect youtube --channel shadow-files --identity-scope
python -m shadow_platform connect youtube --channel football --identity-scope
```

Connect the football channel while signed in to the Google account that owns
**Football Odessa**. Connecting one channel never grants access to another, and a
credential is only ever read for the channel whose slug names its directory.

## Disconnect or replace a credential

```bash
# Disable without destroying the file (renamed to youtube.json.disabled-<epoch>, mode 0600)
python -m shadow_platform connect youtube --channel shadow-files --action disconnect
```

Then revoke Odessa's access in your Google account:
<https://myaccount.google.com/permissions>. Revoking on Google's side makes the
refresh token fail with `invalid_grant`; Odessa reports that clearly and refuses
to upload.

To replace a credential, simply run the connect command again. To replace the
OAuth client itself, run connect with the new `--client-secrets` file.

## Private test upload

Only after the owner confirms the account is connected:

```bash
# 1. Find the publication awaiting approval
python -m shadow_platform --root <workspace> health
# (or read publications from the dashboard / database)

# 2. Approve as the owner
python -m shadow_platform --root <workspace> publish approve \
    --channel shadow-files --publication <PUBLICATION_ID> --role owner

# 3. Upload PRIVATE only
python -m shadow_platform --root <workspace> publish upload \
    --channel shadow-files --publication <PUBLICATION_ID> --privacy private
```

Then open the returned `youtube.com/watch?v=…` URL while signed in and check:
title, description, tags, thumbnail, captions (upload the SRT/VTT separately if
wanted), and that the video is **Private**. Do not delete the private test video
without the owner's permission.

Public or scheduled publishing happens the same way with `--privacy public` or a
scheduled time, and only after explicit owner approval. Odessa's default is
private.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `access_denied` | Account not added as a test user, or consent refused | Add the account under OAuth consent → Test users; rerun |
| `redirect_uri_mismatch` | A Web-application client was used, or a fixed port changed | Create a **Desktop app** client; if `--port` was set, use the same port |
| `invalid_grant` on status | Refresh token revoked, expired (7-day test mode), or issued to another client | Revoke access at myaccount.google.com/permissions, reconnect |
| `No authorization response arrived` | Browser blocked, wrong machine, or port not reachable | Use `--no-browser` and tunnel the loopback port; retry |
| `identity not verified` / `authorised, but the channel identity could not be read` | `youtube.readonly` not granted | Reconnect with `--identity-scope` |
| `insufficient authentication scopes` on analytics | Analytics scope not granted | Reconnect (the flow requests it by default) |
| `Monetary analytics … requires` | Monetary scope not granted | Reconnect with `--monetary-analytics`; Google must also grant it |
| `HTTP 403 quotaExceeded` | Daily API quota exhausted | Wait for the quota reset or request more quota in Google Cloud |
| `invalid_client` | Client id/secret mismatch or client deleted | Recreate the OAuth client and reconnect |
| Upload `HTTP 400` with metadata detail | Title/description/tag/category rejected | Fix the metadata; the message includes YouTube's detail |

Google's own reference: <https://developers.google.com/youtube/v3/guides/authentication>.

## Security rules

- Credentials live only in `credentials/<slug>/youtube.json` (mode `0600`) or a
  user-supplied file outside the repository.
- Never paste a client secret, authorization code, access token or refresh token
  into chat, an issue, a commit, a screenshot or a log.
- Never commit `credentials/`, `client_secret*.json`, `token.json` or `.env`.
- Never move the redirect URI off loopback.
- Request the narrowest scopes; add `--monetary-analytics` only when needed.
- Rotate by reconnecting, and revoke old access in your Google account.
- Publishing API access does **not** imply monetisation eligibility, and Odessa
  never assumes it does.

## Other platforms (not implemented)

These are recorded requirements for future connectors; **none of them exist in the
codebase today**. Odessa does not claim otherwise.

| Platform | Authorization requirements (official) | Notes |
| --- | --- | --- |
| TikTok | TikTok for Developers app, **Content Posting API** product, OAuth 2.0 with `video.publish`/`video.upload` scopes, app audit/approval for direct posting | Unaudited apps are restricted to private/draft posting |
| Instagram | Meta app, Instagram **professional** account linked to a Facebook Page, Instagram Graph API (`instagram_content_publish`), app review | Container-then-publish two-step; rate limits per account |
| Facebook | Meta app, Page access token via OAuth, `pages_manage_posts`/`pages_read_engagement`, app review | Page-level permissions, token refresh through a System User or long-lived token |
| X | X API developer project with OAuth 2.0 user context and write permission | Access tiers and rate limits apply |
| Snapchat | Snap Kit / Marketing API, only where an approved publishing product supports the intended use | Publishing availability depends on approval |

Each connector must implement the same contract as YouTube: authorization,
refresh, identity verification, upload or draft, status, scheduling, analytics
ingestion, revoke — behind a shared interface, with the same approval gate and
duplicate-upload prevention.
