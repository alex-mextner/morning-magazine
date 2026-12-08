# Newspaper density verification

The project owns its OpenCV checker and its `review visual` extension. No global
review-cli installation or registry is modified. The same checker runs before a
publication can become ready and inside native visual review.

## What is measured

PDFium rasterizes each A5 reader page at 120 dpi. OpenCV locates the masthead's
blue rule, then measures the two body columns independently. The crop excludes
the 10 mm outer margins, 5 mm gutter, masthead and 14 mm bottom margin. A dense
left column therefore cannot compensate for an empty right column.

A row needs ink across at least 4% of its column width to count as content; a
thin divider alone does not count. Morphological closing joins normal gaps
between lines up to 4 mm. Connected components in the remaining blank row mask
identify contiguous empty regions, including a large unused column bottom.

The fixed publication thresholds are:

| Measurement | Requirement |
| --- | --- |
| Occupied height of each column | At least 70% |
| Largest continuous empty height in each column | At most 22% |
| Difference between column occupancy values | At most 25 percentage points |

The report also retains raw ink fraction, content bounding boxes and every blank
region of at least 5 mm. `density.json`, clean page rasters and annotated overlays
are written with mode 0600. Green rectangles mark measured body regions; red
rectangles mark large blank regions. Use the **clean** `page-N.png` for subsequent
review, never an annotated overlay.

These measurements detect layout holes. They do not decide whether an article
is interesting, whether an image is meaningful, or whether text is correct.
TextLint, complete-text verification, source checks and visual inspection remain
separate requirements. A missing dependency, missing full-page masthead,
unexpected page dimensions or incomplete rasterization cannot produce a pass.

## Continuous layout and previews

Approved stories continue through available columns. A headline stays with the
opening lines. If a lead image would strand useful space at a column end, its
unchanged image and credit can follow the story's copy. A bounded search balances
column breaks across the occupied pages while preserving article order and page
count; it uses measured typeset heights, without inspecting or changing the CV
thresholds. A separator after the final source is optional at a column bottom.
Identical adjacent image-credit and source-author lines
combine into one attribution that retains the author and domain.

`layout.render_preview` emits only occupied pages, up to 32, ignoring editorial
page hints. It neither pads the issue nor invents content. A short last page can
still fail the density check. The selected-edition flow retains the user's
choices, reports insufficient fill and does not deliver a failing PDF. Its
private diagnostics remain available for repair. A passing preview receipt
still states `print_ready: false`.

The print path still requires four A5 pages and the existing A4 booklet order
4|1, 2|3. Four pages alone do not make an issue ready. Insufficient approved
content blocks publication rather than producing sparse filler pages. Printing
can remain paused independently of all these checks.

The issue date appears once on the cover, for example `8 декабря 2026`. Source
dates are omitted by default; an explicit `source.show_date` shows a human date
when chronology matters. Service descriptions and generic source instructions
are absent from the newspaper itself.

## Run the checker

Install the project requirements into the project `.venv`, then:

```sh
.venv/bin/python -m morning_magazine.visual_quality --pdf reader.pdf --output-dir private/visual
.venv/bin/python -m morning_magazine.visual_quality --pdf preview.pdf --preview --output-dir private/preview-visual
review visual private/visual/page-1.png --project . --check newspaper-density --strict --no-ai --json
```

The standalone checker exits 0 on a complete pass, 2 on a complete density
block, and 3 on a verification error. A native strict visual block exits 10.
`--no-ai` demonstrates this deterministic OpenCV module; it does not replace
other required native review stages. On a passing CV result, native review can
still return `human_review` and exit 10 because it requires a vision verdict for
an overall keep. Inspect the `newspaper-density` module decision separately;
do not relabel that pending overall verdict as a complete visual pass. Full
native visual review needs a configured vision-capable backend. Repeat the check for every clean
reader page, or check an imposed A4 spread: the module measures its two A5 halves
independently.

The native adapter uses this repository's `.venv/bin/python` and exact `src`
tree. An absolute `MORNING_MAGAZINE_VISUAL_PYTHON` can select another project
environment. Missing interpreter, missing dependencies, timeout, malformed JSON
or an incomplete report yield a native blocking verdict, never abstention.

## Regression evidence

The exact original reader PDF reported on 8 December 2026 has SHA-256
`18475f6b832e2d6496602f9db96fa184663cae1c982cccf4ba636c409f041c11`.
It is a negative control: its first page's right column is about 35% occupied,
with a continuous blank region around 63% of the content height. The third and
fourth pages have still larger empty right-column regions. The whole issue
blocks even though its second page passes.

The same five frozen articles and three original images, without new content or
editing calls, now form a three-page layout preview. All six columns pass the
unchanged thresholds. This is evidence of layout behavior, not a new approved
edition. The original PDF and publisher images remain private and are not part
of the repository.

CI runs public geometry regressions for a dense page, the observed empty-column
shape, empty pages, single empty columns, thin rules, normal margins/gutters,
private evidence files, continuous text and compact previews. To additionally
exercise the exact private PDF when it is available:

```sh
MORNING_VISUAL_BASELINE_PDF=/absolute/path/original.pdf .venv/bin/python -m unittest tests.test_visual_quality
```

That test checks the original hash before asserting the blocking result. Without
the private artifact it is explicitly skipped; the public regressions still run.
