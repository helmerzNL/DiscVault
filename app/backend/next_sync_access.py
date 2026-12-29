"""Who may change what, and who receives what, over the native sync routes.

The sync routes are a second door to the same library the web routes serve, so
they apply the same role permissions, ownership and token scopes, per mutation
and per record. Every function takes `api`, the `next_app` module, the way
`next_box_set_refresh` does.

A refused mutation is an ordinary `status: "rejected"` result (sync-contract
§4.3): the rest of the batch goes on, and the client keeps its local change.
"""

from __future__ import annotations

from typing import Any

PERMISSION_DENIED = "permission_denied"

#: Tokens issued by signing in from an app. Their key list is "this app, on this
#: device", not a scope somebody chose, and it deliberately holds no delete or
#: own/group key, so for them the role decides.
NATIVE_TOKEN_KINDS = ("ios", "android")

MOVIE_ADD_PERMISSIONS = ("collection.add", "collection.add_own", "collection.import", "collection.edit_all")
MOVIE_EDIT_ALL_PERMISSIONS = ("collection.edit_all", "collection.bulk_edit", "collection.import")
MOVIE_EDIT_PERMISSIONS = MOVIE_EDIT_ALL_PERMISSIONS + ("collection.edit_own", "collection.edit_group")
MOVIE_DELETE_PERMISSIONS = ("collection.delete_all", "collection.delete_own", "collection.delete_group")
COLLECTION_ITEM_PERMISSIONS = ("containers.edit", "collection.bulk_edit")

# Delta entity types by the kind of record their `entity_id` names.
MOVIE_CHANGE_TYPES = frozenset(
    {"movie", "movie_identifier", "movie_credits", "movie_custom_values", "movie_scans"}
)
CONTAINER_CHANGE_TYPES = frozenset(
    {"container", "container_membership", "container_custom_values", "container_scans"}
)

#: Marks a change published because who may see a record changed.
VISIBILITY_MARKER = "visibility"


# ---------------------------------------------------------------- predicates


def sees_everything(api, actor: dict[str, Any] | None) -> bool:
    return api.actor_collection_visibility_scope(actor)["all"]


def restricted_actor(api, actor: dict[str, Any] | None) -> dict[str, Any] | None:
    """The actor to scope a read by, or None when the role sees everything."""
    return None if sees_everything(api, actor) else actor


def token_may(actor: dict[str, Any] | None, permission_keys: tuple[str, ...]) -> bool:
    token = (actor or {}).get("apiToken")
    if not isinstance(token, dict):
        return True
    if str(token.get("clientKind") or "") in NATIVE_TOKEN_KINDS:
        return True
    keys = {str(item) for item in token.get("permissionKeys") or []}
    if not keys:
        # A token from before scopes existed; see actor_token_allows_permission.
        return True
    return bool(keys & {"*", "api.write", *permission_keys})


def _role_may(api, actor, permission_keys: tuple[str, ...]) -> bool:
    return api.actor_has_any_permission(actor, permission_keys)


def require(allowed: bool, message: str = "You do not have permission to make this change") -> None:
    if not allowed:
        raise _api_error(message)


def _api_error(message: str):
    try:  # pragma: no cover - package import for tests and local tooling
        from .next_common import NextApiError
    except ImportError:  # pragma: no cover - supports gunicorn next_app:app
        from next_common import NextApiError
    return NextApiError(message, 403, code=PERMISSION_DENIED)


def _owns(actor, record: dict[str, Any]) -> bool:
    actor_id = (actor or {}).get("id")
    owner_id = record.get("owner_id")
    return bool(actor_id and owner_id and str(actor_id) == str(owner_id))


def can_view_movie_row(api, conn, actor, movie: dict[str, Any]) -> bool:
    """`actor_can_view_movie`, but also answering for a deleted row."""
    scope = api.actor_collection_visibility_scope(actor)
    if scope["all"]:
        return True
    if scope["own"] and _owns(actor, movie):
        return True
    return scope["group"] and api.movie_is_shared_with_actor(conn, actor, movie["id"])


