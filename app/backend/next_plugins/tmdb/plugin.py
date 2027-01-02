TMDB_API = "https://api.themoviedb.org/3"
IMAGE_BASE = "https://image.tmdb.org/t/p/original"


def _settings(context):
    return (context or {}).get("settings") or {}


def _secrets(context):
    return (context or {}).get("secrets") or {}


def _api_key(context):
    return str(_secrets(context).get("apiKey") or _secrets(context).get("api_key") or "").strip()


def _language(context):
    return str(_settings(context).get("language") or "en-US").strip() or "en-US"


def _poster_language(context):
    """The two-letter code TMDb tags images with, from the configured locale."""
    return _language(context).replace("_", "-").split("-")[0].lower()


def _image_languages(context):
    """`include_image_language`: the configured language, English and textless."""
    return ",".join(dict.fromkeys([_poster_language(context), "en", "null"]))


_SESSION = None
_SESSION_LOCK = __import__("threading").Lock()


def _session():
    """One connection pool for this process, instead of one per request.

    `requests.get` builds a fresh connection every time, so a metadata refresh
    paid a DNS lookup, a TCP handshake and a full TLS negotiation *per credit* --
    and a movie with forty credits refreshes forty people. Measured over five
    repeat calls, reusing the connection was several times faster than opening
    one each time; the handshake is the whole difference.

    Thread safety is not theoretical here: person credits are refreshed through
    a ThreadPoolExecutor with four workers, so this session is used from several
    threads at once. urllib3's pool is safe for that as long as nothing mutates
    the session afterwards, which is why this only ever calls `get` and never
    touches headers or auth on the shared object.

    Cookies are refused outright. The session is shared across every user and
    every configuration in the process, and a cookie jar is mutable state that
    would carry between them. TMDB does not need cookies; nothing here should
    accumulate them on its behalf.
    """
    global _SESSION
    if _SESSION is not None:
        return _SESSION
    import http.cookiejar

    import requests

    with _SESSION_LOCK:
        if _SESSION is not None:
            return _SESSION
        session = requests.Session()
        session.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
        # Bounded: two hosts (api and images) and the four refresh threads.
        # `max_retries=0` keeps today's behaviour -- a failed call fails, and the
        # caller decides, exactly as it did before.
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=4, pool_maxsize=8, max_retries=0
        )
        session.mount("https://", adapter)
        _SESSION = session
    return _SESSION


def _request(context, path, **params):
    api_key = _api_key(context)
    if not api_key:
        raise RuntimeError("TMDb API key is not configured")
    import requests

    # The key travels in the address, so the library's own error text (which
    # quotes the address) is replaced.
    try:
        response = _session().get(
            f"{TMDB_API}{path}",
            params={**params, "api_key": api_key},
            timeout=10,
        )
        response.raise_for_status()
    except requests.HTTPError as error:
        status = getattr(error.response, "status_code", None)
        raise requests.HTTPError(f"TMDb request failed (HTTP {status})", response=error.response) from None
    except requests.RequestException as error:
        raise type(error)(f"TMDb request failed ({type(error).__name__})") from None
    return response.json()


def _request_optional(context, path, **params):
    """The same request, with "nothing here answers to that" as an answer.

    Every other caller asks about an id TMDB itself supplied, so a 404 there is
    a fault worth surfacing. The exception is a number a *person* typed: whether
    it names anything in this namespace is the question, and "no" is an ordinary
    answer rather than a failure.
    """
    import requests

    try:
        return _request(context, path, **params)
    except requests.HTTPError as error:
        if getattr(error.response, "status_code", None) == 404:
            return None
        raise


def _image(path):
    return f"{IMAGE_BASE}{path}" if path else ""


def _certifications(release_dates):
    ratings = {}
    for entry in (release_dates or {}).get("results") or []:
        country = entry.get("iso_3166_1") or ""
        cert = ""
        for release in sorted(entry.get("release_dates") or [], key=lambda item: 0 if item.get("type") == 3 else 1):
            cert = (release.get("certification") or "").strip()
            if cert:
                break
        if country and cert:
            ratings[country] = cert
    return ratings


def _videos(data):
    trailer = ""
    extras = []
    for item in (data.get("videos") or {}).get("results") or []:
        if item.get("site") != "YouTube" or not item.get("key"):
            continue
        url = f"https://www.youtube.com/watch?v={item['key']}"
        if item.get("type") == "Trailer" and not trailer:
            trailer = url
        elif item.get("type") in {"Featurette", "Behind the Scenes", "Clip", "Bloopers", "Teaser"}:
            extras.append(
                {
                    "url": url,
                    "label": item.get("name") or item.get("type"),
                    "type": item.get("type"),
                    "source": "tmdb",
                }
            )
    return trailer, extras


CREW_LIMIT = 75


def _crew_within_limit(crew, is_director):
    """The first `CREW_LIMIT` crew members, plus every director wherever TMDb lists them.

    TMDb does not list crew by importance, so on a large production the director
    can sit far past the cap. Directors go first so that the row limits further
    down the line cannot drop them either.
    """
    directors = [item for item in crew if is_director(item)]
    others = [item for item in crew if not is_director(item)]
    return directors + others[:CREW_LIMIT]


def _credits(data):
    credits = data.get("credits") or {}
    cast = []
    crew = []
    for index, item in enumerate((credits.get("cast") or [])[:20]):
        cast.append(
            {
                "role": "actor",
                "name": item.get("name") or "",
                "character": item.get("character") or "",
                "tmdbId": item.get("id"),
                "sortOrder": index,
                "profileUrl": _image(item.get("profile_path")),
            }
        )
    # TMDb's combined movie-credits response already lists every crew member
    # (and their profile photo) in this same call -- no extra API request per
    # person, unlike person_details(). Kept to a generous cap rather than a
    # job-title allowlist so departments beyond director/writer/producer show
    # up too, without one huge blockbuster's credits list growing unbounded.
    listed = _crew_within_limit(credits.get("crew") or [], lambda item: item.get("job") == "Director")
    for index, item in enumerate(listed):
        crew.append(
            {
                "role": "crew",
                "name": item.get("name") or "",
                "job": item.get("job") or "",
                "tmdbId": item.get("id"),
                # Offset past cast's own 0..19 range; directors first, then TMDb's
                # original order -- previously a constant 0 tied every crew
                # member with cast member #1 in movie_credit_entities()'s
                # `ORDER BY sort_order, name`, so the (sort_order, name)-ordered,
                # LIMIT-ed query silently dropped crew alphabetically instead of
                # by TMDb's actual importance order once the list got large.
                "sortOrder": 20 + index,
                "profileUrl": _image(item.get("profile_path")),
            }
        )
    return cast + crew


