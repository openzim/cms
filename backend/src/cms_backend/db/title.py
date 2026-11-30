import datetime as dt
from collections.abc import Sequence
from pathlib import Path
from typing import Literal
from uuid import UUID

import pycountry
from psycopg.errors import UniqueViolation
from sqlalchemy import exists, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.orm import selectinload

from cms_backend import logger
from cms_backend.context import Context
from cms_backend.db import book as db_book
from cms_backend.db import count_from_stmt
from cms_backend.db import illustration as db_illustration
from cms_backend.db.book_location import (
    clear_book_magnet_links,
    create_book_target_locations,
)
from cms_backend.db.collection import get_collection_by_name
from cms_backend.db.event import create_title_modified_event
from cms_backend.db.exceptions import RecordAlreadyExistsError, RecordDoesNotExistError
from cms_backend.db.flavour import (
    create_title_flavour,
    create_title_flavour_schema,
    get_title_flavour_or_none,
)
from cms_backend.db.models import (
    Book,
    Collection,
    CollectionTitle,
    Title,
    TitleFlavour,
    TitleHistory,
)
from cms_backend.db.rules import apply_retention_rules
from cms_backend.schemas.models import (
    FileLocation,
    TitleCreateSchema,
    TitleUpdateSchema,
)
from cms_backend.schemas.orms import (
    BaseTitleCollectionSchema,
    BaseTitleFlavourSchema,
    BookLightSchema,
    ListResult,
    TitleCollectionSchema,
    TitleFullSchema,
    TitleHistorySchema,
    TitleLightSchema,
)
from cms_backend.utils import is_valid_uuid
from cms_backend.utils.datetime import getnow


def create_title_full_schema(title: Title) -> TitleFullSchema:
    """Create a full schema of a title."""
    return TitleFullSchema(
        id=title.id,
        name=title.name,
        manual_review=title.manual_review,
        temporary_manual_review=any(
            tf.temporary_manual_review for tf in title.flavours
        ),
        events=title.events,
        title=title.title,
        creator=title.creator,
        publisher=title.publisher,
        description=title.description,
        language=title.language,
        illustration_48x48_at_1_hex_digest=title.illustration_48x48_at_1_hex_digest,
        long_description=title.long_description,
        license=title.license,
        relation=title.relation,
        source=title.source,
        flavours=[create_title_flavour_schema(tf) for tf in title.flavours],
        books=[
            BookLightSchema(
                id=book.id,
                title_name=book.title.name,  # pyright: ignore[reportOptionalMemberAccess]
                title_id=book.title_id,
                needs_processing=book.needs_processing,
                has_error=book.has_error,
                needs_file_operation=book.needs_file_operation,
                location_kind=book.location_kind,
                transition_status=book.transition_status,
                transition_started_at=book.transition_started_at,
                created_at=book.created_at,
                deletion_date=book.deletion_date,
                name=book.name,
                date=book.date,
                flavour=book.flavour,
                issues=book.issues,
                offliner=book.zim_metadata.get("Scraper"),
            )
            for book in sorted(
                title.books,
                key=lambda book: (
                    (
                        dt.date.fromisoformat(book.date)
                        if book.date
                        else dt.datetime.fromtimestamp(0).date()
                    ),
                    book.created_at,
                ),
                reverse=True,
            )
        ],
        collections=[
            TitleCollectionSchema(
                collection_id=tc.collection_id,
                collection_name=tc.collection.name,
                path=str(tc.path),
            )
            for tc in title.collections
        ],
        archived=title.archived,
        popularity=title.popularity,
    )


def create_title_light_schema(title: Title) -> TitleLightSchema:
    """Create a light schema of a title."""
    return TitleLightSchema(
        id=title.id,
        name=title.name,
        manual_review=title.manual_review,
        temporary_manual_review=any(
            tf.temporary_manual_review for tf in title.flavours
        ),
        archived=title.archived,
        popularity=title.popularity,
        title=title.title,
        creator=title.creator,
        publisher=title.publisher,
        description=title.description,
        language=title.language,
        illustration_48x48_at_1_hex_digest=title.illustration_48x48_at_1_hex_digest,
        long_description=title.long_description,
        license=title.license,
        relation=title.relation,
        source=title.source,
    )


