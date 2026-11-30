import datetime as dt
import re
from collections.abc import Sequence
from typing import Any, Literal, get_args
from uuid import UUID

import pycountry
import regex
from sqlalchemy import exists, select, update
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.orm import selectinload

from cms_backend import logger
from cms_backend.context import Context
from cms_backend.db import count_from_stmt
from cms_backend.db import illustration as db_illustration
from cms_backend.db import title as db_title
from cms_backend.db.book_location import (
    clear_book_magnet_links,
    create_book_target_locations,
)
from cms_backend.db.exceptions import RecordDoesNotExistError
from cms_backend.db.flavour import get_title_flavour_or_none
from cms_backend.db.models import (
    Book,
    BookHistory,
    BookTransitionStatus,
    CollectionTitle,
    Title,
    ZimfarmNotification,
)
from cms_backend.db.rules import (
    apply_retention_rules,
    title_is_missing_mandatory_metadata,
)
from cms_backend.schemas.models import (
    ZIM_TITLE_NAME_REGEX,
    BadMetadata,
    BookIssue,
    BookUpdateSchema,
    EntryCountIssue,
    FileLocation,
    FlavourMismatch,
    InvalidLanguageCode,
    MetadataMismatch,
    RecipeMismatch,
    ZimcheckIssue,
)
from cms_backend.schemas.orms import (
    BookFullSchema,
    BookHistorySchema,
    BookLocationSchema,
    ListResult,
    ZimcheckSummarySchema,
)
from cms_backend.utils.datetime import getnow
from cms_backend.utils.filename import compute_target_filename
from cms_backend.utils.image import images_differ
from cms_backend.utils.requests import query_api
from cms_backend.utils.zim import (
    get_missing_keys,
    get_missing_metadata_keys,
    parse_zimcheck_result,
)

NOPIC_MEDIA_IGNORE_THRESHOLD = 1000

CountThresholdTier = tuple[int | None, float, float]
CountThresholdTiers = tuple[CountThresholdTier, ...]

# Allowed relative change by previous count, as
# (exclusive upper bound, allowed increase, allowed decrease).
# The last tier has no upper bound.
ARTICLE_COUNT_THRESHOLD_TIERS: CountThresholdTiers = (
    (1_000, 1.0, 0.5),
    (10_000, 0.5, 0.3),
    (50_000, 0.25, 0.15),
    (200_000, 0.15, 0.1),
    (None, 0.1, 0.05),
)
MEDIA_COUNT_THRESHOLD_TIERS: CountThresholdTiers = (
    (500, 1.0, 0.5),
    (5_000, 0.75, 0.4),
    (20_000, 0.5, 0.25),
    (100_000, 0.3, 0.2),
    (None, 0.2, 0.15),
)
ARTICLE_COUNT_MIN_ABSOLUTE_CHANGE = 50
MEDIA_COUNT_MIN_ABSOLUTE_CHANGE = 25


def _get_collection_count_threshold(
    collection_thresholds: Sequence[float | None],
) -> float | None:
    explicit_thresholds = [
        threshold for threshold in collection_thresholds if threshold is not None
    ]
    return min(explicit_thresholds) if explicit_thresholds else None


def _get_adaptive_count_threshold(
    previous_count: int, *, tiers: CountThresholdTiers, increase: bool
) -> float:
    """Return the adaptive default threshold for a count."""
    for upper_bound, increase_threshold, decrease_threshold in tiers:
        if upper_bound is None or previous_count < upper_bound:
            return increase_threshold if increase else decrease_threshold

    raise ValueError("No count threshold tier matched")


def get_book_or_none(
    session: OrmSession,
    book_id: UUID,
    *,
    accessible_collection_ids: Sequence[UUID] | None = None,
    accessible_title_ids: Sequence[UUID] | None = None,
    needs_file_operation: bool | None = None,
    needs_processing: bool | None = None,
    locations: list[str] | None = None,
    has_error: bool | None = None,
    not_in_transition: bool | None = None,
) -> Book | None:
    """Get a book by ID if possible else None

    Only returns books whose title belongs to at least one of the
    accessible_collection_ids or is one of the accessible_title_ids.
    """
    stmt = select(Book).where(
        # If a client provides an argument i.e it is not None,
        # we compare the corresponding model field against the argument,
        # otherwise, we compare the argument to its default which translates
        # to a SQL true i.e we don't filter based on this argument (a no-op).
        (Book.id == book_id),
        (Book.needs_file_operation.is_(needs_file_operation))
        | (needs_file_operation is None),
        (Book.needs_processing.is_(needs_processing)) | (needs_processing is None),
        (Book.has_error.is_(has_error)) | (has_error is None),
        (Book.location_kind.in_(locations or [])) | (locations is None),
        exists().where(
            CollectionTitle.title_id == Book.title_id,
            CollectionTitle.collection_id.in_(accessible_collection_ids or []),
        )
        | (accessible_collection_ids is None)
        | Book.title_id.in_(accessible_title_ids or []),
    )
    if not_in_transition is not None:
        stmt = stmt.where(
            Book.transition_status.is_(None)
            if not_in_transition
            else Book.transition_status.is_not(None)
        )
    return session.scalars(
        stmt.options(
            selectinload(Book.title).selectinload(Title.illustration),
            selectinload(Book.zimfarm_notification),
            selectinload(Book.locations),
            selectinload(Book.illustration),
        )
    ).one_or_none()


def get_book(
    session: OrmSession,
    book_id: UUID,
    *,
    accessible_collection_ids: Sequence[UUID] | None = None,
    accessible_title_ids: Sequence[UUID] | None = None,
    locations: list[str] | None = None,
    needs_file_operation: bool | None = None,
    needs_processing: bool | None = None,
    has_error: bool | None = None,
    not_in_transition: bool | None = None,
) -> Book:
    """Get a book by ID if possible else raise an exception"""
    if (
        book := get_book_or_none(
            session,
            book_id=book_id,
            accessible_collection_ids=accessible_collection_ids,
            accessible_title_ids=accessible_title_ids,
            locations=locations,
            needs_file_operation=needs_file_operation,
            needs_processing=needs_processing,
            has_error=has_error,
            not_in_transition=not_in_transition,
        )
    ) is None:
        raise RecordDoesNotExistError(
            f"Book with ID {book_id} does not exist or is not accessible to you"
        )
    return book


