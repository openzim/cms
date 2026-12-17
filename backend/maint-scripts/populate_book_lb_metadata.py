#!/usr/bin/env python3

"""
Populate missing magnet links and ZIM digests of production books.

For each matching book, the magnet link and the md5/sha1/sha256 digests are
read from the LB payload of the load-balanced download URL of each of its
current locations (by appending ".lb") and stored in the book location.
Existing values are only overwritten when --force is passed.

EXAMPLES:

1. Populate missing magnet links and digests for all production books:
   ./populate_book_lb_metadata.py

2. Only for books whose filename matches a regex:
   ./populate_book_lb_metadata.py --filename="^wikipedia_en_all_"

3. Only for titles whose name matches a regex:
   ./populate_book_lb_metadata.py --title="^wikipedia_"

4. Preview the work without fetching nor storing anything:
   ./populate_book_lb_metadata.py --title="^wikipedia_" --dry-run
"""

import argparse
import re
import sys

from sqlalchemy import select

from cms_backend import logger
from cms_backend.db import Session
from cms_backend.db.models import Book, Title
from cms_backend.utils.magnet import (
    iter_book_lb_locations,
    location_needs_lb_metadata,
    populate_book_lb_metadata,
)
from cms_backend.utils.url import to_internal_url


def _compile_regex(value: str | None, *, name: str) -> re.Pattern[str] | None:
    if not value:
        return None
    try:
        return re.compile(value)
    except re.error as exc:
        raise ValueError(f"Invalid {name} regex '{value}': {exc}") from exc


def main(
    *,
    filename_regex: str | None,
    title_regex: str | None,
    force: bool,
    dry_run: bool,
) -> None:
    _compile_regex(filename_regex, name="filename")
    _compile_regex(title_regex, name="title")

    with Session() as session:
        stmt = (
            select(Book)
            .join(Title, Book.title_id == Title.id)
            .where(
                Book.location_kind == "prod",
                Book.filename.is_not(None),
                Book.needs_file_operation.is_(False),
                Book.needs_processing.is_(False),
                Book.has_error.is_(False),
            )
            .order_by(Book.filename)
        )
        if filename_regex:
            stmt = stmt.where(Book.filename.op("~")(filename_regex))
        if title_regex:
            stmt = stmt.where(Title.name.op("~")(title_regex))

        books = session.scalars(stmt).all()
        logger.info(f"Matched {len(books)} book(s)")

        nb_books_updated = 0
        nb_locations_updated = 0
        for book in books:
            if dry_run:
                targets = [
                    (location, download_url)
                    for location, download_url in iter_book_lb_locations(book)
                    if force or location_needs_lb_metadata(location)
                ]
                for location, download_url in targets:
                    logger.info(
                        f"[dry-run] Would fetch magnet link and digests for "
                        f"{location.full_str} from {download_url}.lb"
                    )
                nb_locations_updated += len(targets)
                nb_books_updated += int(bool(targets))
                continue

            try:
                nb_updated = populate_book_lb_metadata(
                    book, force=force, url_transform=to_internal_url
                )
            except Exception:
                logger.exception(
                    f"Failed to populate magnet links/digests for book {book.id}"
                )
                session.rollback()
                continue

            if nb_updated:
                session.commit()
                nb_books_updated += 1
                nb_locations_updated += nb_updated
                logger.info(
                    f"Updated {nb_updated} location(s) for book {book.filename}"
                )

        if dry_run:
            logger.info(
                f"[dry-run] Would update {nb_locations_updated} location(s) "
                f"on {nb_books_updated} book(s)"
            )
        else:
            logger.info(
                f"Updated {nb_locations_updated} location(s) on "
                f"{nb_books_updated} book(s)"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=(
            "Populate missing magnet links and digests of production books by "
            "fetching them "
            "from the load-balanced download URLs."
        ),
    )
    parser.add_argument(
        "--filename",
        help="Regex matched against the book filename.",
    )
    parser.add_argument(
        "--title",
        help="Regex matched against the title name.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite magnet links/digests already stored for matching books.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Only report what would be fetched and stored.",
    )

    args = parser.parse_args()

    try:
        main(
            filename_regex=args.filename,
            title_regex=args.title,
            force=args.force,
            dry_run=args.dry_run,
        )
    except ValueError as exc:
        logger.error(str(exc))
        sys.exit(1)
    logger.info("FINISH!")