def get_title_by_id_or_none(
    session: OrmSession,
    *,
    title_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
    accessible_title_ids: Sequence[UUID] | None = None,
) -> Title | None:
    """Get a title by ID

    Only returns titles that belong to at least one of the accessible_collection_ids
    or that are one of the accessible_title_ids.
    """
    return session.scalars(
        select(Title)
        .options(
            selectinload(Title.books).selectinload(Book.illustration),
            selectinload(Title.collections),
            selectinload(Title.flavours),
            selectinload(Title.illustration),
        )
        .where(
            Title.id == title_id,
            exists().where(
                CollectionTitle.title_id == Title.id,
                CollectionTitle.collection_id.in_(accessible_collection_ids or []),
            )
            | (accessible_collection_ids is None)
            | Title.id.in_(accessible_title_ids or []),
        )
    ).one_or_none()


def get_title_by_id(
    session: OrmSession,
    *,
    title_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
    accessible_title_ids: Sequence[UUID] | None = None,
) -> Title:
    """Get a title by ID"""

    title = get_title_by_id_or_none(
        session,
        title_id=title_id,
        accessible_collection_ids=accessible_collection_ids,
        accessible_title_ids=accessible_title_ids,
    )
    if not title:
        raise RecordDoesNotExistError(f"Title with id {title_id} does not exist")
    return title


def get_title_by_name_or_none(
    session: OrmSession,
    *,
    name: str,
    accessible_collection_ids: Sequence[UUID] | None = None,
    accessible_title_ids: Sequence[UUID] | None = None,
) -> Title | None:
    """Get a title by name if possible else None

    Only returns titles that belong to at least one of the accessible_collection_ids
    or that are one of the accessible_title_ids.
    """

    return session.scalars(
        select(Title)
        .options(
            selectinload(Title.books).selectinload(Book.illustration),
            selectinload(Title.collections),
            selectinload(Title.flavours),
            selectinload(Title.illustration),
        )
        .where(
            Title.name == name,
            exists().where(
                CollectionTitle.title_id == Title.id,
                CollectionTitle.collection_id.in_(accessible_collection_ids or []),
            )
            | (accessible_collection_ids is None)
            | Title.id.in_(accessible_title_ids or []),
        )
    ).one_or_none()


def get_title_by_name(
    session: OrmSession,
    *,
    name: str,
    accessible_collection_ids: Sequence[UUID] | None = None,
    accessible_title_ids: Sequence[UUID] | None = None,
) -> Title:
    """Get a title or raise RecordDoesNotExistError if it doesn't exist."""
    if (
        title := get_title_by_name_or_none(
            session,
            name=name,
            accessible_collection_ids=accessible_collection_ids,
            accessible_title_ids=accessible_title_ids,
        )
    ) is None:
        raise RecordDoesNotExistError(
            f"Title with name '{name}' does not exist or is not acessible to you"
        )
    return title


def get_title_or_none(
    session: OrmSession,
    title_identifier: str,
    *,
    accessible_collection_ids: Sequence[UUID] | None = None,
    accessible_title_ids: Sequence[UUID] | None = None,
) -> Title | None:
    if is_valid_uuid(title_identifier):
        return get_title_by_id_or_none(
            session,
            title_id=UUID(title_identifier),
            accessible_collection_ids=accessible_collection_ids,
            accessible_title_ids=accessible_title_ids,
        )
    else:
        return get_title_by_name_or_none(
            session,
            name=title_identifier,
            accessible_collection_ids=accessible_collection_ids,
            accessible_title_ids=accessible_title_ids,
        )


def get_title(
    session: OrmSession,
    title_identifier: str,
    *,
    accessible_collection_ids: Sequence[UUID] | None = None,
    accessible_title_ids: Sequence[UUID] | None = None,
) -> Title:
    title = get_title_or_none(
        session,
        title_identifier,
        accessible_collection_ids=accessible_collection_ids,
        accessible_title_ids=accessible_title_ids,
    )
    if title is None:
        raise RecordDoesNotExistError(
            f"Title '{title_identifier}' does not exist or or is not accessible to you"
        )
    return title