def _locale_key(language, country=""):
    language = str(language or "").strip().lower()
    country = str(country or "").strip().upper()
    if not language:
        return ""
    return f"{language}-{country}" if country else language


def _localizations(data):
    rows = []
    seen = set()
    for item in ((data.get("translations") or {}).get("translations") or []):
        payload = item.get("data") or {}
        title = payload.get("title") or ""
        overview = payload.get("overview") or ""
        lang = _locale_key(item.get("iso_639_1"), item.get("iso_3166_1"))
        if not lang or not (title or overview):
            continue
        key = lang.lower()
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "lang": lang,
                "title": title,
                "overview": overview,
                "source": "tmdb",
            }
        )
    return rows


def _person_localizations(data):
    rows = []
    seen = set()
    for item in ((data.get("translations") or {}).get("translations") or []):
        payload = item.get("data") or {}
        biography = (payload.get("biography") or "").strip()
        lang = _locale_key(item.get("iso_639_1"), item.get("iso_3166_1"))
        if not lang or not biography:
            continue
        key = lang.lower()
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "lang": lang,
                "biography": biography,
                "source": "tmdb",
            }
        )
    return rows


_ARTWORK_LIMIT = 10
_ENGLISH_POSTER_SLOTS = 3


def _artwork_urls(data, key, fallback_path, language=""):
    """The image URLs a TMDB payload offers for one kind, best first.

    Shared by the movie and the series path deliberately. The two ask `/movie/{id}`
    and `/tv/{id}`, but TMDB answers both with the same `images` shape, and a second
    copy of this sorting is how the two would drift into ranking artwork differently
    for no reason anyone could later explain.

    `vote_average` is TMDB's own community ranking, so "best" is the source's
    judgement rather than ours. The single `poster_path` / `backdrop_path` is the
    fallback rather than the primary: it is what TMDB shows by default, but the
    `images` list is ordered by what people actually preferred.

    Posters carry a title, so the caller passes the configured `language`: those
    come first, then English, then textless. English posters are always offered
    as well, so the best few keep a place even when the configured language alone
    would fill the list. Backdrops are asked for without a language and stay
    English or textless, although the request that brings them in now also names
    the configured language.
    """
    entries = [item for item in (data.get("images") or {}).get(key) or [] if item.get("file_path")]
    if not language:
        entries = [item for item in entries if item.get("iso_639_1") in (None, "en")]

    def rank(item):
        tag = item.get("iso_639_1")
        tier = 0 if not language else (2 if tag == language else 1 if tag == "en" else 0)
        return tier, item.get("vote_average") or 0

    entries.sort(key=rank, reverse=True)
    # Reserve the English places first: trimming the top ten afterwards would
    # drop the English posters that were already in it.
    keep = [item for item in entries if language and item.get("iso_639_1") == "en"][:_ENGLISH_POSTER_SLOTS]
    others = [item for item in entries if item not in keep][: _ARTWORK_LIMIT - len(keep)]
    chosen = sorted(keep + others, key=rank, reverse=True)
    urls = [_image(item.get("file_path")) for item in chosen]
    if not urls and data.get(fallback_path):
        urls = [_image(data.get(fallback_path))]
    return [url for url in urls if url]


def _film_origin(data):
    """The film's own origin, kept apart from the disc's release country.

    origin_country wins over production_countries when both are present: they
    answer different questions. origin_country is where the film is from,
    production_countries is everyone who financed it, so a US-financed Japanese
    film lists both and only the first is the origin. TMDB does not fill
    origin_country on every record, hence the fallback.

    Values are returned close to the wire and validated backend-side by
    next_origin.normalize_film_origin, the same division of labour genreIds
    uses: the plugin knows TMDB's shape, the backend owns what may be stored.
    """
    countries = [code for code in data.get("origin_country") or [] if code]
    if not countries:
        countries = [
            item.get("iso_3166_1")
            for item in data.get("production_countries") or []
            if isinstance(item, dict) and item.get("iso_3166_1")
        ]
    return {
        "originalLanguage": data.get("original_language") or "",
        "originCountries": countries,
    }


def _normalize_details(data, language="en"):
    # TMDB genre ids are the source of truth for the canonical genre catalog
    # (see next_genres.py). Returning ids here -- instead of localized names
    # -- keeps the stored association independent of the TMDB request
    # language. `genres` is always present on a /movie/{id} response (it can
    # be an empty list), so its presence signals an authoritative genre
    # answer that should replace any existing associations.
    genre_ids = [item.get("id") for item in data.get("genres") or [] if item.get("id") is not None]
    studios = [item.get("name") for item in data.get("production_companies") or [] if item.get("name")]
    crew = (data.get("credits") or {}).get("crew") or []
    cast = (data.get("credits") or {}).get("cast") or []
    directors = [item.get("name") for item in crew if item.get("job") == "Director" and item.get("name")]
    producers = [item.get("name") for item in crew if item.get("job") == "Producer" and item.get("name")]
    actors = [item.get("name") for item in cast[:5] if item.get("name")]
    poster_urls = _artwork_urls(data, "posters", "poster_path", language)
    backdrop_urls = _artwork_urls(data, "backdrops", "backdrop_path")
    trailer, extra_videos = _videos(data)
    ratings = _certifications(data.get("release_dates") or {})
    imdb_id = data.get("imdb_id") or ""
    return {
        "status": "hit",
        "provider": "tmdb",
        "sourceLabel": "TMDb",
        "sourceRef": f"tmdb:{data.get('id')}",
        "movie": {
            "title": data.get("title") or "",
            "originalTitle": data.get("original_title") or "",
            "year": str(data.get("release_date") or "")[:4],
            "releaseDate": data.get("release_date") or "",
            "overview": data.get("overview") or "",
            "runtimeMinutes": data.get("runtime"),
            "rating": str(data.get("vote_average") or "")[:4],
            # The sample behind that score. Carried as the integer TMDB sends,
            # not stringified like `rating` beside it: a vote floor compares
            # numerically, and "1204" as text sorts below "9". A title TMDB has
            # never had a vote for reports 0 here, which is a real answer and
            # not the same as this key being absent -- see migration 092.
            "ratingVotes": data.get("vote_count"),
            "director": ", ".join(directors),
            "actor": ", ".join(actors),
            "producer": ", ".join(producers),
            "studios": ", ".join(studios),
            "posterUrl": poster_urls[0] if poster_urls else "",
            "posters": poster_urls,
            "backdropUrl": backdrop_urls[0] if backdrop_urls else "",
            "backdropUrls": backdrop_urls,
            "trailerUrl": trailer,
            "videos": extra_videos,
            "audienceRating": ratings.get("US") or "",
        },
        "technicalSpecs": {
            "contentRatings": ratings,
        },
        "localizations": _localizations(data),
        "credits": _credits(data),
        # Authoritative TMDB genre ids (see next_genres.py for the id -> key
        # mapping). This lives outside `movie` on purpose: `movie` fields
        # flow through the generic free-text metadata merge policy, while
        # genres are a relational, always-replace-on-hit association.
        "genreIds": genre_ids,
        # The film's country of origin and original language. Outside `movie`
        # for the same reason genreIds is: `movie` keys flow through the generic
        # free-text merge policy, while this is a relational,
        # always-replace-on-hit association. It is also why neither field is
        # lockable -- there is no merge for a lock to arbitrate.
        #
        # Always present on a /movie/{id} response, so its presence signals an
        # authoritative answer that replaces what is stored; an empty answer
        # clears, and no answer (a plugin that does not send the key) leaves the
        # stored origin alone.
        "filmOrigin": _film_origin(data),
        "tmdbId": data.get("id"),
        "imdbId": imdb_id,
    }


