import re
from collections.abc import Callable, Iterator
from http import HTTPStatus
from typing import Any, Literal
from urllib.parse import urlsplit

from cms_backend import logger
from cms_backend.context import Context
from cms_backend.db.models import Book, BookLocation
from cms_backend.utils.datetime import getnow
from cms_backend.utils.filename import construct_download_url
from cms_backend.utils.requests import query_api

DigestAlgorithm = Literal["md5", "sha1", "sha256"]
DIGEST_ALGORITHMS: tuple[DigestAlgorithm, ...] = ("md5", "sha1", "sha256")
_HEX_DIGEST_RE: dict[DigestAlgorithm, re.Pattern[str]] = {
    "md5": re.compile(r"[0-9a-f]{32}"),
    "sha1": re.compile(r"[0-9a-f]{40}"),
    "sha256": re.compile(r"[0-9a-f]{64}"),
}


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


def fetch_lb_payload(
    download_url: str,
    *,
    url_transform: Callable[[str], str] | None = None,
) -> dict[str, Any] | None:
    """Fetch the LB JSON payload of the ZIM file at the given download URL."""
    lb_url = f"{download_url}.lb"
    response = query_api(
        lb_url if url_transform is None else url_transform(lb_url), method="GET"
    )
    if response.status_code != HTTPStatus.OK:
        logger.warning(
            f"failed to fetch LB payload for {download_url}: "
            f"HTTP {response.status_code}"
        )
        return None
    return response.json


def _extract_magnet_link(payload: dict[str, Any]) -> str | None:
    magnet = payload.get("magnet")
    if not isinstance(magnet, str) or not magnet.startswith("magnet:?"):
        return None
    return magnet


def _extract_digest(payload: dict[str, Any], algorithm: DigestAlgorithm) -> str | None:
    digest = payload.get(algorithm)
    if not isinstance(digest, str):
        return None
    digest = digest.strip().lower()
    if not _HEX_DIGEST_RE[algorithm].fullmatch(digest):
        return None
    return digest


def store_location_lb_metadata(
    book: Book,
    location: BookLocation,
    payload: dict[str, Any],
    *,
    force: bool = False,
) -> bool:
    """Store magnet link and digests of a book location from its LB payload.

    Values already stored are left untouched unless `force` is True. Returns
    whether anything was stored.
    """
    stored: list[str] = []

    if force or not location.magnet_link:
        if (magnet := _extract_magnet_link(payload)) is not None:
            location.magnet_link = magnet
            stored.append("magnet link")
        else:
            logger.warning(f"no valid magnet link in LB payload of {location.full_str}")

    for algorithm in DIGEST_ALGORITHMS:
        attr = f"{algorithm}_digest"
        if not force and getattr(location, attr):
            continue
        if (digest := _extract_digest(payload, algorithm)) is not None:
            setattr(location, attr, digest)
            stored.append(f"{algorithm} digest")
        else:
            logger.warning(
                f"no valid {algorithm} digest in LB payload of {location.full_str}"
            )

    if stored:
        book.events.append(
            f"{getnow()}: stored {', '.join(stored)} for {location.full_str}"
        )
    return bool(stored)


def location_needs_lb_metadata(location: BookLocation) -> bool:
    """Whether a location is missing its magnet link or any of its digests."""
    return not (
        bool(location.magnet_link)
        and all(
            getattr(location, f"{algorithm}_digest") for algorithm in DIGEST_ALGORITHMS
        )
    )


def populate_book_lb_metadata(
    book: Book,
    *,
    force: bool = False,
    url_transform: Callable[[str], str] | None = None,
) -> int:
    """Fetch and store magnet links and digests of a book's LB locations.

    Each location missing metadata (all of them if `force`) gets its LB payload
    fetched and processed in turn. Returns the number of locations updated.
    """
    nb_updated = 0
    for location, download_url in iter_book_lb_locations(book):
        if not force and not location_needs_lb_metadata(location):
            continue
        payload = fetch_lb_payload(download_url, url_transform=url_transform)
        if payload is None:
            continue
        if store_location_lb_metadata(book, location, payload, force=force):
            nb_updated += 1
    return nb_updated
