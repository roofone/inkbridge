# Deploying InkBridge (Drive → Notion sync, and Notion → Supernote PDFs)

InkBridge runs as one long-lived container. Every 30 minutes (configurable) it lists your Supernote
folder in Google Drive, downloads only notebooks whose checksum changed, transcribes only pages whose
content changed, and updates Notion. A page you write lands in Notion within about 30 minutes of
the tablet uploading it to Drive. Restart the app to sync right away (it polls on start).

Why 30 minutes: polling more often costs almost nothing, but a page you keep editing would be
re-transcribed on each poll. A longer interval transcribes it once. Set `poll_seconds` lower
(down to 60) if you want pages faster.

## Where to run it

**Pick: your Home Assistant Green, as an app (add-on) installed from this repository.**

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

InkBridge installs from this GitHub repository like any community app. Home Assistant pulls a
prebuilt image (`ghcr.io/roofone/aarch64-inkbridge` on the Green), so installing and updating
take about a minute, with no build on the box.

Paths below use the current Home Assistant names, `/app_configs`. On older versions, where apps
were called add-ons, the same folder is `/addon_configs`.

1. **Settings → Apps → App store** (Add-ons on older versions) **→ ⋮ → Repositories**, add
   `https://github.com/roofone/inkbridge`, **Add**, close.
2. Find **InkBridge** in the store (under the InkBridge repository) → **Install**. Don't start it
   yet.