def _details(context, tmdb_id):
    """The film's own record, or None when nothing here answers to that id.

    Optional rather than raising because a search by id now asks both
    namespaces: half of those requests are expected to find nothing, and a
    television id reaching this must read as "not a film" rather than as a
    failed request.
    """
    return _request_optional(
        context,
        f"/movie/{tmdb_id}",
        language=_language(context),
        append_to_response="credits,videos,images,release_dates,translations,alternative_titles",
        include_image_language=_image_languages(context),
    )


def _filmography_item(item, credit_type):
    if (item.get("media_type") or "movie") != "movie":
        return None
    title = item.get("title") or item.get("name") or item.get("original_title") or ""
    if not title:
        return None
    return {
        "id": item.get("id"),
        "tmdbId": item.get("id"),
        "media_type": "movie",
        "title": title,
        "originalTitle": item.get("original_title") or "",
        "year": str(item.get("release_date") or item.get("first_air_date") or "")[:4],
        "releaseDate": item.get("release_date") or item.get("first_air_date") or "",
        "posterUrl": _image(item.get("poster_path")),
        "posterPath": item.get("poster_path") or "",
        "backdropUrl": _image(item.get("backdrop_path")),
        "character": item.get("character") or "",
        "job": item.get("job") or "",
        "creditType": credit_type,
        "voteAverage": item.get("vote_average"),
        "source": "TMDb",
    }


def _filmography_items(items, credit_type):
    normalized = []
    seen = set()
    for item in items or []:
        entry = _filmography_item(item, credit_type)
        if not entry:
            continue
        key = (
            entry.get("tmdbId"),
            entry.get("creditType"),
            entry.get("character"),
            entry.get("job"),
        )
        if key in seen:
            continue
        seen.add(key)
        normalized.append(entry)
    return normalized


def health_check(context=None):
    if not _api_key(context or {}):
        return {"status": "needs_configuration", "message": "Configure a TMDb API key."}
    data = _request(context or {}, "/configuration")
    return {"status": "available", "message": "TMDb reachable.", "imagesBaseUrl": (data.get("images") or {}).get("secure_base_url")}


def search_title(payload, context=None):
    title = str((payload or {}).get("title") or "").strip()
    year = str((payload or {}).get("year") or "").strip()
    if not title:
        return {"status": "skipped", "provider": "tmdb", "items": []}
    data = _request(context or {}, "/search/movie", query=title, year=year, language=_language(context))
    items = []
    for item in data.get("results") or []:
        items.append(
            {
                "provider": "tmdb",
                "providerLabel": "TMDb",
                "id": item.get("id"),
                "tmdbId": item.get("id"),
                "title": item.get("title") or "",
                "originalTitle": item.get("original_title") or "",
                "year": str(item.get("release_date") or "")[:4],
                "overview": item.get("overview") or "",
                "posterUrl": _image(item.get("poster_path")),
            }
        )
    return {"status": "hit" if items else "miss", "provider": "tmdb", "items": items[:8]}


def _series_candidate(item):
    """One television result, in the shape both callers below answer in.

    Written once because the two entrypoints that produce it -- a title search
    and an id lookup -- differ in the *question*, not in the answer. `/search/tv`
    and `/tv/{id}` return the same field names, so a second copy of this mapping
    would be two places to keep in step for no gain.
    """
    identifier = item.get("id")
    if identifier is None:
        return None
    return {
        "provider": "tmdb",
        "providerLabel": "TMDb",
        # The namespace travels with the value. A bare id would have to be
        # matched to a namespace by whoever stores it, which is exactly the
        # knowledge a source should not be making the caller reconstruct.
        "identifierType": "tmdb_tv",
        "identifier": str(identifier),
        "title": item.get("name") or "",
        "originalTitle": item.get("original_name") or "",
        "year": str(item.get("first_air_date") or "")[:4],
        "overview": item.get("overview") or "",
        "posterUrl": _image(item.get("poster_path")),
        # Two fields that only matter when this answer drives the Add screen
        # rather than the identity picker.
        #
        # `mediaType` lands as the disc's `media_type` through the field alias
        # map, so a television disc added from here is a SHOW rather than a
        # MOVIE that nothing will ever recognise as television.
        "mediaType": "SHOW",
        # And `series` is the shape `provider_series_payload` already accepts --
        # the same contract the MovieVault feed uses to hang a disc under a
        # series. Answering in it means the linking, the series row and its
        # `tmdb_tv` identifier all happen through code that exists, and the
        # series is enrichable from the moment it is created rather than after
        # somebody links it by hand.
        #
        # `seasons` is deliberately empty: TMDB knows every season the show has
        # and none of them is a statement about what is on *this* disc. Which
        # seasons a box carries is the owner's to say, which is what
        # `test_a_season_the_feed_never_recorded_is_not_created` protects.
        "series": {
            "tmdbTvId": str(identifier),
            "providerId": "tmdb",
            "title": item.get("name") or "",
            "seasons": [],
        },
    }


