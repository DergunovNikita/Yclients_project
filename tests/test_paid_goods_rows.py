"""The paid goods rows the goods report sums as the Overview's goods revenue, with their product and seller."""

from datetime import date, datetime

import pytest
import pytest_asyncio

import reports_goods
from models import (
    AccountCatalog,
    Company,
    FinancialTransaction,
    GoodCatalog,
    GoodCategoryCatalog,
    GoodTransaction,
    Group,
    Staff,
)

JANUARY = (date(2025, 1, 1), date(2025, 1, 31))
SEEDED_AT = datetime(2025, 1, 1)
GOODS = 'goods_transaction'


def _payment(payment_id, day, amount, sold_item_id, *, master_id=None, account_id=1):
    return FinancialTransaction(
        id=payment_id, company_id=1, date=datetime(2025, 1, day, 12), amount=amount, sold_item_type=GOODS,
        sold_item_id=sold_item_id, master_id=master_id, account_id=account_id,
    )


@pytest_asyncio.fixture
async def shop(async_session):
    """Three goods payments, one bonus-account payment; the stock operations say who sold what."""
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Seller', position='Барбер', company_id=1),
        Staff(id=2, name='Other', position='Барбер', company_id=1),
        AccountCatalog(company_id=1, account_id=1, title='Наличные', updated_at=SEEDED_AT),
        AccountCatalog(company_id=1, account_id=5, title='Бонусный счёт', updated_at=SEEDED_AT),
        GoodCategoryCatalog(company_id=1, category_id=7, title='Уход', updated_at=SEEDED_AT),
        GoodCatalog(company_id=1, good_id=77, title='Wax pot', category_id=7, updated_at=SEEDED_AT),
    ])
    await async_session.flush()
    async_session.add_all([
        # Sold by barber 1 under the title the operation carries.
        GoodTransaction(id=10, company_id=1, external_id=500, type_id=1, master_id=1, good_id=77,
                        good_title='Wax tin', date=datetime(2025, 1, 12, 12)),
        # Sold by barber 2; the operation has no title, so the catalog names the product.
        GoodTransaction(id=11, company_id=1, external_id=600, type_id=1, master_id=2, good_id=77,
                        good_title=None, date=datetime(2025, 1, 11, 12)),
        _payment(1, 12, 300.0, 500),
        _payment(2, 11, 120.0, 600),
        # No stock operation: the product is the payment's own item id and the seller is the payment's master.
        _payment(3, 12, 80.0, 999, master_id=2),
        _payment(4, 13, 999.0, 500, master_id=1, account_id=5),
    ])
    await async_session.commit()


async def _rows(async_session, **kwargs):
    return await reports_goods.fetch_paid_goods_rows(async_session, *JANUARY, company_id=1, **kwargs)


def _summary(rows):
    return [(row['id'], row['good_id'], row['good_title'], row['master_id'], row['staff_name']) for row in rows]


@pytest.mark.asyncio
async def test_rows_name_the_product_and_the_seller_without_bonus_account_payments(async_session, shop):
    """Titles come from the operation, then the catalog; an unmatched payment keeps its item id and its own master."""
    rows = await _rows(async_session)

    assert _summary(rows) == [
        (2, 77, 'Wax pot', 2, 'Other'),
        (1, 77, 'Wax tin', 1, 'Seller'),
        (3, 999, None, 2, 'Other'),
    ]
    assert [row['amount'] for row in rows] == [120.0, 300.0, 80.0]


@pytest.mark.asyncio
async def test_a_staff_filter_keeps_the_payments_that_person_sold(async_session, shop):
    rows = await _rows(async_session, staff_id=2)

    assert [row['id'] for row in rows] == [2, 3]


@pytest.mark.asyncio
async def test_a_goods_payment_after_the_data_was_current_is_not_a_row(async_session, shop):
    rows = await _rows(async_session, factual_at=datetime(2025, 1, 11, 23))

    assert [row['id'] for row in rows] == [2]
