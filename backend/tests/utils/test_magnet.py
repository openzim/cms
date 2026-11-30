from collections.abc import Callable
from unittest.mock import Mock, patch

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
from cms_backend.utils.magnet import iter_book_lb_locations, populate_book_magnets

LB_DOWNLOAD_BASE_URL = "https://lb.download.kiwix.org/zim/"
PLAIN_DOWNLOAD_BASE_URL = "https://download.kiwix.org/zim/"
FILENAME = "test_en_all_2026-01.zim"
MAGNET = "magnet:?xt=urn:btih:deadbeef&dn=test_en_all_2026-01.zim"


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


def test_populate_book_magnets(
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

    with patch.object(
        magnet_module.requests,
        "get",
        return_value=Mock(status_code=200, text=MAGNET),
    ) as mock_get:
        # Existing links are not fetched again
        assert populate_book_magnets(book) == 1
        assert location.magnet_link == MAGNET
        assert populate_book_magnets(book) == 0
        assert mock_get.call_count == 1

        # Unless force is used
        assert populate_book_magnets(book, force=True) == 1
        assert mock_get.call_count == 2

    assert mock_get.call_args.args[0].endswith(f"/{FILENAME}.magnet")


def test_populate_book_magnets_ignores_failed_fetch(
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

    with patch.object(
        magnet_module.requests,
        "get",
        return_value=Mock(status_code=404, text="not found"),
    ):
        assert populate_book_magnets(book) == 0

    assert location.magnet_link is None
