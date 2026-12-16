"""Callback-only MovieVault distribution adapter for DiscVault 26."""

import hashlib
import uuid

PROVIDER_ID = "movievault_v2"


def _callback(context, name):
    value = (context or {}).get(name)
    return value if callable(value) else None


def _error():
    return {"status": "error", "provider": PROVIDER_ID, "reason": "core_bridge_unavailable"}


def _limit(context):
    try:
        return min(max(int(((context or {}).get("settings") or {}).get("maximumResults", 12)), 1), 50)
    except (TypeError, ValueError):
        return 12


def _barcode_hash(value):
    digits = "".join(character for character in str(value or "") if character.isdigit())
    if len(digits) not in {8, 12, 13, 14}:
        return ""
    return hashlib.sha256(digits.encode("ascii")).hexdigest()


def _lookup(payload, context):
    callback = _callback(context, "movievaultV2Lookup")
    if callback is None:
        return None
    digest = _barcode_hash((payload or {}).get("barcode"))
    request = ({"kind": "barcode", "hash": digest, "limit": _limit(context)} if digest else {"kind": "title", "query": str((payload or {}).get("title") or "").strip(), "limit": _limit(context)})
    if request.get("query") == "":
        return []
    result = callback(request)
    return (result or {}).get("results") or []


def _bucket_lookup(payload, context):
    """Resolve a barcode against MovieVault's anonymous bucket index.

    The local index only carries what this instance has synced, so a disc
    MovieVault knows about but has not distributed here yet misses entirely.
    Buckets are keyed by the SHA-256 of the EAN, which is why this only serves
    barcode lookups - there is no title index to fall back to.

    Core already degrades every failure to an empty result set; the guard here is
    belt-and-braces because the plugin runs in-process and a raise would fail the
    surrounding lookup rather than just the fallback.

    Returns {"records": [...], "attempted": bool, "outcome": "hit"|"miss"|"error"|None,
    "errorCode": str|None}. `outcome`/`errorCode` carry no user-facing data - they exist
    so a caller can tell a real catalog miss apart from a bucket lookup that was never
    reached (disabled, no barcode) or that failed (network/contract error), instead of
    both looking like the same silent "miss"."""
    if (context or {}).get("movievaultV2BucketFallback") is False:
        return {"records": [], "attempted": False, "outcome": None, "errorCode": None}
    digest = _barcode_hash((payload or {}).get("barcode"))
    callback = _callback(context, "movievaultV2BucketLookup")
    if not digest or callback is None:
        return {"records": [], "attempted": False, "outcome": None, "errorCode": None}
    try:
        result = callback({"hash": digest}) or {}
    except Exception:
        return {"records": [], "attempted": True, "outcome": "error", "errorCode": "bucket_callback_exception"}
    if result.get("state") == "unavailable":
        return {"records": [], "attempted": True, "outcome": "error", "errorCode": result.get("errorCode")}
    records = result.get("results") or []
    return {"records": records, "attempted": True, "outcome": "hit" if records else "miss", "errorCode": None}


def _bucket_fallback_audit(bucket):
    return {"attempted": bucket["attempted"], "outcome": bucket["outcome"], "errorCode": bucket["errorCode"]}


def _release_uuid(payload):
    """The v4 catalog keys releases by UUID, so only a well-formed UUID is a usable lookup id.

    The metadata refresh planner hands this entrypoint the movie's stored `movieVaultId`, not a
    `releaseId` - so that key has to be accepted here or a refresh never reaches the catalog.
    But it is deliberately filtered: a `movievault_26`-era id (e.g. "mv_matrix") lives in a
    different namespace and is *not* a v4 release, so treating it as one would look up a
    different disc. Anything that isn't a UUID is simply no match for this provider.
    """
    for key in ("releaseId", "id", "movieVaultId", "movievaultId"):
        value = str((payload or {}).get(key) or "").strip()
        if not value:
            continue
        try:
            return str(uuid.UUID(value))
        except (ValueError, AttributeError, TypeError):
            continue
    return ""


def _poster_fields(record):
    # Core already resolved the poster into a URL a client can load: a
    # DiscVault-served one for a verified cached asset, or MovieVault's stable
    # anonymous asset URL when no checksum was published. Forward it verbatim so
    # the cover reaches the PWA and iOS alike. A pending/unavailable poster has
    # no URL, so nothing is forwarded.
    fields = {}
    poster_url = (record or {}).get("posterUrl")
    if poster_url:
        fields["posterUrl"] = poster_url
        poster_status = (record or {}).get("posterStatus")
        if poster_status:
            fields["posterStatus"] = poster_status
    return fields