3. Note the app's folder name: `/app_configs/<hash>_inkbridge`, where `<hash>` is the prefix
   Home Assistant gave the repository (shown in the app's URL, e.g. `.../app/ad041d88_inkbridge`).
   The Terminal commands below call it `$APP`.
4. Put the Google key where the app can read it. In the **Terminal & SSH** app, run the first
   two lines, paste the whole JSON file's contents, then press Enter and Ctrl-D:

   ```sh
   APP=/app_configs/ad041d88_inkbridge      # your app's folder from step 3
   cat > $APP/google-service-account.json
   chmod 600 $APP/google-service-account.json
   ```

### Moving from the old local app

Earlier installs ran InkBridge as a local app cloned into `/local_apps/inkbridge`
(slug `local_inkbridge`). The repository app has a new slug, so its options, config folder and
`/data` start empty. Sync state is worth keeping: without it every page is transcribed again
(Claude cost) and pen marks on sent PDFs lose their page map. To move:

1. Install the repository app as above (steps 1–3). Don't start it.
2. Copy the options: open the old app's **Configuration** tab → **⋮ → Edit in YAML**, copy all,
   paste into the new app's YAML editor, **Save**.
3. **Stop** the old app, so its database is quiet.
4. In the Terminal app, back up the old app and copy its Google files and state into the new
   app's folder. The backup is made with the `ha` command line on purpose: a backup made from
   the Backups page is encrypted with your backup key, which Terminal can't open.

   ```sh
   APP=/app_configs/ad041d88_inkbridge      # new app's folder
   mkdir -p $APP/import
   ha backups new --name inkbridge-plain --addons local_inkbridge
   BK=$(ls -t /backup/*.tar | head -1); echo "$BK"
   cp /app_configs/local_inkbridge/*.json $APP/ && chmod 600 $APP/*.json
   rm -rf /tmp/ib && mkdir /tmp/ib && tar -xf "$BK" -C /tmp/ib
   tar -xzf "$(find /tmp/ib -name '*inkbridge*.tar.gz' | head -1)" -C /tmp/ib
   cp /tmp/ib/data/inkbridge.db* $APP/import/
   cp /tmp/ib/data/google-oauth-token.json $APP/import/ 2>/dev/null
   ls -l $APP $APP/import; rm -rf /tmp/ib
   ```

5. Start the new app. The log says `imported state from /config/import: ...` and then
   `watching every ...s`. The import runs only when the app has no state yet, so a second start
   never overwrites anything. Turn on **Start on boot**, **Watchdog** and **Show in sidebar**.
6. After a poll or two looks right on the Status page, uninstall the old app and remove the
   clone: `rm -rf /local_apps/inkbridge /local_apps/.inkbridge_deploy_key*` and
   `rm -rf $APP/import`. Delete the deploy key under the repo's **Settings → Deploy keys**, and
   delete the `inkbridge-plain` backup: it is unencrypted and holds the old app's options,
   API keys included.

If anything goes wrong, stop the new app and start the old one: it is untouched until step 6.

## 4. Configure and start

On the app's **Configuration** tab, each option shows a plain name and a short explanation. The
tables here use the option's key, which is what **⋮ → Edit in YAML** shows. Advanced options
(`exclude`, `keyword`, `modified_after`, `split`, `page_limit`, `transcriber`, `preferences`,
`clean_quiet_minutes`, `clean_line_rules`, `clean_keep_original`, `notify_url`, `lan_access`,
`allowed_hosts`, `dev_replay`) stay hidden until set: turn on **Show unused optional configuration
options** below the form.

| Option | Value |
| --- | --- |
| `notion_token` | Notion Internal Integration Secret |
| `notion_data_source_id` | the database's data source ID |
| `anthropic_api_key` | Anthropic key |
| `drive_folder_id` | the Note folder ID from step 1.7 |
| `include` | Folders or notebooks to sync, one per line. Empty (the default) means every notebook. |
| `exclude` | Folders or notebooks to leave out, even inside an included folder. |
| `keyword` | Only sync pages tagged with this Supernote keyword (for example `notion`). Empty means every page. |
| `split` | Older way to choose notebooks for one record per heading (same patterns as `include`), e.g. `My Notebook`. Empty by default. Prefer the **Split by heading** box in the Notebooks database: a notebook matched here gets its box ticked, after which you can clear this option. |
| `modified_after` | Blank syncs every notebook. A date (`YYYY-MM-DD`) skips notebooks last changed before it. |
| `notify_url` | `http://homeassistant:8123/api/webhook/<your-webhook-id>` (step 6), or blank |
| `page_limit` | Most pages transcribed per poll (default `25`; `0` = no cap). Spreads a large first sync over several polls. |
| `poll_seconds` | `1800` (30 min); 60 to 86400 |
| `transcriber` | `auto` |
| `lan_access` | `false` (default): the web UI opens only from the HA sidebar. See "Web UI" below. |
| `allowed_hosts` | Leave empty. Extra host names for direct access, if you use one. |

Save, then on the **Info** tab turn on **Start on boot** and **Watchdog**, and press **Start**.
The **Log** tab should say `watching every 1800s`. If a setting is missing, the log lists exactly
which one and the app stops.

Status page: turn on **Show in sidebar** on the Info tab, then open **InkBridge** in the HA
sidebar and click **Status** (last poll, failing files, recent errors). It works anywhere you can
open Home Assistant, Nabu Casa included, and needs your HA login. `/health` returns 503 when no poll has succeeded in 3 intervals (90 minutes at the default).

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
| Decisions, Open questions, Follow-ups (text) | Items marked \* (or ◆), ? or → in the left margin |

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
- **Meeting notes (margin symbols).** In the left margin, mark an item with □ (action), \*
  (decision; a diamond also works), ? (open question) or → (follow-up or person); leave plain notes unmarked. Items
  can come in any order. An action is a checkbox (so a Tasks row, as above). Decisions, open
  questions and follow-ups keep their symbol on the page and are listed, one per line, in the
  page's **Decisions**, **Open questions** and **Follow-ups** columns. A page with any of these
  also gets Actions / Decisions / Open questions / Follow-ups sections at the top of its
  transcript (only those with items); the items stay where you wrote them below. Write in standard notes
  (not real-time recognition notes), ideally on a template with a narrow left margin column so
  the symbols always sit in the same place: [docs/templates/meeting-margin.png](templates/meeting-margin.png)
  (install steps in [docs/templates/README.md](templates/README.md)). A line that starts with → or ? counts too, even
  without a margin.
- **Emphasis.** Underlined and heavy/boxed words show as underline and bold in Notion.

### One record per heading (Split by heading)

Tick **Split by heading** on a notebook's row in the Notebooks database. From the next poll,
each heading you mark on the tablet (lasso, **Heading**)
starts a new Notion record that runs until the next marked heading, across pages. The record
holds the text of that stretch and the images of every page it covers. Text before the first
marked heading becomes its own record. Page transcripts are kept, so editing one page only
re-transcribes that page.

Ticking the box moves its old one-per-page records to Notion's trash (restorable
for 30 days) once its sections publish. Unticking it does the reverse. Changing a box makes the next poll
read every notebook again once; pages whose ink didn't change are not transcribed again.
Notebooks matched by the older `split` option always split and get their box ticked; clear the
option first if you want to untick one. A record you edited in
Notion is kept either way. A section whose heading you remove is left in Notion as is.

