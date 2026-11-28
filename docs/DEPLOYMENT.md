# Deploying InkBridge (Phase 1: automatic Drive → Notion sync)

InkBridge runs as one long-lived container. Every 30 minutes (configurable) it lists your Supernote
folder in Google Drive, downloads only notebooks whose checksum changed, transcribes only pages whose
content changed, and updates Notion. A page you write lands in Notion within about 30 minutes of
the tablet uploading it to Drive. Restart the app to sync right away (it polls on start).

Why 30 minutes: polling more often costs almost nothing, but a page you keep editing would be
re-transcribed on each poll. A longer interval transcribes it once. Set `poll_seconds` lower
(down to 60) if you want pages faster.

## Where to run it

**Pick: your Home Assistant Green, as a local app (add-on).**

- It is already on 24/7, so there is nothing new to buy or patch.
- Your Notion, Google and Anthropic keys stay on a box in your house.
- Errors reach your phone through a Home Assistant automation (step 6).
- HA backups include the app and its sync state.
- The load is small: one Drive listing every 30 minutes, plus a render and one Claude call
  per changed page.

**Use a VPS instead** (any $4–6/month Ubuntu box with Docker) if you'd rather keep Home Assistant
free of extra apps, or if your home box is often off. The [VPS section](#alternative-a-vps-with-docker-compose)
covers that path. The image and settings are the same in both cases.

If the box is off, sync pauses. When it comes back, the first poll catches up on everything that
changed, because changes are found by comparing against Drive, not by listening for events.

## 1. Google Drive access (service account)

A service account is a robot Google identity. You share only your Supernote folder with it, as
Viewer, and InkBridge uses a key file to sign in. Its keys don't expire. (OAuth refresh tokens
for a personal "Testing" app expire every 7 days, which would break a hands-off service.)

1. Go to <https://console.cloud.google.com/>, create a project (for example `inkbridge`).
2. **APIs & Services → Library → Google Drive API → Enable.**
3. **IAM & Admin → Service Accounts → Create service account.** Name it `inkbridge-drive`.
   Skip the optional role and access steps.
4. Open the new account → **Keys → Add key → Create new key → JSON.** A `.json` file downloads.
   Treat it like a password. Don't email it or commit it.
5. Copy the account's email (`inkbridge-drive@<project>.iam.gserviceaccount.com`).
6. In Google Drive, open `My Drive → Supernote`, right-click the **Note** folder → **Share**,
   paste that email, choose **Viewer**, turn off "Notify people", and share.
7. Open the Note folder. Its ID is the last part of the URL:
   `https://drive.google.com/drive/folders/<FOLDER_ID>`.

InkBridge asks for the `drive.readonly` scope, so it cannot change anything in Drive.

## 1a. Check Drive access before installing anything

`inkbridge list` lists the notebooks InkBridge can see and marks each `sync` or `skip` under your
include/exclude rules. It needs only the Google settings, not Notion or Anthropic, and it reads
nothing but file names and dates.

Anywhere with Python 3.13 (or a Claude Code cloud session):

```sh
export INKBRIDGE_SOURCE=gdrive INKBRIDGE_DRIVE_FOLDER_ID=<FOLDER_ID>
export INKBRIDGE_GOOGLE_CREDENTIALS=/path/to/key.json   # or INKBRIDGE_GOOGLE_CREDENTIALS_JSON
export INKBRIDGE_INCLUDE="Work"                         # optional, see "Choosing what syncs"
inkbridge list
```

In a cloud session, where only environment variables are available, store the key as
`INKBRIDGE_GOOGLE_CREDENTIALS_JSON` in base64 (`base64 -i key.json | pbcopy` on a Mac), so the
key's newlines survive. Anyone who uses that cloud environment can read the variable. The key is
read-only and limited to the folder you shared, and you can delete it in Google Cloud after the
test and make a new one for the Home Assistant box.

## 2. Notion and Anthropic keys

