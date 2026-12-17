from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session as OrmSession

from cms_backend.db.models import (
    Book,
    BookLocation,
    Collection,
    CollectionTitle,
    Title,
    Warehouse,
)
from cms_backend.utils import magnet as magnet_module
from cms_backend.utils.magnet import (
    iter_book_lb_locations,
    populate_book_lb_metadata,
    store_location_lb_metadata,
)
from cms_backend.utils.requests import Response

LB_DOWNLOAD_BASE_URL = "https://lb.download.kiwix.org/zim/"
PLAIN_DOWNLOAD_BASE_URL = "https://download.kiwix.org/zim/"
FILENAME = "test_en_all_2026-01.zim"
MAGNET = "magnet:?xt=urn:btih:deadbeef&dn=test_en_all_2026-01.zim"
DIGESTS = {
    "md5": "98ce369474f0a0c5b0ca940d4987ffc7",
    "sha1": "c2dd150606b4c02bb4e585d1e90a31245d0a55f5",
    "sha256": "e0cabb299ce29d7a60e0a65cab4d3e14d8e60b5995daeb60b2932bbac04e505b",
}


def _make_prod_book(
    *,
    dbsession: OrmSession,
    create_title: Callable[..., Title],
    create_book: Callable[..., Book],
    create_book_location: Callable[..., BookLocation],
    create_warehouse: Callable[..., Warehouse],
    create_collection: Callable[..., Collection],
    create_collection_title: Callable[..., CollectionTitle],
    download_base_url: str = LB_DOWNLOAD_BASE_URL,
) -> tuple[Book, BookLocation]:
    warehouse = create_warehouse()
    collection = create_collection(
        warehouse=warehouse, download_base_url=download_base_url
    )
    title = create_title(name="test_en_all")
    create_collection_title(title=title, collection=collection, path="wikipedia")
    book = create_book(
        name="test_en_all",
        date="2026-01-15",
        flavour="",
        filename=FILENAME,
        title_id=title.id,
        location_kind="prod",
    )
    location = create_book_location(
        book=book,
        warehouse_id=warehouse.id,
        path="wikipedia",
        status="current",
        filename=FILENAME,
    )
    dbsession.flush()
    return book, location


def test_iter_book_lb_locations(
    dbsession: OrmSession,
    create_title: Callable[..., Title],
    create_book: Callable[..., Book],
    create_book_location: Callable[..., BookLocation],
    create_warehouse: Callable[..., Warehouse],
    create_collection: Callable[..., Collection],
    create_collection_title: Callable[..., CollectionTitle],
):
    book, location = _make_prod_book(
        dbsession=dbsession,
        create_title=create_title,
        create_book=create_book,
        create_book_location=create_book_location,
        create_warehouse=create_warehouse,
        create_collection=create_collection,
        create_collection_title=create_collection_title,
    )

    assert list(iter_book_lb_locations(book)) == [
        (location, f"{LB_DOWNLOAD_BASE_URL}wikipedia/{FILENAME}")
    ]


def test_iter_book_lb_locations_skips_non_lb_collection(
    dbsession: OrmSession,
    create_title: Callable[..., Title],
    create_book: Callable[..., Book],
    create_book_location: Callable[..., BookLocation],
    create_warehouse: Callable[..., Warehouse],
    create_collection: Callable[..., Collection],
    create_collection_title: Callable[..., CollectionTitle],
):
    book, _ = _make_prod_book(
        dbsession=dbsession,
        create_title=create_title,
        create_book=create_book,
        create_book_location=create_book_location,
        create_warehouse=create_warehouse,
        create_collection=create_collection,
        create_collection_title=create_collection_title,
        download_base_url=PLAIN_DOWNLOAD_BASE_URL,
    )

    assert list(iter_book_lb_locations(book)) == []


LB_URL = f"{LB_DOWNLOAD_BASE_URL}wikipedia/{FILENAME}"
LB_PAYLOAD: dict[str, Any] = {
    "filename": FILENAME,
    "magnet": MAGNET,
    **DIGESTS,
    "mirrors": [],
}


@pytest.fixture
def prod_book(
    dbsession: OrmSession,
    create_title: Callable[..., Title],
    create_book: Callable[..., Book],
    create_book_location: Callable[..., BookLocation],
    create_warehouse: Callable[..., Warehouse],
    create_collection: Callable[..., Collection],
    create_collection_title: Callable[..., CollectionTitle],
) -> tuple[Book, BookLocation]:
    return _make_prod_book(
        dbsession=dbsession,
        create_title=create_title,
        create_book=create_book,
        create_book_location=create_book_location,
        create_warehouse=create_warehouse,
        create_collection=create_collection,
        create_collection_title=create_collection_title,
    )


def _assert_location_metadata(location: BookLocation, payload: dict[str, Any]):
    assert location.magnet_link == payload["magnet"]
    assert location.md5_digest == payload["md5"]
    assert location.sha1_digest == payload["sha1"]
    assert location.sha256_digest == payload["sha256"]