def _resolver_lookup(payload, context):
    """Resolve a barcode through MovieVault's anonymous release-details resolver.

    Core already degrades every failure (including a `MovieVaultV2Error`) to a
    stable `{"status": "failed", "errorCode": ...}` dict; the guard here is
    belt-and-braces, matching `_bucket_lookup()`.

    Returns {"result": {...}|None, "attempted": bool, "outcome":
    "hit"|"candidates"|"miss"|"ambiguous"|"error"|None, "errorCode": str|None} -
    the same shape `_bucket_lookup()` returns, and for the same reason: a caller
    needs to tell "never asked" apart from "asked and got nothing useable" apart
    from "asked and it failed", not just see a bare miss.

    `candidates` is kept apart from `ambiguous` on purpose. A list of pressings
    of one identified film is an answer a person can settle; `ambiguous` means
    the sources did not agree on which film this even is. Collapsing them would
    record a resolvable choice as a failed identification."""
    callback = _callback(context, "movievaultV2ReleaseDetails")
    barcode = str((payload or {}).get("barcode") or "").strip()
    if callback is None or not _barcode_hash(barcode):
        return {"result": None, "attempted": False, "outcome": None, "errorCode": None}
    request = {"barcode": barcode}
    title = str((payload or {}).get("title") or "").strip()
    if title:
        request["title"] = title
    try:
        result = callback(request)
    except Exception:
        return {"result": None, "attempted": True, "outcome": "error", "errorCode": "resolver_callback_exception"}
    status = (result or {}).get("status") if isinstance(result, dict) else None
    if status in ("canonical_hit", "external_hit"):
        return {"result": result, "attempted": True, "outcome": "hit", "errorCode": None}
    if status == "candidates":
        # Not a hit: no single release was confirmed, so nothing here may be
        # merged onto a movie. It is also not a miss - the film was identified
        # and its pressings are on offer. The list is carried through so the
        # caller can hand it to the user instead of reporting "not found".
        candidates = {
            "film": (result or {}).get("film") or {},
            "releases": (result or {}).get("releases") or [],
        }
        # The provenance rides along: a picker built from this list must keep
        # the unreviewed-source warning visible through to save, and it cannot
        # do that if only the hit statuses carry verificationStatus.
        if (result or {}).get("verificationStatus") in ("canonical", "unreviewed_external"):
            candidates["verificationStatus"] = result["verificationStatus"]
        return {
            "result": None,
            "attempted": True,
            "outcome": "candidates",
            "errorCode": None,
            "candidates": candidates,
        }
    if status == "ambiguous":
        return {"result": None, "attempted": True, "outcome": "ambiguous", "errorCode": None}
    if status == "failed":
        return {
            "result": None,
            "attempted": True,
            "outcome": "error",
            "errorCode": (result or {}).get("errorCode") or "resolver_failed",
        }
    # "miss", "pending", or an unrecognized/malformed response: nothing usable now.
    return {"result": None, "attempted": True, "outcome": "miss", "errorCode": None}


def _resolver_fallback_audit(resolver):
    audit = {
        "attempted": resolver["attempted"],
        "outcome": resolver["outcome"],
        "errorCode": resolver["errorCode"],
    }
    if resolver.get("candidates"):
        audit["candidateCount"] = len(resolver["candidates"].get("releases") or [])
    return audit


def _resolved_details(payload, context):
    """Resolve the scanned barcode through the v2 resolver, for the
    supplementary poster/technical enrichment of an already-confirmed hit.

    The synced catalog carries a poster only once a v4 index sync has published
    one; the resolver answers per barcode and is the source the poster arrives
    on for a freshly scanned disc. Artwork is supplementary, so any resolver
    failure degrades to "no poster" and never fails the surrounding lookup.

    Callers that need the outcome/error diagnostic (a genuine local+bucket miss
    falling through to the resolver as a last resort) use `_resolver_lookup()`
    directly instead - this wrapper exists only for this narrower, "just the
    payload or nothing" use."""
    return _resolver_lookup(payload, context)["result"] or {}


def _resolved_poster(details, *, box_set=False):
    """Pick the poster a resolver hit carries.

    On a box-set result the set's own cover is the more specific answer, so
    `boxSet` wins over `release` there; `release` describes a single disc inside
    the set. Individual members never carry their own artwork."""
    sections = (("boxSet", "release") if box_set else ("release",))
    for key in sections:
        section = (details or {}).get(key)
        if isinstance(section, dict) and section.get("posterUrl"):
            return _poster_fields(section)
    return {}


