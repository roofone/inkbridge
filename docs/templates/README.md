# Supernote templates

## `meeting-margin.png`

A lined page with a narrow left margin column for meeting notes, sized for the A5 X2 Manta
(1920 × 2560, grayscale). Put the margin symbols in the column: □ action, * decision, ? open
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

## `handwriting-sheet-1.png` … `handwriting-sheet-4.png`

Writing sheets for making a font from your handwriting (for e-ink PDFs that look handwritten).
Each box is labelled with one character and has guide lines that show on e-ink: thin ascender
line, dashed x-height, thick baseline, thin descender line. Sheets 1–2 hold every character
once; sheets 3–4 (optional) hold two more copies of a–z and 0–9, labelled #2 and #3. The font
cycles through the copies as it sets text, so repeated letters (the "ll" in "hello") don't look
stamped. Same size and install steps as
above. Regenerate them with `inkbridge font-sheet --out docs/templates`.

1. Make a new standard notebook. Give page N the template `handwriting-sheet-N` (pages 3–4
   can be added later).
2. Write one character per box, sitting on the thick line, at your normal style but a little
   larger. Descenders (g, j, p, q, y) go down to the bottom line. Use the black pen; a box left
   empty is left out of the font. Move the floating toolbar off the boxes while you write.
3. Let it sync to Google Drive, then build the font from the `.note` file:

   ```sh
   pip install -e ".[font]"
   inkbridge font-build "My Handwriting.note" --name "My Handwriting" --out out/hand.otf
   ```

   It reads the pen layer only (the template is hidden), traces each box and writes an
   OpenType font plus `out/hand.png`, a sample line to check spacing and baseline. Use
   `--first-page N` if the sheets don't start on page 1, and `--neat 0` to keep letter
   heights exactly as written (default 0.85 evens them out).
   Add `--make-variants` to have the #2/#3 copies made from your main letters instead of
   writing sheets 3–4.

To use the font on the tablet, upload it to Google Drive in a folder InkBridge's service
account can read (the Note folder works), then set the app's `handwriting` option to on and
`handwriting_font` to the file's link.

Don't commit the notebook or the font: they are your handwriting.
