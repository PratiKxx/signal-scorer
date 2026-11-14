"""Blind labeling tool: one domain at a time, fixed choices only, saved on every change.

Run with `signal-scorer label`. Reads only the label CSV and the rubric (via
signal_scorer.labeling); never the database, out/, or HubSpot.
"""
import streamlit as st

from signal_scorer import labeling as L

st.set_page_config(page_title="Blind labeling", layout="wide")
st.title("Blind labeling")
st.caption("This page reads only the label file and the rubric. It never shows pipeline output.")

file_label = st.selectbox("Label file", list(L.FILES), key="file")
lf = L.FILES[file_label]
columns, rows = L.load(lf)
rubric = L.rubric_sections()

if st.session_state.get("idx_file") != file_label:   # first load, or switched files
    st.session_state.idx_file = file_label
    st.session_state.idx = L.first_unlabeled(lf, rows) or 0
idx = min(st.session_state.idx, len(rows) - 1)
row = rows[idx]
domain = row["domain"]


def widget_key(field: str) -> str:
    return f"{lf.name}:{domain}:{field}"


def save_row() -> None:
    """Called whenever any answer on this row changes."""
    values = {f: st.session_state[widget_key(f)] for f in (*lf.fields, "notes")}
    try:
        L.update_row(lf, columns, rows, idx, values)
        st.session_state.save_error = None
    except PermissionError:
        st.session_state.save_error = (f"Couldn't save: {lf.filename} is open in another program "
                                       "(Excel?). Close it and change the answer again.")


def go(i: int) -> None:
    st.session_state.idx = max(0, min(i, len(rows) - 1))


done, total = L.progress(lf, rows)
st.progress(done / total if total else 0.0, text=f"{done}/{total} labeled")

with st.expander("Rules for the labeler"):
    st.markdown(rubric.get("rules", ""))

nav = st.columns([1, 1, 2, 3])
nav[0].button("Back", on_click=go, args=(idx - 1,), disabled=idx == 0, key="back")
nav[1].button("Next", on_click=go, args=(idx + 1,), disabled=idx == len(rows) - 1, key="next")
target = L.first_unlabeled(lf, rows)
nav[2].button("Jump to first unlabeled", on_click=go, args=(target if target is not None else idx,),
              disabled=target is None, key="jump")
nav[3].markdown(f"Row **{idx + 1}** of {total}" + ("  (labeled)" if L.is_done(lf, row) else ""))

st.header(domain)
link_cols = st.columns(4)
for col, (label, url) in zip(link_cols, L.links(domain).items()):
    col.link_button(label, url)

if st.session_state.get("save_error"):
    st.error(st.session_state.save_error)

for field in lf.fields:
    left, right = st.columns([1, 2])
    options = L.choices(field)
    current = (row.get(field) or "").strip()
    left.selectbox(field, options, index=options.index(current) if current in options else 0,
                   format_func=lambda v: "-- choose --" if v == L.NOT_SET else v,
                   key=widget_key(field), on_change=save_row)
    with right.expander(f"Rubric: {field}", expanded=False):
        st.markdown(rubric.get(field, "(no rubric section found)"))

st.text_input("notes", value=row.get("notes") or "", key=widget_key("notes"), on_change=save_row)
st.caption(f"Saved to data/labels/{lf.filename} after every change. 'unsure' = you looked and couldn't tell.")