def _resolved_technical(details):
    """The technical profile the anonymous resolver carries for a scanned
    barcode. Only ever pulled from `release` - a box set's members are resolved
    individually and never inherit the set's technical data.

    The resolver nests its video facts under `video` and names the disc region
    array `regions`; the sync feed puts them flat on the release and calls the
    array `discRegions`. Both are flattened to the feed's names here so the
    merge pipeline downstream sees one vocabulary.

    The resolver reports subtitles as bare language codes; they are lifted into
    the feed's structured shape with `subtitleType: "full"`, which is what the
    resolver contract can express and nothing more."""
    section = (details or {}).get("release")
    fields = {}
    if isinstance(section, dict):
        if section.get("audioTracks"):
            fields["audioTracks"] = section["audioTracks"]
        if section.get("subtitleLanguages"):
            # Converted to the sync feed's structured shape so everything downstream
            # of this adapter speaks one vocabulary. `full` is not a guess: the
            # resolver contract has no way to express SDH or any other variant, so
            # every track it reports is the complete one.
            fields["subtitles"] = [
                {"languageCode": language, "subtitleType": "full"}
                for language in section["subtitleLanguages"]
                if isinstance(language, str) and language
            ]
        if section.get("packaging"):
            fields["packaging"] = section["packaging"]
        if section.get("regions"):
            fields["discRegions"] = section["regions"]
        video = section.get("video")
        if isinstance(video, dict):
            if video.get("resolution"):
                fields["videoResolution"] = video["resolution"]
            if video.get("codecs"):
                fields["videoCodecs"] = video["codecs"]
            if video.get("hdrFormats"):
                fields["hdrFormats"] = video["hdrFormats"]
            if video.get("aspectRatios"):
                fields["aspectRatios"] = video["aspectRatios"]
    return fields


def _resolved_release_record(details):
    """Map a resolver hit's `film`/`release` shape onto the record shape
    `_release()` already expects from a synced or bucket record, so one
    mapper serves all three match sources. There is no `releaseId`/`filmId`:
    the resolver has no local identity for a release DiscVault has never
    synced - `_release()` already tolerates a missing one."""
    film = (details or {}).get("film") or {}
    release = (details or {}).get("release") or {}
    identifiers = film.get("identifiers") or {}
    record = {
        "canonicalTitle": film.get("title"),
        "releaseYear": film.get("year"),
        "releaseTitle": release.get("title"),
        "format": release.get("format"),
        "edition": release.get("edition"),
        "discCount": release.get("discCount"),
        "releaseBarcodes": [
            item["value"] for item in release.get("barcodes") or []
            if item.get("scope") == "package"
        ],
        # Restated in the sync feed's vocabulary so `_identifiers()` reads one
        # shape. The resolver names them `tmdbMovieId`/`tmdbTvId`/`imdbId` under
        # `film`; the feed puts the same facts in `providerIds`, as `tmdb`,
        # `tmdb_tv` and `imdb`. A resolver hit has no `releaseId`, so without
        # this it carried no identity at all -- which is exactly the disc that
        # most needs one, having never been synced.
        #
        # `tmdbTvId` maps to `tmdb_tv` and never to `tmdb`: the two TMDB spaces
        # overlap, and TMDB's 4613 is both the series *Band of Brothers* and the
        # film *Scorched* (#826). Read under the wrong key, a series' number
        # would be looked up as a film's.
        #
        # `tvdbId` maps to the feed's `tvdb`, TheTVDB's series id. MovieVault
        # publishes it since it made that namespace redistributable, so a disc
        # resolved live reaches the same series a synced one does.
        "providerIds": {
            key: value
            for key, value in {
                "tmdb": identifiers.get("tmdbMovieId"),
                "tmdb_tv": identifiers.get("tmdbTvId"),
                "tvdb": identifiers.get("tvdbId"),
                "imdb": identifiers.get("imdbId"),
            }.items()
            if value not in (None, "")
        },
    }
    # The resolver states the work type the same way the feed does, so it is
    # carried under the feed's key and reaches the same three readers: `_release`
    # proposes SHOW/MOVIE from it, `_identifiers` withholds a film id from a
    # series, and `_series` links a series by its `tmdb_tv` id. Dropping it here
    # is what left a barcode resolved live -- a disc the instance never synced --
    # without either its type or its series. Unstated stays unstated: only
    # `movie` and `tv` are carried, so silence can never overwrite a type.
    if film.get("workType") in ("movie", "tv"):
        record["workType"] = film["workType"]
    # The seasons the release covers, already in the feed's shape (the reader
    # parses them with the feed's own parser), so `_series` hangs them under the
    # series exactly as it does for a synced record. Only a non-empty list is
    # carried: absent and empty both mean "nothing said about seasons" here.
    if isinstance(release.get("seasons"), list) and release["seasons"]:
        record["seasons"] = release["seasons"]
    record.update(_resolved_technical(details))
    record.update(_resolved_poster(details))
    return record


