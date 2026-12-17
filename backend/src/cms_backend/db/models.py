# # ruff: noqa: RUF012
import typing
from datetime import date, datetime
from enum import StrEnum
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    false,
    func,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import ARRAY, INET, JSONB
from sqlalchemy.ext.mutable import MutableDict, MutableList
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    MappedAsDataclass,
    mapped_column,
    relationship,
)
from sqlalchemy.sql.schema import MetaData
from sqlalchemy.types import TypeDecorator

from cms_backend.utils.datetime import getnow


class PathType(TypeDecorator[Path]):
    """A SQLAlchemy TypeDecorator that converts between Python Path objects
    and strings."""

    impl = String
    cache_ok = True

    @typing.override
    def process_bind_param(self, value: Path | None, dialect: Any) -> str | None:
        """Convert Path to string for storage in the database."""
        if value is not None:
            return str(value)
        return value

    @typing.override
    def process_result_value(self, value: str | None, dialect: Any) -> Path | None:
        """Convert string back to Path when retrieving from the database."""
        if value is not None:
            return Path(value)
        return value


class Base(MappedAsDataclass, DeclarativeBase):
    # This map details the specific transformation of types between Python and
    # PostgreSQL. This is only needed for the case where a specific PostgreSQL
    # type has to be used or when we want to ensure a specific setting (like the
    # timezone below)
    type_annotation_map = {  # pyright: ignore[reportUnknownVariableType]
        dict[str, Any]: MutableDict.as_mutable(
            JSONB
        ),  # transform Python Dict[str, Any] into PostgreSQL JSONB
        list[dict[str, Any]]: MutableList.as_mutable(JSONB),
        list[tuple[str, Any]]: MutableList.as_mutable(JSONB),
        datetime: DateTime(
            timezone=False
        ),  # transform Python datetime into PostgreSQL Datetime without timezone
        date: Date,  # transform Python date into PostgreSQL Date
        list[str]: MutableList.as_mutable(
            ARRAY(item_type=String)
        ),  # transform Python List[str] into PostgreSQL Array of strings
        list[int | None]: MutableList.as_mutable(
            ARRAY(item_type=Integer)
        ),  # transform Python List[int | None] into PostgreSQL Array of integers
        IPv4Address: INET,  # transform Python IPV4Address into PostgreSQL INET
        Path: PathType,
    }

    # This metadata specifies some naming conventions that will be used by
    # alembic to generate constraints names (indexes, unique constraints, ...)
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(column_0_label)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    pass


class Illustration(Base):
    __tablename__ = "illustration"
    # Hexadecimal digest of the raw illustration data, computed with xxh3_64.
    hex_digest: Mapped[str] = mapped_column(primary_key=True)
    # Base64 encoded illustration data.
    data: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(
        default_factory=getnow, server_default=func.now()
    )


class ZimfarmNotification(Base):
    __tablename__ = "zimfarm_notification"
    id: Mapped[UUID] = mapped_column(primary_key=True)
    task_id: Mapped[UUID] = mapped_column(primary_key=True)
    received_at: Mapped[datetime]
    content: Mapped[dict[str, Any]]
    status: Mapped[str] = mapped_column(default="pending", server_default="pending")
    events: Mapped[list[str]] = mapped_column(init=False, default_factory=list)

    book_id: Mapped[UUID | None] = mapped_column(ForeignKey("book.id"), init=False)
    book: Mapped[Book | None] = relationship(
        init=False, back_populates="zimfarm_notification"
    )


Index(
    "idx_zimfarm_notification_status_pending",
    ZimfarmNotification.status,
    postgresql_where=text("status = 'pending'"),
)

Index(
    "idx_zimfarm_notification_status_bad_notification",
    ZimfarmNotification.status,
    postgresql_where=text("status = 'bad_notification'"),
)


class BookTransitionStatus(StrEnum):
    """Progress of a book being moved to staging or production."""

    MOVING_FILES = "moving_files"
    CHECKING_MIRRORS = "checking_mirrors"
    CHECKING_LIBRARY = "checking_library"


