---
name: slide-decks
description: Build or edit a slide deck (.pptx or Google Slides), render every slide to an image, look at it, and fix clipping or overflow before delivering. Read this before creating or changing any presentation.
---

# Slide decks

Never deliver a deck you have not looked at.
Text that runs off a slide or out of its box is the most common defect, and you cannot see it from the code that built the deck.

## Build the .pptx with explicit geometry

Build with `python-pptx` (preinstalled) from a script you can rerun, under `/workspace/decks/`, never inside a repository.

- Start from `Presentation()`, set a 16:9 canvas (`slide_width = Inches(13.333)`, `slide_height = Inches(7.5)`) and add slides on the blank layout (`slide_layouts[6]`).
  Layout placeholders bring their own geometry and font sizes, which is where overflow hides.
- Place every text box, shape and image with explicit `left`, `top`, `width` and `height`, inside 0.5in margins: `left + width <= 12.83in`, `top + height <= 7in`.
- Set every font size and paragraph alignment explicitly (shapes center their text by default), `word_wrap = True` and `auto_size = MSO_AUTO_SIZE.NONE`.
  Autofit is a flag PowerPoint applies when it opens the file; LibreOffice and Google Slides do not apply it the same way, so never rely on it.
- Budget text to its box before rendering: a line holds about `width_pt / (0.5 * font_pt)` characters and a box about `height_pt / (1.2 * font_pt)` lines.
  Keep titles to one or two lines at 28–40pt and body text at 14pt or more.
- When content does not fit, cut words or split the slide before shrinking type.

## Render every slide

LibreOffice may not be in the image yet; install it once per sandbox if `soffice` is missing:

```bash
command -v soffice >/dev/null || (apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends libreoffice-impress poppler-utils)
```

Then render the deck to one PNG per slide:

```bash
deck=/workspace/decks/deck.pptx out=$(mkdir -p /workspace/decks && mktemp -d /workspace/decks/render-XXXXXX)
soffice --headless -env:UserInstallation=file:///tmp/lo-profile \
  --convert-to 'pdf:impress_pdf_Export:{"ExportHiddenSlides":{"type":"boolean","value":"true"}}' --outdir "$out" "$deck"
pdftoppm -png -r 80 "$out"/*.pdf "$out/slide"
```

Each image is exactly the slide canvas, so anything past an edge is cut off in the image.
Hidden slides are rendered too, so `slide-N.png` is slide N of the deck.
Each render gets a new directory under `/workspace`, so you can share its PNGs and links you already shared keep showing the slides they showed.
If the install or render fails, say the deck is unverified and why; never describe it as checked.

## Look, fix, repeat

Open every `slide-*.png` with `read_file`, which shows you the image, and check each one for:

- text cut off at a slide edge, or running past the bottom or side of its box;
- shapes, text or images overlapping each other;
- titles wrapping onto more lines than planned, or a box with lots of empty space next to cramped text;
- leftover placeholder text, low-contrast text, or a substituted font.

Fix the build script, never the rendered output, then render and look again.
Stop when every slide is clean; after three rounds, report the slides that still have a defect.
LibreOffice wraps text almost, but not exactly, like PowerPoint and Google Slides, so leave a line of slack in every box.

## Deliver

Share the `.pptx` with `create_sandbox_file_download_url` (`content_type` `application/vnd.openxmlformats-officedocument.presentationml.presentation`), and include the rendered PNGs when the person would want a preview.
Say which slides you rendered and checked.

Google Slides needs extra care, because Robin's Google tools cannot do everything a deck needs:

- Before building, use `search_tools` to see what the connected Google Slides and Drive tools can do.
  At the time of writing they can create a presentation, add slides by layout, replace and style text, and insert images, but cannot set a shape's size or position, autofit text, render a slide thumbnail, or upload a file to Drive.
- For a new deck the person wants in Google Slides, build and verify the `.pptx` here and share it with the steps to convert it: upload it to Drive and choose **Open with → Google Slides**, or use **File → Import slides** in an existing deck.
  Only say the deck is in their Drive if a tool actually put it there.
- When editing an existing Google Slides deck through the text tools, you cannot see the result.
  Keep replacement text no longer than what it replaces, and tell the person the change is visually unverified.
  If they share the deck as a `.pptx` or PDF export, render and check that instead.