def _resolved_box_set_record(details):
    """Map a resolver hit's `boxSet` shape onto the record shape `_proposal()`
    expects from a synced or bucket box-set record. Members carry no local
    identity either, for the same reason a release resolved this way doesn't."""
    box_set = (details or {}).get("boxSet") or {}
    members = [
        {
            key: value
            for key, value in {
                "position": member.get("position"),
                "canonicalTitle": member.get("title"),
                "format": member.get("discFormat"),
            }.items()
            if value not in (None, "")
        }
        for member in box_set.get("members") or []
    ]
    record = {"title": box_set.get("title"), "members": members}
    record.update(_resolved_poster(details, box_set=True))
    return record


def _identifiers(record):
    """Emit the ids this release is known by, as durable identifier rows.

    The catalog release id is the one that makes a *refresh* work. `movie_details`
    looks a movie up by release (`_release_uuid()` above), so that is the id a
    refresh can actually use; a `filmId` would occupy the one `movie_id` slot this
    provider gets without resolving anything. Records that carry no `releaseId` --
    resolver hits, which have no local identity for a release DiscVault never
    synced -- emit nothing *for this provider* rather than an empty row.

    The film's TMDB and IMDb ids travel beside it, under their own providers.
    MovieVault has always published them in `providerIds` and DiscVault dropped
    them here, so a disc that came from MovieVault carried no TMDB id and every
    source keyed on one was cut off: a later refresh had a title to work with and
    quietly found nothing. It is worst for a box-set member, which additionally
    has a synthetic barcode and no year the box-set feed ever states.

    `tmdb` is the *film* id space and `tmdb_tv` the series one -- separate
    upstream precisely so a work can carry both (see `_series`). A television
    release's identity is emitted by `_series`, so the film id is withheld there
    rather than attached to a SHOW. A record whose `workType` the feed has not
    stated keeps its film id: that is every record projected before MovieVault
    added the field, and refusing those would drop the id for most of the catalog.
    """
    rows = []
    release_id = str((record or {}).get("releaseId") or "").strip()
    if release_id:
        rows.append({
            "provider_id": PROVIDER_ID,
            "identifier": release_id,
            "identifier_type": "movie_id",
        })
    provider_ids = (record or {}).get("providerIds")
    if not isinstance(provider_ids, dict):
        return rows
    # Shape-checked rather than trusted. `providerIds` is an open map of strings
    # upstream, so a key this plugin claims to understand still has to look like
    # the id it claims to be before it is written as one.
    tmdb_id = str(provider_ids.get("tmdb") or "").strip()
    if tmdb_id.isdigit() and (record or {}).get("workType") != "tv":
        rows.append({"provider_id": "tmdb", "identifier": tmdb_id, "identifier_type": "movie_id"})
    imdb_id = str(provider_ids.get("imdb") or "").strip()
    if imdb_id.startswith("tt") and imdb_id[2:].isdigit():
        rows.append({"provider_id": "imdb", "identifier": imdb_id, "identifier_type": "movie_id"})
    return rows


