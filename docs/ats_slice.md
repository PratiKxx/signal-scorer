# Random ATS slice

**Why it exists.** The 84-account test set came from a list of companies already known to
have a Greenhouse or Lever board, so it overstates how often ATS detection succeeds. This
slice measures ATS detection on companies picked for some other reason.

**How the 30 domains were drawn** (`scripts/make_ats_slice.py`, reproducible):

| | |
|---|---|
| frame | Y Combinator company directory, community mirror `https://yc-oss.github.io/api/companies/all.json` |
| snapshot | fetched 2026-11-13, sha256 `caaff1f28ef4d6e8759f2c901fc88a8fafe8400214016cfe8700cb544fec513e`, 6,394 companies |
| filters | status Active, industry B2B, has a website, team size >= 11, not in the dev, test or adopt-test sets |
| frame size after filters | 742 |
| draw | `random.Random(20261113).sample(sorted(frame), 30)` |

No filter looked at hiring or job boards. Team size >= 11 drops tiny teams that rarely run
an ATS at all; including them would mostly measure "no jobs".

**The frame's own bias.** YC companies lean toward modern ATSs (Ashby, Greenhouse), so this
slice is "random among YC B2B startups", not "random among all B2B companies". It's a
different bias from the test set's, and that's the point of having both numbers.

**Labeling.** Fill only the `ats` column of `data/labels/ats_slice.csv`, using the `ats` rules
in `docs/labeling_rubric.md` (`greenhouse`, `lever`, `ashby`, `other`, `none`; blank = couldn't
tell). Label blind: the pipeline's output for these domains is hidden from every command
and never synced to HubSpot.

**Pipeline input.** The slice runs with domains only (no company names), like the test set,
and only the stages ATS detection needs, so it costs nothing:

```bash
uv run signal-scorer run --input data/labels/ats_slice.csv --stages homepage,hiring
```
