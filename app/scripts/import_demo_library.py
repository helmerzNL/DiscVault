#!/usr/bin/env python3
"""Copies the demo library of the iOS app into the backend.

The shelf of invented films is generated in one place, the iOS app repository
(`Flux76HQ/DiscVaultApp`, `scripts/demo-library/build.py`). This script lifts
its output, unchanged, into `app/backend/demo_library/`: the JSON out of
`Sources/Persistence/DemoLibraryData.swift` and the pictures out of the asset
catalogue. Do not edit the copy by hand.

Usage, from the repository root:

  python3 app/scripts/import_demo_library.py /path/to/DiscVaultApp
"""
import json
import pathlib
import shutil
import sys

OUT = pathlib.Path(__file__).resolve().parent.parent / "backend" / "demo_library"
START = 'static let json = #"""\n'
END = '\n"""#'


def picture_names(library):
    """Every picture a record names, so none is missing and none is left over."""
    names = set()
    for section in ("films", "wishlist", "boxSets"):
        for record in library[section]:
            names.update(name for name in (record.get("poster"), record.get("backdrop")) if name)
    return names


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    ios = pathlib.Path(sys.argv[1])
    swift = (ios / "Sources/Persistence/DemoLibraryData.swift").read_text(encoding="utf-8")
    start = swift.index(START) + len(START)
    text = swift[start:swift.index(END, start)]
    library = json.loads(text)

    covers = OUT / "covers"
    if covers.exists():
        shutil.rmtree(covers)
    covers.mkdir(parents=True)
    assets = ios / "Resources/Assets.xcassets/DemoLibrary"
    for name in sorted(picture_names(library)):
        shutil.copyfile(assets / f"{name}.dataset" / f"{name}.jpg", covers / f"{name}.jpg")
    (OUT / "library.json").write_text(text + "\n", encoding="utf-8")
    size = sum(path.stat().st_size for path in covers.iterdir())
    print(f"{len(library['films'])} films, {len(picture_names(library))} pictures, {size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