def _series(record):
    """The series a television release belongs to, keyed by its series ids.

    Emitted only for a release the feed calls `tv` and only when at least one
    series id is present: the TMDB television id (`tmdb_tv`), TheTVDB's series
    id (`tvdb`), or both. Both halves matter. Without the type, a film with a
    stray id would propose a series link the schema forbids on a MOVIE; without
    an id there is nothing to resolve a series *by*, and matching on the title
    instead would mint a fresh series for every release of the same show.

    Each id is its own namespace upstream, separate from the movie id space,
    which is what lets a work carry several without any being ambiguous. Both
    are sent when both are known, because the host finds a series by *any* of
    its ids and adds the ones it lacks (App-Guidance
    media-type-and-series-hierarchy §7r): a series somebody picked from TheTVDB
    and the same show arriving here as `tmdb_tv` are then one series, not two.
    `tvdb` reaches this plugin since MovieVault made the namespace
    redistributable; before that it was withheld upstream.

    Seasons ride along rather than sitting beside this, because they are only
    meaningful under a series: `movie_seasons` carries a `series_id` and the
    schema refuses a season whose series does not match the disc's.
    """
    if record.get("workType") != "tv":
        return None
    provider_ids = record.get("providerIds")
    tmdb_tv_id = ""
    tvdb_id = ""
    if isinstance(provider_ids, dict):
        tmdb_tv_id = str(provider_ids.get("tmdb_tv") or "").strip()
        tvdb_id = str(provider_ids.get("tvdb") or "").strip()
    # Shape-checked like `_identifiers`: an open map upstream is not a promise
    # that a key holds the id it is named after.
    if not tmdb_tv_id.isdigit():
        tmdb_tv_id = ""
    if not tvdb_id.isdigit():
        tvdb_id = ""
    if not tmdb_tv_id and not tvdb_id:
        return None
    seasons = [
        {key: value for key, value in {
            "seasonNumber": season.get("seasonNumber"),
            "title": season.get("title"),
            "year": season.get("releaseYear"),
            "episodeCount": season.get("episodeCount"),
        }.items() if value is not None}
        for season in (record.get("seasons") or [])
        if isinstance(season, dict) and isinstance(season.get("seasonNumber"), int)
    ]
    return {key: value for key, value in {
        "provider": PROVIDER_ID,
        "tmdbTvId": tmdb_tv_id,
        "tvdbId": tvdb_id,
        # The work's title, not the edition's: a series is named once and the
        # box it came in is named separately.
        "title": record.get("canonicalTitle"),
        # Deliberately omitted when empty rather than sent as []. An empty list
        # here would read as "this release covers no seasons", which is a
        # statement the feed is entitled to make but this plugin cannot
        # distinguish from a release nobody has curated yet. Proposing nothing
        # matches `mediaType` above: the merge policy only ever sees a field the
        # feed actually stated, so it can never clear what a user recorded.
        "seasons": seasons,
    }.items() if value not in (None, "", [], {})}


#: The feed's disc keys against DiscVault's. Three differ, and they differ for
#: reasons on both sides: MovieVault says `discRegions` because a release record
#: already carries a scalar `region`, DiscVault says `regions` because a disc
#: row has no other kind. Restated as a map rather than trusted to memory --
#: the last time a disc converter guessed at key names it dropped every field
#: whose spellings differed and looked populated doing it.
_DISC_KEYS = (
    ("discType", "discType"),
    ("discRole", "discRole"),
    ("discTypeOther", "discTypeOther"),
    ("label", "label"),
    ("videoResolution", "videoResolution"),
    ("videoCodecs", "videoCodecs"),
    ("hdrFormats", "hdr"),
    ("aspectRatios", "screenRatios"),
    ("discRegions", "regions"),
    ("audioTracks", "audioTracks"),
    ("subtitles", "subtitles"),
)


def _discs(record):
    """The catalogue's per-disc breakdown, in DiscVault's own disc shape.

    Outside `movie` for the same reason `series` is: a disc breakdown is not a
    field of the release, it is a set of rows the host owns. The host decides
    whether to write them at all -- see `apply_movie_disc_enrichment`, which
    fills only emptiness.

    `position` is dropped. The feed orders by it and DiscVault orders by list
    order, so carrying it would state the same thing twice and give the two a
    way to disagree.
    """
    entries = record.get("discs")
    if not isinstance(entries, list) or not entries:
        return []
    ordered = sorted(
        (entry for entry in entries if isinstance(entry, dict)),
        key=lambda entry: entry.get("position") or 0,
    )
    discs = []
    for entry in ordered:
        disc = {}
        for source, target in _DISC_KEYS:
            value = entry.get(source)
            if value not in (None, "", [], {}):
                disc[target] = value
        if disc:
            discs.append(disc)
    return discs