def token_reaches_movie(
    api, conn, actor, movie: dict[str, Any], *, broad: tuple[str, ...], own: str, group: str
) -> bool:
    """Each own or group key of a token reaches as far as the same key of a role.

    A token naming none of the three kinds of key is left to the route's own
    permission check.
    """
    if token_may(actor, broad):
        return True
    keys = set((actor or {})["apiToken"].get("permissionKeys") or [])
    if not keys & {own, group}:
        return True
    if own in keys and _owns(actor, movie):
        return True
    return group in keys and api.movie_is_shared_with_actor(conn, actor, movie["id"])


def can_edit_movie(api, conn, actor, movie: dict[str, Any]) -> bool:
    """`actor_can_edit_visible_movie` plus the token, deleted rows included."""
    if not token_may(actor, MOVIE_EDIT_PERMISSIONS) or not can_view_movie_row(api, conn, actor, movie):
        return False
    if not token_reaches_movie(
        api, conn, actor, movie,
        broad=MOVIE_EDIT_ALL_PERMISSIONS, own="collection.edit_own", group="collection.edit_group",
    ):
        return False
    if _role_may(api, actor, MOVIE_EDIT_ALL_PERMISSIONS):
        return True
    if api.actor_has_permission(actor, "collection.edit_own") and _owns(actor, movie):
        return True
    return api.actor_has_permission(actor, "collection.edit_group") and api.movie_is_shared_with_actor(
        conn, actor, movie["id"]
    )


def _token_may_delete(api, conn, actor, movie: dict[str, Any]) -> bool:
    return token_may(actor, MOVIE_DELETE_PERMISSIONS) and token_reaches_movie(
        api, conn, actor, movie,
        broad=("collection.delete_all",), own="collection.delete_own", group="collection.delete_group",
    )


def can_delete_movie(api, conn, actor, movie: dict[str, Any]) -> bool:
    if not can_view_movie_row(api, conn, actor, movie) or not _token_may_delete(api, conn, actor, movie):
        return False
    if api.actor_can_delete_movie(actor or {}, movie):
        return True
    return api.actor_has_permission(actor, "collection.delete_group") and api.movie_is_shared_with_actor(
        conn, actor, movie["id"]
    )


def can_add_movie(api, actor) -> bool:
    return token_may(actor, MOVIE_ADD_PERMISSIONS) and _role_may(api, actor, MOVIE_ADD_PERMISSIONS)


def can_edit_container(api, conn, actor, container_id) -> bool:
    return (
        token_may(actor, ("containers.edit",))
        and _role_may(api, actor, ("containers.edit",))
        and api.actor_can_view_container(conn, actor, container_id)
    )


# ----------------------------------------------------------------- mutations


def _adopted_result(api, conn, *, client_id, idem_key, mutation, entity_type, record, matched_by):
    """Answer a create that matched a record the actor may read but not change.

    Nothing is written but the id mapping, as the web import answers
    `already_exists`: the device takes over the server's record.
    """
    client_entity_id = str(mutation.get("clientEntityId") or "").strip() or None
    api.store_client_entity_mapping(
        conn,
        client_id=client_id,
        client_entity_id=client_entity_id,
        entity_type=entity_type,
        entity_id=record["id"],
        idem_key=idem_key,
    )
    entity = (
        api.movie_entity(conn, record["id"])
        if entity_type == "movie"
        else api.single_container_sync_entity(conn, record["id"])
    )
    return {
        "clientMutationId": mutation["clientMutationId"],
        "status": "applied",
        "entityType": entity_type,
        "operation": "upsert",
        "entityId": record["id"],
        "clientEntityId": client_entity_id,
        "revision": api.current_revision(conn),
        "entity": entity or {},
        "created": False,
        "matchedBy": matched_by or "barcode",
        "recordClientId": record.get("client_id"),
    }


def _is_create(api, conn, client_id: str, mutation: dict[str, Any], entity_type: str) -> bool:
    if mutation.get("entityId"):
        return False
    client_entity_id = str(mutation.get("clientEntityId") or "").strip() or None
    return not (
        client_entity_id
        and api.client_entity_mapping(
            conn, client_id=client_id, entity_type=entity_type, client_entity_id=client_entity_id
        )
    )