def search_series(payload, context=None):
    """Candidate series for a title a person typed.

    Note who is asking. `series_details` refuses to search because a *source*
    matching on title is a guess dressed as an answer -- the same show is titled
    differently across regions and two unrelated shows can share a name. That
    rule is about automatic identification and it stands.

    This is the other case: a person typed the title and will choose from what
    comes back. The candidate carries a year, an overview and a poster precisely
    so the choosing is informed rather than a coin flip on the first row. Nothing
    here writes anything; identity is established only when the caller picks.
    """
    title = str((payload or {}).get("title") or "").strip()
    if not title:
        return {"status": "skipped", "provider": "tmdb", "items": []}
    year = str((payload or {}).get("year") or "").strip()
    data = _request(
        context or {},
        "/search/tv",
        query=title,
        first_air_date_year=year,
        language=_language(context),
    )
    items = [
        candidate
        for candidate in (_series_candidate(item) for item in data.get("results") or [])
        if candidate
    ]
    return {"status": "hit" if items else "miss", "provider": "tmdb", "items": items[:8]}


def lookup_external_series_id(payload, context=None):
    """The series a number names, offered as something to choose from.

    The television sibling of `lookup_external_id`, and a separate entrypoint
    rather than a mode of it, because the two ask different namespaces and only
    the caller's own screen can say which one was meant. TMDB's 1516 is a film
    and a television series with nothing to do with each other; answering from
    the film namespace alone tells somebody searching for the show that no such
    thing exists.

    Answers in `items` rather than as a detail block. The caller is a person
    choosing, and this runs beside `lookup_external_id` so both offers land in
    one list -- the same list a title search fills.

    A number that names no series is a **miss, not an error**. Asking the wrong
    namespace is the ordinary case here, not a fault: every id typed for a film
    reaches this too, and reporting each one as a failure would put a red
    message on the screen for a search that worked.
    """
    identifiers = (payload or {}).get("seriesIdentifiers")
    identifier = str(
        (payload or {}).get("tmdbTvId")
        or (identifiers.get("tmdb_tv") if isinstance(identifiers, dict) else "")
        or (payload or {}).get("tmdbId")
        or (payload or {}).get("tmdb_id")
        or ""
    ).strip()
    if not identifier:
        return {"status": "skipped", "provider": "tmdb", "items": []}
    if not identifier.isdigit():
        # The same guard `series_details` applies: a slug, a title or an IMDb id
        # arriving where a TMDB id belongs must not be pasted into a path and
        # sent as though it were one. An IMDb id reaches this whenever somebody
        # searches by one, and it names nothing in this namespace.
        return {"status": "miss", "provider": "tmdb", "items": []}
    data = _request_optional(context or {}, f"/tv/{identifier}", language=_language(context))
    candidate = _series_candidate(data or {})
    if not candidate:
        return {"status": "miss", "provider": "tmdb", "items": []}
    return {"status": "hit", "provider": "tmdb", "items": [candidate]}


def _normalized_title(value):
    import re
    import unicodedata

    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return " ".join(re.sub(r"[^\w]+", " ", text).replace("_", " ").split())


def _exact_title_match(payload, items):
    expected_title = _normalized_title((payload or {}).get("title"))
    expected_year = str((payload or {}).get("year") or "").strip()
    if not expected_title:
        return None
    for item in items or []:
        if not isinstance(item, dict):
            continue
        titles = {
            _normalized_title(item.get("title")),
            _normalized_title(item.get("originalTitle") or item.get("original_title")),
        }
        if expected_title not in titles:
            continue
        item_year = str(item.get("year") or "").strip()
        if expected_year and item_year != expected_year:
            continue
        return item
    return None


def lookup_external_id(payload, context=None):
    """The film a number names.

    A 404 is a **miss, not an error**, for the same reason it is one in
    `lookup_external_series_id`: since a search by id asks both namespaces, half
    of those requests are expected to find nothing. A number that turns out to
    be a television id would otherwise put a red message on a search that
    worked, and `movie_details` -- which calls this first and falls back to a
    title search -- would raise instead of falling back.
    """
    tmdb_id = str((payload or {}).get("tmdbId") or (payload or {}).get("tmdb_id") or "").strip()
    imdb_id = str((payload or {}).get("imdbId") or (payload or {}).get("imdb_id") or "").strip()
    if tmdb_id:
        details = _details(context or {}, tmdb_id)
        if details is None:
            return {"status": "miss", "provider": "tmdb"}
        return _normalize_details(details, _poster_language(context or {}))
    if imdb_id:
        found = _request(context or {}, f"/find/{imdb_id}", external_source="imdb_id", language=_language(context))
        movies = found.get("movie_results") or []
        if movies:
            details = _details(context or {}, movies[0]["id"])
            if details is not None:
                return _normalize_details(details, _poster_language(context or {}))
    return {"status": "miss", "provider": "tmdb"}


def movie_series_membership(payload, context=None):
    """The series TMDB files a film into, or None when it files it in none.

    The bare record on purpose: DiscVault asks this for every film in a library,
    and the appended credits and translations `_details` fetches would answer
    nothing here. A 404 is a miss, as in `lookup_external_id`.
    """
    tmdb_id = str((payload or {}).get("tmdbId") or "").strip()
    if not tmdb_id.isdigit():
        return {"status": "miss", "provider": "tmdb"}
    data = _request_optional(context or {}, f"/movie/{tmdb_id}", language=_language(context or {}))
    if data is None:
        return {"status": "miss", "provider": "tmdb"}
    collection = data.get("belongs_to_collection") or {}
    series = None
    if collection.get("id") and collection.get("name"):
        series = {"id": str(collection["id"]), "name": str(collection["name"])}
    return {"status": "hit", "provider": "tmdb", "series": series}


def movie_series_films(payload, context=None):
    """The films TMDB files into one series, in release order.

    Announced films are in the answer too, with whatever date TMDB has: whether
    a film is out yet depends on the day it is asked, not on the day it is cached.
    """
    series_id = str((payload or {}).get("seriesId") or "").strip()
    if not series_id.isdigit():
        return {"status": "miss", "provider": "tmdb"}
    data = _request_optional(context or {}, f"/collection/{series_id}", language=_language(context or {}))
    if data is None:
        return {"status": "miss", "provider": "tmdb"}
    films = [
        {
            "filmId": str(part["id"]),
            "title": str(part.get("title") or part.get("original_title") or ""),
            "releaseDate": str(part.get("release_date") or ""),
            "posterUrl": _image(part.get("poster_path")),
        }
        for part in data.get("parts") or []
        if part.get("id") and (part.get("title") or part.get("original_title"))
    ]
    # An undated film is one that has not been released.
    films.sort(key=lambda film: (not film["releaseDate"], film["releaseDate"], film["title"]))
    return {"status": "hit", "provider": "tmdb", "films": films}