def test_store_location_lb_metadata(prod_book: tuple[Book, BookLocation]):
    book, location = prod_book

    assert store_location_lb_metadata(book, location, LB_PAYLOAD) is True
    _assert_location_metadata(location, LB_PAYLOAD)
    assert any("stored magnet link, md5 digest" in event for event in book.events)

    # Existing values are not overwritten...
    new_payload = {
        **LB_PAYLOAD,
        "magnet": "magnet:?xt=urn:btih:cafe",
        "md5": "0" * 32,
        "sha1": "0" * 40,
        "sha256": "0" * 64,
    }
    assert store_location_lb_metadata(book, location, new_payload) is False
    _assert_location_metadata(location, LB_PAYLOAD)

    # ...unless force is used
    assert store_location_lb_metadata(book, location, new_payload, force=True) is True
    _assert_location_metadata(location, new_payload)


def test_store_location_lb_metadata_only_fills_missing_values(
    prod_book: tuple[Book, BookLocation],
):
    book, location = prod_book
    location.magnet_link = "magnet:?xt=urn:btih:existing"
    location.md5_digest = "f" * 32

    assert store_location_lb_metadata(book, location, LB_PAYLOAD) is True
    assert location.magnet_link == "magnet:?xt=urn:btih:existing"
    assert location.md5_digest == "f" * 32
    assert location.sha1_digest == DIGESTS["sha1"]
    assert location.sha256_digest == DIGESTS["sha256"]


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param(
            {"magnet": None, "md5": None, "sha1": None, "sha256": None}, id="null"
        ),
        pytest.param(
            {"magnet": "http://x", "md5": "abc", "sha1": 1, "sha256": ""}, id="bad"
        ),
        pytest.param(
            {"md5": DIGESTS["sha1"], "sha1": DIGESTS["md5"], "sha256": "z" * 64},
            id="wrong-length-or-not-hex",
        ),
    ],
)
def test_store_location_lb_metadata_ignores_invalid_values(
    prod_book: tuple[Book, BookLocation], overrides: dict[str, Any]
):
    book, location = prod_book
    payload = {**LB_PAYLOAD, "magnet": "not-a-magnet", **overrides}

    assert store_location_lb_metadata(book, location, payload) is False
    assert location.magnet_link is None
    assert location.md5_digest is None
    assert location.sha1_digest is None
    assert location.sha256_digest is None


def test_store_location_lb_metadata_ignores_missing_keys(
    prod_book: tuple[Book, BookLocation],
):
    book, location = prod_book

    assert (
        store_location_lb_metadata(book, location, {"sha256": DIGESTS["sha256"]})
        is True
    )
    assert location.magnet_link is None
    assert location.md5_digest is None
    assert location.sha1_digest is None
    assert location.sha256_digest == DIGESTS["sha256"]


def test_store_location_lb_metadata_normalizes_digest_case(
    prod_book: tuple[Book, BookLocation],
):
    book, location = prod_book
    payload = {**LB_PAYLOAD, "sha1": DIGESTS["sha1"].upper()}

    assert store_location_lb_metadata(book, location, payload) is True
    assert location.sha1_digest == DIGESTS["sha1"]


def test_populate_book_lb_metadata(prod_book: tuple[Book, BookLocation]):
    book, location = prod_book

    with patch.object(
        magnet_module,
        "query_api",
        return_value=Response(status_code=200, success=True, json=LB_PAYLOAD),
    ) as mock_query:
        assert populate_book_lb_metadata(book) == 1
        mock_query.assert_called_once()
        assert mock_query.call_args.args[0] == f"{LB_URL}.lb"
        _assert_location_metadata(location, LB_PAYLOAD)

        # Nothing to fetch once all metadata is stored...
        mock_query.reset_mock()
        assert populate_book_lb_metadata(book) == 0
        mock_query.assert_not_called()

        # ...unless force is used
        assert populate_book_lb_metadata(book, force=True) == 1
        mock_query.assert_called_once()

        # A single missing value is enough to fetch again
        location.sha1_digest = None
        assert populate_book_lb_metadata(book) == 1
        assert location.sha1_digest == DIGESTS["sha1"]


def test_populate_book_lb_metadata_applies_url_transform(
    prod_book: tuple[Book, BookLocation],
):
    book, _ = prod_book

    with patch.object(
        magnet_module,
        "query_api",
        return_value=Response(status_code=200, success=True, json=LB_PAYLOAD),
    ) as mock_query:
        assert (
            populate_book_lb_metadata(
                book,
                url_transform=lambda url: url.replace("https://", "http://internal/"),
            )
            == 1
        )

    assert mock_query.call_args.args[0] == (
        f"http://internal/{LB_URL.removeprefix('https://')}.lb"
    )


def test_populate_book_lb_metadata_ignores_failed_fetch(
    prod_book: tuple[Book, BookLocation],
):
    book, location = prod_book

    with patch.object(
        magnet_module,
        "query_api",
        return_value=Response(status_code=404, success=False, json={}),
    ):
        assert populate_book_lb_metadata(book) == 0
    assert location.magnet_link is None
    assert location.sha256_digest is None