def _release(record):
    movie = {key: value for key, value in {
        "title": record.get("canonicalTitle") or record.get("releaseTitle") or "",
        "releaseTitle": record.get("releaseTitle"), "year": record.get("releaseYear"),
        "format": record.get("format"), "edition": record.get("edition"),
        # The one place MovieVault's movie/tv meets DiscVault's MOVIE/SHOW.
        # An absent or unrecognised workType proposes nothing, so it can never
        # overwrite a type the user set -- the merge policy only sees a field
        # when the feed actually stated one.
        **({"mediaType": "SHOW"} if record.get("workType") == "tv"
           else {"mediaType": "MOVIE"} if record.get("workType") == "movie" else {}),
        "studio": record.get("studio"), "distributor": record.get("distributor"),
        "runtimeMinutes": record.get("runtimeMinutes"),
        "audioTracks": record.get("audioTracks"), "subtitles": record.get("subtitles"),
        "packaging": record.get("packaging"),
        "videoResolution": record.get("videoResolution"),
        "videoCodecs": record.get("videoCodecs"), "hdrFormats": record.get("hdrFormats"),
        "aspectRatios": record.get("aspectRatios"), "discRegions": record.get("discRegions"),
        **_poster_fields(record)}.items() if value not in (None, "", [], {})}
    return {key: value for key, value in {
        "provider": PROVIDER_ID, "id": record.get("releaseId"), "releaseId": record.get("releaseId"),
        "filmId": record.get("filmId"), "title": movie["title"], "movie": movie,
        "releaseTitle": record.get("releaseTitle"), "year": record.get("releaseYear"),
        "discCount": record.get("discCount"), "releaseBarcodes": record.get("releaseBarcodes"),
        "studio": record.get("studio"), "distributor": record.get("distributor"),
        "runtimeMinutes": record.get("runtimeMinutes"), "format": record.get("format"),
        "edition": record.get("edition"), "sourceRef": f"release:{record.get('releaseId') or ''}",
        # `releaseId` and `filmId` above are read by the callers that already
        # hold the whole result dict; nothing persists them, so the link was
        # lost the moment the refresh finished. Emitting them as identifier rows
        # is what makes the link durable: the movie then carries the catalog id
        # it was matched to, and a later refresh can look the release up
        # directly instead of hoping a barcode still resolves.
        "identifiers": _identifiers(record),
        # Outside `movie` on purpose: a series is not a property of this disc,
        # it is the thing this disc is one edition of. The host resolves it to a
        # local series row and links the disc to it; nothing about it belongs in
        # the flat field merge that `movie` feeds.
        "series": _series(record),
        # Outside `movie` for the same reason as `series` above: these are rows
        # the host owns, not a field to merge. Emitted whenever the feed states
        # them; the host is what refuses to overwrite a breakdown somebody
        # entered by hand.
        "discs": _discs(record),
        **_poster_fields(record)}.items()
        if value not in (None, "", [], {})}


def _proposal(record):
    members = [{key: value for key, value in {
        "position": member.get("position"), "releaseId": member.get("releaseId"),
        "filmId": member.get("filmId"), "title": member.get("canonicalTitle"),
        "releaseTitle": member.get("releaseTitle"), "edition": member.get("releaseEdition"),
        "releaseEdition": member.get("releaseEdition"), "format": member.get("format"),
        "studio": member.get("studio"), "distributor": member.get("distributor"),
        "runtimeMinutes": member.get("runtimeMinutes"), "relationship": "contains"}.items()
        if value not in (None, "", [], {})} for member in record.get("members") or []]
    return {"id": record.get("boxSetId"), "boxSetId": record.get("boxSetId"), "title": record.get("title"), "members": members, "memberCount": len(members), "isBoxSet": True, **_poster_fields(record)}


def health_check(context=None):
    callback = _callback(context, "movievaultV2Status")
    if callback is None:
        return _error()
    state = callback({}) or {}
    return {"status": {"current": "available", "stale": "degraded", "syncing": "syncing", "unconfigured": "needs_configuration"}.get(state.get("state"), "unavailable"), "provider": PROVIDER_ID, **state}


def sync_index(payload=None, context=None):
    callback = _callback(context, "movievaultV2Sync")
    return _error() if callback is None else {"status": "completed", "provider": PROVIDER_ID, **(callback({}) or {})}