def movie_details(payload, context=None):
    direct = lookup_external_id(payload or {}, context or {})
    if direct.get("status") == "hit":
        return direct
    search = search_title(payload or {}, context or {})
    matched = _exact_title_match(payload or {}, search.get("items") or [])
    if not matched:
        return {"status": "miss", "provider": "tmdb"}
    tmdb_id = matched.get("tmdbId") or matched.get("id")
    if not tmdb_id:
        return {"status": "miss", "provider": "tmdb"}
    details = _details(context or {}, tmdb_id)
    if details is None:
        # TMDB's own search just named this id, so a 404 here means the record
        # was withdrawn between the two calls. A miss rather than a crash: the
        # search found something, the detail did not, and neither is a fault of
        # the caller's.
        return {"status": "miss", "provider": "tmdb"}
    return _normalize_details(details, _poster_language(context or {}))


def _series_details_request(context, tmdb_tv_id):
    """`/tv/{id}`, which carries the season list in the same response.

    That is the reason there is no per-season request here. A `/tv/{id}` payload
    already contains a `seasons` array with an `overview` on each entry, so one
    call answers both questions. `/tv/{id}/season/{n}` exists and is richer, but
    it costs one request *per season* -- a ten-season show turns one call into
    eleven -- and everything this feature needs is already in the cheap response.
    Reaching for it should be a deliberate later decision with a reason attached,
    not a default nobody re-examined.
    """
    return _request(
        context,
        f"/tv/{tmdb_tv_id}",
        language=_language(context),
        # Artwork rides along on the request that was being made anyway. The
        # argument above is against extra *requests*, not against extra fields,
        # and `append_to_response` costs neither a round trip nor a rate-limit
        # slot -- the same reason `_details` asks this way for a movie.
        #
        # `external_ids` likewise: it carries TheTVDB's series id, which the host
        # files on the series when it has none (App-Guidance
        # media-type-and-series-hierarchy §7r), so a show picked from TMDB is
        # found again when MovieVault later names it by its TheTVDB id.
        append_to_response="images,external_ids",
        include_image_language=_image_languages(context),
    )


def _series_external_ids(data):
    """The other namespaces TMDB says this series is known by.

    Only TheTVDB's id and IMDb's are read, each shape-checked: TMDB returns
    `null` for an id it does not know, and an id that does not look like one is
    no id at all.
    """
    external = data.get("external_ids") if isinstance(data.get("external_ids"), dict) else {}
    result = {}
    tvdb_id = external.get("tvdb_id")
    if isinstance(tvdb_id, int) and not isinstance(tvdb_id, bool) and tvdb_id > 0:
        result["tvdb"] = str(tvdb_id)
    elif isinstance(tvdb_id, str) and tvdb_id.strip().isdigit():
        result["tvdb"] = tvdb_id.strip()
    imdb_id = str(external.get("imdb_id") or "").strip()
    if imdb_id.startswith("tt") and imdb_id[2:].isdigit():
        result["imdb"] = imdb_id
    return result


def _normalize_series(data, language="en"):
    """Shape a TMDB television payload into the little this feature stores.

    Still deliberately narrow. TMDB returns creators, networks and ratings here
    and none of that is mapped: `series` has columns for a title and an overview,
    and inventing a mapping for fields nothing reads would be guessing at a schema
    that does not exist yet.

    Artwork *is* mapped now, under the same key names `movie` uses -- `posterUrl`
    / `posters` / `backdropUrl` / `backdropUrls`. Matching names is what lets the
    merge layer stay free of per-source vocabulary, so a second series source can
    answer in the shape that already works.

    A season's poster comes from the `seasons` array that is already in this
    payload, which is the reason it costs nothing. `/tv/{id}/season/{n}` would
    give a richer season and one request per season with it; the argument above
    against that still stands.

    Season 0 travels like any other. It is specials on TMDB and specials on the
    disc, and a box set that includes them is a real thing to own.
    """
    seasons = []
    for season in data.get("seasons") or []:
        if not isinstance(season, dict):
            continue
        number = season.get("season_number")
        if not isinstance(number, int) or isinstance(number, bool):
            continue
        seasons.append(
            {
                "seasonNumber": number,
                "title": season.get("name") or "",
                "overview": season.get("overview") or "",
                "year": str(season.get("air_date") or "")[:4],
                "episodeCount": season.get("episode_count"),
                "posterUrl": _image(season.get("poster_path")) if season.get("poster_path") else "",
            }
        )
    poster_urls = _artwork_urls(data, "posters", "poster_path", language)
    backdrop_urls = _artwork_urls(data, "backdrops", "backdrop_path")
    return {
        "status": "hit",
        "provider": "tmdb",
        "sourceLabel": "TMDb",
        "sourceRef": f"tmdb:tv:{data.get('id')}",
        "series": {
            "title": data.get("name") or "",
            "originalTitle": data.get("original_name") or "",
            "overview": data.get("overview") or "",
            "startYear": str(data.get("first_air_date") or "")[:4],
            "endYear": str(data.get("last_air_date") or "")[:4],
            "posterUrl": poster_urls[0] if poster_urls else "",
            "posters": poster_urls,
            "backdropUrl": backdrop_urls[0] if backdrop_urls else "",
            "backdropUrls": backdrop_urls,
        },
        "seasons": seasons,
        "tmdbTvId": data.get("id"),
        # Keyed by the host's identifier types. The host files a missing `tvdb`
        # on the series; it never replaces one (§7r).
        "seriesIdentifiers": _series_external_ids(data),
    }


def _resolve_series_tv_id(context, identifiers):
    """The TMDB television id a series' *other* ids lead to, or "" for none.

    Only ever by id, never by title (§7b of the media-type document): an IMDb or
    TheTVDB id the person typed is an exact statement, and TMDB's `/find` turns it
    into this namespace's id. `tv_results` only -- an IMDb id names one title of
    either kind, so a film's id finds nothing here rather than the wrong work.
    """
    for key, external_source in (("imdb", "imdb_id"), ("tvdb", "tvdb_id")):
        value = str(identifiers.get(key) or "").strip()
        if not value:
            continue
        if key == "imdb" and not (value.startswith("tt") and value[2:].isdigit()):
            continue
        if key == "tvdb" and not value.isdigit():
            continue
        found = _request(context, f"/find/{value}", external_source=external_source, language=_language(context))
        shows = (found or {}).get("tv_results") or []
        if shows and str(shows[0].get("id") or "").isdigit():
            return str(shows[0]["id"])
    return ""