class MovieUpsertGate:
    """Asked by `apply_movie_upsert` once it knows which row it would write."""

    def __init__(self, api, conn, actor, *, client_id, idem_key, mutation) -> None:
        require(
            can_add_movie(api, actor)
            or (token_may(actor, MOVIE_EDIT_PERMISSIONS) and _role_may(api, actor, MOVIE_EDIT_PERMISSIONS))
        )
        self.api, self.conn, self.actor = api, conn, actor
        self.client_id, self.idem_key, self.mutation = client_id, idem_key, mutation
        self.is_create = _is_create(api, conn, client_id, mutation, "movie")

    def visible(self, movie_id) -> bool:
        return sees_everything(self.api, self.actor) or self.api.actor_can_view_movie(
            self.conn, self.actor, movie_id
        )

    def check(self, existing: dict[str, Any] | None, matched_by: str | None) -> dict[str, Any] | None:
        """None lets the write go on; a result replaces it; otherwise refused."""
        api, conn, actor = self.api, self.conn, self.actor
        if existing is None:
            require(can_add_movie(api, actor), "You do not have permission to add movies")
            return None
        if can_edit_movie(api, conn, actor, existing):
            return None
        require(
            self.is_create
            and can_add_movie(api, actor)
            and existing.get("deleted_at") is None
            and can_view_movie_row(api, conn, actor, existing),
            "You do not have permission to change this movie",
        )
        return _adopted_result(
            api, conn, client_id=self.client_id, idem_key=self.idem_key, mutation=self.mutation,
            entity_type="movie", record=existing, matched_by=matched_by,
        )


class ContainerUpsertGate:
    """Asked by `apply_container_upsert` once it knows which row it would write."""

    def __init__(self, api, conn, actor, *, client_id, idem_key, mutation) -> None:
        require(
            can_add_movie(api, actor)
            or (token_may(actor, ("containers.edit",)) and _role_may(api, actor, ("containers.edit",)))
        )
        self.api, self.conn, self.actor = api, conn, actor
        self.client_id, self.idem_key, self.mutation = client_id, idem_key, mutation
        self.is_create = _is_create(api, conn, client_id, mutation, "container")

    def check(
        self, existing: dict[str, Any] | None, container_type: str | None, matched_by: str | None
    ) -> dict[str, Any] | None:
        api, conn, actor = self.api, self.conn, self.actor
        may_manage = token_may(actor, ("containers.edit",)) and _role_may(api, actor, ("containers.edit",))
        if existing is None:
            # The web import creates a box set for somebody who may add movies.
            require(
                may_manage or (container_type == "box_set" and can_add_movie(api, actor)),
                "You do not have permission to create containers",
            )
            return None
        if can_edit_container(api, conn, actor, existing["id"]):
            return None
        require(
            self.is_create
            and can_add_movie(api, actor)
            and api.actor_can_view_container(conn, actor, existing["id"]),
            "You do not have permission to change this container",
        )
        return _adopted_result(
            api, conn, client_id=self.client_id, idem_key=self.idem_key, mutation=self.mutation,
            entity_type="container", record=existing, matched_by=matched_by,
        )