class AppBuildPhase(StrEnum):
    """Progress of an application build towards an app store."""

    REQUESTED = "requested"
    CHECKS = "checks"
    MERGE = "merge"
    RELEASE = "release"
    BUILDING = "building"
    UPLOADED = "uploaded"


class Book(Base):
    __tablename__ = "book"
    id: Mapped[UUID] = mapped_column(primary_key=True)
    created_at: Mapped[datetime]
    article_count: Mapped[int] = mapped_column(BigInteger)
    media_count: Mapped[int] = mapped_column(BigInteger)
    size: Mapped[int] = mapped_column(BigInteger)
    zim_metadata: Mapped[dict[str, Any]]
    name: Mapped[str | None]
    date: Mapped[str | None]
    flavour: Mapped[str]
    zimcheck_result_url: Mapped[str | None]
    filename: Mapped[str | None] = mapped_column(init=False, default=None)
    needs_processing: Mapped[bool] = mapped_column(
        init=False, default=False, server_default="false"
    )
    has_error: Mapped[bool] = mapped_column(
        init=False, default=False, server_default="false"
    )
    needs_file_operation: Mapped[bool] = mapped_column(
        init=False, default=False, server_default="false"
    )
    location_kind: Mapped[str] = mapped_column(
        init=False, default="quarantine", server_default="quarantine"
    )
    # Progress of an ongoing move to staging/production.
    # None when the book is not in transition.
    transition_status: Mapped[str | None] = mapped_column(init=False, default=None)
    transition_started_at: Mapped[datetime | None] = mapped_column(
        init=False, default=None
    )
    # ideally, these issues should not prevent a book from being acted upon
    issues: Mapped[list[str]] = mapped_column(
        default_factory=list, server_default="{}", init=False
    )
    deletion_date: Mapped[datetime | None] = mapped_column(default=None, init=False)
    events: Mapped[list[str]] = mapped_column(init=False, default_factory=list)

    title_id: Mapped[UUID | None] = mapped_column(ForeignKey("title.id"), init=False)
    title: Mapped[Title | None] = relationship(init=False, foreign_keys=[title_id])
    illustration: Mapped[Illustration | None] = relationship(
        init=False,
        viewonly=True,
        primaryjoin=(
            "Illustration.hex_digest == "
            "foreign(Book.zim_metadata['Illustration_48x48@1_hex_digest'].astext)"
        ),
    )

    zimfarm_notification: Mapped[ZimfarmNotification | None] = relationship(
        back_populates="book"
    )
    recipe_id: Mapped[UUID | None] = mapped_column(default=None)
    task_id: Mapped[UUID | None] = mapped_column(default=None)

    zimcheck_summary: Mapped[dict[str, Any]] = mapped_column(
        default_factory=dict, server_default="{}"
    )

    zimcheck_s3_deleted: Mapped[bool] = mapped_column(
        default=False, server_default=false()
    )

    updated_at: Mapped[datetime] = mapped_column(
        default_factory=getnow, onupdate=getnow, server_default=func.now()
    )

    locations: Mapped[list[BookLocation]] = relationship(
        back_populates="book",
        cascade="all, delete-orphan",
        init=False,
    )
    history_entries: Mapped[list[BookHistory]] = relationship(
        back_populates="book",
        cascade="all, delete",
        passive_deletes=True,
        init=False,
        default_factory=list,
        # return the history entries in descending order of created_at
        order_by="BookHistory.created_at.desc()",
    )


class BookHistory(Base):
    __tablename__ = "book_history"
    id: Mapped[UUID] = mapped_column(
        init=False, primary_key=True, server_default=text("uuid_generate_v4()")
    )
    book_id: Mapped[UUID] = mapped_column(
        ForeignKey("book.id", ondelete="CASCADE"), init=False
    )
    author_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"), init=False)
    comment: Mapped[str | None]
    name: Mapped[str | None]
    flavour: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(
        default_factory=getnow, server_default=func.now()
    )
    book: Mapped[Book] = relationship(back_populates="history_entries", init=False)
    author: Mapped[Account] = relationship(init=False)


