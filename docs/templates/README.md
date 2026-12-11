# Supernote templates

## `meeting-margin.png`

A lined page with a narrow left margin column for meeting notes, sized for the A5 X2 Manta
(1920 × 2560, grayscale). Put the margin symbols in the column: □ action, ◆ decision, ? open
question, → follow-up or person. See "Meeting notes (margin symbols)" in
[DEPLOYMENT.md](../DEPLOYMENT.md).

Install it on the tablet:

1. Download the PNG (on GitHub, open the file and use **Download raw file**).
2. Copy it to the tablet's `MyStyle` folder: over USB, with Supernote Partner, or by putting it
   in `Supernote/MyStyle` on Google Drive and syncing (tick MyStyle in the tablet's Drive sync
   folders if it isn't already).
3. On the tablet, in a standard (not real-time recognition) notebook, tap **Templates** in the
   toolbar (under the ⋯ menu when the toolbar is docked top or bottom), open **MyStyle** or
   **Customization**, and tap the image.

To use it on existing pages, open the notebook's **Pages** screen, select the pages, tap
**Templates** and pick the image. Changing the template changes those pages' content hash, so
InkBridge transcribes them again on the next poll (a page edited in Notion since InkBridge last
wrote it is left alone and logged as a conflict).

A Nomad needs 1404 × 1872; this image is Manta-sized and would be scaled.