def authorize_mutation(
    api, conn, actor, *, client_id: str, entity_type: str, operation: str, mutation: dict[str, Any]
) -> None:
    """Every mutation but the two upserts, which are gated inside their writer."""
    payload = mutation.get("payload") if isinstance(mutation.get("payload"), dict) else {}

    def resolve(kind: str, *names: str):
        raw = next((payload.get(name) for name in names if payload.get(name)), None)
        return api.resolve_sync_entity_id(conn, client_id=client_id, entity_type=kind, raw_value=raw)

    def mutation_target(kind: str):
        client_entity_id = str(mutation.get("clientEntityId") or "").strip() or None
        return api.parse_uuid(mutation.get("entityId"), "entityId") or api.client_entity_mapping(
            conn, client_id=client_id, entity_type=kind, client_entity_id=client_entity_id
        )

    if entity_type == "movie" and operation == "delete":
        require(token_may(actor, MOVIE_DELETE_PERMISSIONS) and _role_may(api, actor, MOVIE_DELETE_PERMISSIONS))
        entity_id = mutation_target("movie")
        movie = api.movie_entity(conn, entity_id) if entity_id else None
        if movie:
            require(can_delete_movie(api, conn, actor, movie), "You do not have permission to delete this movie")
    elif entity_type == "container" and operation == "delete":
        require(token_may(actor, ("containers.delete",)) and _role_may(api, actor, ("containers.delete",)))
        entity_id = mutation_target("container")
        if entity_id and api.container_entity(conn, entity_id):
            require(api.actor_can_view_container(conn, actor, entity_id))
    elif entity_type == "containerMovie" and operation in ("upsert", "delete"):
        container_id = resolve("container", "containerId", "container_id")
        movie_id = resolve("movie", "movieId", "movie_id")
        may_manage = token_may(actor, ("containers.edit",)) and _role_may(api, actor, ("containers.edit",))
        if may_manage:
            if container_id and api.container_entity(conn, container_id):
                require(api.actor_can_view_container(conn, actor, container_id))
            return
        # Filling a box set of one's own with films of one's own, as the web
        # import does when it adds a set.
        require(operation == "upsert" and can_add_movie(api, actor))
        container = api.container_entity(conn, container_id) if container_id else None
        movie = api.movie_entity(conn, movie_id) if movie_id else None
        require(
            bool(container and movie)
            and container.get("container_type") == "box_set"
            and _owns(actor, container)
            and _owns(actor, movie)
        )
    elif entity_type == "collectionItem" and operation in ("upsert", "delete"):
        require(
            token_may(actor, COLLECTION_ITEM_PERMISSIONS)
            and _role_may(api, actor, COLLECTION_ITEM_PERMISSIONS)
        )
        collection_id = resolve("container", "collectionId", "collection_id")
        if collection_id and api.container_entity(conn, collection_id):
            require(api.actor_can_view_container(conn, actor, collection_id))
    elif entity_type == "ownImage" and operation in ("update", "delete"):
        require(token_may(actor, ("collection.edit_all",)) and _role_may(api, actor, ("collection.edit_all",)))
        kind = str(payload.get("entityType") or payload.get("entity_type") or "").strip()
        if kind in ("movie", "container"):
            entity_id = resolve(kind, "entityId", "entity_id")
            if kind == "movie":
                movie = api.movie_entity(conn, entity_id) if entity_id else None
                if movie:
                    require(can_edit_movie(api, conn, actor, movie))
            elif entity_id and api.container_entity(conn, entity_id):
                require(api.actor_can_edit_visible_container(conn, actor, entity_id))
    elif entity_type == "movieCustomValue" and operation in ("upsert", "delete"):
        require(token_may(actor, ("collection.edit_all",)) and _role_may(api, actor, ("collection.edit_all",)))
        movie_id = api.parse_uuid(payload.get("movieId") or payload.get("movie_id"), "movieId")
        movie = api.movie_entity(conn, movie_id) if movie_id else None
        if movie:
            require(can_edit_movie(api, conn, actor, movie))
    elif entity_type == "containerCustomValue":
        # The writer checks the role and the container; this adds the token.
        require(token_may(actor, ("containers.edit", "collection.edit_all")))


def redact_tombstone(api, conn, actor, result: dict[str, Any]) -> None:
    """A deleted record the actor never saw is only named, not described."""
    entity = result.get("entity")
    if not entity or sees_everything(api, actor) or _owns(actor, entity):
        return
    if result.get("entityType") == "movie":
        visible = can_view_movie_row(api, conn, actor, entity)
    else:
        visible = api.actor_can_view_container(conn, actor, entity["id"])
    if not visible:
        result["entity"] = {"id": entity.get("id"), "deleted_at": entity.get("deleted_at")}