Index(
    "idx_book_needs_processing",
    Book.needs_processing,
    postgresql_where=text("needs_processing = TRUE"),
)

Index(
    "idx_book_has_error",
    Book.has_error,
    postgresql_where=text("has_error = TRUE"),
)

Index(
    "idx_book_needs_file_operation",
    Book.needs_file_operation,
    postgresql_where=text("needs_file_operation = TRUE"),
)

Index(
    "idx_book_zimcheck_s3_deleted",
    Book.zimcheck_s3_deleted,
    postgresql_where=text("zimcheck_s3_deleted = FALSE"),
)

Index(
    "idx_book_location_kind_quarantine",
    Book.location_kind,
    postgresql_where=text("location_kind = 'quarantine'"),
)

Index(
    "idx_book_location_kind_staging",
    Book.location_kind,
    postgresql_where=text("location_kind = 'staging'"),
)

Index(
    "idx_book_transition_status",
    Book.transition_status,
    postgresql_where=text("transition_status IS NOT NULL"),
)


class Title(Base):
    __tablename__ = "title"
    id: Mapped[UUID] = mapped_column(
        init=False, primary_key=True, server_default=text("uuid_generate_v4()")
    )
    name: Mapped[str] = mapped_column(unique=True, index=True)
    title: Mapped[str | None] = mapped_column(default=None)
    creator: Mapped[str | None] = mapped_column(default=None)
    publisher: Mapped[str | None] = mapped_column(default=None)
    description: Mapped[str | None] = mapped_column(default=None)
    language: Mapped[str | None] = mapped_column(default=None)
    illustration_48x48_at_1_hex_digest: Mapped[str | None] = mapped_column(
        ForeignKey("illustration.hex_digest"), default=None
    )
    long_description: Mapped[str | None] = mapped_column(default=None)
    license: Mapped[str | None] = mapped_column(default=None)
    relation: Mapped[str | None] = mapped_column(default=None)
    source: Mapped[str | None] = mapped_column(default=None)
    illustration: Mapped[Illustration | None] = relationship(init=False)

    manual_review: Mapped[bool] = mapped_column(
        init=False, index=True, default=True, server_default=true()
    )
    events: Mapped[list[str]] = mapped_column(init=False, default_factory=list)
    archived: Mapped[bool] = mapped_column(default=False, server_default=false())
    popularity: Mapped[int] = mapped_column(init=False, default=1, server_default="1")

    books: Mapped[list[Book]] = relationship(
        back_populates="title",
        cascade="save-update, merge, refresh-expire",
        init=False,
        foreign_keys=[Book.title_id],
    )

    collections: Mapped[list[CollectionTitle]] = relationship(
        back_populates="title",
        cascade="all, delete-orphan",
        init=False,
    )

    history_entries: Mapped[list[TitleHistory]] = relationship(
        back_populates="title_",
        cascade="all, delete",
        passive_deletes=True,
        init=False,
        default_factory=list,
        # return the history entries in descending order of created_at
        order_by="TitleHistory.created_at.desc()",
    )
    flavours: Mapped[list[TitleFlavour]] = relationship(
        back_populates="title",
        cascade="all, delete",
        passive_deletes=True,
        default_factory=list,
    )
    uploads: Mapped[list[TitleUpload]] = relationship(
        back_populates="title", init=False, default_factory=list
    )


class TitleFlavour(Base):
    __tablename__ = "title_flavour"
    title_id: Mapped[UUID] = mapped_column(
        ForeignKey("title.id", ondelete="CASCADE"), init=False, primary_key=True
    )
    flavour: Mapped[str] = mapped_column(primary_key=True)
    recipe_id: Mapped[UUID | None]
    last_book_added_at: Mapped[datetime | None] = mapped_column(
        default=None, server_default=func.now()
    )
    archived: Mapped[bool] = mapped_column(default=False, server_default=false())
    temporary_manual_review: Mapped[bool] = mapped_column(
        default=False, server_default=false()
    )
    title: Mapped[Title] = relationship(back_populates="flavours", init=False)
    applications: Mapped[list[Application]] = relationship(
        back_populates="title_flavour",
        cascade="all, delete-orphan",
        passive_deletes=True,
        default_factory=list,
    )