def get_titles(
    session: OrmSession,
    *,
    accessible_collection_ids: Sequence[UUID] | None = None,
    accessible_title_ids: Sequence[UUID] | None = None,
    skip: int,
    limit: int,
    name: str | None = None,
    omit_names: list[str] | None = None,
    collection_name: str | None = None,
    archived: bool = False,
    is_rotten: bool | None = None,
    sort: Literal["popularity", "name"] = "popularity",
) -> ListResult[TitleLightSchema]:
    """Get a list of titles

    Only returns titles that belong to at least one of the accessible_collection_ids
    or that are one of the accessible_title_ids.
    """

    stmt = (
        select(
            Title.id.label("title_id"),
            Title.name.label("title_name"),
            Title.manual_review.label("title_manual_review"),
            exists()
            .where(
                TitleFlavour.title_id == Title.id,
                TitleFlavour.temporary_manual_review.is_(True),
            )
            .label("title_temporary_manual_review"),
            Title.archived.label("title_archived"),
            Title.title.label("title_title"),
            Title.creator.label("title_creator"),
            Title.publisher.label("title_publisher"),
            Title.description.label("title_description"),
            Title.language.label("title_language"),
            Title.illustration_48x48_at_1_hex_digest.label(
                "title_illustration_48x48_at_1_hex_digest"
            ),
            Title.long_description.label("title_long_description"),
            Title.license.label("title_license"),
            Title.relation.label("title_relation"),
            Title.source.label("title_source"),
            Title.popularity.label("title_popularity"),
        )
        .join(CollectionTitle, CollectionTitle.title_id == Title.id, isouter=True)
        .join(Collection, CollectionTitle.collection_id == Collection.id, isouter=True)
        .distinct()
        .where(
            # If a client provides an argument i.e it is not None,
            # we compare the corresponding model field against the argument,
            # otherwise, we compare the argument to its default which translates
            # to a SQL true i.e we don't filter based on this argument (a no-op).
            CollectionTitle.collection_id.in_(accessible_collection_ids or [])
            | (accessible_collection_ids is None)
            | Title.id.in_(accessible_title_ids or []),
            (
                Title.name.ilike(f"%{name if name is not None else ''}%")
                | (name is None)
            ),
            (Title.name.not_in(omit_names or []) | (omit_names is None)),
            (Title.archived.is_(archived)),
            (
                Collection.name.ilike(
                    f"%{collection_name if collection_name is not None else ''}%"
                )
                | (collection_name is None)
            ),
        )
    )

    if is_rotten is not None:
        rotten_titles_subquery = (
            select(Title.id)
            .join(TitleFlavour, TitleFlavour.title_id == Title.id)
            .where(
                TitleFlavour.last_book_added_at
                < (getnow() - Context.rotten_flavour_threshold)
            )
            .distinct()
        )
        if is_rotten:
            stmt = stmt.where(Title.id.in_(rotten_titles_subquery))
        else:
            stmt = stmt.where(Title.id.not_in(rotten_titles_subquery))

    if sort == "name":
        stmt = stmt.order_by(Title.name)
    else:
        stmt = stmt.order_by(Title.popularity.desc(), Title.name)

    return ListResult[TitleLightSchema](
        nb_records=count_from_stmt(session, stmt),
        records=[
            TitleLightSchema(
                id=title_id,
                name=title_name,
                manual_review=title_manual_review,
                temporary_manual_review=title_temporary_manual_review,
                archived=title_archived,
                popularity=title_popularity,
                title=title_title,
                creator=title_creator,
                publisher=title_publisher,
                description=title_description,
                language=title_language,
                illustration_48x48_at_1_hex_digest=(
                    title_illustration_48x48_at_1_hex_digest
                ),
                long_description=title_long_description,
                license=title_license,
                relation=title_relation,
                source=title_source,
            )
            for (
                title_id,
                title_name,
                title_manual_review,
                title_temporary_manual_review,
                title_archived,
                title_title,
                title_creator,
                title_publisher,
                title_description,
                title_language,
                title_illustration_48x48_at_1_hex_digest,
                title_long_description,
                title_license,
                title_relation,
                title_source,
                title_popularity,
            ) in session.execute(stmt.offset(skip).limit(limit)).all()
        ],
    )