### Notebooks database

On its first start, InkBridge creates a **Notebooks** database on the same Notion page as the
pages database, with one row per notebook (Name, Folder, Path, Split by heading) and a two-way link: each page's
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

Updates appear in **Settings → Updates** (and on the app's page) like any other app: press
**Update**. Turn on **Auto update** on the app's Info tab to skip even that. Home Assistant
checks the repository every few hours; **Settings → Apps → App store → ⋮ → Check for updates**
looks now.

How a release ships: a merged pull request that bumps `version` in `inkbridge/config.yaml`
triggers the `docker` workflow, which pushes `ghcr.io/roofone/{aarch64,amd64}-inkbridge:<version>`
(about 10 minutes). If you press Update before that finishes, the pull fails; try again later.
Sync state lives in the app's `/data` and survives updates and restores from backup.

## 8. Send Notion pages to the Supernote (Phase 3)

Choose a Notion page, and within one poll (30 minutes) it appears on the tablet as a PDF in
**Document → InkBridge**, sized to the Manta's screen, black on white, with a wide right margin
and a lined **Notes** page at the end for handwriting. Edit the page in Notion and the PDF
updates. One-time setup takes about 15 minutes.

### Why there is a second Google step

The service account from step 1 can read Drive but can't write to it: Google gives service
accounts no storage of their own, so they can't create files in a personal Drive even when
they're an Editor on the folder. Sending uses a second, narrower permission instead: Google's
`drive.file` scope, which lets InkBridge see and change **only files it created itself**. It
can't open your notebooks or anything else in your Drive.

Because of that, InkBridge creates its own **InkBridge** folder in My Drive and you drag it
into **Supernote/Document** once. It keeps access after the move.

### 8.1 Google Cloud (same project as the service account)

In [console.cloud.google.com](https://console.cloud.google.com), pick the InkBridge project.

1. **Google Auth Platform** (APIs & Services → OAuth consent screen) → **Get started**. App
   name `InkBridge`, your email for support and contact, audience **External** → **Create**.
2. **Data access** → **Add or remove scopes** → filter for `drive.file` → tick
   `.../auth/drive.file` → **Update** → **Save**. Add no other scopes.
3. **Audience** → **Publish app** → **Confirm**, so the status reads **In production**. If you
   leave it in Testing, Google cuts the connection every 7 days. `drive.file` is a
   non-sensitive scope, so publishing needs no Google review.
4. **Clients** → **Create client** → type **Desktop app**, name `InkBridge` → **Create** →
   **Download JSON**.
5. Put that file next to the service account key, the same way as step 3.4. In the
   Terminal app set `APP` as in step 3.4, run the first line, paste the downloaded file's contents, then press Enter and
   Ctrl-D:

   ```sh
   cat > $APP/google-oauth-client.json
   chmod 600 $APP/google-oauth-client.json
   ```

   The client secret in this file only identifies the app; it can't reach your Drive without
   the sign-in in 8.4.

### 8.2 Notion: how you'll choose pages

Use either or both.

- **A checkbox in a database (recommended for databases you already use).** Connect the
  **SuperNote Sync** integration to the database (open it → **•••** → **Connections**), then
  copy its link (**•••** → **Copy link**). InkBridge adds two columns the first time:
  **Send to Supernote** (tick it to send) and **Sent to Supernote** (the date it last went).
- **An inbox page (for any page, in a database or not).** Make a page called
  `Send to Supernote`, connect the integration to it, and copy its link. Every page you add
  to it as a sub-page, a "Link to page" block, or an @-mention gets sent.

Either way, the integration needs access to the pages themselves. Access flows down to
sub-pages, so connecting it to a top-level page (for example **Projects**) covers everything
under it. If it can't open a page, the status page says so.

### 8.3 App options

Update the app (step 7), then on the **Configuration** tab:

| Option | Value |
| --- | --- |
| `send_databases` | One database link per line (from 8.2). |
| `send_inbox_page` | The inbox page link, or blank. |
| `send_notes_page` | `true` adds the lined Notes page at the end of each PDF. |
| `send_clear_inbox` | `true` (default): once a page is on the tablet, its link line in the send inbox is deleted (the page itself stays). Later edits then stay in Notion until you link the page again. A sub-page inside the inbox, or a mention inside other text, isn't removed. |
| `send_to_notebooks` | `false` (default). `true` files each sent page into a matching notebook, as new pages at its end, instead of a PDF. See "Filing sent pages into notebooks". Needs Drive connected with full access. |
| `handwriting` | `true` sets the PDFs' text in your handwriting font (needs `handwriting_font`). |
| `handwriting_font` | Drive link or file ID of the font from `inkbridge font-build`. Put the file in a folder InkBridge's service account can read, such as the Supernote Note folder. |
| `clean_up` | `true` lets you clean up pages: a circled **c** in a page's bottom-right corner (or the **Clean up** box on its record) rewrites the page in your font, in place. Needs `handwriting_font` and Drive connected with full access. See "Clean up handwritten pages". |
| `clean_quiet_minutes` | Only rewrite a notebook that hasn't changed for this long (default 10). |
| `clean_layout` | `tidy` (default): each line is redrawn where you wrote it, arrows and drawings stay as drawn, blank lines close up, left edges line up and to-dos with a drawn checkbox gather under "Actions" at the foot. `keep`: the same without tidying. Both need `anthropic_api_key`. `reflow`: the transcript is written top to bottom. |
| `clean_notebooks` | Clean only these notebooks (names without `.note`, case ignored). Marks in other notebooks are ignored and show as failed on the status page. Empty (default) = every notebook. |
| `clean_keep_original` | `false` (default): the marked page is rewritten in place. `true`: the marked page stays and the clean page is added right after it, on the same template. Useful while testing. |
| `dev_replay` | `false` (default). Development only: `POST /replay` with `{"record": "<Notion page id>"}` re-runs that record's clean-up on its archived original, in memory, and returns the clean page's picture, transcript, titles and keywords. It writes nothing. |
| (clean-up redo) | With `clean_up` on, `POST /redo` with `{"record": "<Notion page id>", "page": <page number>}` cleans a cleaned page again with the current version: its archived original goes back on the next pass and is cleaned again from its own mark on the pass after. |
| `clean_line_rules` | `1` (default): each tidy or restructured line sits between two ruled lines. `2`: each line takes two ruled lines, so the writing is bigger, closer to most handwriting. |

To have the page reorganised instead (a title, points grouped under headings, then Decisions, Actions and Open questions), draw a circled r in the bottom-right corner, or tick the record's "Restructure" box. It is written top to bottom rather than in the original layout; nothing is dropped or added. Words the transcription isn't sure of carry " (?)".

To undo a clean-up, draw a circled u in the bottom-right corner of the clean page, or tick the record's "Undo clean-up" box in Notion. An added clean page is removed; a page cleaned in place is put back from its archived original. The notebook as it was just before the undo is archived first.

**Save** and **Restart**.

### 8.4 Connect Google Drive and place the folder

1. Open **InkBridge** in the HA sidebar, click **Google Drive for sending**, then **Open Google**. Pick your account
   and allow access. If Google shows "Google hasn't verified this app", click **Advanced →
   Go to InkBridge**: it's your own app.
2. Google then sends the browser to a `127.0.0.1` page that doesn't load. That's expected.
   Copy the full address from the address bar, paste it into the InkBridge page, and press
   **Connect**.
3. The page links to the new **InkBridge** folder in My Drive. In
   [drive.google.com](https://drive.google.com), drag it into **Supernote → Document**.
4. Tick **Send to Supernote** on one page. Restart the app (it checks on start) or wait for
   the next poll, then sync the tablet. The PDF is in **Document → InkBridge**.

`/status` shows a `send_to_supernote` section: Drive connection, folder link, what's on the
tablet, and any errors.

### How sending behaves

| You do | InkBridge does |
| --- | --- |
| Tick a page (or link it from the inbox) | Sends `Title.pdf` on the next poll. |
| Edit the page in Notion | Replaces the PDF in place, if you haven't written on it. |
| Edit a page you've annotated on the tablet | Leaves your annotated copy alone and sends `Title (v2).pdf` next to it. |
| Edit only a property it doesn't print | Nothing. |
| Delete the PDF on the tablet | Doesn't send it again while the page stays ticked. Untick and tick again to resend. |
| Untick the page | Stops updating it. The PDF stays on the tablet until you delete it. |

Annotations are checked through the service account: InkBridge shares its folder with the
service account (read-only) when it creates it, so it can see the tablet's `.mark` annotation
files. If it can't tell, it always makes a new version rather than risk overwriting your
handwriting.

Each PDF records which Notion block sits where on each page, so your handwriting can come
back as proposed edits (section 9).

### Filing sent pages into notebooks

With `send_to_notebooks: true`, a sent page goes inside a notebook instead of into
**Document → InkBridge**: each printed page becomes a new page at the end of the notebook,
with the printed page as its background, so you write on it like any other page.

1. Turn the option on, restart, and connect Drive again with full access (open **/drive**).
2. Name the notebook on the page: a line of its own near the top reading
   `Notebook: Work` (or `Notebook: PDF` to keep it a PDF). Databases in `send_databases`
   also get a **Supernote notebook** column for the same choice. With neither, or a name no
   notebook has, Claude picks the notebook that clearly fits (from the names), or none, in
   which case the page goes out as a PDF.
3. InkBridge adds the pages once the notebook has been quiet on Drive for
   `clean_quiet_minutes`. Before it writes, it checks that nothing already in the notebook
   would change, and pins Drive's copy of the notebook as it was (File → Manage versions in
   Drive keeps it), so you can always go back.

Your marks on filed pages become proposed edits, as on PDFs (section 9). Filed pages are
Notion pages, so they don't sync back as notes. Editing the page in Notion files it again as
new pages after the old ones, which stay (delete them on the tablet if you don't need them).
Only Manta notebooks take filed pages; anything else gets a PDF. Once a page is filed, its
earlier PDFs in **Document → InkBridge** go to the Drive trash, except any you've written on
(they keep their `.mark`, and stay).

Check a page's look without sending it: `inkbridge pdf <page link> --out page.pdf` on any
machine with `NOTION_TOKEN` set.

## 9. Annotations back to Notion (Phase 4)

Write on a PDF InkBridge sent, and the change comes back to Notion: applied at once when
Claude is sure of it, otherwise as a proposal you approve. On by default when sending is set
up; it needs nothing new beyond the service account key (already there) and
`anthropic_api_key`. Turn it off with the `annotations` option.

1. On the tablet, open a PDF from Document → InkBridge and write on it: strike out words and
   write the new ones above, tick boxes, cross out a whole line, write in the margin, or use
   the Notes page at the end. Close the document and let the tablet sync.
2. On the next poll (or `POST /annotations` on the status port, or `inkbridge annotations`),
   InkBridge reads the tablet's `.mark` file, finds the ink added since last time, and asks
   Claude what each mark means.
3. Each mark becomes a row in **Proposed edits**, a database InkBridge creates next to your
   synced-pages database. The row shows the printed text, the proposed text, and a picture of
   your handwriting on the line.
4. With `auto_apply: all` (the default) every edit is made right away and the row says
   **Auto-applied**. You only check exceptions, and you find them while reading the page:
   - An edit Claude wasn't sure of (medium or low confidence, or an `[illegible]` word) is
     made and marked " [?]" after the changed words, e.g. "hiking at the river [?]". An unsure
     tick is ticked with " [?]" at the end; an unsure strike-through crosses the text out
     (strikethrough plus " [?]") instead of deleting the block.
   - If you changed the block in Notion since it was printed, your text stays. The pen's
     version goes on a line under it: "✍️ From the tablet: … [?]" (at the end of the page if
     the block is gone). The row says **Conflict**.
   - Margin notes are added as a paragraph after their line. Bare underlines or circles
     (no words) stay in the database only.

   Clear an exception by deleting the " [?]" or fixing the text. `high` or `medium` apply only
   edits at that confidence and leave the rest **New** for you; `off` reviews everything.
5. For a New row, set **Status** to **Apply** or **Dismiss** (typing just "Apply" or
   "Dismiss" into the Result column works too). You can fix the Proposed text (or switch
   Change, e.g. Note → Add text) before you pick Apply. InkBridge makes the change on its next
   poll and sets the row to **Applied**.
6. To take back an applied edit, set its Status to **Undo** (or type "Undo" in Result). The
   block goes back to how it was printed (a deleted block is restored, an added paragraph
   removed) and the row says **Undone**. To correct one instead, fix its Proposed text and set
   Status to **Apply** again.

InkBridge adds two tabs to the database: **To review** (New, Conflict and Failed rows) and
**Done** (everything else, newest first, where recent auto-applied edits are checked and
undone). Rows are kept as history. Delete a tab and it comes back on the next start; rename it
to keep it gone.

| Mark on the PDF | Proposed change |
| --- | --- |
| Words struck out, new words written in or above | Replace text (rest of the block kept, formatting too) |
| Whole line or block crossed out | Delete block (Undo restores it) |
| Box ticked / tick struck out | Tick / Untick the to-do |
| Arrow or insertion with new text | Add text after the block |
| Margin note, question, Notes page writing | Note: a paragraph after the block (or at the end of the page) |

If the block was edited in Notion after the PDF was printed, Apply leaves the page alone and
sets the row to **Conflict**. Undo and corrections likewise leave a block alone if it was
edited after InkBridge changed it, and say so in Result. The PDF and the `.mark` are only ever read. `/status` shows an
`annotations` section with the database link, counts per status, and errors.
`inkbridge annotations --dry-run` prints what would be proposed without writing anything.

## 10. Checkbox tasks in Todoist

Checkboxes already become rows in the **Tasks** database. With a Todoist token set, each new
row also becomes a Todoist task, and ticking it off on either side carries over.

1. In Todoist, open Settings → Integrations → Developer and copy the API token.
2. Paste it into the app's `todoist_token` option and save. Tasks go to a project called
   **InkBridge** (created if it doesn't exist), with one section per notebook. Set
   `todoist_project` for another project ("Inbox" for the Inbox), or turn
   `todoist_sections` off for no sections.
3. On the next poll, open checkbox tasks written from now on appear in Todoist. Each task's
   description links to its Tasks row and the page it was written on, and the Tasks row gets a
   **Todoist** link column.

How it behaves:

- **No duplicates.** Each row's Todoist ID is kept in the state DB; a re-synced page reuses it.
- **Completion both ways.** Ticking the box on the tablet or Done in Notion completes the
  Todoist task (unticking reopens it). Completing a task in Todoist ticks Done in Notion. If
  both sides changed between polls, Notion wins.
- **Backlog.** Open tasks from before the token was set are skipped. To add them once, run
  `inkbridge todoist --backlog` (try `--dry-run` first to see the list), or
  `POST /todoist?backlog=true` on the app.
- A section is named after the notebook when the task is created. Moving a task to another
  section or project in Todoist is kept; completion still syncs.
- Tasks already done when first seen aren't added. A task deleted in Todoist stays deleted;
  a row deleted in Notion leaves its Todoist task alone. At most 50 new tasks per poll.
- `/status` has a `todoist` section; `POST /todoist` runs a pass now.

## 11. Appointments in Google Calendar

With a calendar set, an appointment you write in a notebook ("Dentist Jan 5, 2pm") becomes an
event that links back to its page (ADR 0016).

1. In the Google Cloud project that holds your service account, enable the **Google Calendar
   API** (APIs & Services → Library).
2. In Google Calendar, open Settings → your calendar → **Shared with specific people**, and add
   the service account's address (`client_email` in its key file) with **Make changes to
   events**.
3. Set the app's `calendar_id` option to the calendar's ID (Settings → your calendar →
   Integrate calendar; for your main calendar it is your address). Save and restart the app.

How it behaves:

- **What counts:** something you'll attend, with a stated day. Page dates, due dates, to-dos,
  repeating events and past days are left out.
- With no time written it's an all-day event; with no end, an hour. Times are in the calendar's
  time zone unless the page names another.
- **Unsure readings** are added with " [?]" after the title.
- **No duplicates.** An event already on the calendar at that time with a word of its title in
  common is left alone.
- **Changes.** Correct the day or time on the page and the event moves, unless you moved it
  yourself. Nothing is ever deleted: delete the event in the calendar and it stays deleted.
- `/status` has a `calendar` section; `POST /appointments` runs a pass now.
  `calendar_appointments: false` keeps the calendar readable but adds nothing.

## 12. Weekly review page

Set `weekly_day` (and `weekly_hour`, default 5, local time) and restart the app. Sending must be
set up (section 8), and reading pen marks needs section 9. On that day InkBridge writes a page
under **Weekly reviews** in Notion and puts it in the tablet's Note folder as a new notebook,
"Weekly review <date>". If you turn it on midweek, the first page is made at once.

The notebook needs `send_to_notebooks: true` and full Drive access (section 8); otherwise the page
goes to Document/InkBridge as a PDF. Each week gets a new file, so nothing you have open on the
tablet is rewritten. Move or delete old ones as you like: ticks still count after a move. A page
you add to the notebook syncs like any note.

| On the page | What it does |
| --- | --- |
| Tick, or cross out, an action | Done on its row in Tasks |
| Tick, or cross out, a question or follow-up | "✓ " before the line in the record's column |
| Correct an action's wording | Renames its row in Tasks |
| Write on a blank line under New actions | New row in Tasks, notebook "Weekly review" |
| Anything else (margin notes) | Stays on the weekly page in Notion |

Ticking the page in Notion works the same way; unticking, or Undo in Proposed edits, reopens.
Deleting the page or a line by hand in Notion closes nothing. The last five pages are read.

To keep a notebook off the page, tick **Leave out of weekly review** on its row in Notebooks.
`POST /weekly` makes a page now; `/status` has a `weekly_review` section.

## 13. Claude's notes on your pages

Claude can add a few short notes at the bottom of a page, above the scan: another page of yours
that answers a line, two pages that disagree, or the answer to a factual question, with its
source. Most pages get none. It needs `anthropic_api_key`, and is off until you ask for it:

- **For a notebook:** tick **Claude's notes** on its row in Notebooks. Pages you write or change
  from then on are read, half an hour after you stop writing on them; the ones already there are
  left alone.
- **For one page:** draw a **?** with a circle around it in the page's bottom-right corner. It is
  read at once, and its notebook needn't be ticked. While the mark is there the notes are kept up
  to date. (A page with the tablet's own recognized text isn't read by Claude, so the mark isn't
  seen there.)

Good to know:

- **On the tablet:** a page with the circled ? also gets its notes in its empty space, in your
  handwriting font. This needs Clean-up on (its font and full Drive access; see below) and happens
  once the notebook has been quiet for as long as Clean-up waits. As after a clean-up, sync the
  tablet before writing more in that notebook. Rub the notes out to be rid of them, and the ?
  too, or they come back. A page with no room keeps them in Notion only.
- Your words aren't touched. The notes are in a grey "Claude's notes" box in Notion.
  They aren't printed on pages you send to the tablet, and don't reach Tasks, the weekly review or the calendar.
- To compare pages, Claude is shown the newest pages of the ticked notebooks and of the page's
  own notebook, never those of others. For a web search only the question is sent, worded without
  private names.
- Rewriting the page replaces its notes. If you edit the page in Notion, InkBridge leaves it
  alone from then on, notes included.
- Untick the box to stop. Notes already written stay until the page changes.
- Cost: roughly 3 cents per page read, about 10 when it searches the web.
- `/status` has a `claude_notes` section; `POST /notes` runs a pass now.

## Clean up handwritten pages

With `clean_up: true`, InkBridge can rewrite a page neatly in your handwriting font, inside
the same notebook, as pen strokes you can still lasso and erase (ADR 0013).

1. Set `handwriting_font` (see above) and `clean_up: true`, then restart the app.
2. Open the status page's Drive link and connect again. Google now asks for access to your
   whole Drive, because InkBridge has to change files the tablet created. Google may warn
   that the app isn't verified; it's your own OAuth client, so continue.
3. On the tablet, draw a small **c** with a circle around it in the bottom-right corner of a
   page you want cleaned. (Or tick **Clean up** on the page's record in Notion, after fixing
   any transcription mistakes there.)
4. After the next check, once the notebook has been left alone for 10 minutes, the page is
   rewritten from its transcript: each line where you wrote it (at its angle if you wrote it
   turned), with your arrows, boxes and sketches left exactly as drawn. The original notebook (zipped) and the page scan are in
   the record's **Original** column. To undo, download that zip and put the .note back in
   the Supernote folder on Drive.

Not cleaned (the status page says why): text with `[illegible]`, more text than fits one
page, pages with ink on extra layers or text boxes, landscape pages, and notebooks split by
heading.

## 11. Writing preferences (how Claude reads your handwriting)

On its first poll after this update, InkBridge creates a **Writing preferences** page on the
Notion page that holds Synced pages (next to Notebooks and Tasks). Whatever you write there
is added to what Claude reads before it transcribes a page or reads your pen marks on a sent
PDF. Use it for things Claude can't know or keeps getting wrong, for example:

- how you form a letter or digit ("my 1 has a flag at the top and a short foot; it is not a 2")
- the languages you write in, and whether you mix them on one page
- your name and initials, names of people and places you write often
- abbreviations you use ("w/" = with, "mtg" = meeting)

Write under the headings in plain sentences or bullets. The gray callout at the top is help
text and isn't sent; a page with only headings counts as empty. Edits apply within about
10 minutes, to pages read after that: pages already in Notion aren't re-read. Keep it short
(the first 4,000 characters are used). Pages the tablet recognized itself (notebooks with
handwriting recognition on) use the tablet's text, so preferences don't change those.

Moving or renaming the page is fine: InkBridge remembers it by ID. If you delete it, it is
created again, empty. Turn the feature off with the `preferences` option.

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

To send Notion pages to the tablet (section 8) from a VPS: put the OAuth client file at
`config/google-oauth-client.json`, set `INKBRIDGE_GOOGLE_OAUTH_CLIENT=/config/google-oauth-client.json`
and `INKBRIDGE_SEND_DATABASES` / `INKBRIDGE_SEND_INBOX_PAGE` in `.env`, then run
`docker compose exec inkbridge inkbridge drive-connect` once and follow its prompts.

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
| `conflict-copy` events | The tablet's sync conflicted and left a `<name>_CONFLICT_<time>.note` beside the notebook. InkBridge skips the copy. Take what you need from it on the tablet, then delete it. |
| `Send to Supernote: Google Drive isn't connected yet` | Do section 8.4. |
| `Send to Supernote: Google Drive access was revoked or expired` | The OAuth app is still in Testing (8.1.3), or you removed its access. Publish it, then open InkBridge in the sidebar → Google Drive → **Connect again**. |
| `Send to Supernote: Notion database …: 404` | Connect the integration to that database (8.2). |
| PDFs never reach the tablet | The InkBridge folder isn't inside Supernote/Document (8.4.3), or the tablet hasn't synced. |
| Nothing new appears | The tablet hasn't uploaded yet. Check the file's modified time in Drive and `modified_after`. |

A file that fails is retried after 5 minutes, then 10, 20 and so on up to every 6 hours, until it
succeeds or the file changes. Network errors, rate limits and 5xx responses are also retried a
few times within a poll.

## Web UI access (security)

The web UI (status page, Google Drive sign-in) has no login of its own, so by default it opens
only through Home Assistant ingress, the **InkBridge** sidebar entry, which needs your HA login.
Requests from anywhere else are refused.

If you need direct access on the LAN (for scripts or `curl`):

1. On the app's **Network** tab, set a host port for `8080/tcp` (for example `8765`).
2. Set the option `lan_access` to `true`, then **Save** and **Restart**.

Anyone on your LAN can then use it, including reconnecting Google Drive to a different
account. InkBridge still refuses requests whose `Host` isn't an IP address, a single-label
name like `homeassistant`, or a `.local` name (this blocks DNS-rebinding web pages), and
cross-site POSTs. Whenever Google Drive is connected, InkBridge logs the account and sends a
`notify_url` alert, so a change you didn't make shows up.