class Application(Base):
    """Per-store application configuration for a title flavour."""

    __tablename__ = "application"

    id: Mapped[UUID] = mapped_column(
        init=False, primary_key=True, server_default=text("uuid_generate_v4()")
    )
    title_id: Mapped[UUID]
    flavour: Mapped[str]
    store: Mapped[str]
    name: Mapped[str]
    enabled: Mapped[bool] = mapped_column(default=False, server_default=false())
    title_flavour: Mapped[TitleFlavour] = relationship(
        back_populates="applications", init=False
    )
    history_entries: Mapped[list[ApplicationHistory]] = relationship(
        back_populates="application",
        cascade="all, delete",
        passive_deletes=True,
        init=False,
        default_factory=list,
        # return the history entries in descending order of created_at
        order_by="ApplicationHistory.created_at.desc()",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["title_id", "flavour"],
            ["title_flavour.title_id", "title_flavour.flavour"],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "title_id",
            "flavour",
            "store",
            name="uq_application_title_id_flavour_store",
        ),
        UniqueConstraint("name", "store", name="uq_application_name_store"),
    )


class ApplicationHistory(Base):
    __tablename__ = "application_history"

    id: Mapped[UUID] = mapped_column(
        init=False, primary_key=True, server_default=text("uuid_generate_v4()")
    )
    application_id: Mapped[UUID] = mapped_column(
        ForeignKey("application.id", ondelete="CASCADE"), init=False
    )
    title_id: Mapped[UUID] = mapped_column(init=False)
    flavour: Mapped[str] = mapped_column(init=False)
    store: Mapped[str]
    author_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"), init=False)
    comment: Mapped[str | None]
    name: Mapped[str]
    enabled: Mapped[bool] = mapped_column(default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(
        default_factory=getnow, server_default=func.now()
    )
    application: Mapped[Application] = relationship(
        back_populates="history_entries", init=False
    )
    author: Mapped[Account] = relationship(init=False)


class ApplicationBuild(Base):
    """A build of a title flavour to an app store."""

    __tablename__ = "application_build"

    id: Mapped[UUID] = mapped_column(
        init=False, primary_key=True, server_default=text("uuid_generate_v4()")
    )
    application_id: Mapped[UUID] = mapped_column(
        ForeignKey("application.id", ondelete="CASCADE"), index=True
    )
    title_id: Mapped[UUID]
    flavour: Mapped[str]
    store: Mapped[str]
    content_version: Mapped[str]
    app_name: Mapped[str]
    zim_filename: Mapped[str]
    repository: Mapped[str]
    workflow: Mapped[str]
    branch: Mapped[str]
    tag: Mapped[str | None] = mapped_column(default=None)
    commit_sha: Mapped[str | None] = mapped_column(default=None)
    merge_commit_sha: Mapped[str | None] = mapped_column(default=None)
    pr_number: Mapped[int | None] = mapped_column(BigInteger, default=None)
    pr_url: Mapped[str | None] = mapped_column(default=None)
    status: Mapped[str] = mapped_column(default="pending", server_default="pending")
    phase: Mapped[str | None] = mapped_column(default=None)
    phase_started_at: Mapped[datetime | None] = mapped_column(default=None)
    release_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    release_url: Mapped[str | None] = mapped_column(default=None)
    run_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    run_url: Mapped[str | None] = mapped_column(default=None)
    error: Mapped[str | None] = mapped_column(default=None)
    events: Mapped[list[str]] = mapped_column(init=False, default_factory=list)
    application: Mapped[Application] = relationship(init=False)
    requested_by_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("account.id", ondelete="SET NULL"), default=None
    )
    requested_by: Mapped[Account | None] = relationship(
        init=False, foreign_keys=[requested_by_id]
    )
    cancelled_by_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("account.id", ondelete="SET NULL"), default=None
    )
    cancelled_by: Mapped[Account | None] = relationship(
        init=False, foreign_keys=[cancelled_by_id]
    )
    created_at: Mapped[datetime] = mapped_column(
        default_factory=getnow, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        default_factory=getnow, onupdate=getnow, server_default=func.now()
    )

    __table_args__ = (Index("ix_application_build_tag", "tag", unique=True),)