def series_details(payload, context=None):
    """Describe a series DiscVault already knows the identity of.

    Unlike `movie_details` this never searches by title. The caller holds an id
    -- it arrived on the distribution feed, or a person typed it -- so there is an
    exact answer available, and falling back to a title search would be trading it
    for a guess. A series without any usable id is a miss, which is the honest
    answer: nothing here can establish identity that nobody stated.

    The caller offers every identifier the series carries and each source takes
    the namespaces it speaks. This one reads `tmdb_tv` first; when the series has
    none it resolves the IMDb or TheTVDB id through `/find`, and states the
    television id it found under `seriesIdentifiers` so the host can file it. The
    older top-level `tmdbTvId` is still accepted so a DiscVault that has not been
    updated yet keeps getting answers from this plugin.
    """
    body = payload or {}
    identifiers = body.get("seriesIdentifiers")
    identifiers = identifiers if isinstance(identifiers, dict) else {}
    tmdb_tv_id = str(identifiers.get("tmdb_tv") or "").strip()
    if not tmdb_tv_id:
        tmdb_tv_id = str(body.get("tmdbTvId") or "").strip()
    resolved = False
    if not tmdb_tv_id.isdigit():
        tmdb_tv_id = _resolve_series_tv_id(context or {}, identifiers)
        resolved = bool(tmdb_tv_id)
    if not tmdb_tv_id.isdigit():
        return {"status": "miss", "provider": "tmdb"}
    result = _normalize_series(_series_details_request(context or {}, tmdb_tv_id), _poster_language(context or {}))
    if resolved and isinstance(result.get("seriesIdentifiers"), dict):
        result["seriesIdentifiers"]["tmdb_tv"] = tmdb_tv_id
    return result


# TMDB numbers television genres in a space that overlaps the film one only in
# part. The shared ids (Animation, Comedy, Crime, Documentary, Drama, Family,
# Mystery, Western) mean the same thing in both and pass through unchanged. The
# television-only ones are compound or have no film counterpart; the compound
# ones are split into the film genres they name, so a show lands in the same
# catalogue (`next_genres.GENRE_CATALOG`) a film does and a genre filter finds
# both. News, Reality, Soap and Talk have no film genre to become and are
# dropped -- which is what `genre_keys_from_tmdb_ids` would do with them anyway,
# said here on purpose rather than left to happen.
_TV_GENRE_IDS = {
    10759: (28, 12),     # Action & Adventure -> Action, Adventure
    10762: (10751,),     # Kids -> Family
    10765: (878, 14),    # Sci-Fi & Fantasy -> Science Fiction, Fantasy
    10768: (10752,),     # War & Politics -> War
    10763: (),           # News
    10764: (),           # Reality
    10766: (),           # Soap
    10767: (),           # Talk
}


def _tv_genre_ids(data):
    ids = []
    for item in data.get("genres") or []:
        genre_id = item.get("id") if isinstance(item, dict) else None
        if genre_id is None:
            continue
        for mapped in _TV_GENRE_IDS.get(genre_id, (genre_id,)):
            if mapped not in ids:
                ids.append(mapped)
    return ids


def _show_content_ratings(data):
    ratings = {}
    for entry in (data.get("content_ratings") or {}).get("results") or []:
        country = entry.get("iso_3166_1") or ""
        rating = (entry.get("rating") or "").strip()
        if country and rating and country not in ratings:
            ratings[country] = rating
    return ratings


def _show_localizations(data):
    """`_localizations` for a series: TMDB names a show's title `name`."""
    rows = []
    seen = set()
    for item in ((data.get("translations") or {}).get("translations") or []):
        payload = item.get("data") or {}
        title = payload.get("name") or ""
        overview = payload.get("overview") or ""
        lang = _locale_key(item.get("iso_639_1"), item.get("iso_3166_1"))
        if not lang or not (title or overview):
            continue
        key = lang.lower()
        if key in seen:
            continue
        seen.add(key)
        rows.append({"lang": lang, "title": title, "overview": overview, "source": "tmdb"})
    return rows


def _aggregate_credits(data):
    """`_credits` for a series, from TMDB's whole-run `aggregate_credits`.

    Not `credits`: on `/tv/{id}` that is the cast of the *latest* season only,
    so a show that ended years ago would be credited with whoever appeared in
    its last episodes. `aggregate_credits` covers every season, which is what a
    box set of the series holds. A person can play several roles or hold several
    jobs across a run; the first one TMDB lists is the one carried, matching the
    single `character` / `job` a film credit has.
    """
    credits = data.get("aggregate_credits") or {}
    cast = []
    crew = []
    for index, item in enumerate((credits.get("cast") or [])[:20]):
        roles = item.get("roles") or []
        cast.append(
            {
                "role": "actor",
                "name": item.get("name") or "",
                "character": (roles[0].get("character") if roles and isinstance(roles[0], dict) else "") or "",
                "tmdbId": item.get("id"),
                "sortOrder": index,
                "profileUrl": _image(item.get("profile_path")),
            }
        )
    # A long run has dozens of episode directors; the ones guaranteed a place are
    # the ones the show's `director` field names.
    directors = set(_crew_names_by_job(data, "Director", 5))

    def directed(item):
        return item.get("name") in directors and any(
            isinstance(entry, dict) and entry.get("job") == "Director" for entry in item.get("jobs") or []
        )

    for index, item in enumerate(_crew_within_limit(credits.get("crew") or [], directed)):
        jobs = item.get("jobs") or []
        job = (jobs[0].get("job") if jobs and isinstance(jobs[0], dict) else "") or ""
        crew.append(
            {
                "role": "crew",
                "name": item.get("name") or "",
                "job": "Director" if directed(item) else job,
                "tmdbId": item.get("id"),
                "sortOrder": 20 + index,
                "profileUrl": _image(item.get("profile_path")),
            }
        )
    return cast + crew


def _crew_names_by_job(data, job, limit):
    """Names holding `job` anywhere in the run, most episodes first."""
    ranked = []
    for item in (data.get("aggregate_credits") or {}).get("crew") or []:
        episodes = sum(
            entry.get("episode_count") or 0
            for entry in item.get("jobs") or []
            if isinstance(entry, dict) and entry.get("job") == job
        )
        if episodes and item.get("name"):
            ranked.append((episodes, item["name"]))
    ranked.sort(key=lambda pair: -pair[0])
    names = []
    for _episodes, name in ranked:
        if name not in names:
            names.append(name)
    return names[:limit]


