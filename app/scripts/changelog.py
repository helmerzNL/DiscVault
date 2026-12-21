#!/usr/bin/env python3
"""The "What's new" changelog: fragments, versioned files and release notes.

Follows App-Guidance ``shared/guidelines/whats-new.md``. One text, written by the
change that made it, in every language the app writes release text in, feeds
three things: the pop-up (``js/whatsnew.js``), the Profile card button and the
GitHub release notes.

Two file kinds, both plain JSON:

* a **fragment**, ``app/changelog.d/<name>.json``, written by a pull request::

      {"entries": [{"type": "new", "nl": "Dutch text", "en": "English text"}]}

* a **versioned file**, ``app/changelog/<X.Y.Z>.json``, made by the CI step that
  raises ``app/VERSION`` on beta (``collect``) and shipped in the image::

      {"version": "27.0.46", "date": "2026-12-21", "entries": [...]}

A pull request never knows its own version number (CI hands it out after the
merge, see AGENTS.md section 5), which is why a change adds a fragment and not a
line in one shared file: fragments cannot conflict, and no pull request has to
guess a number.

Sub-commands::

    validate                      every fragment and versioned file must be valid
    check-pr --base A --head B    the pull request check (``changelog-check``)
    collect --version X [--date]  turn the fragments into ``changelog/X.json``
    notes --version X [--after Y] release notes, English first, then Dutch

Only the standard library is used so CI can run it without installing anything.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP_DIR = ROOT / "app"
FRAGMENT_DIR_NAME = "changelog.d"
VERSIONED_DIR_NAME = "changelog"

# English first, then Dutch: the order project-baseline.md section 5 asks of release notes.
LANGUAGES = ("en", "nl")
TYPES = ("new", "improved", "fix")
MAX_TEXT = 300
NO_CHANGELOG_LABEL = "no-changelog"

# The paths whose change a user can notice. Mirrors bump_version.PROTECTED_PREFIXES, which
# decides whether a version bump is due: a change that earns a version number earns a line
# in "What's new" unless it is labelled `no-changelog`.
USER_VISIBLE_PREFIXES = (
    ".github/workflows/",
    "app/Dockerfile",
    "app/backend/",
    "app/deploy/",
    "app/docker-compose",
    "app/frontend/",
    "app/mcp-server/",
    "app/scripts/",
    "dist/plugins/",
)
# Tests and the changelog machinery itself are never something a person using the app sees.
NOT_USER_VISIBLE_MARKERS = ("/tests/", "/test_")
NOT_USER_VISIBLE_PREFIXES = (
    f"app/{FRAGMENT_DIR_NAME}/",
    f"app/{VERSIONED_DIR_NAME}/",
)
IGNORED_SUFFIXES = (".md", ".txt")

SECTION_TITLES = {
    "en": {"new": "New", "improved": "Improved", "fix": "Fixed"},
    "nl": {"new": "Nieuw", "improved": "Verbeterd", "fix": "Opgelost"},
}
VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HTML_RE = re.compile(r"<[^>]*>|&[#a-zA-Z0-9]+;")
MARKDOWN_RE = re.compile(r"(\*\*|__|`|^\s*[-*#>]\s|\[[^\]]*\]\([^)]*\))")


# ---------------------------------------------------------------- versions
def parse_version(value: object) -> tuple[int, int, int] | None:
    """``"27.0.9"`` -> ``(27, 0, 9)``; anything that is not a plain X.Y.Z -> ``None``.

    Compared as numbers everywhere: ``27.0.10`` is newer than ``27.0.9``.
    """
    match = VERSION_RE.match(str(value or "").strip())
    if not match:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


# -------------------------------------------------------------- validation
def validate_entry(entry: object, where: str) -> list[str]:
    if not isinstance(entry, dict):
        return [f"{where}: an entry must be an object"]
    errors: list[str] = []
    allowed = {"type", *LANGUAGES}
    for key in sorted(set(entry) - allowed):
        errors.append(f"{where}: unknown key {key!r} (allowed: type, {', '.join(LANGUAGES)})")
    if entry.get("type") not in TYPES:
        errors.append(f"{where}: type must be one of {', '.join(TYPES)} (got {entry.get('type')!r})")
    for lang in LANGUAGES:
        text = entry.get(lang)
        if not isinstance(text, str) or not text.strip():
            # A missing translation is an error, not a fallback: it is how a Dutch
            # person ends up reading English.
            errors.append(f"{where}: missing text for language {lang!r}")
            continue
        if len(text) > MAX_TEXT:
            errors.append(f"{where}: {lang} text is {len(text)} characters (maximum {MAX_TEXT})")
        if "\n" in text or "\r" in text:
            errors.append(f"{where}: {lang} text must be one line")
        if HTML_RE.search(text):
            errors.append(f"{where}: {lang} text must be plain text, no HTML")
        if MARKDOWN_RE.search(text):
            errors.append(f"{where}: {lang} text must be plain text, no Markdown")
    return errors


def validate_entries(entries: object, where: str) -> list[str]:
    if not isinstance(entries, list) or not entries:
        return [f"{where}: 'entries' must be a non-empty list"]
    errors: list[str] = []
    for index, entry in enumerate(entries, 1):
        errors.extend(validate_entry(entry, f"{where} entry {index}"))
    return errors


def read_json(path: Path) -> tuple[object, str | None]:
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError) as exc:
        return None, f"{path.name}: cannot be read as JSON ({exc})"


def validate_fragment_data(data: object, name: str) -> list[str]:
    if not isinstance(data, dict):
        return [f"{name}: the file must be a JSON object with an 'entries' list"]
    errors = [f"{name}: unknown key {key!r}" for key in sorted(set(data) - {"entries"})]
    errors.extend(validate_entries(data.get("entries"), name))
    return errors


def validate_versioned_data(data: object, name: str, expected_version: str) -> list[str]:
    if not isinstance(data, dict):
        return [f"{name}: the file must be a JSON object"]
    errors: list[str] = []
    if data.get("version") != expected_version:
        errors.append(f"{name}: 'version' must be {expected_version!r} (the file name), got {data.get('version')!r}")
    if not DATE_RE.match(str(data.get("date") or "")):
        errors.append(f"{name}: 'date' must be a day like 2026-12-21")
    errors.extend(f"{name}: unknown key {key!r}" for key in sorted(set(data) - {"version", "date", "entries"}))
    errors.extend(validate_entries(data.get("entries"), name))
    return errors


def fragment_paths(app_dir: Path = APP_DIR) -> list[Path]:
    folder = app_dir / FRAGMENT_DIR_NAME
    return sorted(folder.glob("*.json")) if folder.is_dir() else []


def versioned_paths(app_dir: Path = APP_DIR) -> list[Path]:
    folder = app_dir / VERSIONED_DIR_NAME
    return sorted(folder.glob("*.json")) if folder.is_dir() else []


def validate_fragment_file(path: Path) -> list[str]:
    data, problem = read_json(path)
    if problem:
        return [problem]
    return validate_fragment_data(data, path.name)


def validate_tree(app_dir: Path = APP_DIR) -> tuple[int, list[str]]:
    """Validate every fragment and versioned file. Returns (files checked, errors)."""
    errors: list[str] = []
    count = 0
    for path in fragment_paths(app_dir):
        count += 1
        errors.extend(validate_fragment_file(path))
    for path in versioned_paths(app_dir):
        count += 1
        version = path.stem
        if parse_version(version) is None:
            errors.append(f"{path.name}: the file name must be a version like 27.0.46.json")
            continue
        data, problem = read_json(path)
        errors.extend([problem] if problem else validate_versioned_data(data, path.name, version))
    return count, errors


# ------------------------------------------------------------------ collect
def collect(version: str, date: str, app_dir: Path = APP_DIR) -> Path | None:
    """Turn the valid fragments into ``changelog/<version>.json`` and delete them.

    A fragment that is not valid is left where it is, with a warning, and never makes
    this fail: a typo must not stop a release. The next run takes it along once someone
    has corrected it. With no valid fragment nothing is written, so a version without
    user-visible change has no file (and no pop-up).
    """
    if parse_version(version) is None:
        raise SystemExit(f"collect: {version!r} is not a version like 27.0.46")
    entries: list[dict] = []
    used: list[Path] = []
    for path in fragment_paths(app_dir):
        errors = validate_fragment_file(path)
        if errors:
            for error in errors:
                print(f"::warning::changelog fragment left in place: {error}", file=sys.stderr)
            continue
        data, _ = read_json(path)
        entries.extend({"type": e["type"], **{lang: e[lang].strip() for lang in LANGUAGES}} for e in data["entries"])  # type: ignore[index]
        used.append(path)
    if not entries:
        return None
    target = app_dir / VERSIONED_DIR_NAME / f"{version}.json"
    if target.exists():
        print(f"::warning::{target.name} already exists; the fragments stay for the next version", file=sys.stderr)
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    order = {kind: index for index, kind in enumerate(TYPES)}
    entries.sort(key=lambda e: order[e["type"]])  # stable: keeps authoring order within a type
    payload = {"version": version, "date": date, "entries": entries}
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for path in used:
        path.unlink()
    return target


# -------------------------------------------------------------------- notes
def load_versions(app_dir: Path = APP_DIR) -> list[dict]:
    """Every readable versioned file, newest first. An unreadable one is skipped."""
    versions: list[dict] = []
    for path in versioned_paths(app_dir):
        parsed = parse_version(path.stem)
        data, problem = read_json(path)
        if parsed is None or problem or validate_versioned_data(data, path.name, path.stem):
            continue
        versions.append(data)  # type: ignore[arg-type]
    versions.sort(key=lambda item: parse_version(item["version"]), reverse=True)
    return versions


def render_notes(versions: list[dict], *, compare_url: str = "") -> str:
    """English first, then Dutch; a heading per version, entries grouped by type."""
    blocks: list[str] = []
    for lang in LANGUAGES:
        lines: list[str] = []
        for item in versions:
            lines.append(f"## v{item['version']} - {item['date']}" if len(versions) > 1 else f"## {item['date']}")
            for kind in TYPES:
                texts = [e[lang] for e in item["entries"] if e["type"] == kind]
                if not texts:
                    continue
                lines.append("")
                lines.append(f"### {SECTION_TITLES[lang][kind]}")
                lines.extend(f"- {text}" for text in texts)
            lines.append("")
        blocks.append("\n".join(lines).rstrip())
    notes = "\n\n---\n\n".join(block for block in blocks if block)
    if notes and compare_url:
        notes += f"\n\n**Full changelog**: {compare_url}"
    return notes + ("\n" if notes else "")


def notes_for(version: str, after: str | None, app_dir: Path = APP_DIR) -> list[dict]:
    upper = parse_version(version)
    lower = parse_version(after) if after else None
    chosen = []
    for item in load_versions(app_dir):
        number = parse_version(item["version"])
        if upper and number > upper:
            continue
        if lower and number <= lower:
            continue
        chosen.append(item)
    return chosen


# ----------------------------------------------------------------- PR check
def is_user_visible(path: str) -> bool:
    path = path.replace("\\", "/")
    if path.startswith(NOT_USER_VISIBLE_PREFIXES) or any(m in path for m in NOT_USER_VISIBLE_MARKERS):
        return False
    if path.endswith(IGNORED_SUFFIXES):
        return False
    return path.startswith(USER_VISIBLE_PREFIXES)


def git_lines(*args: str) -> list[str]:
    out = subprocess.check_output(["git", *args], text=True, cwd=ROOT)
    return [line.strip() for line in out.splitlines() if line.strip()]


def check_pr(changed: list[str], added_fragments: list[str], labels: set[str], app_dir: Path = APP_DIR) -> list[str]:
    """The ``changelog-check`` job. Returns the problems; empty means green."""
    errors: list[str] = []
    # Every fragment the pull request carries is validated even when the label is there.
    for rel in added_fragments:
        path = ROOT / rel
        if path.exists():
            errors.extend(validate_fragment_file(path))
    if errors:
        return errors
    visible = [path for path in changed if is_user_visible(path)]
    if visible and not added_fragments and NO_CHANGELOG_LABEL not in labels:
        example = {"entries": [{"type": "improved", "nl": "Wat de gebruiker nu kan of ziet.", "en": "What the user can now do or see."}]}
        errors.append(
            "This pull request changes the app but adds no 'What's new' fragment.\n"
            f"  Add app/{FRAGMENT_DIR_NAME}/<branch-name>.json, one plain line per language, for example:\n"
            f"  {json.dumps(example, ensure_ascii=False)}\n"
            f"  Types: {', '.join(TYPES)}. Or add the label '{NO_CHANGELOG_LABEL}' when nobody using the app would notice "
            "(a refactor, a test, a pipeline change).\n"
            f"  Changed: {', '.join(visible[:5])}{' ...' if len(visible) > 5 else ''}"
        )
    return errors


# --------------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("validate", help="validate every fragment and versioned file")
    pr = sub.add_parser("check-pr", help="the pull request check")
    pr.add_argument("--base", required=True)
    pr.add_argument("--head", required=True)
    pr.add_argument("--labels", default="[]", help="JSON list of the pull request's label names")
    col = sub.add_parser("collect", help="turn fragments into changelog/<version>.json")
    col.add_argument("--version", required=True)
    col.add_argument("--date", default=datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    nt = sub.add_parser("notes", help="print release notes, English first, then Dutch")
    nt.add_argument("--version", required=True)
    nt.add_argument("--after", default="", help="the previous stable version: only newer ones are printed")
    nt.add_argument("--compare-url", default="")
    args = parser.parse_args(argv)

    if args.command == "validate":
        count, errors = validate_tree()
        for error in errors:
            print(f"::error::{error}")
        print(f"{count} changelog file(s) checked, {len(errors)} problem(s).")
        return 1 if errors else 0
    if args.command == "check-pr":
        names = git_lines("diff", "--name-only", f"{args.base}...{args.head}")
        added = [p for p in git_lines("diff", "--name-only", "--diff-filter=AM", f"{args.base}...{args.head}")
                 if p.startswith(f"app/{FRAGMENT_DIR_NAME}/") and p.endswith(".json")]
        labels = {str(x) for x in json.loads(args.labels or "[]")}
        errors = check_pr(names, added, labels)
        _, tree_errors = validate_tree()
        errors.extend(e for e in tree_errors if e not in errors)
        for error in errors:
            print(f"::error::{error}")
        if not errors:
            print("changelog-check: ok")
        return 1 if errors else 0
    if args.command == "collect":
        target = collect(args.version, args.date)
        print(f"wrote {target.relative_to(ROOT)}" if target else "no fragments to collect")
        return 0
    if args.command == "notes":
        selected = notes_for(args.version, args.after or None)
        sys.stdout.write(render_notes(selected, compare_url=args.compare_url))
        return 0 if selected else 3  # 3: nothing written, the caller falls back or refuses
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
