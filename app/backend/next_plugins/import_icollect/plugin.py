try:
    from next_plugins._collection_import_base import CollectionImportPlugin
except ImportError:  # pragma: no cover
    try:
        from app.backend.next_plugins._collection_import_base import CollectionImportPlugin
    except ImportError:
        import sys
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from _collection_import_base import CollectionImportPlugin


SOURCE = {
    "id": "import_icollect",
    "name": "iCollect Movies",
    "sourceKind": "icollect_export",
    "defaultPath": "/data/import/icollect",
    "aliases": {
        # Match material only: the item id never becomes a field.
        "externalId": ("Item ID", "ItemID"),
        "title": ("Title",),
        "year": ("Movie Release Year", "Release Year", "Year"),
        # The disc's date, not the film's (`A Quiet Place`: film 2018, disc
        # 2018-07-10). Written yyyy-mm-dd in one export and month-first m/d/yyyy
        # in another; see slashDatesAreMonthFirst below.
        "releaseDate": ("Release Date",),
        "barcode": ("Barcode", "UPC"),
        # A list of everything in the box, digital copies included
        # (`Blu-ray, Digital Copy, 4K Ultra HD`); see formatIsList below.
        "format": ("Format",),
        "edition": ("Edition",),
        "overview": ("Synopsis", "Plot", "Description"),
        "runtime": ("Runtime",),
        "director": ("Directors", "Director"),
        "actor": ("Actors", "Cast"),
        "genre": ("Genres", "Genre"),
        "imdbId": ("IMDb ID", "IMDB ID", "IMDb"),
        "tmdbId": ("TMDb ID", "TMDB ID"),
        "poster": ("Cover", "Cover URL", "Poster", "Poster URL"),
        "discCount": ("Discs",),
    },
    # Not imported from this app: ratings, `Notes`, `Storage Location`, `Owner`,
    # purchase and sale columns, and the audio/video technical columns. The
    # shared aliases would otherwise pick some of them up.
    "exclusiveAliasFields": (
        "format",
        "releaseDate",
        "rating",
        "tags",
        "collection",
        "language",
        "country",
        "sourceUrl",
        "watchedAt",
        "watchlisted",
    ),
    "releaseDateIsEditionDate": True,
    "slashDatesAreMonthFirst": True,
    "formatIsList": True,
    # The header is written ` Collection/Wishlist`, with a leading space. A
    # wishlist row is something the owner wants, not a disc on the shelf: it is
    # counted in the preview and the report and never imported as owned.
    "notOwned": {
        "aliases": ("Collection/Wishlist", "Collection Wishlist"),
        "values": ("Wishlist", "Wish List"),
    },
    "recognition": {
        "fileNameHints": ("icollect",),
        "columnHints": (
            "Item ID",
            "Movie Release Year",
            "Collection/Wishlist",
            "Storage Location",
            "Estimated Value",
            "Packaging",
        ),
        "columnSets": (
            ("Collection/Wishlist",),
            ("Item ID", "Barcode", "Date Added"),
        ),
        "requiredMappedFields": ("title", "year", "barcode", "format"),
    },
}

PLUGIN = CollectionImportPlugin(SOURCE)


def health_check(context=None):
    return PLUGIN.health_check(context)


def inspect_source(payload=None, context=None):
    return PLUGIN.inspect_source(payload, context)


def plan_import(payload=None, context=None):
    return PLUGIN.plan_import(payload, context)


def import_source(payload=None, context=None):
    return PLUGIN.import_source(payload, context)