class DownloadStats(Base):
    """
    Number of downloads per title flavour and per day.
    """

    __tablename__ = "download_stats"
    title_id: Mapped[UUID] = mapped_column(primary_key=True)
    flavour: Mapped[str] = mapped_column(primary_key=True)
    year: Mapped[int] = mapped_column(primary_key=True, index=True)
    lb_downloads: Mapped[list[int | None]] = mapped_column(
        default_factory=lambda: [None] * 366,
        server_default=text("array_fill(NULL::integer, ARRAY[366])"),
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["title_id", "flavour"],
            ["title_flavour.title_id", "title_flavour.flavour"],
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "array_length(lb_downloads, 1) = 366",
            name="lb_downloads_length",
        ),
    )


class DownloadStatsFetch(Base):
    """
    Bookkeeping of the days whose download stats have been fetched to completion.
    """

    __tablename__ = "download_stats_fetch"
    day: Mapped[date] = mapped_column(primary_key=True)
    fetched_at: Mapped[datetime] = mapped_column(
        default_factory=getnow, server_default=func.now()
    )
    nb_downloads: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")


class TitleHistory(Base):
    __tablename__ = "title_history"
    id: Mapped[UUID] = mapped_column(
        init=False, primary_key=True, server_default=text("uuid_generate_v4()")
    )
    title_id: Mapped[UUID] = mapped_column(
        ForeignKey("title.id", ondelete="CASCADE"), init=False
    )
    author_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"), init=False)
    comment: Mapped[str | None]
    name: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(
        default_factory=getnow, server_default=func.now()
    )
    title: Mapped[str | None] = mapped_column(default=None)
    creator: Mapped[str | None] = mapped_column(default=None)
    publisher: Mapped[str | None] = mapped_column(default=None)
    description: Mapped[str | None] = mapped_column(default=None)
    language: Mapped[str | None] = mapped_column(default=None)
    illustration_48x48_at_1_hex_digest: Mapped[str | None] = mapped_column(
        ForeignKey("illustration.hex_digest"), default=None
    )
    long_description: Mapped[str | None] = mapped_column(default=None)
    license: Mapped[str | None] = mapped_column(default=None)
    relation: Mapped[str | None] = mapped_column(default=None)
    source: Mapped[str | None] = mapped_column(default=None)
    manual_review: Mapped[bool] = mapped_column(default=True, server_default=true())
    archived: Mapped[bool] = mapped_column(default=False, server_default=false())
    flavours: Mapped[list[dict[str, Any]]] = mapped_column(
        default_factory=list, server_default="{}"
    )
    collection_titles: Mapped[list[dict[str, Any]]] = mapped_column(
        default_factory=list, server_default="{}"
    )
    title_: Mapped[Title] = relationship(back_populates="history_entries", init=False)
    author: Mapped[Account] = relationship(init=False)


