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
    "id": "import_bluray_com",
    "name": "Blu-ray.com",
    "sourceKind": "bluray_com_collection_export",
    "defaultPath": "/data/import/bluray_com",
    "aliases": {
        "externalId": ("ID", "Movie ID", "Release ID", "Blu-ray.com ID"),
        "title": ("Title", "Movie", "Name"),
        "originalTitle": ("Original Title", "OriginalTitle"),
        "year": ("Year", "Release Year", "Movie Year"),
        # "Release date" in a Blu-ray.com collection export is the date the disc
        # was published, never the film's release. See releaseDateIsEditionDate
        # below: it is read as edition data, not as the film's year.
        "releaseDate": ("Release Date", "Edition Release Date"),
        "discCount": ("Blu-ray discs", "DVD discs", "4K discs", "Discs"),
        # `barcode` resolves a scan and holds one value; the typed aliases below
        # keep the other codes the same pressing carries. UPC leads here because
        # a Blu-ray.com row fills it only for North American pressings, where it
        # is the code printed on the disc a scanner will read.
        "barcode": ("UPC", "EAN", "Barcode"),
        "ean": ("EAN",),
        "upc": ("UPC",),
        "asin": ("ASIN",),
        "format": ("Format", "Media", "Media Type", "Type"),
        "edition": ("Edition", "Packaging", "Release"),
        "country": ("Country", "Country Code", "Locality"),
        "language": ("Language", "Audio Language"),
        "overview": ("Overview", "Plot", "Description"),
        "runtime": ("Runtime", "Running Time"),
        "rating": ("Rating", "User Rating", "IMDb Rating"),
        "director": ("Director", "Directors"),
        "actor": ("Cast", "Actors"),
        "genre": ("Genre", "Genres"),
        "imdbId": ("IMDb ID", "IMDB ID", "IMDb", "imdb_id"),
        "tmdbId": ("TMDb ID", "TMDB ID", "tmdb_id"),
        "poster": ("Cover", "Cover URL", "Poster", "Poster URL"),
        "backdrop": ("Backdrop", "Backdrop URL"),
        "sourceUrl": ("URL", "Detail URL", "Blu-ray.com URL"),
        "tags": ("Tags", "Collection"),
        "collection": ("Collection", "List", "Folder", "Group"),
        "boxSet": ("Box Set", "BoxSet", "Boxset", "Set", "Series", "Franchise"),
        "vault": ("Vault", "Vault Title", "Version Group", "Edition Group"),
    },
    "defaultFormat": "Blu-ray",
    # Blu-ray.com exports carry the disc format in the title ("Basic Instinct
    # 4K") and no box-set column at all, and their date column describes the
    # disc rather than the film. All three are normalized on import.
    "normalizeTitleFormats": True,
    "detectBoxSetsFromTitle": True,
    "releaseDateIsEditionDate": True,
    "recognition": {
        "fileNameHints": ("bluray", "blu-ray", "bluray.com", "blu-ray.com"),
        "columnHints": (
            "Blu-ray discs",
            "DVD discs",
            "Slipcover",
            "Casing",
            "Memorabilia",
            "Digital copy",
            "Date added",
            "Price comment",
        ),
        "columnSets": (
            ("Blu-ray discs",),
            ("Country code", "Casing"),
        ),
        "requiredMappedFields": ("title", "barcode", "releaseDate"),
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