def create_title(
    session: OrmSession,
    *,
    author_id: UUID,
    payload: TitleCreateSchema,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Title:
    """Create a new title"""

    title = Title(
        name=payload.name,
    )
    title.manual_review = payload.manual_review
    title.title = payload.title
    title.creator = payload.creator
    title.publisher = payload.publisher
    title.language = payload.language
    title.illustration_48x48_at_1_hex_digest = (
        db_illustration.create_illustration(
            session, data=payload.illustration_48x48_at_1
        ).hex_digest
        if payload.illustration_48x48_at_1 is not None
        else None
    )
    title.license = payload.license
    title.relation = payload.relation
    title.source = payload.source
    title.description = payload.description
    title.long_description = payload.long_description
    title.events.append(f"{getnow()}: title created")

    if payload.collection_titles:
        # Create the collection titles for the title
        for entry in payload.collection_titles:
            collection = get_collection_by_name(
                session,
                collection_name=entry.collection_name,
                accessible_collection_ids=accessible_collection_ids,
            )

            collection_title = CollectionTitle(path=Path(entry.path))
            collection_title.collection = collection
            collection_title.title = title

            session.add(collection_title)

    if payload.flavours:
        # Create the title flavours for the title
        for entry in payload.flavours:
            create_title_flavour(
                session,
                title,
                recipe_id=entry.recipe_id,
                flavour=entry.flavour,
            )

    create_title_history_entry(
        session, title, author_id, comment="Create initial history"
    )

    session.add(title)

    try:
        session.flush()
    except IntegrityError as exc:
        if isinstance(exc.orig, UniqueViolation):
            raise RecordAlreadyExistsError(
                f"Title with name {payload.name} already exists"
            ) from exc
        logger.exception("Unknown exception encountered while creating title")
        raise

    create_title_modified_event(
        session, action="created", title_name=title.name, title_id=title.id
    )

    return title


def create_title_history_entry(
    session: OrmSession, title: Title, author_id: UUID, comment: str | None = None
) -> TitleHistory:
    history_entry = TitleHistory(
        name=title.name,
        title=title.title,
        comment=comment,
        creator=title.creator,
        publisher=title.publisher,
        description=title.description,
        language=title.language,
        illustration_48x48_at_1_hex_digest=title.illustration_48x48_at_1_hex_digest,
        long_description=title.long_description,
        license=title.license,
        relation=title.relation,
        source=title.source,
        manual_review=title.manual_review,
        archived=title.archived,
        flavours=[
            {
                "flavour": tf.flavour,
                "recipe_id": str(tf.recipe_id) if tf.recipe_id else None,
                "archived": tf.archived,
                "temporary_manual_review": tf.temporary_manual_review,
            }
            for tf in title.flavours
        ],
        collection_titles=[
            {
                "collection_name": ct.collection.name,
                "path": str(ct.path),
            }
            for ct in title.collections
        ],
    )
    history_entry.title_ = title
    history_entry.author_id = author_id
    session.add(history_entry)
    return history_entry


def update_title(
    session: OrmSession,
    *,
    title_identifier: str,
    author_id: UUID,
    payload: TitleUpdateSchema,
    accessible_collection_ids: Sequence[UUID] | None = None,
    create_event: bool = True,
) -> Title:
    """Update a title's details

    When collection_titles changes:
    - A pure path rename (same set of collections, only the path differs) just
      updates the CollectionTitle row in place; already-prod books are left
      where they are and only pick up the new path next time they transition
      to prod.
    - Adding or removing a collection:
      - Finds all books associated with this title where location_kind == 'prod'
      - Updates their locations according to the new collection configuration
      - Sets the needs_file_operation flag to true for these books
    """
    title = get_title(
        session, title_identifier, accessible_collection_ids=accessible_collection_ids
    )

    # Return early if no update data
    if not payload.model_dump(exclude_unset=True, mode="json"):
        return title

    # Determine whether to permit update based on value of archived parameter
    if payload.archived is None and title.archived:
        raise RecordDoesNotExistError("Title is archived")

    if payload.archived is True and title.archived:
        raise RecordDoesNotExistError("Title is already archived.")

    if payload.archived is False and not title.archived:
        raise RecordDoesNotExistError("Title is not archived.")

    update_data = payload.model_dump(
        exclude_unset=True,
        exclude={"collection_titles", "comment", "flavours"},
        mode="json",
    )
    if "illustration_48x48_at_1" in update_data:
        illustration = update_data.pop("illustration_48x48_at_1")
        update_data["illustration_48x48_at_1_hex_digest"] = (
            db_illustration.create_illustration(session, data=illustration).hex_digest
            if illustration is not None
            else None
        )
    name_changed = payload.name is not None and payload.name != title.name

    if update_data:
        try:
            title = session.scalars(
                update(Title)
                .where(Title.id == title.id)
                .values(**update_data)
                .returning(Title)
            ).one()
        except IntegrityError as exc:
            raise RecordAlreadyExistsError(
                f"Title with name '{payload.name}' already exists"
            ) from exc

    # Create new title flavours and delete outdated ones
    existing_flavour_map = {tf.flavour: tf for tf in title.flavours}
    existing_flavours = set(existing_flavour_map.keys())
    if payload.flavours is not None:
        new_flavours = {tf.flavour for tf in payload.flavours}
        flavours_to_delete = existing_flavours - new_flavours
        flavours_to_create = new_flavours - existing_flavours
        retained_flavours = existing_flavours & new_flavours

        for flavour in flavours_to_delete:
            delete_title_flavour(
                session,
                title,
                flavour=flavour,
            )

        for tf in payload.flavours:
            if tf.flavour in flavours_to_create:
                create_title_flavour(session, title, tf.recipe_id, tf.flavour)
            elif tf.flavour in retained_flavours:
                existing_flavour_map[tf.flavour].recipe_id = tf.recipe_id

    # Determine how collection_titles changed: a pure path rename of a
    # collection the title already belongs to is handled separately from a
    # collection being added or removed.
    collection_titles_changed = False
    added_names: set[str] = set()
    removed_names: set[str] = set()

    if payload.collection_titles is not None:
        current_by_name: dict[str, Path] = {
            tc.collection.name: tc.path for tc in title.collections
        }
        new_by_name: dict[str, Path] = {
            entry.collection_name: Path(entry.path)
            for entry in payload.collection_titles
        }

        added_names = new_by_name.keys() - current_by_name.keys()
        removed_names = current_by_name.keys() - new_by_name.keys()
        renamed_names = {
            name
            for name in current_by_name.keys() & new_by_name.keys()
            if current_by_name[name] != new_by_name[name]
        }

        collection_titles_changed = bool(added_names or removed_names)

        # Pure path rename: update the row in place. Already-prod books keep
        # their current location; only books entering prod afterwards use
        # the new path.
        if renamed_names:
            for tc in title.collections:
                if tc.collection.name in renamed_names:
                    tc.path = new_by_name[tc.collection.name]

    if collection_titles_changed and payload.collection_titles is not None:
        # Remove collections no longer associated with the title
        for tc in list(title.collections):
            if tc.collection.name in removed_names:
                session.delete(tc)
                title.collections.remove(tc)

        session.flush()

        # Add newly associated collections
        for entry in payload.collection_titles:
            if entry.collection_name in added_names:
                collection = get_collection_by_name(
                    session,
                    collection_name=entry.collection_name,
                    accessible_collection_ids=accessible_collection_ids,
                )

                collection_title = CollectionTitle(path=Path(entry.path))
                collection_title.collection = collection
                collection_title.title = title

                session.add(collection_title)

        # Collections were added or removed: update book locations for
        # prod books so they reflect the new set of collections.
        prod_books = [book for book in title.books if book.location_kind == "prod"]
        for book in prod_books:
            # Since book is already in prod, it should have at least one
            # current location
            if not book.locations:
                raise ValueError(
                    f"Book {book.id} has location_kind='prod' but no locations"
                )

            current_location = next(
                (loc for loc in book.locations if loc.status == "current"),
                None,
            )
            if not current_location:
                raise ValueError(
                    f"Book {book.id} has location_kind='prod' but no current location"
                )

            # Build new target locations based on updated collection_titles
            target_locations = [
                FileLocation(
                    tc.collection.warehouse_id, tc.path, current_location.filename
                )
                for tc in title.collections
            ]

            for loc in list(book.locations):
                if loc.status == "target":
                    session.delete(loc)

            # Collection paths changed, so existing magnet links no longer match
            # the locations the files will be served from.
            clear_book_magnet_links(book)
            create_book_target_locations(
                session=session,
                book=book,
                target_locations=target_locations,
            )
            db_book.start_book_transition(book)

            book.events.append(
                f"{getnow()}: locations updated due to title collection change"
            )

    for book in title.books:
        db_book.update_book_issues(session, book)

    if name_changed and create_event:
        create_title_modified_event(
            session, action="updated", title_name=title.name, title_id=title.id
        )

    create_title_history_entry(session, title, author_id, payload.comment)

    return get_title_by_id(
        session,
        title_id=title.id,
        accessible_collection_ids=accessible_collection_ids,
    )


def get_known_languages(language: str | None) -> list[str]:
    languages: list[str] = []
    if not language:
        return languages
    for lang_code in language.split(","):
        if (
            lang_code not in languages and pycountry.languages.get(alpha_3=lang_code)  # pyright: ignore[reportUnknownMemberType]
        ):
            languages.append(lang_code)
    return languages


def should_update_title_languages_from_book(
    title: Title, book: Book, min_language_count: int
) -> bool:
    """Whether the title languages should be updated from the book.

    This is the case when:
    - the set of known languages is identical in book and title metadata
      (only their order differs), or
    - both book and title metadata have at least `min_language_count` known
      languages.
    """
    book_languages = set(get_known_languages(book.zim_metadata.get("Language")))
    title_languages = set(get_known_languages(title.language))

    if book_languages and title_languages and book_languages == title_languages:
        return True

    return (
        len(book_languages) >= min_language_count
        and len(title_languages) >= min_language_count
    )


def update_title_languages_from_book(
    session: OrmSession,
    title: Title,
    book: Book,
    min_language_count: int,
    *,
    author_id: UUID,
) -> Title:
    """Update the title language from book when:
    - set of languages is identical in book and title metadata (only order changed)
    - number of languages is min_language_count or more in book and title metadata.
    """
    if not should_update_title_languages_from_book(title, book, min_language_count):
        return title

    language = ",".join(get_known_languages(book.zim_metadata.get("Language")))
    if title.language == language:
        return title

    return update_title(
        session,
        title_identifier=title.name,
        payload=TitleUpdateSchema(
            language=language,
            comment=f"Languages updated from book {book.id}",
        ),
        author_id=author_id,
    )


def archive_title(
    session: OrmSession,
    title_identifier: str,
    author_id: UUID,
    *,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Title:
    """Mark a title as archived.

    All books belonging to the title are marked for deletion immediately
    """
    title = update_title(
        session,
        author_id=author_id,
        title_identifier=title_identifier,
        accessible_collection_ids=accessible_collection_ids,
        payload=TitleUpdateSchema(archived=True),
    )

    logger.info(f"marking books belonging to title {title.id} for deletion.")

    nb_deleted = 0
    for book in title.books:
        with session.begin_nested():
            try:
                db_book.delete_book(
                    session,
                    book_id=book.id,
                    accessible_collection_ids=accessible_collection_ids,
                )
            except Exception:
                logger.exception(f"error while deleting book {book.id}")
            else:
                nb_deleted += 1

    if nb_deleted:
        title.events.append(f"{getnow()}: marked books in title for deletion.")

    session.add(title)
    session.flush()

    return title


def archive_titles(
    session: OrmSession,
    *,
    author_id: UUID,
    title_names: list[str],
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> None:
    """Archive a list of titles"""
    for title_name in title_names:
        archive_title(
            session,
            title_name,
            author_id,
            accessible_collection_ids=accessible_collection_ids,
        )


def restore_title(
    session: OrmSession,
    title_identifier: str,
    author_id: UUID,
    *,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Title:
    """Remove a title from the archive status.

    Restores books belonging to title that have not been deleted.
    """

    title = update_title(
        session,
        author_id=author_id,
        title_identifier=title_identifier,
        accessible_collection_ids=accessible_collection_ids,
        payload=TitleUpdateSchema(archived=False),
    )
    now = getnow()
    logger.info(
        f"recovering books belonging to title {title.id} that have been marked for "
        "deletion."
    )
    nb_recovered = 0
    for book in title.books:
        with session.begin_nested():
            try:
                db_book.recover_book(
                    session,
                    book.id,
                    accessible_collection_ids=accessible_collection_ids,
                )
            except Exception:
                logger.exception(f"error while restoring title book {book.id}")
            else:
                nb_recovered += 1

    if nb_recovered:
        title.events.append(f"{now}: recovered books in title for deletion.")

    session.add(title)
    session.flush()

    return title


def restore_titles(
    session: OrmSession,
    *,
    title_names: list[str],
    author_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> None:
    """Restore a list of archived titles"""
    for title_name in title_names:
        restore_title(
            session,
            title_name,
            author_id,
            accessible_collection_ids=accessible_collection_ids,
        )


def create_title_history_schema(entry: TitleHistory) -> TitleHistorySchema:
    return TitleHistorySchema(
        id=entry.id,
        created_at=entry.created_at,
        archived=entry.archived,
        name=entry.name,
        manual_review=entry.manual_review,
        temporary_manual_review=any(
            tf.get("temporary_manual_review", False) for tf in entry.flavours
        ),
        author=entry.author.display_name,
        title=entry.title,
        creator=entry.creator,
        publisher=entry.publisher,
        description=entry.description,
        language=entry.language,
        illustration_48x48_at_1_hex_digest=entry.illustration_48x48_at_1_hex_digest,
        long_description=entry.long_description,
        license=entry.license,
        relation=entry.relation,
        source=entry.source,
        flavours=[
            BaseTitleFlavourSchema(
                flavour=tf["flavour"],
                recipe_id=UUID(tf["recipe_id"]) if tf.get("recipe_id") else None,
                archived=tf.get("archived", False),
                temporary_manual_review=tf.get("temporary_manual_review", False),
            )
            for tf in entry.flavours
        ],
        comment=entry.comment,
        collections=[
            BaseTitleCollectionSchema(
                collection_name=collection["collection_name"], path=collection["path"]
            )
            for collection in entry.collection_titles
        ],
    )


def get_title_history(
    session: OrmSession,
    *,
    title_identifier: str,
    skip: int,
    limit: int,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> ListResult[TitleHistorySchema]:
    """Get a title's history"""
    title = get_title(
        session, title_identifier, accessible_collection_ids=accessible_collection_ids
    )
    stmt = (
        select(TitleHistory)
        .where(TitleHistory.title_id == title.id)
        .options(selectinload(TitleHistory.author))
        .order_by(TitleHistory.created_at.desc())
    )
    return ListResult[TitleHistorySchema](
        nb_records=count_from_stmt(session, stmt),
        records=[
            create_title_history_schema(entry)
            for entry in session.scalars(stmt.offset(skip).limit(limit)).all()
        ],
    )


def get_title_history_entry_or_none(
    session: OrmSession,
    *,
    title_identifier: str,
    history_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> TitleHistory | None:
    """Get a title's history entry or None if it does not exist"""
    title = get_title(
        session, title_identifier, accessible_collection_ids=accessible_collection_ids
    )
    return session.scalars(
        select(TitleHistory).where(
            TitleHistory.id == history_id, TitleHistory.title_id == title.id
        )
    ).one_or_none()


def get_title_history_entry(
    session: OrmSession,
    *,
    title_identifier: str,
    history_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> TitleHistory:
    """Get a title's history entry"""
    if history_entry := get_title_history_entry_or_none(
        session,
        title_identifier=title_identifier,
        history_id=history_id,
        accessible_collection_ids=accessible_collection_ids,
    ):
        return history_entry
    raise RecordDoesNotExistError(
        f"Title '{title_identifier}' does not have a history entry with id {history_id}"
    )


def revert_title(
    session: OrmSession,
    *,
    title_identifier: str,
    history_id: UUID,
    author_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
    comment: str | None = None,
) -> Title:
    """Revert the title configuration and settings to those defined in history_id"""
    entry = get_title_history_entry(
        session,
        title_identifier=title_identifier,
        history_id=history_id,
        accessible_collection_ids=accessible_collection_ids,
    )
    title = update_title(
        session,
        title_identifier=title_identifier,
        author_id=author_id,
        accessible_collection_ids=accessible_collection_ids,
        payload=TitleUpdateSchema(
            comment=comment,
            name=entry.name,
            manual_review=entry.manual_review,
            collection_titles=[
                BaseTitleCollectionSchema(
                    collection_name=collection["collection_name"],
                    path=collection["path"],
                )
                for collection in entry.collection_titles
            ],
            long_description=entry.long_description,
            license=entry.license,
            relation=entry.relation,
            source=entry.source,
            title=entry.title,
            creator=entry.creator,
            description=entry.description,
            publisher=entry.publisher,
            language=entry.language,
            illustration_48x48_at_1=(
                db_illustration.get_illustration(
                    session, entry.illustration_48x48_at_1_hex_digest
                ).data
                if entry.illustration_48x48_at_1_hex_digest
                else None
            ),
        ),
    )
    return title


def merge_titles(
    session: OrmSession,
    target_title_name: str,
    source_title_names: list[str],
    *,
    author_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> None:
    """
    Merge list of titles in sources to the target title.

    - Books belonging to the source titles are associated with the target title.
    - The source titles are deleted along with their collection titles
    - Books are re-processed as if they are new
    """
    if not source_title_names:
        raise ValueError("No sources to merge from")

    if target_title_name in source_title_names:
        raise ValueError("Target title must not be in the list of sources")

    source_titles = [
        get_title_by_name(
            session,
            name=source_title_name,
            accessible_collection_ids=accessible_collection_ids,
        )
        for source_title_name in source_title_names
    ]
    target_title = get_title_by_name(
        session,
        name=target_title_name,
        accessible_collection_ids=accessible_collection_ids,
    )
    source_books = [book for title in source_titles for book in title.books]
    # Attach all the books to the new title
    for source_book in source_books:
        source_book.title = target_title
        session.add(source_book)

    for source_title in source_titles:
        for collection_title in source_title.collections:
            session.delete(collection_title)
        session.delete(source_title)

    for source_book in source_books:
        db_book.process_book(session, source_book, author_id=author_id)

    apply_retention_rules(session, target_title)


def delete_title_flavour(
    session: OrmSession,
    title: Title,
    flavour: str,
    *,
    accessible_collection_ids: Sequence[UUID] | None = None,
):
    """Delete a title flavour and mark associated books for deletion.

    Only books that are in staging, prod or quarantine and do not have any pending
    operations are eligible for deletion.
    """
    tf = get_title_flavour_or_none(
        session,
        title_id=title.id,
        flavour=flavour,
        accessible_collection_ids=accessible_collection_ids,
    )
    if tf is None:
        raise RecordDoesNotExistError(
            f"Title flavour '{flavour}' for title {title.id} does not exist"
        )
    book_ids_to_delete = session.scalars(
        select(Book.id).where(
            Book.needs_file_operation.is_(False),
            Book.needs_processing.is_(False),
            Book.location_kind.in_(["staging", "prod", "quarantine"]),
            Book.title_id == tf.title_id,
            Book.flavour == tf.flavour,
        )
    ).all()
    for book_id in book_ids_to_delete:
        db_book.delete_book(
            session,
            book_id=book_id,
            accessible_collection_ids=accessible_collection_ids,
        )
    title.flavours.remove(tf)
    session.delete(tf)
    session.flush()