class Collection(Base):
    __tablename__ = "collection"
    id: Mapped[UUID] = mapped_column(
        init=False, primary_key=True, server_default=text("uuid_generate_v4()")
    )
    name: Mapped[str] = mapped_column(unique=True, index=True)
    warehouse_id: Mapped[UUID] = mapped_column(ForeignKey("warehouse.id"))
    download_base_url: Mapped[str | None] = mapped_column(default=None)
    view_base_url: Mapped[str | None] = mapped_column(default=None)
    article_count_increase_threshold: Mapped[float | None] = mapped_column(default=None)
    media_count_increase_threshold: Mapped[float | None] = mapped_column(default=None)
    article_count_decrease_threshold: Mapped[float | None] = mapped_column(default=None)
    media_count_decrease_threshold: Mapped[float | None] = mapped_column(default=None)

    is_private: Mapped[bool] = mapped_column(default=False, server_default="false")
    retain_old_books: Mapped[bool] = mapped_column(
        default=False, server_default="false"
    )

    titles: Mapped[list[CollectionTitle]] = relationship(
        back_populates="collection",
        cascade="all, delete-orphan",
        init=False,
    )

    warehouse: Mapped[Warehouse] = relationship(
        back_populates="collections", init=False
    )

    history_entries: Mapped[list[CollectionHistory]] = relationship(
        back_populates="collection",
        cascade="all, delete",
        passive_deletes=True,
        init=False,
        default_factory=list,
        # return the history entries in descending order of created_at
        order_by="CollectionHistory.created_at.desc()",
    )


class CollectionPermission(Base):
    __tablename__ = "collection_permission"
    collection_id: Mapped[UUID] = mapped_column(
        ForeignKey("collection.id", ondelete="CASCADE"), primary_key=True
    )
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("account.id", ondelete="CASCADE"), primary_key=True
    )


class TitlePermission(Base):
    __tablename__ = "title_permission"
    title_id: Mapped[UUID] = mapped_column(
        ForeignKey("title.id", ondelete="CASCADE"), primary_key=True
    )
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("account.id", ondelete="CASCADE"), primary_key=True
    )


class AppBuildPermission(Base):
    __tablename__ = "app_build_permission"
    title_id: Mapped[UUID] = mapped_column(
        ForeignKey("title.id", ondelete="CASCADE"), primary_key=True
    )
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("account.id", ondelete="CASCADE"), primary_key=True
    )


class CollectionHistory(Base):
    __tablename__ = "collection_history"
    id: Mapped[UUID] = mapped_column(
        init=False, primary_key=True, server_default=text("uuid_generate_v4()")
    )
    collection_id: Mapped[UUID] = mapped_column(
        ForeignKey("collection.id", ondelete="CASCADE"), init=False
    )
    author_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"), init=False)
    comment: Mapped[str | None]
    name: Mapped[str]
    download_base_url: Mapped[str | None]
    view_base_url: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(
        default_factory=getnow, server_default=func.now()
    )
    is_private: Mapped[bool] = mapped_column(default=False, server_default="false")
    article_count_increase_threshold: Mapped[float | None] = mapped_column(default=None)
    media_count_increase_threshold: Mapped[float | None] = mapped_column(default=None)
    article_count_decrease_threshold: Mapped[float | None] = mapped_column(default=None)
    media_count_decrease_threshold: Mapped[float | None] = mapped_column(default=None)
    retain_old_books: Mapped[bool] = mapped_column(
        default=False, server_default="false"
    )

    collection: Mapped[Collection] = relationship(
        back_populates="history_entries", init=False
    )
    author: Mapped[Account] = relationship(init=False)


class CollectionTitle(Base):
    __tablename__ = "collection_title"
    title_id: Mapped[UUID] = mapped_column(
        ForeignKey("title.id"), primary_key=True, init=False
    )
    collection_id: Mapped[UUID] = mapped_column(
        ForeignKey("collection.id"), primary_key=True, init=False
    )
    path: Mapped[Path] = mapped_column()

    title: Mapped[Title] = relationship(back_populates="collections", init=False)
    collection: Mapped[Collection] = relationship(back_populates="titles", init=False)


class Warehouse(Base):
    __tablename__ = "warehouse"
    id: Mapped[UUID] = mapped_column(
        init=False, primary_key=True, server_default=text("uuid_generate_v4()")
    )
    name: Mapped[str] = mapped_column(unique=True, index=True)

    collections: Mapped[list[Collection]] = relationship(
        back_populates="warehouse",
        cascade="all, delete-orphan",
        init=False,
    )