def search_barcode(payload, context=None):
    records = _lookup(payload, context)
    if records is None:
        return _error()
    release = next((item for item in records if item.get("recordType") == "release"), None)
    match_source = "local_index" if release is not None else None
    bucket = None
    resolver = None
    if release is None:
        # Not in the synced index - ask the anonymous bucket before giving up.
        bucket = _bucket_lookup(payload, context)
        release = next((item for item in bucket["records"] if item.get("recordType") == "release"), None)
        if release is not None:
            match_source = "bucket_fallback"
    if release is None:
        # Local index and the anonymous bucket both missed - ask the resolver
        # as a last resort, the same as DiscVaultApp's iOS client does. A hit
        # here already carries its own technical profile, so it never needs
        # the supplementary enrichment call below.
        resolver = _resolver_lookup(payload, context)
        if resolver["result"] is not None:
            release = _resolved_release_record(resolver["result"])
            match_source = "resolver_fallback"
    if release is None:
        result = {"status": "miss", "provider": PROVIDER_ID, "items": []}
        if bucket is not None:
            result["bucketFallback"] = _bucket_fallback_audit(bucket)
        if resolver is not None:
            result["resolverFallback"] = _resolver_fallback_audit(resolver)
            if resolver.get("candidates"):
                # A miss for the merge pipeline - nothing was confirmed for this
                # barcode - but not a dead end for the user: these are the
                # pressings a source found under the film's title.
                result["releaseCandidates"] = resolver["candidates"]
        return result
    # Fall back to the resolver's poster and/or technical specs when the
    # synced record doesn't carry them yet (not synced, or a v4-sync-disabled
    # instance still relying purely on the anonymous resolver). Skipped when
    # the release already came from the resolver - that call already carries
    # everything it has, and a second call would only cost another live
    # round-trip for nothing.
    if match_source != "resolver_fallback" and (
        not (release or {}).get("posterUrl") or not (release or {}).get("audioTracks")
    ):
        details = _resolved_details(payload, context)
        resolved = {**_resolved_poster(details), **_resolved_technical(details)}
        if resolved:
            release = {**release, **resolved}
    item = _release(release)
    if "release_ean" in (release.get("matchSources") or []):
        item["releaseBarcodes"] = [str((payload or {}).get("barcode") or "").strip()]
    if resolver and (resolver["result"] or {}).get("status") == "canonical_hit":
        item["canonicalRelease"] = True
    result = {"status": "hit", **item, "items": [item], "matchSource": match_source}
    if bucket is not None:
        result["bucketFallback"] = _bucket_fallback_audit(bucket)
    if resolver is not None:
        result["resolverFallback"] = _resolver_fallback_audit(resolver)
        # The resolver's own contract marks an unmoderated external match this
        # way; canonical_hit is MovieVault-verified data and needs no notice.
        if (resolver["result"] or {}).get("status") == "external_hit":
            result["verificationStatus"] = "unreviewed_external"
    return result


def search_title(payload, context=None):
    records = _lookup(payload, context)
    if records is None:
        return _error()
    # No bucket fallback here: buckets are keyed by the hash of the EAN, so a
    # title query has nothing to look up.
    items = [_release(item) for item in records[:_limit(context)] if item.get("recordType") == "release"]
    return {"status": "hit" if items else "miss", "provider": PROVIDER_ID, "items": items}


def movie_details(payload, context=None):
    callback = _callback(context, "movievaultV2Lookup")
    if callback is None:
        return _error()
    release_id = _release_uuid(payload)
    if not release_id:
        return {"status": "miss", "provider": PROVIDER_ID}
    try:
        records = (callback({"kind": "release", "releaseId": release_id, "limit": 1}) or {}).get("results") or []
    except Exception:
        # A catalog that is unconfigured/mid-resync must degrade to a miss. Letting this raise
        # failed the *whole* plugin execution, so a refresh returned nothing from MovieVault at
        # all - no audio, subtitles or packaging - rather than just skipping this one lookup.
        return {"status": "miss", "provider": PROVIDER_ID}
    return {"status": "miss", "provider": PROVIDER_ID} if not records else {"status": "hit", **_release(records[0])}


