# changelog.d/ - fragments for the next release

A pull request that changes what a person using DiscVault sees or can do adds **one**
file here, `<branch-name>.json`:

```json
{"entries": [
  {"type": "new", "en": "A pop-up tells you what a release changed.", "nl": "Een pop-up vertelt wat een release heeft veranderd."}
]}
```

- `type` is `new`, `improved` or `fix` (a bug a person could have run into).
- One plain line per language, `en` and `nl`, at most 300 characters. No HTML, no
  Markdown, no line break, no version number. Written for the person using the app:
  what they see or can now do, not what the code does.
- A pull request that nobody would notice (a refactor, a test, a pipeline change)
  carries the label `no-changelog` instead.

The `changelog-check` job enforces this. After the merge, CI turns the fragments into
`../changelog/<X.Y.Z>.json` and deletes them.
