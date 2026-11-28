# ADR 0007: Phase 3, Notion pages to the Supernote as PDFs

Status: accepted (2026-11-28). Not yet verified on the device.

## Context

Spec requirement NT-07: render chosen Notion pages as e-ink PDFs and deliver them to the tablet,
without ever modifying native notebooks, and in a form Phase 4 can read annotations back from.
The A5 X2 Manta syncs the `Supernote` folder in the user's personal Google Drive; documents live
in `Supernote/Document`.

## Decisions

**Choosing pages.** A "Send to Supernote" checkbox on rows of configured databases (InkBridge adds
the column, plus a "Sent to Supernote" date), and an optional inbox page whose sub-pages, page
links and @-mentions are sent. The checkbox is the natural Notion gesture; the inbox covers pages
that aren't in a database.

**Writing to Drive: OAuth with `drive.file`, not the service account.** Service accounts have no
Drive storage quota, so they can't create files in a personal My Drive ("Service Accounts do not
have storage quota"); shared drives, the usual workaround, need Google Workspace. `drive.file` is
the narrowest scope that works: InkBridge only sees files it created. It is non-sensitive, so the
OAuth app can be published to production without Google review, and production refresh tokens
don't expire after 7 days. The cost: `drive.file` can't create files in a folder it didn't create,
so InkBridge makes its own `InkBridge` folder and the user moves it into `Supernote/Document`
once. The sign-in uses the loopback redirect with a paste-back step (served at `/drive`) because
the app runs headless on the HA box. The refresh token is stored at
`/data/google-oauth-token.json` (0600), next to the state DB, never in options or source.

Rejected: full `drive` scope (restricted; needs a security assessment or 7-day tokens);
Apps Script relay (another secret and deployment); Supernote "Browse & Access" over Wi-Fi
(manual, only while the screen is open).

**Rendering: WeasyPrint (HTML/CSS).** Page size 162.6 x 216.7 mm, the Manta screen's exact
3:4 shape at 300 ppi, so text prints at true size with no letterboxing. Black only, 11.5 pt
serif body, 34 mm right margin for handwriting, optional lined Notes page. Images are fetched
up front (Notion's signed URLs expire in an hour), converted to grayscale, and capped at screen
size. Needs Pango and fonts from the OS (Dockerfile).

**Change detection.** Notion's `last_edited_time` gates a fetch; a hash of the printable HTML
(image URLs without their signatures, no edit time) gates a render and upload. Writing the
"Sent to Supernote" date stores the returned edit time, so it doesn't trigger a resend.

**Never overwrite handwriting.** The Supernote keeps PDF annotations in a `.mark` file beside the
PDF. InkBridge shares its folder with the service account (reader) and checks for one before
replacing a PDF. If there is one, or it can't check, the update goes to `Title (vN).pdf` and the
annotated file stays. If the user deletes the PDF on the tablet, it isn't resent until the page
is unchosen and chosen again.

**Phase 4 hooks.** Each block gets a PDF anchor `b-<block id>`. Per file version, the state DB
keeps the page map (block ID and y position on each PDF page) and the printed text of every
block (`sent_files` table), and Drive `appProperties` carry the Notion page ID and version.
Annotation strokes can then be mapped to the block they sit beside and turned into proposed
edits.

## Open questions (need the device)

- `.mark` file naming as uploaded by current firmware (`Title.pdf.mark` assumed; `Title.mark`
  also checked).
- Whether the tablet picks up a replaced PDF's new contents without user action.