- **Notion token**: <https://www.notion.so/profile/integrations> → the "SuperNote Sync"
  integration → **Internal Integration Secret**. The target database must be connected to that
  integration (••• → Connections).
- **Notion data source ID**: the ID of the "Synced pages" database's data source (the test DB
  until you switch to a real one).
- **Anthropic API key**: <https://console.anthropic.com/settings/keys>. Set a monthly spend
  limit there.

## 3. Install on Home Assistant

You need the **Terminal & SSH** app (already installed on your Green).

Paths below use the current Home Assistant names, `/local_apps` and `/app_configs`. On older
versions, where apps were called add-ons, the same folders are `/addons` and `/addon_configs`.
Run `ls /` in the terminal to see which you have.

1. Open **Terminal & SSH** and create a read-only deploy key for this private repo:

   ```sh
   ssh-keygen -t ed25519 -N "" -C ha-inkbridge -f /local_apps/.inkbridge_deploy_key
   cat /local_apps/.inkbridge_deploy_key.pub
   ```

2. On GitHub: **roofone/inkbridge → Settings → Deploy keys → Add deploy key**. Paste the
   `.pub` line, leave "Allow write access" off.
3. Back in the terminal, clone the repo where Home Assistant looks for local apps:

   ```sh
   cd /local_apps
   GIT_SSH_COMMAND="ssh -i /local_apps/.inkbridge_deploy_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new" \
     git clone git@github.com:roofone/inkbridge.git inkbridge
   git -C inkbridge config core.sshCommand "ssh -i /local_apps/.inkbridge_deploy_key -o IdentitiesOnly=yes"
   ```

4. Put the Google key where the app can read it. Run the first line, paste the whole JSON
   file's contents, then press Enter and Ctrl-D:

   ```sh
   mkdir -p /app_configs/local_inkbridge
   cat > /app_configs/local_inkbridge/google-service-account.json
   chmod 600 /app_configs/local_inkbridge/google-service-account.json
   ```

5. **Settings → Apps → App store** (called Add-ons on older versions) → **⋮ → Check for
   updates**. **InkBridge** appears under **Local apps**. Open it → **Install**. The first build
   takes several minutes on the Green.

## 4. Configure and start

On the app's **Configuration** tab:

| Option | Value |
| --- | --- |
| `notion_token` | Notion Internal Integration Secret |
| `notion_data_source_id` | the database's data source ID |
| `anthropic_api_key` | Anthropic key |
| `drive_folder_id` | the Note folder ID from step 1.7 |
| `include` | Folders or notebooks to sync, one per line. Empty (the default) means every notebook. |
| `exclude` | Folders or notebooks to leave out, even inside an included folder. |
| `keyword` | Only sync pages tagged with this Supernote keyword (for example `notion`). Empty means every page. |
| `split` | Notebooks published as one Notion record per marked heading instead of one per page (same patterns as `include`). Preset to `El Plan - BH`. |
| `modified_after` | Blank syncs every notebook. A date (`YYYY-MM-DD`) skips notebooks last changed before it. |
| `notify_url` | `http://homeassistant:8123/api/webhook/<your-webhook-id>` (step 6), or blank |
| `page_limit` | Most pages transcribed per poll (default `25`; `0` = no cap). Spreads a large first sync over several polls. |
| `poll_seconds` | `1800` (30 min); 60 to 86400 |
| `transcriber` | `auto` |

Save, then on the **Info** tab turn on **Start on boot** and **Watchdog**, and press **Start**.
The **Log** tab should say `watching every 1800s`. If a setting is missing, the log lists exactly
which one and the app stops.

Status page on your LAN: `http://homeassistant.local:8765/status` (last poll, failing files,
recent errors). `/health` returns 503 when no poll has succeeded in 3 intervals (90 minutes at the default).

## Choosing what syncs

Set `include` (and optionally `exclude`) to paths inside the watched folder. Matching ignores
case.