def series_details(payload, context=None):
    """What MovieVault's catalogue states about a television show a person named.

    Identity and structure, and nothing else, which is MovieVault's whole remit:
    it is not licensed to redistribute provider prose, so no synopsis and no
    artwork comes from here. What it can say is which other ids the show is known
    by (a show typed in by its TheTVDB id learns its TMDB television id and IMDb
    id from a release MovieVault has catalogued) and which seasons the catalogue
    has seen -- the latter being the only answer for a show no other source covers.

    Looked up by id against the synced index and never by title, like every other
    series source (§7b of the media-type document). A release the catalogue links
    to a *different* show under any namespace the series already holds is
    discarded: matching on one id must not let a neighbour's ids in under another.
    """
    callback = _callback(context, "movievaultV2Lookup")
    if callback is None:
        return _error()
    stored = (payload or {}).get("seriesIdentifiers")
    stored = {
        key: str(stored.get(key) or "").strip()
        for key in ("tvdb", "tmdb_tv", "imdb")
        if isinstance(stored, dict) and str(stored.get(key) or "").strip()
    }
    if not stored:
        return {"status": "miss", "provider": PROVIDER_ID}
    try:
        records = (callback({"kind": "series", "identifiers": stored, "limit": 50}) or {}).get("results") or []
    except Exception:
        # Unconfigured or mid-resync: a miss, not a failure of the whole refresh.
        return {"status": "miss", "provider": PROVIDER_ID}
    stated = {}
    seasons = {}
    title = ""
    first_release = ""
    for record in records:
        if not isinstance(record, dict) or record.get("workType") != "tv":
            continue
        provider_ids = record.get("providerIds") if isinstance(record.get("providerIds"), dict) else {}
        record_ids = {}
        for key in ("tvdb", "tmdb_tv"):
            value = str(provider_ids.get(key) or "").strip()
            if value.isdigit():
                record_ids[key] = value
        imdb_id = str(provider_ids.get("imdb") or "").strip()
        if imdb_id.startswith("tt") and imdb_id[2:].isdigit():
            record_ids["imdb"] = imdb_id
        if any(key in stored and stored[key] != value for key, value in record_ids.items()):
            continue
        for key, value in record_ids.items():
            if key not in stored:
                stated.setdefault(key, value)
        if not title:
            title = str(record.get("canonicalTitle") or "").strip()
            first_release = str(record.get("releaseId") or "").strip()
        for season in record.get("seasons") or []:
            number = season.get("seasonNumber") if isinstance(season, dict) else None
            if not isinstance(number, int) or isinstance(number, bool) or number in seasons:
                continue
            seasons[number] = {key: value for key, value in {
                "seasonNumber": number,
                "title": season.get("title"),
                "year": season.get("releaseYear"),
                "episodeCount": season.get("episodeCount"),
            }.items() if value is not None}
    if not title:
        return {"status": "miss", "provider": PROVIDER_ID}
    return {
        "status": "hit",
        "provider": PROVIDER_ID,
        "sourceLabel": "MovieVault",
        "sourceRef": f"movievault:release:{first_release}" if first_release else "movievault:series",
        "series": {"title": title},
        "seasons": [seasons[number] for number in sorted(seasons)],
        "seriesIdentifiers": stated,
    }


def box_set_candidates(payload, context=None):
    records = _lookup(payload, context)
    if records is None:
        return _error()
    box_sets = [item for item in records if item.get("recordType") == "box_set"]
    match_source = "local_index" if box_sets else None
    bucket = None
    resolver = None
    if not box_sets:
        # A box set is reachable by hash too: bucket records match on the set's
        # own eanHashes as well as on each member's discBarcodeHash.
        bucket = _bucket_lookup(payload, context)
        box_sets = [item for item in bucket["records"] if item.get("recordType") == "box_set"]
        if box_sets:
            match_source = "bucket_fallback"
    resolver_hit = None
    if not box_sets:
        # Local index and the anonymous bucket both missed - ask the resolver
        # as a last resort, same as search_barcode()'s primary fallback.
        resolver = _resolver_lookup(payload, context)
        resolver_hit = resolver["result"]
        if resolver_hit is not None and (resolver_hit.get("boxSet") or {}).get("members"):
            box_sets = [_resolved_box_set_record(resolver_hit)]
            match_source = "resolver_fallback"
    # A scanned box-set's cover arrives on the resolver's `boxSet`, so fill it in
    # when the synced record has none. Only the first proposal matches the
    # scanned barcode, so the resolver's cover is applied to that one alone.
    # Skipped when the proposal already came from the resolver - it already
    # carries whatever cover that call had.
    if box_sets and match_source != "resolver_fallback" and not box_sets[0].get("posterUrl"):
        resolved = _resolved_poster(_resolved_details(payload, context), box_set=True)
        if resolved:
            box_sets = [{**box_sets[0], **resolved}, *box_sets[1:]]
    proposals = [_proposal(item) for item in box_sets]
    result = {"status": "hit" if proposals else "miss", "provider": PROVIDER_ID, "boxSetProposal": proposals[0] if proposals else {}, "boxSetProposals": proposals, "items": proposals}
    if match_source:
        result["matchSource"] = match_source
    if bucket is not None:
        result["bucketFallback"] = _bucket_fallback_audit(bucket)
    if resolver is not None:
        result["resolverFallback"] = _resolver_fallback_audit(resolver)
        if (resolver_hit or {}).get("status") == "external_hit":
            result["verificationStatus"] = "unreviewed_external"
    return result