#: What a replayed answer keeps when its record may no longer be described: enough
#: for the device to settle its queue and its id mapping.
REPLAY_SAFE_KEYS = (
    "clientMutationId",
    "status",
    "entityType",
    "operation",
    "entityId",
    "clientEntityId",
    "revision",
)


def redact_replay(api, conn, actor, result: dict[str, Any], *, owner_id: Any) -> None:
    """Strip a stored answer unless this actor may still be told what is in it.

    `owner_id` is the account the answer was stored for; answers stored before
    that was recorded have none, and are judged on visibility alone.
    """
    same_account = owner_id is None or str(owner_id) == str((actor or {}).get("id"))
    if same_account and _may_replay(api, conn, actor, result):
        return
    for key in [key for key in result if key not in REPLAY_SAFE_KEYS]:
        del result[key]


def _may_replay(api, conn, actor, result: dict[str, Any]) -> bool:
    if sees_everything(api, actor):
        return True
    entity_id = api.parse_uuid(result.get("entityId"), "entityId")
    if not entity_id:
        return False
    entity_type = str(result.get("entityType") or "")
    # An own image answers with the movie or container it hangs on.
    if entity_type in ("movie", "movieCustomValue", "ownImage"):
        movie = api.movie_entity(conn, entity_id)
        if movie:
            return can_view_movie_row(api, conn, actor, movie)
        if entity_type != "ownImage":
            return False
    return api.actor_can_view_container(conn, actor, entity_id)


def republish_refused_delete(api, conn, actor, mutation: dict[str, Any]) -> None:
    """Send a record again after its delete was refused.

    A client may drop its copy whatever the answer says; the next delta then
    brings it back.
    """
    entity_type = mutation.get("entityType")
    if mutation.get("operation") != "delete" or entity_type not in ("movie", "container"):
        return
    entity_id = api.parse_uuid(mutation.get("entityId"), "entityId")
    if not entity_id:
        return
    if entity_type == "movie":
        movie = api.movie_entity(conn, entity_id)
        if not movie or movie.get("deleted_at") or not api.actor_can_view_movie(conn, actor, entity_id):
            return
        api.sync_change(
            conn,
            revision=api.next_revision(conn),
            entity_type="movie",
            entity_id=str(entity_id),
            operation="upsert",
            payload={"entity": movie},
        )
        return
    container = api.container_entity(conn, entity_id)
    if not container or container.get("deleted_at") or not api.actor_can_view_container(conn, actor, entity_id):
        return
    api.emit_container_change(conn, entity_id, operation="upsert")
    api.emit_container_membership_change(conn, entity_id)


# --------------------------------------------------------------------- reads


def visible_ids(api, conn, actor, table: str, ids: list[Any]) -> set[str]:
    """The ids among `ids` of live movies or containers the actor may see."""
    wanted = [str(item) for item in ids if item]
    if not wanted or not api.table_exists(conn, table):
        return set()
    if table == "movies":
        alias = "m"
        where, params = api.visible_movie_where_sql(conn, actor, alias)
    else:
        alias = "c"
        where, params = api.visible_container_where_sql(conn, actor, alias)
        where = f"{alias}.deleted_at IS NULL AND {where}"
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT {alias}.id FROM {table} {alias} WHERE {alias}.id = ANY(%s::uuid[]) AND {where}",
            (wanted, *params),
        )
        return {str(row["id"]) for row in cur.fetchall()}