def create_book_full_schema(book: Book) -> BookFullSchema:
    # Separate current and target locations
    current_locations = [
        BookLocationSchema(
            warehouse_name=location.warehouse.name,
            path=str(location.path),
            filename=location.filename,
            status=location.status,
            is_backup=location.is_backup,
        )
        for location in book.locations
        if location.status == "current"
    ]

    target_locations = [
        BookLocationSchema(
            warehouse_name=location.warehouse.name,
            path=str(location.path),
            filename=location.filename,
            status=location.status,
            is_backup=location.is_backup,
        )
        for location in book.locations
        if location.status == "target"
    ]

    return BookFullSchema(
        id=book.id,
        title_id=book.title_id,
        title_name=book.title.name if book.title else None,
        needs_processing=book.needs_processing,
        has_error=book.has_error,
        needs_file_operation=book.needs_file_operation,
        location_kind=book.location_kind,
        transition_status=book.transition_status,
        transition_started_at=book.transition_started_at,
        created_at=book.created_at,
        name=book.name,
        date=book.date,
        deletion_date=book.deletion_date,
        flavour=book.flavour,
        issues=book.issues,
        article_count=book.article_count,
        media_count=book.media_count,
        size=book.size,
        zimcheck_result_url=book.zimcheck_result_url,
        zim_metadata=book.zim_metadata,
        events=book.events,
        current_locations=current_locations,
        target_locations=target_locations,
        title_archived=book.title.archived if book.title else False,
        has_backup=any(
            current_location.is_backup for current_location in current_locations
        ),
        zimcheck_s3_deleted=book.zimcheck_s3_deleted,
        zimcheck_summary=ZimcheckSummarySchema.model_validate(book.zimcheck_summary)
        if book.zimcheck_summary
        else None,
        offliner=book.zim_metadata.get("Scraper"),
        recipe_id=book.recipe_id,
        task_id=book.task_id,
    )


def create_book(
    session: OrmSession,
    *,
    book_id: UUID,
    author_id: UUID,
    article_count: int,
    media_count: int,
    size: int,
    zim_metadata: dict[str, Any],
    zimcheck_result_url: str,
    zimfarm_notification: ZimfarmNotification,
) -> Book:
    """Create a new book"""

    # Extract metadata fields (optional fields may not be present)
    name = zim_metadata.get("Name")
    date = zim_metadata.get("Date")
    flavour = zim_metadata.get("Flavour", "")

    # Illustrations are stored in their own table and referenced by digest.
    zim_metadata = db_illustration.extract_illustrations_from_metadata(
        session, zim_metadata
    )

    book = Book(
        id=book_id,
        created_at=getnow(),
        article_count=article_count,
        media_count=media_count,
        size=size,
        zim_metadata=zim_metadata,
        zimcheck_result_url=zimcheck_result_url,
        name=name,
        date=date,
        flavour=flavour,
        zimfarm_notification=zimfarm_notification,
        recipe_id=UUID(zimfarm_notification.content["recipe_id"])
        if zimfarm_notification.content.get("recipe_id")
        else None,
    )
    session.add(book)

    book.events.append(
        f"{getnow()}: created from Zimfarm notification {zimfarm_notification.id}"
    )

    session.flush()

    zimfarm_notification.events.append(
        f"{getnow()}: notification transformed into book"
    )

    create_book_history_entry(
        session, book, author_id, comment="Create initial history"
    )

    return book


def get_next_book_to_move_files_or_none(
    session: OrmSession,
) -> Book | None:
    return session.scalars(
        select(Book)
        .where(
            Book.needs_file_operation.is_(True),
            Book.has_error.is_(False),
            Book.location_kind.not_in(["to_delete", "deleted"]),
        )
        .order_by(Book.created_at)
        .limit(1)
    ).one_or_none()


def get_next_book_to_process_or_none(
    session: OrmSession,
) -> Book | None:
    """Get next book that needs processing (not errored)."""
    return session.scalars(
        select(Book)
        .where(Book.needs_processing.is_(True))
        .where(Book.has_error.is_(False))
        .order_by(Book.created_at)
        .limit(1)
    ).one_or_none()


def get_books_in_transition(session: OrmSession) -> list[Book]:
    """Get every book currently being moved to staging/production (not errored)."""
    return list(
        session.scalars(
            select(Book)
            .where(
                Book.transition_status.is_not(None),
                Book.has_error.is_(False),
            )
            .order_by(Book.transition_started_at)
        ).all()
    )


def start_book_transition(book: Book) -> None:
    """Mark a book as being moved to staging/production."""
    if book.transition_status is not None:
        return
    book.transition_status = BookTransitionStatus.MOVING_FILES
    book.transition_started_at = getnow()


