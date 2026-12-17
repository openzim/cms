from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple, cast
from uuid import UUID

from psycopg.errors import UniqueViolation
from pydantic import AnyUrl
from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.orm import aliased, selectinload

from cms_backend import logger
from cms_backend.context import Context
from cms_backend.db import count_from_stmt
from cms_backend.db.exceptions import RecordAlreadyExistsError, RecordDoesNotExistError
from cms_backend.db.models import (
    Book,
    BookLocation,
    BookTransitionStatus,
    Collection,
    CollectionHistory,
    CollectionPermission,
    CollectionTitle,
    Illustration,
    Title,
    TitleFlavour,
)
from cms_backend.db.warehouse import get_warehouse
from cms_backend.schemas.models import CollectionUpdateSchema
from cms_backend.schemas.orms import (
    CollectionFullSchema,
    CollectionHistorySchema,
    CollectionLightSchema,
    ListResult,
)
from cms_backend.utils import is_valid_uuid


def get_collection_by_id_or_none(
    session: OrmSession,
    collection_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Collection | None:
    """Get a collection by ID if possible else None"""
    return session.scalars(
        select(Collection)
        .where(
            Collection.id == collection_id,
            (
                Collection.id.in_(accessible_collection_ids or [])
                | (accessible_collection_ids is None)
            ),
        )
        .options(selectinload(Collection.titles))
    ).one_or_none()


def get_collection_by_id(
    session: OrmSession,
    collection_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Collection:
    """Get a collection by ID if possible else raise an exception"""
    if (
        collection := get_collection_by_id_or_none(
            session,
            collection_id=collection_id,
            accessible_collection_ids=accessible_collection_ids,
        )
    ) is None:
        raise RecordDoesNotExistError(
            f"Collection with ID {collection_id} does not exist or is not "
            "accessible to you"
        )
    return collection


def get_collection_by_name_or_none(
    session: OrmSession,
    collection_name: str,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Collection | None:
    """Get a collection by name if possible else None"""
    return session.scalars(
        select(Collection)
        .where(
            Collection.name == collection_name,
            Collection.id.in_(accessible_collection_ids or [])
            | (accessible_collection_ids is None),
        )
        .options(selectinload(Collection.titles))
    ).one_or_none()


def get_collection_by_name(
    session: OrmSession,
    collection_name: str,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Collection:
    """Get a collection by name if possible else raise an exception"""
    if (
        collection := get_collection_by_name_or_none(
            session,
            collection_name=collection_name,
            accessible_collection_ids=accessible_collection_ids,
        )
    ) is None:
        raise RecordDoesNotExistError(
            f"Collection '{collection_name}' does not exist or is not accessible to you"
        )
    return collection


def get_collection_or_none(
    session: OrmSession,
    collection_identifier: str,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Collection | None:
    """Get a collection by it's name or ID if possible else None"""
    if is_valid_uuid(collection_identifier):
        collection = get_collection_by_id_or_none(
            session, UUID(collection_identifier), accessible_collection_ids
        )
    else:
        collection = get_collection_by_name_or_none(
            session, collection_identifier, accessible_collection_ids
        )
    return collection


def get_collection(
    session: OrmSession,
    collection_identifier: str,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Collection:
    collection = get_collection_or_none(
        session, collection_identifier, accessible_collection_ids
    )
    if collection is None:
        raise RecordDoesNotExistError(
            f"Collection '{collection_identifier}' does not exist or is not "
            "accessible to you"
        )
    return collection


class LibraryBookData(NamedTuple):
    """Tuple containing book alongside other data needed for library rendering."""

    book: Book
    title: Title
    download_base_url: str | None
    path: Path
    filename: str
    illustration_data: str | None = None
    illustration_hex_digest: str | None = None
    magnet_link: str | None = None
    md5_digest: str | None = None
    sha1_digest: str | None = None
    sha256_digest: str | None = None


def get_latest_books_for_collection(
    session: OrmSession,
    collection_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> list[LibraryBookData]:
    """
    Get the latest published book for each name+flavour combination in a collection.

    A collection contains many books, this function return only the most recently
     published book (by created_at) for each name+flavour combination.

    Args:
        session: ORM session
        collection_id: ID of the collection

    Returns:
        List of LibraryBookData objects, one per name+flavour combination
    """
    # Get all books in the library's warehouse paths that are published
    # and currently located there
    title_illustration = aliased(Illustration)
    book_illustration = aliased(Illustration)
    stmt = (
        select(
            Book,
            Title,
            Collection.download_base_url,
            BookLocation.path.label("subpath"),
            BookLocation.filename,
            BookLocation.magnet_link,
            BookLocation.md5_digest,
            BookLocation.sha1_digest,
            BookLocation.sha256_digest,
            func.coalesce(title_illustration.data, book_illustration.data).label(
                "illustration_data"
            ),
            func.coalesce(
                title_illustration.hex_digest, book_illustration.hex_digest
            ).label("illustration_hex_digest"),
        )
        .join(BookLocation)
        .join(Title, Book.title_id == Title.id)
        .join(CollectionTitle)
        .join(Collection)
        .outerjoin(
            title_illustration,
            title_illustration.hex_digest == Title.illustration_48x48_at_1_hex_digest,
        )
        .outerjoin(
            book_illustration,
            book_illustration.hex_digest
            == Book.zim_metadata["Illustration_48x48@1_hex_digest"].astext,
        )
        .where(
            and_(
                Book.location_kind == "prod",
                BookLocation.status == "current",
                BookLocation.warehouse_id == Collection.warehouse_id,
                ~and_(
                    BookLocation.warehouse_id == Context.staging_warehouse_id,
                    BookLocation.path == Context.staging_base_path,
                ),
                Book.needs_processing.is_(False),
                Book.has_error.is_(False),
                Book.needs_file_operation.is_(False),
                or_(
                    Book.transition_status.is_(None),
                    Book.transition_status
                    == BookTransitionStatus.CHECKING_LIBRARY.value,
                ),
                Collection.id == collection_id,
                Collection.id.in_(accessible_collection_ids or [])
                | (accessible_collection_ids is None),
                BookLocation.is_backup.is_(False),
                ~exists().where(
                    TitleFlavour.title_id == Book.title_id,
                    TitleFlavour.flavour == Book.flavour,
                    TitleFlavour.archived.is_(True),
                ),
            )
        )
        .order_by(Title.id, Book.flavour, Book.created_at.desc())
    )
    # Filter to keep only the latest book per name+flavour combination
    seen: set[tuple[UUID, str | None]] = set()
    latest_books: list[LibraryBookData] = []
    for row in session.execute(stmt).all():
        book = cast(Book, row.Book)
        title = cast(Title, row.Title)
        key = (title.id, book.flavour)
        if key not in seen:
            seen.add(key)
            latest_books.append(
                LibraryBookData(
                    book=book,
                    title=title,
                    path=row.subpath,
                    download_base_url=row.download_base_url,
                    filename=row.filename,
                    illustration_data=row.illustration_data,
                    illustration_hex_digest=row.illustration_hex_digest,
                    magnet_link=row.magnet_link,
                    md5_digest=row.md5_digest,
                    sha1_digest=row.sha1_digest,
                    sha256_digest=row.sha256_digest,
                )
            )

    return latest_books


def get_collections(
    session: OrmSession,
    *,
    skip: int,
    limit: int,
    name: str | None = None,
    is_private: bool | None = None,
    accessible_collection_ids: Sequence[UUID] | None = None,
    accessible_by: UUID | None = None,
) -> ListResult[CollectionLightSchema]:
    """Get the list of collections."""
    stmt = (
        select(
            Collection.id,
            Collection.name,
            Collection.is_private,
            Collection.retain_old_books,
            func.coalesce(
                func.array_agg(func.distinct(CollectionTitle.path)).filter(
                    CollectionTitle.path.is_not(None)
                ),
                [],
            ).label("paths"),
        )
        .where(
            Collection.id.in_(accessible_collection_ids or [])
            | (accessible_collection_ids is None),
            # If a client provides an argument i.e it is not None,
            # we compare the corresponding model field against the argument,
            # otherwise, we compare the argument to its default which translates
            # to a SQL true i.e we don't filter based on this argument (a no-op).
            (
                Collection.name.ilike(f"%{name if name is not None else ''}%")
                | (name is None)
            ),
            Collection.is_private.is_(bool(is_private)) | (is_private is None),
        )
        .outerjoin(CollectionTitle)
        .group_by(Collection.id)
        .order_by(Collection.name.desc())
    )
    if accessible_by is not None:
        stmt = stmt.join(
            CollectionPermission, CollectionPermission.collection_id == Collection.id
        ).where(CollectionPermission.account_id == accessible_by)

    return ListResult[CollectionLightSchema](
        nb_records=count_from_stmt(session, stmt),
        records=[
            CollectionLightSchema(
                id=collection_id,
                name=collection_name,
                is_private=is_private,
                retain_old_books=retain_old_books,
                paths=cast(list[Path], paths),
            )
            for (
                collection_id,
                collection_name,
                is_private,
                retain_old_books,
                paths,
            ) in session.execute(stmt.offset(skip).limit(limit)).all()
        ],
    )


def create_collection_full_schema(collection: Collection) -> CollectionFullSchema:
    return CollectionFullSchema(
        id=collection.id,
        warehouse=collection.warehouse.name,
        name=collection.name,
        download_base_url=collection.download_base_url,
        view_base_url=collection.view_base_url,
        article_count_increase_threshold=collection.article_count_increase_threshold,
        media_count_increase_threshold=collection.media_count_increase_threshold,
        article_count_decrease_threshold=collection.article_count_decrease_threshold,
        media_count_decrease_threshold=collection.media_count_decrease_threshold,
        is_private=collection.is_private,
        paths=[ct.path for ct in collection.titles],
        retain_old_books=collection.retain_old_books,
    )


def create_collection_history_entry(
    session: OrmSession,
    collection: Collection,
    author_id: UUID,
    comment: str | None = None,
) -> CollectionHistory:
    history_entry = CollectionHistory(
        name=collection.name,
        comment=comment,
        download_base_url=collection.download_base_url,
        view_base_url=collection.view_base_url,
        article_count_increase_threshold=collection.article_count_increase_threshold,
        media_count_increase_threshold=collection.media_count_increase_threshold,
        article_count_decrease_threshold=collection.article_count_decrease_threshold,
        media_count_decrease_threshold=collection.media_count_decrease_threshold,
        is_private=collection.is_private,
        retain_old_books=collection.retain_old_books,
    )
    history_entry.collection = collection
    history_entry.author_id = author_id
    session.add(history_entry)
    return history_entry


def create_collection(
    session: OrmSession,
    *,
    name: str,
    author_id: UUID,
    warehouse_name: str,
    is_private: bool,
    retain_old_books: bool,
    download_base_url: str | None = None,
    view_base_url: str | None = None,
    article_count_increase_threshold: float | None = None,
    media_count_increase_threshold: float | None = None,
    article_count_decrease_threshold: float | None = None,
    media_count_decrease_threshold: float | None = None,
) -> Collection:
    warehouse = get_warehouse(session, warehouse_name)
    collection = Collection(
        name=name,
        download_base_url=download_base_url,
        view_base_url=view_base_url,
        warehouse_id=warehouse.id,
        article_count_increase_threshold=article_count_increase_threshold,
        article_count_decrease_threshold=article_count_decrease_threshold,
        media_count_increase_threshold=media_count_increase_threshold,
        media_count_decrease_threshold=media_count_decrease_threshold,
        is_private=is_private,
        retain_old_books=retain_old_books,
    )
    session.add(collection)
    try:
        session.flush()
    except IntegrityError as exc:
        if isinstance(exc.orig, UniqueViolation):
            raise RecordAlreadyExistsError(
                f"Collection with name {name} already exists"
            ) from exc
        logger.exception("Unknown exception encountered while creating collection")
        raise

    create_collection_history_entry(
        session, collection, author_id, comment="Create initial history"
    )

    return collection


def update_collection(
    session: OrmSession,
    *,
    collection_id: str,
    author_id: UUID,
    request: CollectionUpdateSchema,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Collection:
    """Update a collection"""
    collection = get_collection(session, collection_id, accessible_collection_ids)

    values = request.model_dump(exclude_unset=True, exclude={"comment"}, mode="json")
    if not values:
        return collection

    try:
        collection = session.scalars(
            update(Collection)
            .values(**values)
            .where(Collection.id == collection.id)
            .returning(Collection)
        ).one()
    except IntegrityError as exc:
        if isinstance(exc.orig, UniqueViolation):
            raise RecordAlreadyExistsError(
                f"Collection with name {request.name} already exists"
            ) from exc
        logger.exception("Unknown exception encountered while creating collection")
        raise

    create_collection_history_entry(session, collection, author_id, request.comment)
    return collection


def create_collection_history_schema(
    entry: CollectionHistory,
) -> CollectionHistorySchema:
    return CollectionHistorySchema(
        id=entry.id,
        created_at=entry.created_at,
        comment=entry.comment,
        name=entry.name,
        download_base_url=entry.download_base_url,
        view_base_url=entry.view_base_url,
        author=entry.author.display_name,
        article_count_increase_threshold=entry.article_count_increase_threshold,
        article_count_decrease_threshold=entry.article_count_decrease_threshold,
        media_count_increase_threshold=entry.media_count_increase_threshold,
        media_count_decrease_threshold=entry.media_count_decrease_threshold,
        is_private=entry.is_private,
        retain_old_books=entry.retain_old_books,
    )


def get_collection_history(
    session: OrmSession,
    *,
    collection_id: str,
    skip: int,
    limit: int,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> ListResult[CollectionHistorySchema]:
    """Get a collection's history"""
    collection = get_collection(session, collection_id, accessible_collection_ids)
    stmt = (
        select(CollectionHistory)
        .where(CollectionHistory.collection_id == collection.id)
        .options(selectinload(CollectionHistory.author))
        .order_by(CollectionHistory.created_at.desc())
    )
    return ListResult[CollectionHistorySchema](
        nb_records=count_from_stmt(session, stmt),
        records=[
            create_collection_history_schema(entry)
            for entry in session.scalars(stmt.offset(skip).limit(limit)).all()
        ],
    )


def get_collection_history_entry_or_none(
    session: OrmSession,
    *,
    collection_id: str,
    history_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> CollectionHistory | None:
    """Get a collecton's history entry or None if it does not exist"""
    collection = get_collection(session, collection_id, accessible_collection_ids)
    return session.scalars(
        select(CollectionHistory).where(
            CollectionHistory.id == history_id,
            CollectionHistory.collection_id == collection.id,
        )
    ).one_or_none()


def get_collection_history_entry(
    session: OrmSession,
    *,
    collection_id: str,
    history_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> CollectionHistory:
    """Get a book's history entry"""
    if history_entry := get_collection_history_entry_or_none(
        session,
        collection_id=collection_id,
        history_id=history_id,
        accessible_collection_ids=accessible_collection_ids,
    ):
        return history_entry
    raise RecordDoesNotExistError(
        f"Collection '{collection_id}' does not have a history entry with id "
        f"{history_id}"
    )


def revert_collection(
    session: OrmSession,
    *,
    collection_id: str,
    history_id: UUID,
    author_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
    comment: str | None = None,
) -> Collection:
    """Revert the collection configuration to those defined in history_id"""
    entry = get_collection_history_entry(
        session,
        collection_id=collection_id,
        history_id=history_id,
        accessible_collection_ids=accessible_collection_ids,
    )
    collection = update_collection(
        session,
        author_id=author_id,
        collection_id=str(collection_id),
        accessible_collection_ids=accessible_collection_ids,
        request=CollectionUpdateSchema(
            name=entry.name,
            comment=comment,
            download_base_url=AnyUrl(entry.download_base_url)
            if entry.download_base_url
            else None,
            view_base_url=AnyUrl(entry.view_base_url) if entry.view_base_url else None,
            article_count_increase_threshold=entry.article_count_increase_threshold,
            article_count_decrease_threshold=entry.article_count_decrease_threshold,
            media_count_increase_threshold=entry.media_count_increase_threshold,
            media_count_decrease_threshold=entry.media_count_decrease_threshold,
        ),
    )

    return collection