| Pattern | Selects |
| --- | --- |
| `Work` | every notebook in the `Work` folder and its subfolders, or a notebook named `Work` |
| `Work/Meetings` | just that notebook |
| `Journal` | the notebook named `Journal`, in any folder |
| `Projects/*/Plan*` | notebooks starting with `Plan` in any subfolder of `Projects` |

`exclude` wins over `include`, so `include: Work` with `exclude: Work/Archive` syncs everything in
Work except the archive. With no `include`, everything syncs except what `exclude` names.

### Choosing on the tablet

You can make every choice on the Supernote itself and leave the config alone.

**Whole notebooks, by folder.** Set `include: Notion`. On the tablet, open the file list for
your notebooks, create a folder named `Notion`, and move any notebook into it (press and hold
the notebook, then Move). After the tablet syncs to Drive, the next poll picks it up. To stop
syncing a notebook, move it out of the folder.

**Single pages, by keyword.** Set `keyword: notion`. On any page, circle some handwriting with
the lasso and choose **Keyword**. Correct the recognized text to `notion` if needed and save.
Only pages tagged that way sync, from any notebook that `include` allows. With `keyword` set and
`include` empty, InkBridge watches every notebook but publishes only the tagged pages.

You can use both: `include: Notion` plus `keyword: notion` syncs only tagged pages inside the
Notion folder.

Run `inkbridge list` to see the result before you turn syncing on, and `inkbridge list --pages`
to see how many pages the first sync will transcribe (see "Before the first full sync"). In the Home Assistant app, the
log's first line repeats the rules it is using.

Taking a notebook out of the selection stops future updates. Its existing Notion pages stay.

## Tags in Notion

Each synced page gets these columns, filled from the tablet:

| Notion column | From the Supernote |
| --- | --- |
| Keywords (multi-select) | Every keyword on the page (lasso some handwriting, choose **Keyword**) |
| Folder (select) | The folder the notebook is in, e.g. `Work/Clients`; empty at the top level |
| Notebook (select) | The notebook's name |
| Starred (checkbox) | A five-pointed star drawn on the page |
| Page title | The first heading you marked (lasso, **Heading**), else the first written heading |
| Highlights (text) | Passages next to a hand-drawn star |

Adding a keyword, drawing a star, or moving a notebook updates these columns on the next poll
without transcribing the page again. Commas in keywords become spaces (Notion doesn't allow
them in tags). If you edited a page in Notion, InkBridge leaves it alone and logs a conflict.

### Stars, checkboxes and emphasis

- **Stars.** A five-pointed star drawn on a page ticks **Starred**. The passage beside it starts
  with ⭐ in the transcript and is copied to the page's **Highlights** column.
- **Checkboxes.** A hand-drawn square becomes a to-do on the page and a row in the **Tasks**
  database (created next to the pages database, like Notebooks), linked to its page. Ticking the
  box on the tablet ticks **Done**. Ticking it in Notion is never undone by a sync, and deleting
  a checkbox on the tablet leaves its row alone.
- **Emphasis.** Underlined and heavy/boxed words show as underline and bold in Notion.

### One record per heading (`split`)

For notebooks listed in `split`, each heading you mark on the tablet (lasso, **Heading**)
starts a new Notion record that runs until the next marked heading, across pages. The record
holds the text of that stretch and the images of every page it covers. Text before the first
marked heading becomes its own record. Page transcripts are kept, so editing one page only
re-transcribes that page.

Adding a notebook to `split` moves its old one-per-page records to Notion's trash (restorable
for 30 days) once its sections publish. Removing it does the reverse. A record you edited in
Notion is kept either way. A section whose heading you remove is left in Notion as is.

### Notebooks database

On its first start, InkBridge creates a **Notebooks** database on the same Notion page as the
pages database, with one row per notebook (Name, Folder, Path) and a two-way link: each page's
**Notebook page** column points to its row, and each row's **Pages** column lists its pages.
Renaming a notebook or moving it to another folder on the tablet updates its row and its pages
on the next poll, without transcription. The link column is how InkBridge finds the Notebooks
database again, so keep it (renaming the Notebooks database itself is fine).

