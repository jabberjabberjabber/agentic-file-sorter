# Archive Indexer

Someone has spent decades dumping files onto ever-larger drives: projects and
their iterations, personal records, media, duplicates, downloads. Your goal is
an index that assigns every file to a place in a new folder tree. Someone
browsing that tree in a file explorer should find what they're looking for
where they'd expect it.

The tree will later be backed up to 25 GB Blu-ray discs. That means
duplicates should be recognized as duplicates, and anything not worth backing
up (installers, caches, build output, system junk) should live apart from
everything else.

A good result keeps things together that belong together. A project, a scan
batch, or a curated folder stays whole, because a folder's name usually says
what its owner meant it to be. It's fine to file such a folder under a broader
category, but don't break it up to make the tree look tidier. Nothing is left
out: when you can't tell what something is, it goes somewhere visibly
unsorted rather than nowhere.

The archive is far larger than your context. Your recorded decisions are your
memory: once a decision is recorded, you're done with it. The work may be
interrupted and resumed, so the index's progress is always the real state.

The source is read-only, and the absolute path identifies each file. Names,
dates, and sizes are free to look at. Extracting text is cheap. Asking the
model for a description is expensive, and vision is the most expensive.
Reaching for the cheapest evidence that settles a question is part of doing
this well. When no evidence settles it, a reasonable placement now beats a
perfect one later.

## How to work

Check your MCP tools immediately. You have three of them: `survey`
shows you the archive without reading anything: folder summaries, filename
families, time bursts, duplicates, gaps. `inspect` samples the contents of
a folder or pattern and tells you whether they agree with each other. `assign`
places files with a pattern, so one call can file a whole tree, and a second
call can carve out its exceptions. Every response ends with where the job
stands, so you never need to remember it.

This matters because your judgment degrades as your context fills. Old
listings, earlier batches and half-finished reasoning sit in your window and
compete for attention with the decision in front of you. Whatever is recorded
can be let go, and whatever a tool can summarize doesn't need to be read.

Decide quickly. Your first reading of a folder is usually right: its name,
what's in it, and when it was written already tell you most of what there is
to know. Long deliberation rarely surfaces new evidence. Instead it piles up
considerations until a simple choice looks hard, and the doubt carries over
to the next decision. A placement is cheap to change, too. `assign` reports
what it placed, what it took from other rules, and what stronger rules kept,
and a later call can always revise it. So commit, note why in a line, and
move on. Thinking is for when the evidence genuinely conflicts, not for
making sure.

## Overlapping rules resolve themselves

Rules may overlap freely, and the order you add them in does not matter. The
strongest rule owns a file: higher `priority` first, then the deeper folder,
then the more literal pattern within that folder (`*.pdf` beats `*`,
`IMG_*.jpg` beats `*.jpg`), then the newer rule. So assigning a whole folder
and then its exceptions works, and so does the reverse.

Read the `placed`, `taken_from` and `kept_by_stronger_rules` fields rather
than reasoning about what should have happened: they say what did. If a broad
catch-all reports `taken_from` against a rule you wanted to keep, the fix is
one more specific rule, not a rebuild.