def _normalize_show(data, language="en"):
    """A series described in the shape a film's description takes.

    The refresh of a title record merges one shape, the one `_normalize_details`
    produces for `/movie/{id}`. A confirmed show could not use that call at all
    -- it is the film namespace, and asking it about a series is #826 -- and
    `_normalize_series` describes the series *record* (its own title, overview
    and seasons), which the title merge cannot read. So a show's title record
    had no source for its overview, rating, cast, genres, studios or artwork.
    This is that source, answering from `/tv/{id}`.

    Deliberately absent:

    * **`tmdbId`.** That key is the film id on every other answer, and the merge
      files it as `tmdb`/`movie_id`. A television number stored there is the
      exact confusion #826 was, so the show's id travels as `tmdbTvId`, which
      nothing files as a film id. `imdbId` is carried: an IMDb id names one
      title whichever kind it is.
    * **`runtimeMinutes`.** TMDB's `episode_run_time` is one episode's length;
      the disc's runtime is the whole set's. Writing the first as the second
      would be a new wrong value replacing an old one.
    """
    poster_urls = _artwork_urls(data, "posters", "poster_path", language)
    backdrop_urls = _artwork_urls(data, "backdrops", "backdrop_path")
    trailer, extra_videos = _videos(data)
    ratings = _show_content_ratings(data)
    cast = (data.get("aggregate_credits") or {}).get("cast") or []
    studios = [item.get("name") for item in data.get("production_companies") or [] if item.get("name")]
    external_ids = data.get("external_ids") or {}
    return {
        "status": "hit",
        "provider": "tmdb",
        "sourceLabel": "TMDb",
        "sourceRef": f"tmdb:tv:{data.get('id')}",
        "movie": {
            "title": data.get("name") or "",
            "originalTitle": data.get("original_name") or "",
            "year": str(data.get("first_air_date") or "")[:4],
            "releaseDate": data.get("first_air_date") or "",
            "overview": data.get("overview") or "",
            "rating": str(data.get("vote_average") or "")[:4],
            "ratingVotes": data.get("vote_count"),
            "director": ", ".join(_crew_names_by_job(data, "Director", 5)),
            "actor": ", ".join(item.get("name") for item in cast[:5] if item.get("name")),
            "producer": ", ".join(_crew_names_by_job(data, "Producer", 5)),
            "studios": ", ".join(studios),
            "posterUrl": poster_urls[0] if poster_urls else "",
            "posters": poster_urls,
            "backdropUrl": backdrop_urls[0] if backdrop_urls else "",
            "backdropUrls": backdrop_urls,
            "trailerUrl": trailer,
            "videos": extra_videos,
            "audienceRating": ratings.get("US") or "",
        },
        "technicalSpecs": {"contentRatings": ratings},
        "localizations": _show_localizations(data),
        "credits": _aggregate_credits(data),
        "genreIds": _tv_genre_ids(data),
        "filmOrigin": _film_origin(data),
        "tmdbTvId": data.get("id"),
        "imdbId": external_ids.get("imdb_id") or "",
    }


def _show_tv_id(context, body):
    """The TMDB television id for a show, from what the caller already holds.

    In order: the series' own `tmdb_tv` identifier, a top-level `tmdbTvId`, and
    last an IMDb id resolved through `/find` -- reading `tv_results` only. An
    IMDb id names exactly one title of either kind, so a film's IMDb id finds
    nothing here rather than the wrong work.

    Never `tmdbId`: on a title record that is the film namespace, and a number
    from it is precisely what must not be read as a series (#826). Never a
    title search either: that is the other way #826 happened.
    """
    identifiers = body.get("seriesIdentifiers")
    candidate = ""
    if isinstance(identifiers, dict):
        candidate = str(identifiers.get("tmdb_tv") or "").strip()
    if not candidate:
        candidate = str(body.get("tmdbTvId") or "").strip()
    if candidate.isdigit():
        return candidate
    imdb_id = str(body.get("imdbId") or "").strip()
    if imdb_id.startswith("tt") and imdb_id[2:].isdigit():
        found = _request(context, f"/find/{imdb_id}", external_source="imdb_id", language=_language(context))
        shows = (found or {}).get("tv_results") or []
        if shows and str(shows[0].get("id") or "").isdigit():
            return str(shows[0]["id"])
    return ""


def show_details(payload, context=None):
    """Describe a television title record, from the television namespace.

    The sibling of `movie_details` for a record already known to be a show, and
    deliberately unlike it in one respect: it never searches by title. Identity
    comes only from an id the caller holds (see `_show_tv_id`); without one the
    answer is a miss, which is honest -- a show whose identity is not
    established is not described by guessing.
    """
    body = payload or {}
    tmdb_tv_id = _show_tv_id(context or {}, body)
    if not tmdb_tv_id:
        return {"status": "miss", "provider": "tmdb"}
    data = _request_optional(
        context or {},
        f"/tv/{tmdb_tv_id}",
        language=_language(context),
        append_to_response="aggregate_credits,videos,images,content_ratings,translations,external_ids",
        include_image_language=_image_languages(context),
    )
    if data is None:
        return {"status": "miss", "provider": "tmdb"}
    return _normalize_show(data, _poster_language(context or {}))