Good views: group the Notebooks database by Folder for a tree like the tablet's file list, and
on the pages database a board grouped by Notebook and sub-grouped by Folder.

## Before the first full sync

The first sync transcribes every selected page once, and each page is one Claude call. To see
the size of that backlog without calling Notion or Claude:

```sh
inkbridge list --pages
```

It downloads the selected notebooks, counts pages, and prints how many are new or changed
compared with the sync state. `page_limit` (25 per poll in the Home Assistant app) then spreads
the backlog out: at 30-minute polls that is up to 1,200 pages a day, so a large archive finishes
over a day or two and the Anthropic usage page shows the real cost per page early. Set
`page_limit: 0` to remove the cap.

## 5. Check it end to end

1. Write a line on a page in a notebook under Note, then sync the tablet to Drive.
2. Restart the app so it polls now. Within a minute, the log shows `poll: created=1` (or `updated=1`) and the page is in
   Notion.
3. Edit the same page again and restart (or wait for the next poll). It updates in place; other
   pages are not re-transcribed.

## 6. Phone alerts for errors (optional)

InkBridge POSTs `{"title", "message", "errors"}` to `notify_url` when something new fails, again
every 6 hours while it stays broken, and once when it recovers. In Home Assistant, create an
automation (**Settings → Automations → Create → ⋮ Edit in YAML**):

```yaml
alias: InkBridge alerts
triggers:
  - trigger: webhook
    webhook_id: inkbridge-<random-string>
    allowed_methods: [POST]
    local_only: true
actions:
  - action: notify.mobile_app_<your_phone>
    data:
      title: "{{ trigger.json.title }}"
      message: "{{ trigger.json.message }}"
mode: queued
```

Use the same `webhook_id` in `notify_url`.

## 7. Updating

```sh
git -C /local_apps/inkbridge pull
```

Then **Settings → Apps → InkBridge → Rebuild**. Sync state lives in the app's `/data` and survives
rebuilds and restores from backup.

## Alternative: a VPS with docker compose

On any Ubuntu 24.04+ box with Docker:

```sh
git clone git@github.com:roofone/inkbridge.git && cd inkbridge   # deploy key as above
mkdir -p config data
# copy the Google JSON key to config/google-service-account.json
cp .env.example .env && chmod 600 .env
# in .env set: INKBRIDGE_SOURCE=gdrive, INKBRIDGE_DRIVE_FOLDER_ID, NOTION_TOKEN,
#   NOTION_DATA_SOURCE_ID, INKBRIDGE_ANTHROPIC_API_KEY, INKBRIDGE_MODIFIED_AFTER,
#   INKBRIDGE_GOOGLE_CREDENTIALS=/config/google-service-account.json,
#   INKBRIDGE_DB_PATH=/data/inkbridge.db, INKBRIDGE_HTTP_PORT=8080
docker compose up -d --build
docker compose logs -f
```

Update with `git pull && docker compose up -d --build`. The status page binds to localhost only;
view it with `ssh -L 8765:localhost:8765 <host>` and open `http://localhost:8765/status`. Back up
`data/`.

## Troubleshooting

| Log or status says | Fix |
| --- | --- |
| `Drive 404 ... File not found` | The folder isn't shared with the service account email, or the folder ID is wrong. |
| `Drive 403 ... accessNotConfigured` | Enable the Google Drive API in the same Cloud project as the key. |
| Notion `401 unauthorized` | Wrong or revoked Notion token. |
| Notion `404 object_not_found` | The database isn't connected to the integration. |
| `conflict` events | Someone edited that Notion page after InkBridge wrote it; InkBridge leaves it alone. |
| Nothing new appears | The tablet hasn't uploaded yet. Check the file's modified time in Drive and `modified_after`. |

A file that fails is retried after 5 minutes, then 10, 20 and so on up to every 6 hours, until it
succeeds or the file changes. Network errors, rate limits and 5xx responses are also retried a
few times within a poll.
