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
    "id": "import_mymovies_dk",
    "name": "My Movies",
    "sourceKind": "mymovies_dk_export",
    "defaultPath": "/data/import/mymovies",
    "aliases": {
        # Match material only: the collection number never becomes a field.
        "externalId": ("Collection Number", "CollectionNumber", "Id", "ID", "Movie ID", "MovieId"),
        "title": ("Title", "Local Title", "Sort Title", "Name", "MovieTitle"),
        "originalTitle": ("Original Title", "OriginalTitle", "Original Name"),
        "year": ("Production Year", "Year", "Release Year", "ReleaseYear"),
        # The disc's date, not the film's (`100 Feet`: produced 2008, released
        # 2009-10-27). See releaseDateIsEditionDate below.
        "releaseDate": ("Release Date", "ReleaseDate", "Local Release Date"),
        "barcode": ("Barcode", "UPC", "EAN", "Disc Barcode"),
        # `Disc Type`. `Media Type` holds "Movie" and `Type` holds something
        # else entirely, so neither may supply the format (excludedAliases).
        "format": ("Disc Type", "DiscType", "Format"),
        "edition": ("Edition", "Edition Type", "Version"),
        "country": ("Country", "CountryCode", "Locality"),
        "language": ("Language", "Audio Language"),
        "overview": ("Description", "Overview", "Plot", "Synopsis"),
        # Written h:mm (`1:49` is 109 minutes); the base reads the colon.
        "runtime": ("Running Time", "Runtime", "Minutes"),
        "rating": ("IMDB Rating", "IMDb Rating"),
        "director": ("Director", "Directors"),
        "actor": ("Actors", "Cast", "Actor"),
        "genre": ("Genres", "Genre", "Categories"),
        "imdbId": ("IMDB Id", "IMDB", "IMDb", "IMDb Id", "IMDB ID", "imdb_id"),
        "tmdbId": ("TMDb", "TMDb Id", "TMDB ID", "tmdb_id"),
        "poster": ("Poster", "Cover", "Cover Url", "Cover URL", "Poster URL"),
        "backdrop": ("Backdrop", "Backdrop URL", "Background"),
        "sourceUrl": ("URL", "Web", "Link"),
        "tags": ("Tags", "Categories"),
        "collection": ("Collection", "List", "Folder", "Group", "Category"),
        "boxSet": ("Box Set", "BoxSet", "Boxset", "Set", "Series", "Franchise"),
        "vault": ("Vault", "Vault Title", "Version Group", "Edition Group"),
    },
    # Personal data the app exports but DiscVault does not import from it:
    # `Personal Rating`, `Watched`, `Notes`, `Lent To`, `Location` and prices.
    "exclusiveAliasFields": ("rating", "tags", "watchedAt", "watchlisted"),
    "excludedAliases": {"format": ("Media Type", "Type", "Media", "Medium")},
    "releaseDateIsEditionDate": True,
    "recognition": {
        "fileNameHints": ("mymovies", "my movies", "my_movies"),
        "columnHints": (
            "Collection Item Type",
            "Collection Number",
            "Disc Type",
            "Production Year",
            "Running Time",
            "IMDB Id",
        ),
        "columnSets": (
            ("Collection Item Type",),
            ("Disc Type", "Production Year", "Collection Number"),
        ),
        "requiredMappedFields": ("title", "year", "format"),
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