def delete_book(
    session: OrmSession,
    *,
    book_id: UUID,
    force_delete: bool = False,
    deletion_delay: dt.timedelta = Context.book_deletion_delay,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Book:
    """Mark a book as deleted.

    - Only books in staging, prod or quarantine are eligible to be marked for deletion.
    - Setting force_delete makes the book deletion_date to be set to now instead of the
       env BOOK_DELETION_DELAY. This potentially makes the book unrecoverable.
    """
    now = getnow()
    book = get_book_or_none(
        session,
        book_id=book_id,
        accessible_collection_ids=accessible_collection_ids,
        needs_processing=False,
        needs_file_operation=False,
        locations=["staging", "prod", "quarantine"],
    )
    if book is None:
        raise RecordDoesNotExistError(
            f"Book {book_id} does not meet criteria to be marked as deleted or "
            "is not accessible to you."
        )

    deletion_date = now if force_delete else now + deletion_delay

    if book.location_kind in ("staging", "prod", "quarantine"):
        book.deletion_date = deletion_date
    else:  # should never get here because of filtering by locations
        raise ValueError(
            "Cannot determine how to delete book with location kind "
            f"'{book.location_kind}'"
        )
    book.location_kind = "to_delete"
    book.needs_file_operation = True
    book.transition_status = None
    book.transition_started_at = None
    book.events.append(
        f"{now}: marked for deletion, will be deleted after {deletion_date}"
    )
    session.add(book)
    session.flush()
    return book


def move_book(
    session: OrmSession,
    *,
    book_id: UUID,
    destination: Literal["staging", "prod"],
    author_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Book:
    """Move a book in staging/prod to prod/staging.

    Destination location must be different from current location.
    Book title must not be archived
    """
    book = get_book_or_none(
        session,
        book_id=book_id,
        accessible_collection_ids=accessible_collection_ids,
        needs_file_operation=False,
        needs_processing=False,
        locations=["staging", "prod"],
        has_error=False,
        not_in_transition=True,
    )

    if book is None:
        raise RecordDoesNotExistError(
            f"Book {book_id} does not meet criteria to be moved or is not "
            "accessible to you."
        )

    return move_book_to_destination(
        session, book=book, destination=destination, author_id=author_id
    )


def move_book_to_destination(
    session: OrmSession,
    *,
    book: Book,
    destination: Literal["staging", "prod"],
    author_id: UUID,
) -> Book:
    if not book.title:
        raise ValueError(f"Book {book.id} has no associated title.")

    if book.title and book.title.archived:
        raise ValueError(f"Book title {book.title_id} is currently archived")

    if book.location_kind == destination:
        raise ValueError("Book destination must be different from current location.")

    current_location = next(
        (loc for loc in book.locations if loc.status == "current"), None
    )
    if not current_location:
        raise ValueError(f"Book {book.id} has no current location")

    if destination == "prod" and book_has_flavour_mismatch(book):
        raise ValueError(
            f"Book flavour '{book.flavour}' is not in title expected flavours "
            f"{book.title.flavours}"
        )

    existing_filename = current_location.filename

    goes_to_staging = destination == "staging"
    target_locations = (
        [
            FileLocation(
                Context.staging_warehouse_id,
                Context.staging_base_path,
                existing_filename,
            )
        ]
        if goes_to_staging
        else [
            FileLocation(tc.collection.warehouse_id, tc.path, existing_filename)
            for tc in book.title.collections
        ]
    )

    create_book_target_locations(
        session=session,
        book=book,
        target_locations=target_locations,
    )
    clear_book_magnet_links(book)
    book.events.append(
        f"{getnow()}: Book scheduled to be moved from '{book.location_kind}' to "
        f"'{destination}'"
    )
    book.location_kind = "staging" if goes_to_staging else "prod"
    start_book_transition(book)
    session.add(book)
    session.flush()

    if not goes_to_staging:
        db_title.update_title_languages_from_book(
            session,
            book.title,
            book,
            Context.min_languages_for_title_sync,
            author_id=author_id,
        )
        apply_retention_rules(session, book.title)

    return book


def determine_current_location_kind(
    book: Book,
) -> Literal["prod", "staging", "quarantine", "backup"]:
    """Determine the location kind of a book based on its current locations."""
    current_locations = [loc for loc in book.locations if loc.status == "current"]
    if not current_locations:
        raise ValueError(f"Book {book.id} has no current location.")

    for loc in current_locations:
        if (
            loc.warehouse_id == Context.quarantine_warehouse_id
            and loc.path.is_relative_to(Context.quarantine_base_path)
        ):
            return "quarantine"

        if loc.warehouse_id == Context.staging_warehouse_id and loc.path.is_relative_to(
            Context.staging_base_path
        ):
            return "staging"

        if loc.warehouse_id == Context.backup_warehouse_id and loc.path.is_relative_to(
            Context.backup_base_path
        ):
            return "backup"

    return "prod"


def recover_book(
    session: OrmSession,
    book_id: UUID,
    *,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Book:
    """Recover a book marked for deletion."""
    now = getnow()
    book = get_book_or_none(
        session,
        book_id,
        accessible_collection_ids=accessible_collection_ids,
        needs_processing=False,
        locations=["to_delete", "deleted"],
    )

    if book is None:
        raise RecordDoesNotExistError(
            f"Book {book_id} is not eligible for recovery or is not accessible to you."
        )

    if book.title and book.title.archived:
        raise ValueError(f"Book title {book.title_id} is currently archived")

    if book.location_kind == "deleted" and book.needs_file_operation is False:
        return _recover_deleted_book(session, book)

    if book.location_kind == "to_delete" and book.needs_file_operation is False:
        raise RecordDoesNotExistError(
            f"Book {book_id} is not eligible for recovery or is not accessible to you."
        )

    if book.deletion_date and book.deletion_date <= now:
        raise RecordDoesNotExistError(
            f"Book {book_id} is not eligible for recovery or is not accessible to you."
        )

    location_kind = determine_current_location_kind(book)
    book.needs_processing = False
    book.events.append(
        f"{now}: Book restored from {book.location_kind} to {location_kind}"
    )
    book.location_kind = location_kind
    book.deletion_date = None
    book.needs_file_operation = False
    update_book_issues(session, book)
    session.add(book)
    session.flush()
    return book


MetadataKey = Literal[
    "Name",
    "Title",
    "Creator",
    "Publisher",
    "Description",
    "Language",
    "Illustration_48x48@1",
    "LongDescription",
    "License",
    "Relation",
    "Source",
]


def get_book_metadata(book: Book, key: MetadataKey) -> str | None:
    """Get the value of a metadata in book"""
    if key == "Name":
        return book.name
    if key.startswith("Illustration"):
        return book.illustration.data if book.illustration else None
    return book.zim_metadata.get(key)


def get_book_title_metadata(book: Book, key: MetadataKey) -> str | None:

    if book.title is None:
        raise ValueError("Book has no associated title.")

    title_metadata: dict[MetadataKey, str | None] = {
        "Name": book.title.name,
        "Title": book.title.title,
        "Creator": book.title.creator,
        "Publisher": book.title.publisher,
        "Description": book.title.description,
        "Language": book.title.language,
        "Illustration_48x48@1": (
            book.title.illustration.data if book.title.illustration else None
        ),
        "LongDescription": book.title.long_description,
        "License": book.title.license,
        "Relation": book.title.relation,
        "Source": book.title.source,
    }
    return title_metadata[key]


def get_differing_metadata_keys(book: Book) -> list[MetadataKey]:
    """Get the list of metadata keys that are different between book and it's title.

    Assumes book has mandatory metadata set.
    Assumes that the book name and title name already match, thus aren't checked.
    Language is omitted while the book is not in prod and its languages are
    pending synchronization; the change will be applied automatically on
    promotion. If the sync conditions are not met, Language is reported.
    """

    if book.title is None:
        raise ValueError("Book has no associated title.")

    ignore_language = (
        book.location_kind != "prod"
        and db_title.should_update_title_languages_from_book(
            book.title, book, Context.min_languages_for_title_sync
        )
    )

    keys: list[MetadataKey] = []
    for key in get_args(MetadataKey):
        if key == "Language" and ignore_language:
            continue
        book_value = get_book_metadata(book, key)
        title_value = get_book_title_metadata(book, key)
        if key == "Illustration_48x48@1":
            # If only one is None, then, no need for comparsion
            if bool(book_value is None) ^ bool(title_value is None):
                keys.append(key)
                continue

            if book_value and title_value and images_differ(book_value, title_value)[0]:
                keys.append(key)
        elif book_value != title_value:
            keys.append(key)
    return keys


def create_book_history_entry(
    session: OrmSession, book: Book, author_id: UUID, comment: str | None = None
) -> BookHistory:
    history_entry = BookHistory(
        name=book.name,
        comment=comment,
        flavour=book.flavour,
    )
    history_entry.book = book
    history_entry.author_id = author_id
    session.add(history_entry)
    return history_entry


def update_book(
    session: OrmSession,
    *,
    author_id: UUID,
    book_id: UUID,
    payload: BookUpdateSchema,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Book:
    book = get_book(
        session, book_id, accessible_collection_ids=accessible_collection_ids
    )
    if book.location_kind == "deleted":
        raise RecordDoesNotExistError(f"Book {book_id} is already deleted.")

    if book.title and book.title.archived:
        raise ValueError(f"Book title {book.title_id} is currently archived")

    # Return early if no update data
    update_data = payload.model_dump(
        exclude_unset=True, exclude={"comment"}, mode="json"
    )
    if not update_data:
        return book

    if payload.flavour and payload.flavour == book.flavour:
        return book

    book = session.scalars(
        update(Book).where(Book.id == book.id).values(**update_data).returning(Book)
    ).one()
    update_book_issues(session, book)

    create_book_history_entry(session, book, author_id, payload.comment)
    session.flush()
    return book


def create_book_history_schema(entry: BookHistory) -> BookHistorySchema:
    return BookHistorySchema(
        id=entry.id,
        created_at=entry.created_at,
        name=entry.name,
        flavour=entry.flavour,
        comment=entry.comment,
        author=entry.author.display_name,
    )


def get_book_history(
    session: OrmSession,
    *,
    book_id: UUID,
    skip: int,
    limit: int,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> ListResult[BookHistorySchema]:
    """Get a book's history"""
    book = get_book(
        session, book_id, accessible_collection_ids=accessible_collection_ids
    )
    stmt = (
        select(BookHistory)
        .where(BookHistory.book_id == book.id)
        .options(selectinload(BookHistory.author))
        .order_by(BookHistory.created_at.desc())
    )
    return ListResult[BookHistorySchema](
        nb_records=count_from_stmt(session, stmt),
        records=[
            create_book_history_schema(entry)
            for entry in session.scalars(stmt.offset(skip).limit(limit)).all()
        ],
    )


def get_book_history_entry_or_none(
    session: OrmSession,
    *,
    book_id: UUID,
    history_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> BookHistory | None:
    """Get a book's history entry or None if it does not exist"""
    book = get_book(
        session, book_id, accessible_collection_ids=accessible_collection_ids
    )
    return session.scalars(
        select(BookHistory).where(
            BookHistory.id == history_id, BookHistory.book_id == book.id
        )
    ).one_or_none()


def get_book_history_entry(
    session: OrmSession,
    *,
    book_id: UUID,
    history_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> BookHistory:
    """Get a book's history entry"""
    if history_entry := get_book_history_entry_or_none(
        session,
        book_id=book_id,
        history_id=history_id,
        accessible_collection_ids=accessible_collection_ids,
    ):
        return history_entry
    raise RecordDoesNotExistError(
        f"Book '{book_id}' does not have a history entry with id {history_id}"
    )


def revert_book(
    session: OrmSession,
    *,
    book_id: UUID,
    history_id: UUID,
    author_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
    comment: str | None = None,
) -> Book:
    """Revert the book configuration and settings to those defined in history_id"""
    entry = get_book_history_entry(
        session,
        book_id=book_id,
        history_id=history_id,
        accessible_collection_ids=accessible_collection_ids,
    )
    book = update_book(
        session,
        author_id=author_id,
        book_id=book_id,
        accessible_collection_ids=accessible_collection_ids,
        payload=BookUpdateSchema(
            comment=comment,
            flavour=entry.flavour,
        ),
    )

    return book


def get_book_metadata_issues(book: Book) -> list[BadMetadata]:
    issues: list[BadMetadata] = []
    name = book.zim_metadata["Name"]

    if not re.match(ZIM_TITLE_NAME_REGEX, name):
        issues.append(
            BadMetadata(
                message=f"book Name metadata ({name}) does not meet naming conventions"
            )
        )

    title = book.zim_metadata["Title"]
    title_length = len(regex.findall(r"\X", title))

    if title_length > Context.zim_title_max_length:
        issues.append(
            BadMetadata(
                message=(
                    f"book Title metadata ({title}) is {title_length} characters long, "
                    f"maximum length: {Context.zim_title_max_length}"
                )
            )
        )

    description = book.zim_metadata["Description"]
    description_length = len(regex.findall(r"\X", description))
    if description_length > Context.zim_description_max_length:
        issues.append(
            BadMetadata(
                message=(
                    f"book Description metadata ({description}) is "
                    f"{description_length} characters "
                    f"long, maximum length: {Context.zim_description_max_length}"
                )
            )
        )
    flavour = book.zim_metadata.get("Flavour")
    if flavour and not flavour.isalpha():
        issues.append(
            BadMetadata(
                message=(
                    f"book Flavour metadata ({flavour}) contains non-alphabetic "
                    "characters"
                )
            )
        )

    return issues


def get_book_article_count_issues(
    *, book: Book, previous_book: Book
) -> list[EntryCountIssue]:

    if book.article_count == previous_book.article_count:
        return []

    increase = book.article_count > previous_book.article_count
    collection_article_count_change_threshold = _get_collection_count_threshold(
        [
            (
                tc.collection.article_count_increase_threshold
                if increase
                else tc.collection.article_count_decrease_threshold
            )
            for tc in book.title.collections  # pyright: ignore[reportOptionalMemberAccess]
        ]
    )
    uses_adaptive_threshold = collection_article_count_change_threshold is None
    if collection_article_count_change_threshold is None:
        collection_article_count_change_threshold = _get_adaptive_count_threshold(
            previous_book.article_count,
            tiers=ARTICLE_COUNT_THRESHOLD_TIERS,
            increase=increase,
        )

    article_count_delta = abs(book.article_count - previous_book.article_count)
    if (
        uses_adaptive_threshold
        and article_count_delta <= ARTICLE_COUNT_MIN_ABSOLUTE_CHANGE
    ):
        return []

    if previous_book.article_count == 0:
        # At this point, previous book had an article count of zero whereas book
        # does not
        article_count_diff = 1.0
        exceeds_threshold = (
            True
            if uses_adaptive_threshold
            else article_count_diff > collection_article_count_change_threshold
        )
    else:
        article_count_diff = article_count_delta / previous_book.article_count
        exceeds_threshold = (
            article_count_diff > collection_article_count_change_threshold
        )

    if exceeds_threshold:
        return [
            EntryCountIssue(
                previous_book_id=previous_book.id,
                current_book_id=book.id,
                alert_threshold=collection_article_count_change_threshold,
                previous_book_count=previous_book.article_count,
                current_book_count=book.article_count,
                change_ratio=article_count_diff,
            )
        ]
    return []


def get_book_media_count_issues(
    *, book: Book, previous_book: Book
) -> list[EntryCountIssue]:

    if book.media_count == previous_book.media_count:
        return []

    if book.flavour == "nopic" and book.media_count < NOPIC_MEDIA_IGNORE_THRESHOLD:
        return []

    increase = book.media_count > previous_book.media_count
    collection_media_count_change_threshold = _get_collection_count_threshold(
        [
            (
                tc.collection.media_count_increase_threshold
                if increase
                else tc.collection.media_count_decrease_threshold
            )
            for tc in book.title.collections  # pyright: ignore[reportOptionalMemberAccess]
        ]
    )
    uses_adaptive_threshold = collection_media_count_change_threshold is None
    if collection_media_count_change_threshold is None:
        collection_media_count_change_threshold = _get_adaptive_count_threshold(
            previous_book.media_count,
            tiers=MEDIA_COUNT_THRESHOLD_TIERS,
            increase=increase,
        )

    media_count_delta = abs(book.media_count - previous_book.media_count)
    if uses_adaptive_threshold and media_count_delta <= MEDIA_COUNT_MIN_ABSOLUTE_CHANGE:
        return []

    if previous_book.media_count == 0:
        # At this point, previous book had a media count of zero whereas book does not
        media_count_diff = 1.0
        exceeds_threshold = (
            True
            if uses_adaptive_threshold
            else media_count_diff > collection_media_count_change_threshold
        )
    else:
        media_count_diff = media_count_delta / previous_book.media_count
        exceeds_threshold = media_count_diff > collection_media_count_change_threshold

    if exceeds_threshold:
        return [
            EntryCountIssue(
                previous_book_id=previous_book.id,
                current_book_id=book.id,
                alert_threshold=collection_media_count_change_threshold,
                previous_book_count=previous_book.media_count,
                current_book_count=book.media_count,
                change_ratio=media_count_diff,
            )
        ]
    return []


def get_book_unsupported_languages(book: Book) -> list[InvalidLanguageCode]:

    unknown_languages: list[InvalidLanguageCode] = []
    for language_code in book.zim_metadata["Language"].split(","):
        if pycountry.languages.get(alpha_3=language_code) is None:  # pyright: ignore[reportUnknownMemberType]
            unknown_languages.append(InvalidLanguageCode(code=language_code))
    return unknown_languages


def get_latest_prod_book(
    session: OrmSession,
    *,
    title_id: UUID | None,
    flavour: str,
    exclude_book_id: UUID | None = None,
) -> Book | None:
    """Get the latest prod book if any for the title+flavour combination."""
    stmt = (
        select(Book)
        .where(
            Book.location_kind == "prod",
            Book.title_id == title_id,
            Book.flavour == flavour,
        )
        .order_by(Book.created_at.desc())
    )
    if exclude_book_id is not None:
        stmt = stmt.where(Book.id != exclude_book_id)

    return session.scalars(stmt).first()


def get_latest_prod_book_or_current_book(session: OrmSession, current_book: Book):
    """Get the latest prod book or current one if unavailable"""
    return (
        get_latest_prod_book(
            session,
            title_id=current_book.title_id,
            flavour=current_book.flavour,
            exclude_book_id=current_book.id,
        )
        or current_book
    )


KnownIssues = (
    BookIssue[InvalidLanguageCode]
    | BookIssue[MetadataMismatch]
    | BookIssue[FlavourMismatch]
    | BookIssue[RecipeMismatch]
    | BookIssue[BadMetadata]
    | BookIssue[ZimcheckIssue]
    | BookIssue[EntryCountIssue]
)


def get_book_issues(
    session: OrmSession, book: Book, *, raise_exceptions: bool = False
) -> dict[str, KnownIssues]:
    """
    Compute book issues based on it's associated title

    Makes the same assumptions as the update_book_issues function
    """
    if book.title is None or book.title_id is None:
        raise ValueError("Book must have a title in order to compute issues")
    issues: dict[str, KnownIssues] = {}
    unknown_languages = get_book_unsupported_languages(book)
    if unknown_languages:
        issues["invalid language code"] = BookIssue[InvalidLanguageCode](
            issues=unknown_languages
        )

    different_metadata_keys = get_differing_metadata_keys(book)
    if different_metadata_keys:
        issues["metadata mismatch"] = BookIssue[MetadataMismatch](
            issues=[
                MetadataMismatch(
                    name=key,
                    book_value=get_book_metadata(book, key),
                    title_value=get_book_title_metadata(book, key),
                )
                for key in different_metadata_keys
            ]
        )

    if book_has_flavour_mismatch(book):
        title_flavours = [tf.flavour for tf in book.title.flavours]
        issues["flavour mismatch"] = BookIssue[FlavourMismatch](
            issues=[
                FlavourMismatch(
                    book_flavour=book.flavour, title_flavours=title_flavours
                )
            ]
        )

    if book.zimfarm_notification and book_has_recipe_issue(book):
        matching_flavour = next(
            (tf for tf in book.title.flavours if tf.flavour == book.flavour), None
        )
        if matching_flavour:
            issues["recipe issue"] = BookIssue[RecipeMismatch](
                issues=[
                    RecipeMismatch(
                        book_recipe_id=book.recipe_id,
                        flavour_recipe_id=matching_flavour.recipe_id,
                    )
                ]
            )
    metadata_issues = get_book_metadata_issues(book)
    if metadata_issues:
        issues["bad metadata"] = BookIssue[BadMetadata](issues=metadata_issues)

    previous_book = get_latest_prod_book_or_current_book(session, book)

    article_count_issues = get_book_article_count_issues(
        book=book, previous_book=previous_book
    )
    if article_count_issues:
        issues["article count"] = BookIssue[EntryCountIssue](
            issues=article_count_issues
        )

    media_count_issues = get_book_media_count_issues(
        book=book, previous_book=previous_book
    )
    if media_count_issues:
        issues["media count"] = BookIssue[EntryCountIssue](issues=media_count_issues)

    zimcheck_errors = get_zimcheck_errors(book, raise_exceptions=raise_exceptions)
    if zimcheck_errors:
        issues["zimcheck error"] = BookIssue[ZimcheckIssue](issues=zimcheck_errors)

    return issues


def can_compute_book_issues(book: Book) -> bool:
    """Deterimine if a book's issues can be computed.

    A book's issues cannot be computed if:
    - it has no associated title
    - it is missing mandatory metadata keys
    - it's associated title is missing mandatory metadata
    - it's location kind is to_delete or deleted
    """
    if (
        not book.title
        or get_missing_metadata_keys(book.zim_metadata)
        or title_is_missing_mandatory_metadata(book.title)
        or book.location_kind in ["deleted", "to_delete"]
    ):
        return False
    return True


def book_is_whitelisted_from_zimcheck(book: Book) -> bool:
    scraper = book.zim_metadata.get("Scraper", "")
    if Context.zimcheck_scrapers_whitelist_regex is not None and re.search(
        Context.zimcheck_scrapers_whitelist_regex, scraper
    ):
        return True
    return False


def update_book_issues(
    session: OrmSession,
    book: Book,
    *,
    update_events: bool = False,
    raise_exceptions: bool = False,
) -> dict[str, KnownIssues]:
    """
    Update book issues based on it's associated title and optionally update book events.

    Book's issues will be updated it it meets the requirements of the
    can_compute_book_issues function
    """

    if not can_compute_book_issues(book):
        return {}

    issues = get_book_issues(session, book, raise_exceptions=raise_exceptions)
    issue_keys = list(issues.keys())
    book.issues = issue_keys
    if update_events and book_is_whitelisted_from_zimcheck(book):
        book.events.append(f"{getnow()}: book is whitelisted for zimcheck quality")
    if update_events and issue_keys:
        book.events.append(
            f"{getnow()}: book has the following issues: {','.join(issue_keys)}"
        )

    session.add(book)
    session.flush()
    return issues


def get_zimcheck_errors(
    book: Book, *, raise_exceptions: bool = False
) -> list[ZimcheckIssue]:
    """Run checks for zimcheck quality if scraper is not whitelisted.

    If book is missing zimcheck summary, results will be downloaded from URL and set.
    """
    issues: list[ZimcheckIssue] = []
    # Determine whether we need to fetch zimcheck results or not
    missing_summary_keys = get_missing_keys(
        book.zimcheck_summary,
        "zimcheck_version",
        "status",
        "checks",
        "error_count",
        "warning_count",
        "retcode",
    )
    zimcheck_summary: ZimcheckSummarySchema
    if missing_summary_keys:
        if not book.zimcheck_result_url:
            issues.append(ZimcheckIssue(message="book has no zimcheck url"))
            return issues

        zimcheck_response = query_api(book.zimcheck_result_url)
        if zimcheck_response.success:
            zimcheck_summary = parse_zimcheck_result(zimcheck_response.json)
            book.zimcheck_summary = zimcheck_summary.model_dump(mode="json")
        else:
            issues.append(
                ZimcheckIssue(
                    message=(
                        f"unable to retrieve zimcheck results from "
                        f"{book.zimcheck_result_url}"
                    )
                )
            )
            message = (
                "Unable to retrieve zimcheck results from "
                f"{book.zimcheck_result_url}: {zimcheck_response.json}"
            )
            logger.debug(message)
            if raise_exceptions:
                raise ValueError(message)
            return issues
    else:
        zimcheck_summary = ZimcheckSummarySchema.model_validate(book.zimcheck_summary)

    if book_is_whitelisted_from_zimcheck(book):
        return []

    if zimcheck_summary.error_count is not None and zimcheck_summary.error_count > 0:
        issues.append(
            ZimcheckIssue(
                message=f"book has {zimcheck_summary.error_count} error(s) in zimcheck"
            )
        )
    return issues


def backup_book(
    session: OrmSession,
    *,
    book_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Book:
    """Create a backup of a book."""
    book = get_book_or_none(
        session,
        book_id=book_id,
        accessible_collection_ids=accessible_collection_ids,
        has_error=False,
        needs_processing=False,
        needs_file_operation=False,
        locations=["staging", "quarantine", "prod"],
        not_in_transition=True,
    )

    if book is None:
        raise RecordDoesNotExistError(
            f"Book {book_id} does not meet criteria to be backed up or is not "
            "accessible to you."
        )

    if book.title is None:
        raise ValueError("Book has no associated title.")

    if book.title.archived:
        raise ValueError(f"Book title {book.title_id} is currently archived")

    current_location = next(
        (loc for loc in book.locations if loc.status == "current"), None
    )

    if not current_location:
        raise ValueError(f"Book {book_id} has no current location")

    existing_backup = next(
        (loc for loc in book.locations if loc.status == "current" and loc.is_backup),
        None,
    )

    if existing_backup:
        raise ValueError("Book already has a backup.")

    target_locations = [
        FileLocation(loc.warehouse_id, loc.path, loc.filename)
        for loc in book.locations
        if loc.status == "current"
    ]
    target_locations.append(
        FileLocation(
            Context.backup_warehouse_id,
            Context.backup_base_path,
            current_location.filename,
            is_backup=True,
        )
    )
    create_book_target_locations(
        session=session,
        book=book,
        target_locations=target_locations,
    )
    book.events.append(
        f"{getnow()}: Book scheduled to be copied from '{book.location_kind}' to "
        f"'backup'"
    )

    session.add(book)
    session.flush()
    return book


def remove_book_backup(
    session: OrmSession,
    *,
    book_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Book:
    """Create a backup of a book."""
    book = get_book_or_none(
        session,
        book_id=book_id,
        accessible_collection_ids=accessible_collection_ids,
        has_error=False,
        needs_processing=False,
        needs_file_operation=False,
        locations=["staging", "quarantine", "prod", "deleted"],
        not_in_transition=True,
    )

    if book is None:
        raise RecordDoesNotExistError(
            f"Book {book_id} does not meet criteria for it's backup to be "
            "removed or is not accessible to you."
        )

    if book.title is None:
        raise ValueError("Book has no associated title.")

    if book.title.archived:
        raise ValueError(f"Book title {book.title_id} is currently archived")

    existing_backups = [
        loc for loc in book.locations if loc.status == "current" and loc.is_backup
    ]
    if not existing_backups:
        raise ValueError("Book does not have a backup.")

    target_locations = [
        FileLocation(loc.warehouse_id, loc.path, loc.filename)
        for loc in book.locations
        if loc.status == "current" and not loc.is_backup
    ]

    for backup in existing_backups:
        backup.is_backup = False
        session.add(backup)

    if book.location_kind == "deleted":
        # book has no target locations and only backups exist
        book.location_kind = "to_delete"
        book.needs_file_operation = True
        book.deletion_date = getnow()
        session.add(book)
        session.flush()
        return book

    create_book_target_locations(
        session=session,
        book=book,
        target_locations=target_locations,
    )

    book.events.append(f"{getnow()}: Book backup scheduled to be removed")
    session.add(book)
    session.flush()
    return book


def book_goes_to_staging(book: Book) -> bool:
    """Determine if a book goes to staging.

    Assumes book already has an associated title. A book goes to `prod` if:
    - manual review is disabled for the book title and its flavour, and
    - book has no issues
    """
    if not book.title:
        raise ValueError("Book must have a title.")

    if book.location_kind == "prod":
        return False

    has_temporary_manual_review = any(
        tf.flavour == book.flavour and tf.temporary_manual_review
        for tf in book.title.flavours
    )
    return (
        book.title.manual_review or has_temporary_manual_review or len(book.issues) != 0
    )


def process_book(
    session: OrmSession,
    book: Book,
    *,
    author_id: UUID,
    is_new: bool = False,
) -> Book:
    """Process a book as if it just arrived.

    - Makes the same assumptions as the update_book_issues function
    - Books with location kind in "to_delete" and "deleted" are skipped
    """
    if book.location_kind in ["to_delete", "deleted"]:
        logger.debug(
            f"Skipping action to process book {book.id} with location kind "
            f"{book.location_kind}"
        )
        return book

    if book.needs_processing or book.needs_file_operation:
        raise ValueError(
            f"Cannot process book {book.id} belonging to title "
            f"'{book.title.name}' because book either needs "  # pyright: ignore[reportOptionalMemberAccess]
            "processing or file operation."
        )

    if not book.filename:
        raise ValueError(f"Book {book.id} has no filename")

    current_location = next(
        (
            loc
            for loc in book.locations
            if loc.status == "current" and not loc.is_backup
        ),
        None,
    )
    if not current_location:
        logger.debug(
            f"Skipping action to process book {book.id} because it has no current "
            "location"
        )
        return book

    update_book_issues(session, book, update_events=is_new, raise_exceptions=is_new)
    goes_to_staging = book_goes_to_staging(book)
    book.location_kind = "staging" if goes_to_staging else "prod"
    target_locations = (
        [
            FileLocation(
                Context.staging_warehouse_id,
                Context.staging_base_path,
                book.filename,
            )
        ]
        if goes_to_staging
        else [
            FileLocation(tc.collection.warehouse_id, tc.path, book.filename)
            for tc in book.title.collections  # pyright: ignore[reportOptionalMemberAccess]
        ]
    )
    create_book_target_locations(
        session=session,
        book=book,
        target_locations=target_locations,
    )
    start_book_transition(book)
    if not goes_to_staging:
        db_title.update_title_languages_from_book(
            session,
            book.title,  # pyright: ignore[reportArgumentType]
            book,
            Context.min_languages_for_title_sync,
            author_id=author_id,
        )
    return book


def reprocess_book(
    session: OrmSession,
    *,
    book_id: UUID,
    author_id: UUID,
    accessible_collection_ids: Sequence[UUID] | None = None,
) -> Book:
    """Reprocess a book that errored while processing its notification."""
    book = get_book_or_none(
        session,
        book_id,
        accessible_collection_ids=accessible_collection_ids,
        locations=["quarantine"],
        has_error=True,
        needs_processing=False,
        needs_file_operation=False,
        not_in_transition=True,
    )
    if book is None:
        raise RecordDoesNotExistError(
            f"Book {book_id} is not eligible for reprocessing or "
            "is not accessible to you."
        )

    if book.title is None:
        raise ValueError("Book has no associated title.")

    notification = book.zimfarm_notification
    if notification is None:
        raise ValueError(
            f"Book {book_id} has no associated zimfarm notification "
            "and cannot be reprocessed"
        )

    if notification.status != "processed":
        raise ValueError(
            f"Book {book_id} cannot be reprocessed because its Zimfarm "
            f"notification (id={notification.id}) is in '{notification.status}' "
            "state."
        )

    title = book.title
    title.books.remove(book)
    book.has_error = False
    book.events.append(f"{getnow()}: reprocessing book")
    logger.info(f"Reprocessing quarantined book {book.id}")
    return add_book_to_title(session, book, title, author_id=author_id, is_new=True)


def _recover_deleted_book(session: OrmSession, book: Book) -> Book:
    """Helper function to recover a book that is deleted.

    This can only happen if the book has a backup.
    """
    if book.title is None:
        raise ValueError("Book has no associated title.")

    existing_backup = next(
        (loc for loc in book.locations if loc.status == "current" and loc.is_backup),
        None,
    )

    if not existing_backup:
        raise ValueError("Book does not have a backup.")

    target_filename = existing_backup.filename
    # update the book location so we can update book issues
    book.location_kind = "staging"
    update_book_issues(session, book)
    goes_to_staging = book_goes_to_staging(book)
    # reset book location based on issues and manual review settings
    book.location_kind = "staging" if goes_to_staging else "prod"
    book.deletion_date = None

    target_locations = (
        [
            FileLocation(
                Context.staging_warehouse_id,
                Context.staging_base_path,
                target_filename,
            )
        ]
        if goes_to_staging
        else [
            FileLocation(tc.collection.warehouse_id, tc.path, target_filename)
            for tc in book.title.collections
        ]
    )
    # move_files does not consider backup locations as sources as it removes excessive
    # current locations. so, we need to remove the backup property and recreate a new
    # backup in target. This duplication will be a no-op that will only update the
    # is_backup property of the existing backup.
    existing_backup.is_backup = False
    target_locations.append(
        FileLocation(
            existing_backup.warehouse_id,
            existing_backup.path,
            target_filename,
            is_backup=True,
        )
    )

    create_book_target_locations(
        session=session,
        book=book,
        target_locations=target_locations,
    )
    book.events.append(f"{getnow()}: Book restored from 'deleted'")
    session.add(book)
    session.flush()

    return book


def book_has_recipe_issue(book: Book) -> bool:
    """Check if book has recipe issues."""
    if book.title is None:
        raise ValueError("Book must be associated with a title.")

    matching_flavour = next(
        (tf for tf in book.title.flavours if tf.flavour == book.flavour), None
    )
    if matching_flavour is None:
        return False

    return matching_flavour.recipe_id != book.recipe_id


def book_has_flavour_mismatch(
    book: Book,
) -> bool:
    if book.title is None:
        raise ValueError("Book must be associated with a title.")

    title_flavours = [tf.flavour for tf in book.title.flavours]

    return book.flavour not in title_flavours


def add_book_to_title(
    session: OrmSession,
    book: Book,
    title: Title,
    *,
    author_id: UUID,
    is_new: bool = True,
) -> Book:
    try:
        # Retrieve name from book.name directly
        if not book.name:
            raise Exception("book name is missing or invalid")

        # Validate book.date is also present and valid
        if not book.date:
            raise Exception("book date is missing or invalid")

        title.books.append(book)
        book.events.append(f"{getnow()}: book added to title {title.id}")
        title.events.append(f"{getnow()}: book {book.id} added to title")

        # Compute target filename once for this book
        book.filename = compute_target_filename(
            session,
            name=title.name,
            flavour=book.flavour,
            date=book.date,
            book_id=book.id,
        )

        tf = get_title_flavour_or_none(session, title.id, book.flavour)
        if tf is not None:
            tf.last_book_added_at = getnow()

        process_book(session, book, author_id=author_id, is_new=is_new)
        if book.location_kind == "prod":
            apply_retention_rules(session, title)

    except Exception as exc:
        book.events.append(
            f"{getnow()}: error encountered while adding to title {title.id}\n{exc}"
        )
        title.events.append(
            f"{getnow()}: error encountered while adding book {book.id}\n{exc}"
        )
        book.has_error = True
        logger.exception(f"Failed to add book {book.id} to title {title.id}")
    return book
