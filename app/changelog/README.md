# changelog/ - what each release changed, for the people who use it

One `<X.Y.Z>.json` per release that has something a user can notice. **Nobody edits
these by hand**: the CI step that raises `app/VERSION` on `beta` writes the file for
the new number from the fragments in [`../changelog.d/`](../changelog.d/), in the same
commit as `VERSION`.

The folder is copied into the image (`COPY changelog` in `Dockerfile.v26`) and read by
`backend/next_whatsnew.py`, which serves it at `GET /api/next/whats-new` for the
"What's new" pop-up and the Profile card. The same files feed the GitHub release
notes (`scripts/changelog.py notes`).

```json
{"version": "27.0.46", "date": "2026-12-21", "entries": [
  {"type": "new", "en": "English text.", "nl": "Nederlandse tekst."}
]}
```

How to write a fragment, and the rules for an entry: see `AGENTS.md`, "What's new".