def visible_owned_rows(api, conn, actor, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter own-image sets (`entityType`, `entityId`) to visible owners."""
    if sees_everything(api, actor):
        return rows

    def kind(row):
        return row.get("entityType") or row.get("entity_type")

    def owner(row):
        return row.get("entityId") or row.get("entity_id")

    movies = visible_ids(api, conn, actor, "movies", [owner(r) for r in rows if kind(r) == "movie"])
    containers = visible_ids(
        api, conn, actor, "containers", [owner(r) for r in rows if kind(r) == "container"]
    )
    return [
        row for row in rows
        if kind(row) not in ("movie", "container")
        or str(owner(row)) in (movies if kind(row) == "movie" else containers)
    ]


def scope_delta(api, conn, actor, changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The part of a delta page a restricted role may receive.

    A change about a record it may not see is left out, except that a deletion
    keeps its id, and a record it lost sight of is sent as a deletion.
    """
    if sees_everything(api, actor):
        return changes

    members: list[dict[str, Any]] = []
    for change in changes:
        if change["entity_type"] == "container_membership":
            members.extend((change.get("payload") or {}).get("members") or [])
    movies = visible_ids(
        api, conn, actor, "movies",
        [c["entity_id"] for c in changes if c["entity_type"] in MOVIE_CHANGE_TYPES]
        + [m.get("movie_id") for m in members],
    )
    containers = visible_ids(
        api, conn, actor, "containers",
        [c["entity_id"] for c in changes if c["entity_type"] in CONTAINER_CHANGE_TYPES]
        + [m.get("child_container_id") for m in members],
    )
    announced = {str(c["entity_id"]) for c in changes if c["entity_type"] == "container"}

    result: list[dict[str, Any]] = []
    for change in changes:
        entity_type = change["entity_type"]
        entity_id = str(change["entity_id"])
        payload = change.get("payload") or {}
        if entity_type in MOVIE_CHANGE_TYPES:
            visible = entity_id in movies
        elif entity_type in CONTAINER_CHANGE_TYPES:
            visible = entity_id in containers
        else:
            result.append(change)
            continue
        if change["operation"] == "delete":
            if entity_type in ("movie", "container"):
                change = {**change, "payload": {"id": entity_id, "entityId": entity_id}}
            result.append(change)
            continue
        if not visible:
            gone = {"operation": "delete", "payload": {"id": entity_id, "entityId": entity_id}}
            if entity_type in ("movie", "container") and payload.get(VISIBILITY_MARKER):
                result.append({**change, **gone})
            elif entity_type == "container_membership":
                # Losing its last visible member hides the container, and no
                # container change announces that either.
                result.append({**change, "entity_type": "container", **gone})
            continue
        if entity_type == "container_membership":
            # A container becomes visible through its first visible member,
            # and no container change announces that.
            if entity_id not in announced:
                entity = api.single_container_sync_entity(conn, change["entity_id"])
                if entity:
                    announced.add(entity_id)
                    result.append(
                        {**change, "entity_type": "container", "payload": {"id": entity_id, "entity": entity}}
                    )
            kept = [
                m for m in payload.get("members") or []
                if (str(m.get("movie_id")) in movies if m.get("movie_id")
                    else str(m.get("child_container_id")) in containers)
            ]
            change = {**change, "payload": {**payload, "members": kept}}
        result.append(change)
    return result


def publish_visibility_change(api, conn, movie_ids: list[Any]) -> None:
    """Send these films, and the containers holding them, to the delta again.

    Who may see a film follows media groups, which change no film. `scope_delta`
    turns each change into an upsert or a deletion for whoever pulls it.
    """
    if not movie_ids or not api.table_exists(conn, "sync_changes"):
        return

    def publish(entity_type: str, entity_id, payload: dict[str, Any]) -> None:
        api.sync_change(
            conn,
            revision=api.next_revision(conn),
            entity_type=entity_type,
            entity_id=str(entity_id),
            operation="upsert",
            payload={**payload, VISIBILITY_MARKER: True},
        )

    live: list[Any] = []
    for movie_id in movie_ids:
        entity = api.movie_entity(conn, movie_id)
        if entity and not entity.get("deleted_at"):
            live.append(movie_id)
            publish("movie", movie_id, {"entity": entity})
            _publish_film_sets(api, conn, movie_id)
    if not live or not api.table_exists(conn, "containers"):
        return
    container_ids: list[Any] = []
    with conn.cursor() as cur:
        # The containers holding a film, and the collections holding those.
        cur.execute(
            """
            WITH direct AS (
                SELECT container_id AS id FROM container_movies WHERE movie_id = ANY(%s::uuid[])
                UNION
                SELECT collection_id FROM collection_items
                WHERE item_type = 'movie' AND item_id = ANY(%s::uuid[])
            )
            SELECT c.id FROM containers c
            WHERE c.deleted_at IS NULL AND (
                c.id IN (SELECT id FROM direct)
                OR EXISTS (SELECT 1 FROM collection_items ci
                           WHERE ci.collection_id = c.id AND ci.item_type <> 'movie'
                             AND ci.item_id IN (SELECT id FROM direct))
            )
            """,
            (live, live),
        )
        container_ids = [row["id"] for row in cur.fetchall()]
    for container_id in container_ids:
        entity = api.single_container_sync_entity(conn, container_id)
        if entity:
            publish("container", container_id, {"id": str(container_id), "entity": entity})
            publish(
                "container_membership",
                container_id,
                {"containerId": str(container_id), "members": api.container_membership_snapshot(conn, container_id)},
            )


def has_restricted_users(api, conn) -> bool:
    """Whether anybody's role sees less than the whole library."""
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM users ORDER BY id")
        user_ids = [row["id"] for row in cur.fetchall()]
    return any("collection.view_all" not in api.next_user_permission_keys(conn, user_id) for user_id in user_ids)


def republish_visibility(api, conn, *, batch_size: int = 200) -> dict[str, Any]:
    """Once after an upgrade: send every live film and container to the delta again.

    Devices that synced before reads were scoped keep what their role may not
    see. `scope_delta` turns each of these changes into an upsert or a deletion
    for whoever pulls it. Skipped where every user sees everything.
    """
    if not api.table_exists(conn, "sync_changes") or not has_restricted_users(api, conn):
        return {"movies": 0, "containers": 0}

    def ids(table: str) -> list[Any]:
        with conn.cursor() as cur:
            cur.execute(f"SELECT id FROM {table} WHERE deleted_at IS NULL ORDER BY created_at, id")
            return [row["id"] for row in cur.fetchall()]

    def publish(entity_type: str, entity_id, payload: dict[str, Any]) -> None:
        api.sync_change(
            conn,
            revision=api.next_revision(conn),
            entity_type=entity_type,
            entity_id=str(entity_id),
            operation="upsert",
            payload={**payload, VISIBILITY_MARKER: True},
        )

    counts = {"movies": 0, "containers": 0}
    for position, movie_id in enumerate(ids("movies"), start=1):
        entity = api.movie_entity(conn, movie_id)
        if entity:
            publish("movie", movie_id, {"entity": entity})
            counts["movies"] += 1
        if position % batch_size == 0:
            conn.commit()
    for position, container_id in enumerate(ids("containers"), start=1):
        entity = api.single_container_sync_entity(conn, container_id)
        if entity:
            publish("container", container_id, {"id": str(container_id), "entity": entity})
            publish(
                "container_membership",
                container_id,
                {"containerId": str(container_id), "members": api.container_membership_snapshot(conn, container_id)},
            )
            counts["containers"] += 1
        if position % batch_size == 0:
            conn.commit()
    conn.commit()
    return counts


def _publish_film_sets(api, conn, movie_id) -> None:
    """The entities that travel beside a film and that gaining access must deliver."""
    api.emit_movie_identifiers_change(conn, movie_id)
    api.emit_movie_custom_values_change(conn, movie_id)
    api.emit_entity_scan_change(conn, "movie", movie_id)
    if api.table_exists(conn, "movie_credit_lookups"):
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM movie_credit_lookups WHERE movie_id=%s", (movie_id,))
            looked_up = cur.fetchone()
        if looked_up:
            try:  # pragma: no cover - package import for tests and local tooling
                from .next_movie_credits import emit_movie_credits_change
            except ImportError:  # pragma: no cover - supports gunicorn next_app:app
                from next_movie_credits import emit_movie_credits_change
            emit_movie_credits_change(conn, movie_id)


def group_movie_ids(api, conn, group_id) -> list[Any]:
    if not api.table_exists(conn, "media_group_movies"):
        return []
    with conn.cursor() as cur:
        cur.execute("SELECT movie_id FROM media_group_movies WHERE group_id=%s", (group_id,))
        return [row["movie_id"] for row in cur.fetchall()]
