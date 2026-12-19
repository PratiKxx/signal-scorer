# 3-minute demo: one account, raw domain to HubSpot record

The account is `webflow.com`, because it has both kinds of uncertainty: an industry guess at
0.60 confidence, and a headcount nobody could find. `algolia.com` shows a source that failed.

## Before recording

1. Open a terminal in the project folder with a large font, and HubSpot on the Webflow company.
2. In HubSpot, check that Signal tier, Signal score and Score reasons are visible on the record.
3. Run `uv run signal-scorer sync` once, so the first sync on camera has nothing left over.
4. Don't open `data/labels/`, and don't pass `--include-test-set`: the test set is still blind.

## Script

**0:00 What it is.** "This takes a company domain, researches it, scores it and syncs it to
HubSpot. I'll follow one account all the way through, including a field it wasn't sure about."

**0:15 One account.**

    uv run signal-scorer trace webflow.com

"Four sources ran. Here are the fields, each with the quote it came from. The model gave
industry 0.60, so it's flagged. It had no quote for headcount, so it returned nothing
instead of guessing. The score comes from a config file, not the model."

**0:55 The unsure field in HubSpot.** Show Score reasons on the Webflow record.
"The rep sees the same warning: industry is a low-confidence guess, headcount unknown. An A
built on a guess shouldn't look like a solid A."

**1:15 A source misses.**

    uv run signal-scorer trace algolia.com

"Their homepage blocked us with a 403. The run carries on, the score is marked provisional,
and the reason is written to HubSpot. If a job board disappears and that would lower a tier,
the sync holds the write and asks a person."

**1:45 A conflict with the CRM.** In HubSpot, change Webflow's Signal tier from A to C and save.

    uv run signal-scorer sync
    uv run signal-scorer trace webflow.com

"I'm a rep and I disagree. The sync checks who last wrote the field, sees a person, keeps C,
and puts both values in the review queue." Refresh HubSpot: still C.

**2:30 A person decides.**

    uv run signal-scorer review correct webflow.com industry productivity_collaboration --note "Checked their site"

"My answer now wins on every later run, and the model's original is kept so I can still
measure the model."

**2:45 Honest close.** "I'm hand-labeling a blind test set now, so I'm not quoting an accuracy
number yet. It also hasn't run for a real client. What would break first?"

## After recording

Clear Signal tier on Webflow in HubSpot and run `uv run signal-scorer sync`. An empty field
means "use the pipeline's value", so A comes back and the conflict clears.

## Likely questions

- **How do you know a person made the edit?** HubSpot stores the source of every change. API writes say `INTEGRATION`, a person says `CRM_UI`. No history is treated as a person's.
- **What isn't covered?** Another integration's edit also says `INTEGRATION`, so it would be overwritten. An edit made in the seconds between our read and our write is also missed.
- **Can you undo a bad write?** Every change is stored locally with its before and after values (`crm_writes`). There is no automatic rollback.