class BookLocation(Base):
    __tablename__ = "book_location"
    book_id: Mapped[UUID] = mapped_column(ForeignKey("book.id"), primary_key=True)
    warehouse_id: Mapped[UUID] = mapped_column(
        ForeignKey("warehouse.id"), primary_key=True
    )
    path: Mapped[Path] = mapped_column(primary_key=True)
    status: Mapped[str] = mapped_column(primary_key=True)  # 'current' or 'target'
    filename: Mapped[str]
    is_backup: Mapped[bool] = mapped_column(default=False, server_default=false())
    magnet_link: Mapped[str | None] = mapped_column(default=None)
    md5_digest: Mapped[str | None] = mapped_column(default=None)
    sha1_digest: Mapped[str | None] = mapped_column(default=None)
    sha256_digest: Mapped[str | None] = mapped_column(default=None)

    book: Mapped[Book] = relationship(back_populates="locations", init=False)
    warehouse: Mapped[Warehouse] = relationship(init=False)

    def full_local_path(self, warehouse_local_folders_map: dict[UUID, Path]) -> Path:
        return warehouse_local_folders_map[self.warehouse.id] / self.path_in_warehouse

    @property
    def path_in_warehouse(self) -> Path:
        return self.path / self.filename

    @property
    def full_str(self) -> str:
        return f"{self.warehouse.name}:{self.path_in_warehouse}"


class Account(Base):
    __tablename__ = "account"
    id: Mapped[UUID] = mapped_column(
        init=False, primary_key=True, server_default=text("uuid_generate_v4()")
    )
    # Due to account registration coming from both Kiwix SSO and local registration,
    # there is a possibility of having usernames from the SSO conflicting with
    # a local account, thus, username field isn't distinct. While username will mostly
    # be set for locally registered accounts, display_name will set for all accounts
    username: Mapped[str | None] = mapped_column(unique=True, index=True)
    display_name: Mapped[str]
    role: Mapped[str]
    password_hash: Mapped[str | None]
    deleted: Mapped[bool] = mapped_column(default=False, server_default=false())
    idp_sub: Mapped[UUID | None] = mapped_column(index=True, unique=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        default_factory=getnow, server_default=func.now()
    )

    refresh_tokens: Mapped[list[Refreshtoken]] = relationship(
        back_populates="account", cascade="all, delete-orphan", init=False
    )


class Refreshtoken(Base):
    __tablename__ = "refresh_token"
    id: Mapped[UUID] = mapped_column(
        init=False, primary_key=True, server_default=text("uuid_generate_v4()")
    )
    token: Mapped[UUID] = mapped_column(server_default=text("uuid_generate_v4()"))
    expire_time: Mapped[datetime]
    account_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"), init=False)

    account: Mapped[Account] = relationship(back_populates="refresh_tokens", init=False)

    __table_args__ = (
        Index("ix_refresh_token_account_id_token", "account_id", "token", unique=True),
    )


class Event(Base):
    __tablename__ = "event"
    id: Mapped[UUID] = mapped_column(
        init=False, primary_key=True, server_default=text("uuid_generate_v4()")
    )
    created_at: Mapped[datetime]
    topic: Mapped[str]
    payload: Mapped[dict[str, Any]]


class TitleUpload(Base):
    __tablename__ = "title_upload"
    id: Mapped[UUID] = mapped_column(primary_key=True)  # the zimfarm task id
    recipe_id: Mapped[UUID]
    s3_key: Mapped[str | None]
    status: Mapped[str]
    requested_by_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("account.id", ondelete="SET NULL")
    )

    title_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("title.id", ondelete="SET NULL")
    )
    book_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("book.id", ondelete="CASCADE")
    )
    s3_file_deleted: Mapped[bool] = mapped_column(default=False, server_default=false())
    requested_by: Mapped[Account | None] = relationship(
        init=False, foreign_keys=[requested_by_id]
    )
    title: Mapped[Title | None] = relationship(init=False, back_populates="uploads")
    created_at: Mapped[datetime] = mapped_column(
        default_factory=getnow, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        default_factory=getnow, onupdate=getnow, server_default=func.now()
    )