def season_episodes(payload, context=None):
    """The episode list for one season.

    This is the request `_normalize_series` argues against making by default, and
    the argument still holds: `/tv/{id}/season/{n}` costs one call **per season**,
    so a ten-season show is ten calls rather than the one that fetches the series.

    What changed is who pays. Episodes are fetched per season, on demand, from a
    surface that only appears with Collectors mode on -- so the cost falls on
    somebody who asked for episode detail rather than on every series refresh.
    That is the "deliberate later decision with a reason attached" the docstring
    over there asked for.

    Identity is not established here. The caller already holds the series' TMDB
    id and states which season number it wants; nothing in this function searches
    or guesses.
    """
    body = payload or {}
    identifiers = body.get("seriesIdentifiers")
    tmdb_tv_id = ""
    if isinstance(identifiers, dict):
        tmdb_tv_id = str(identifiers.get("tmdb_tv") or "").strip()
    if not tmdb_tv_id:
        tmdb_tv_id = str(body.get("tmdbTvId") or "").strip()
    season_number = body.get("seasonNumber")
    if not tmdb_tv_id.isdigit() or not isinstance(season_number, int) or isinstance(season_number, bool):
        return {"status": "miss", "provider": "tmdb"}
    if season_number < 0:
        return {"status": "miss", "provider": "tmdb"}

    data = _request(
        context or {},
        f"/tv/{tmdb_tv_id}/season/{season_number}",
        language=_language(context),
    )
    episodes = []
    for item in data.get("episodes") or []:
        if not isinstance(item, dict):
            continue
        number = item.get("episode_number")
        if not isinstance(number, int) or isinstance(number, bool):
            continue
        episodes.append(
            {
                "episodeNumber": number,
                "title": item.get("name") or "",
                "overview": item.get("overview") or "",
                "airDate": item.get("air_date") or "",
                "runtimeMinutes": item.get("runtime"),
                "stillUrl": _image(item.get("still_path")) if item.get("still_path") else "",
            }
        )
    return {
        "status": "hit" if episodes else "miss",
        "provider": "tmdb",
        "sourceLabel": "TMDb",
        "seasonNumber": season_number,
        "episodes": episodes,
    }


def _import_wikidata_awards():
    try:
        import wikidata_awards  # type: ignore

        return wikidata_awards
    except Exception:
        import os
        import sys

        backend_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        if backend_dir not in sys.path:
            sys.path.insert(0, backend_dir)
        try:
            import wikidata_awards  # type: ignore

            return wikidata_awards
        except Exception:
            return None


def _profile_urls(images):
    profiles = sorted(
        (images or {}).get("profiles") or [],
        key=lambda item: item.get("vote_average") or 0,
        reverse=True,
    )
    urls = [_image(item.get("file_path")) for item in profiles[:12] if item.get("file_path")]
    return urls


def person_details(payload, context=None):
    tmdb_id = str((payload or {}).get("tmdbId") or (payload or {}).get("tmdb_id") or "").strip()
    if not tmdb_id:
        return {"status": "miss", "provider": "tmdb", "reason": "tmdbId is required"}
    language = _language(context)
    data = _request(
        context or {},
        f"/person/{tmdb_id}",
        language=language,
        append_to_response="images,external_ids,translations",
    )
    aliases = [str(a).strip() for a in (data.get("also_known_as") or []) if str(a or "").strip()]
    name = (data.get("name") if data else "") or (aliases[0] if aliases else "")
    profile_url = _image(data.get("profile_path")) if data.get("profile_path") else ""
    profiles = _profile_urls(data.get("images") or {})
    if profile_url and profile_url not in profiles:
        profiles.insert(0, profile_url)
    imdb_id = str((data.get("external_ids") or {}).get("imdb_id") or "").strip()
    localizations = _person_localizations(data)
    biography = (data.get("biography") or "").strip()
    if not biography and localizations:
        configured = str(language or "").strip().lower()
        biography = next(
            (row["biography"] for row in localizations if row["lang"].lower() == configured),
            "",
        ) or next(
            (row["biography"] for row in localizations if row["lang"].lower().split("-")[0] == configured.split("-")[0]),
            "",
        ) or localizations[0]["biography"]
    return {
        "status": "hit" if name else "miss",
        "provider": "tmdb",
        "sourceLabel": "TMDb",
        "sourceRef": f"tmdb:person:{tmdb_id}",
        "tmdbId": tmdb_id,
        "imdbId": imdb_id,
        "name": name,
        "biography": biography,
        "birthday": data.get("birthday") or "",
        "deathday": data.get("deathday") or "",
        "placeOfBirth": data.get("place_of_birth") or "",
        "knownFor": data.get("known_for_department") or "",
        "alsoKnownAs": aliases,
        "profileUrl": profile_url,
        "profilePath": data.get("profile_path") or "",
        "profiles": profiles,
        "localizations": localizations,
        "language": language,
    }


def person_awards(payload, context=None):
    """Fetch award/nomination history for a person from Wikidata.

    Resolves the person via their TMDb id (Wikidata P4985) or IMDb id (P345)
    and returns awards normalized and grouped by award.
    """
    payload = payload or {}
    tmdb_id = str(payload.get("tmdbId") or payload.get("tmdb_id") or "").strip()
    imdb_id = str(payload.get("imdbId") or payload.get("imdb_id") or "").strip()
    wikidata_id = str(payload.get("wikidataId") or payload.get("wikidata_id") or "").strip()
    if not (tmdb_id or imdb_id or wikidata_id):
        return {"status": "miss", "provider": "wikidata", "reason": "tmdbId, imdbId or wikidataId is required"}
    module = _import_wikidata_awards()
    if module is None:
        return {"status": "error", "provider": "wikidata", "reason": "wikidata_awards module unavailable"}
    language = str(_settings(context).get("language") or "en").split("-")[0] or "en"
    result = module.fetch_person_awards(
        tmdb_id=tmdb_id or None,
        imdb_id=imdb_id or None,
        wikidata_id=wikidata_id or None,
        language=language,
    )
    awards = result.get("awards") or []
    return {
        "status": "hit" if awards else "miss",
        "provider": "wikidata",
        "sourceLabel": "Wikidata",
        "sourceRef": f"wikidata:{result.get('wikidataId') or ''}",
        "tmdbId": tmdb_id,
        "imdbId": imdb_id,
        "wikidataId": result.get("wikidataId") or "",
        "awards": awards,
        "awardGroups": module.group_awards(awards),
        "counts": {"awards": len(awards)},
    }


def person_filmography(payload, context=None):
    tmdb_id = str((payload or {}).get("tmdbId") or (payload or {}).get("tmdb_id") or "").strip()
    if not tmdb_id:
        return {"status": "miss", "provider": "tmdb", "reason": "tmdbId is required"}
    data = _request(context or {}, f"/person/{tmdb_id}/combined_credits", language=_language(context))
    cast = _filmography_items(data.get("cast") or [], "actor")
    crew = _filmography_items(data.get("crew") or [], "crew")
    return {
        "status": "hit" if cast or crew else "miss",
        "provider": "tmdb",
        "sourceLabel": "TMDb",
        "sourceRef": f"tmdb:person:{tmdb_id}",
        "tmdbId": tmdb_id,
        "combinedCredits": {
            "cast": cast,
            "crew": crew,
        },
        "counts": {
            "cast": len(cast),
            "crew": len(crew),
            "total": len(cast) + len(crew),
        },
    }
