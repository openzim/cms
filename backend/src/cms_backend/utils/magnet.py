from collections.abc import Callable, Iterator
from http import HTTPStatus
from urllib.parse import urlsplit

import requests

from cms_backend import logger
from cms_backend.context import Context
from cms_backend.db.models import Book, BookLocation
from cms_backend.utils.datetime import getnow
from cms_backend.utils.filename import construct_download_url


def iter_book_lb_locations(book: Book) -> Iterator[tuple[BookLocation, str]]:
    """Yield current locations of a book served through the download LB.

    Each item is a tuple of the matching book location and the download URL it is
    served at. Locations which do not belong to a load-balanced collection are
    skipped.
    """
    if not book.filename or not book.title:
        return
    if book.location_kind != "prod":
        return

    current_locations = {
        (location.warehouse_id, location.path): location
        for location in book.locations
        if location.status == "current" and not location.is_backup
    }

    for collection_title in book.title.collections:
        collection = collection_title.collection
        if not collection.download_base_url:
            continue
        url_parts = urlsplit(collection.download_base_url)
        if url_parts.netloc != Context.download_lb_host:
            logger.debug(
                f"Collection '{collection.name}' download URL netloc"
                f"'{url_parts.netloc}' differs from '{Context.download_lb_host}'"
            )
            continue

        location = current_locations.get(
            (collection.warehouse_id, collection_title.path)
        )
        if location is None:
            continue

        yield (
            location,
            construct_download_url(
                collection.download_base_url, location.path, location.filename
            ),
        )


def fetch_magnet_link(
    download_url: str,
    *,
    url_transform: Callable[[str], str] | None = None,
) -> str | None:
    """Fetch the magnet link of the ZIM file at the given download URL."""
    magnet_url = f"{download_url}.magnet"
    try:
        response = requests.get(
            magnet_url if url_transform is None else url_transform(magnet_url),
            timeout=Context.requests_timeout,
        )
    except Exception:
        logger.exception(f"failed to fetch magnet link for {download_url}")
        return None

    if response.status_code != HTTPStatus.OK:
        logger.warning(
            f"failed to fetch magnet link for {download_url}: "
            f"HTTP {response.status_code}"
        )
        return None

    magnet = response.text.strip()
    if not magnet.startswith("magnet:?"):
        logger.warning(
            f"unexpected magnet link response for {download_url}: {magnet[:100]!r}"
        )
        return None

    return magnet


def populate_book_magnets(
    book: Book,
    *,
    force: bool = False,
    url_transform: Callable[[str], str] | None = None,
) -> int:
    """Fetch and store magnet links for a book's load-balanced locations.

    Existing magnet links are left untouched unless `force` is True. Returns the
    number of locations updated.
    """
    nb_updated = 0
    for location, download_url in iter_book_lb_locations(book):
        if location.magnet_link and not force:
            continue

        magnet = fetch_magnet_link(download_url, url_transform=url_transform)
        if magnet is None:
            continue

        location.magnet_link = magnet
        book.events.append(f"{getnow()}: stored magnet link for {location.full_str}")
        nb_updated += 1

    return nb_updated
