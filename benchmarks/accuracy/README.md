# Accuracy benchmark

Shows whether a change makes the tool better or worse, before it is committed.

It sends fixed rows through the real pipeline and compares every link with the
answers in the BDR and with the last accepted result.

| Rows | What they are |
|---|---|
| 69 hard | one-word titles, namesakes, wrong client links, titles without an account of their own |
| 50 normal | brands whose client links are filled in |

## Before every commit

```
python benchmarks/accuracy/run.py
```

Free and offline: Google, the model, Apify and the pages answer from `answers.jsonl.xz`.
It ends with `nothing got worse`, or lists each link that did, before and now. It fails when

- a client's link was lost,
- a right link was lost, or is no longer Verified,
- a new Verified link is not in the answers,
- a link that must not appear is back.

**`NOT COMPLETE`** means the change asks something new (another prompt, another page). Run it
once with `--fetch`; it uses the keys in `.env`. Google searches are capped at 100 a run
(`--max-google`).

**24 of the 50 normal rows are skipped for now** (`"waiting"` in `cases.json`): the Google
credits ran out before their answers were saved. With about 100 credits: run
`--waiting --fetch`, remove the `"waiting"` lines, then `--accept`.

## When the result is better

```
python benchmarks/accuracy/run.py --accept
```

Saves the result as the new baseline. Do this only after reading the list of changes, and
commit `baseline.json` and `answers.jsonl.xz` with the change.

## Before a deploy

```
python benchmarks/accuracy/run.py --fresh
```

Asks the model, Apify and every page again (about 10 minutes); Google's saved answers are
reused. Pages and the model vary a little from day to day, so read the list instead of
expecting no changes.

## Adding a reviewed case

Add a row to `cases.json`:

- `row`: the input columns as in the client's file,
- `answers`: the right handles per platform, lower case,
- `must_not`: handles that must never appear,
- `must`: `["handle", "Verified"]` when a link has to be found.

Then run with `--fetch` and `--accept`.

## Limits

- The rules were tuned on these rows, so the numbers here are higher than on new brands.
  Check accuracy on brands that are not in this file.
- The Apify profile search is switched off here: its runs have failed since 15 December 2026.
- The BDR lists one account per platform. "Another account" can be the same person's second
  official account.
- `answers.jsonl.xz` holds public search results and pages, no keys.
