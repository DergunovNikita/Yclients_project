from datetime import date

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    MetaData,
    Numeric,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
)
from sqlalchemy.orm import declarative_base, relationship

# The indexes in `system` were created without the schema in their name (`ix_portal_users_role`); metadata would
# otherwise call them `ix_system_portal_users_role`. Only `ix`: constraint names must stay what the database has.
Base = declarative_base(metadata=MetaData(naming_convention={'ix': 'ix_%(table_name)s_%(column_0_name)s'}))
SYSTEM_SCHEMA = 'system'

# YClients ids are global counters that already passed 2^31, so every id mirrored from
# upstream is stored as BIGINT. SQLite only auto-increments a primary key typed exactly
# INTEGER (its rowid alias), and its integers are 64-bit regardless, so the test engine
# keeps INTEGER while PostgreSQL gets BIGINT.
BigIntPK = BigInteger().with_variant(Integer, 'sqlite')

# Validity of a KPI-group definition (`kpi_group_periods`, `kpi_group_services`): from the first day it holds to the day
# after the last one. A definition that has always held starts at `KPI_HISTORY_START`, the one in force now ends at
# `KPI_OPEN_END`; real dates on both sides keep the read-side range test free of NULL branches.
# `KPI_OPEN_END` is deliberately not `date.max`: asyncpg writes `date.max` as PostgreSQL `infinity`, a different value
# from the `9999-12-31` a migration would store, so the stretch in force now would no longer be found by `==`.
KPI_HISTORY_START = date(1970, 1, 1)
KPI_OPEN_END = date(9999, 1, 1)

# `staff.source_type` of the synthetic row a portal account gets per branch (`portal_staff_sync`), as opposed to
# the rows that come from YClients. A row linked to a portal user is the portal's own only when it carries this.
SOURCE_PORTAL = 'portal'


def _source_type_column() -> Column:
    """A fresh 'source_type' Column for one table.

    A Column instance is bound to a single Table on assignment, so the 7 identical
    columns below cannot share one module-level object — each call returns a new one.
    """
    return Column(String, nullable=False, default='yclients', server_default='yclients')


class Group(Base):
    __tablename__ = 'groups'

    id = Column(Integer, primary_key=True)
    portal_account_id = Column(Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_accounts.id'), index=True)
    external_id = Column(Integer, index=True)
    title = Column(String, nullable=False)

    __table_args__ = (
        Index('uq_groups_account_external', 'portal_account_id', 'external_id', unique=True),
    )


class Company(Base):
    __tablename__ = 'companies'

    id = Column(Integer, primary_key=True)
    portal_account_id = Column(Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_accounts.id'), index=True)
    external_id = Column(Integer, index=True)
    title = Column(String, nullable=False)
    group_id = Column(Integer, ForeignKey('groups.id'), index=True)
    source_type = _source_type_column()
    timezone = Column(String)
    # Upstream keeps records that predate the branch opening (test bookings, a previous
    # location on the same YClients id). Reports must not treat them as branch history.
    reporting_start_date = Column(Date)
    # Last day the branch belongs to this tenant, inclusive. A branch that leaves keeps its
    # history here — deleting the `portal_branches` row would take the history with it.
    reporting_end_date = Column(Date)

    __table_args__ = (
        Index(
            'uq_companies_account_source_external',
            'portal_account_id',
            'source_type',
            'external_id',
            unique=True,
        ),
    )


class ServiceCategoryCatalog(Base):
    __tablename__ = 'service_category_catalog'

    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), primary_key=True)
    category_id = Column(Integer, primary_key=True)
    title = Column(String, nullable=False)
    weight = Column(Integer)
    api_id = Column(String)
    updated_at = Column(DateTime, nullable=False)

    __table_args__ = (
        Index('ix_service_category_catalog_category_id', 'category_id'),
    )


class ServiceCatalog(Base):
    __tablename__ = 'service_catalog'

    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), primary_key=True)
    service_id = Column(Integer, primary_key=True)
    title = Column(String, nullable=False)
    price_min = Column(Float)
    duration = Column(Integer)
    category_id = Column(Integer)
    category_title = Column(String)
    is_active = Column(Boolean, nullable=False, default=True, server_default='true', index=True)
    updated_at = Column(DateTime, nullable=False)

    __table_args__ = (
        Index('ix_service_catalog_service_id', 'service_id'),
        Index('ix_service_catalog_company_category', 'company_id', 'category_title'),
    )


class KpiGroup(Base):
    """A service group the tenant owner defines; its units sold are a KPI and, when flagged, count as extra services."""

    __tablename__ = 'kpi_groups'

    id = Column(Integer, primary_key=True, autoincrement=True)
    portal_account_id = Column(
        Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_accounts.id', ondelete='CASCADE'), nullable=False
    )
    # Never changes: the four migrated groups keep their historical plan metric codes, new ones are `kpi_<id>`.
    code = Column(String, nullable=False)
    title = Column(String, nullable=False)
    # The state in force now. Reports read the state of each month from `periods`; the two are kept equal by
    # `kpi_group_admin` (the only writer), so the editor and the title check can read the columns without a join.
    counts_as_extra = Column(Boolean, nullable=False, default=True, server_default='true')
    is_active = Column(Boolean, nullable=False, default=True, server_default='true')
    sort_order = Column(Integer, nullable=False, default=0, server_default='0')
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)
    # Write-only: lets a new group be added together with its first period. `raise` keeps an async session from
    # lazy-loading it; read periods with a query.
    periods = relationship('KpiGroupPeriod', lazy='raise')

    __table_args__ = (
        Index('uq_kpi_groups_account_code', 'portal_account_id', 'code', unique=True),
    )


class KpiGroupPeriod(Base):
    """One stretch of a group's life: whether it was active and counted as an extra service from `valid_from`.

    The stretches of a group do not overlap; the last one ends at `KPI_OPEN_END`. A group has no row before it was
    created, so it is in no report of an earlier month. Changes only ever start on the first day of a month.
    """

    __tablename__ = 'kpi_group_periods'

    group_id = Column(Integer, ForeignKey('kpi_groups.id', ondelete='CASCADE'), primary_key=True)
    valid_from = Column(Date, primary_key=True)
    valid_to = Column(Date, nullable=False, default=KPI_OPEN_END, server_default=KPI_OPEN_END.isoformat())
    counts_as_extra = Column(Boolean, nullable=False)
    is_active = Column(Boolean, nullable=False)


class KpiGroupService(Base):
    """The group of a branch's service from `valid_from` on. No row: not reviewed yet; `group_id` NULL: reviewed, in
    no group.

    A pair has one row per stretch of its history, the last ending at `KPI_OPEN_END`; a visit line is read against the
    row valid on the visit's date, so regrouping a service never rewrites a closed month.

    `group_period_from` points at the `KpiGroupPeriod` of `group_id` this stretch lies in (that period's `valid_from`;
    NULL exactly when `group_id` is NULL), so a visit line reads the group's flag and archive state through an equality
    join, while the only date range against the visit stays the stretch's own. A stretch therefore never straddles a
    boundary of its group's periods, and `kpi_group_admin` splits it when the group's state changes. No foreign key:
    the pair `(group_id, group_period_from)` is the periods' primary key and the writer keeps it.

    No foreign key to `service_catalog` on purpose: old visit lines reference services the catalog no longer has.
    """

    __tablename__ = 'kpi_group_services'

    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), primary_key=True)
    service_id = Column(Integer, primary_key=True)
    valid_from = Column(Date, primary_key=True, default=KPI_HISTORY_START, server_default=KPI_HISTORY_START.isoformat())
    valid_to = Column(Date, nullable=False, default=KPI_OPEN_END, server_default=KPI_OPEN_END.isoformat())
    group_id = Column(Integer, ForeignKey('kpi_groups.id', ondelete='CASCADE'), nullable=True, index=True)
    group_period_from = Column(Date, nullable=True)
    updated_at = Column(DateTime, nullable=False)


class PlanBranchGroupSetting(Base):
    """Monthly plan percent of one KPI group in one branch (a fraction, like `PlanBranchSetting`)."""

    __tablename__ = 'plan_branch_group_settings'

    id = Column(Integer, primary_key=True, autoincrement=True)
    period_start = Column(Date, nullable=False)
    period_end = Column(Date, nullable=False)
    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), nullable=False, index=True)
    group_id = Column(Integer, ForeignKey('kpi_groups.id', ondelete='CASCADE'), nullable=False, index=True)
    pct = Column(Float, nullable=False)
    updated_at = Column(DateTime, nullable=False)

    __table_args__ = (
        Index(
            'uq_plan_branch_group_setting_period_company_group',
            'period_start',
            'period_end',
            'company_id',
            'group_id',
            unique=True,
        ),
    )


class Staff(Base):
    __tablename__ = 'staff'

    id = Column(Integer, primary_key=True)
    external_id = Column(Integer, index=True)
    source_type = _source_type_column()
    name = Column(String, nullable=False)
    email = Column(String)
    specialization = Column(String)
    position = Column(String, index=True)
    # YClients position id, the barber "level". No FK: the same title can sit under several ids, even in one branch.
    position_id = Column(Integer)
    rating = Column(Float)
    votes_count = Column(Integer)
    bookable = Column(Boolean, default=True)
    fired = Column(Integer, nullable=False, default=0, index=True)
    user_id = Column(Integer, index=True)
    portal_user_id = Column(Integer, index=True)
    company_id = Column(Integer, ForeignKey('companies.id'), index=True)

    __table_args__ = (
        Index('uq_staff_company_source_external', 'company_id', 'source_type', 'external_id', unique=True),
    )


class StaffPositionMonth(Base):
    """Position of a staff member as the sync saw it in a calendar month (the level history).

    YClients keeps only the current position, so each sync overwrites the row of its own month;
    the last sync of the month wins. `month` is always the 1st.
    """

    __tablename__ = 'staff_position_months'

    staff_id = Column(Integer, ForeignKey('staff.id', ondelete='CASCADE'), primary_key=True)
    month = Column(Date, primary_key=True)
    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), nullable=False)
    position_id = Column(Integer, nullable=True)
    position_title = Column(String, nullable=True)
    updated_at = Column(DateTime, nullable=False)


class Client(Base):
    __tablename__ = 'clients'

    id = Column(Integer, primary_key=True)
    external_id = Column(Integer, index=True)
    source_type = _source_type_column()
    name = Column(String, nullable=False)
    phone = Column(String)
    email = Column(String)
    birth_date = Column(Date)
    visits_count = Column(Integer, default=0)
    last_visit_date = Column(Date)
    discount = Column(Float, default=0)
    company_id = Column(Integer, ForeignKey('companies.id'), index=True)

    __table_args__ = (
        Index('uq_clients_company_source_external', 'company_id', 'source_type', 'external_id', unique=True),
    )


class AccountCatalog(Base):
    __tablename__ = 'account_catalog'

    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), primary_key=True)
    account_id = Column(Integer, primary_key=True)
    title = Column(String, nullable=False)
    type = Column(Integer)
    comment = Column(Text)
    updated_at = Column(DateTime, nullable=False)

    __table_args__ = (
        Index('ix_account_catalog_account_id', 'account_id'),
    )


class GoodCategoryCatalog(Base):
    __tablename__ = 'good_category_catalog'

    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), primary_key=True)
    category_id = Column(Integer, primary_key=True)
    title = Column(String, nullable=False)
    parent_category_id = Column(Integer)
    updated_at = Column(DateTime, nullable=False)

    __table_args__ = (
        Index('ix_good_category_catalog_category_id', 'category_id'),
    )


class GoodCatalog(Base):
    __tablename__ = 'good_catalog'

    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), primary_key=True)
    good_id = Column(Integer, primary_key=True)
    title = Column(String, nullable=False)
    cost = Column(Float)
    actual_cost = Column(Float)
    barcode = Column(String)
    unit_short_title = Column(String)
    category_id = Column(Integer)
    last_change_date = Column(DateTime)
    updated_at = Column(DateTime, nullable=False)

    __table_args__ = (
        Index('ix_good_catalog_good_id', 'good_id'),
        Index('ix_good_catalog_company_category', 'company_id', 'category_id'),
    )


class Appointment(Base):
    __tablename__ = 'appointments'

    id = Column(BigIntPK, primary_key=True)
    external_id = Column(BigInteger, index=True)
    source_type = _source_type_column()
    company_id = Column(Integer, ForeignKey('companies.id'), index=True)
    staff_id = Column(Integer, index=True)
    client_id = Column(Integer, index=True)
    created_user_id = Column(Integer, index=True)
    date = Column(Date, index=True)
    datetime = Column(DateTime)
    create_date = Column(DateTime)
    seance_length = Column(Integer)
    attendance = Column(Integer, default=0, index=True)
    comment = Column(Text)

    __table_args__ = (
        Index('uq_appointments_company_source_external', 'company_id', 'source_type', 'external_id', unique=True),
        # Dashboard facts are always read as one branch over a date window; the date is the
        # visit for reports and the creation for OPZ events.
        Index('ix_appointments_company_date', 'company_id', 'date'),
        Index('ix_appointments_company_create_date', 'company_id', 'create_date'),
    )


class Transaction(Base):
    __tablename__ = 'transactions'

    id = Column(BigIntPK, primary_key=True, autoincrement=True)
    appointment_id = Column(BigInteger, ForeignKey('appointments.id'), index=True)
    service_id = Column(Integer, index=True)
    service_title = Column(String)
    cost = Column(Float)
    first_cost = Column(Float)
    amount = Column(Integer, default=1)
    company_id = Column(Integer, index=True)


class FinancialTransaction(Base):
    __tablename__ = 'financial_transactions'

    id = Column(BigIntPK, primary_key=True)
    external_id = Column(BigInteger, index=True)
    source_type = _source_type_column()
    document_id = Column(BigInteger)
    expense_id = Column(Integer)
    expense_title = Column(String)
    date = Column(DateTime, index=True)
    amount = Column(Float)
    comment = Column(Text)
    account_id = Column(Integer, index=True)
    client_id = Column(Integer)
    master_id = Column(Integer, index=True)
    record_id = Column(BigInteger, index=True)
    visit_id = Column(BigInteger)
    sold_item_id = Column(BigInteger)
    sold_item_type = Column(String)
    company_id = Column(Integer, ForeignKey('companies.id'), index=True)

    __table_args__ = (
        Index(
            'uq_financial_transactions_company_source_external', 'company_id', 'source_type', 'external_id', unique=True
        ),
        Index('ix_financial_transactions_company_date', 'company_id', 'date'),
    )


class SyncSourceState(Base):
    """Successful coverage of a detailed upstream source for a company."""

    __tablename__ = 'sync_source_states'

    company_id = Column(Integer, ForeignKey('companies.id'), primary_key=True)
    source = Column(String, primary_key=True)
    period_start = Column(Date, nullable=False)
    period_end = Column(Date, nullable=False)


class GoodTransaction(Base):
    __tablename__ = 'goods_transactions'

    id = Column(BigIntPK, primary_key=True)
    external_id = Column(BigInteger, index=True)
    source_type = _source_type_column()
    document_id = Column(BigInteger)
    type_id = Column(Integer)
    good_id = Column(BigInteger, index=True)
    good_title = Column(String)
    storage_id = Column(Integer)
    storage_title = Column(String)
    amount = Column(Float)
    cost_per_unit = Column(Float)
    cost = Column(Float)
    discount = Column(Float)
    master_id = Column(Integer, index=True)
    client_id = Column(Integer)
    company_id = Column(Integer, ForeignKey('companies.id'), index=True)
    date = Column(DateTime, index=True)

    __table_args__ = (
        Index('uq_goods_transactions_company_source_external', 'company_id', 'source_type', 'external_id', unique=True),
        # Dashboard reads filter goods sales by one branch and a date window (mirrors
        # appointments/financial_transactions in 0043).
        Index('ix_goods_transactions_company_date', 'company_id', 'date'),
    )


class Comment(Base):
    __tablename__ = 'comments'

    id = Column(BigIntPK, primary_key=True)
    external_id = Column(BigInteger, index=True)
    source_type = _source_type_column()
    type = Column(String)
    master_id = Column(Integer, index=True)
    text = Column(Text)
    date = Column(DateTime, index=True)
    rating = Column(Float)
    user_id = Column(Integer)
    user_name = Column(String)
    record_id = Column(BigInteger)
    company_id = Column(Integer, ForeignKey('companies.id'), index=True)

    __table_args__ = (
        Index('uq_comments_company_source_external', 'company_id', 'source_type', 'external_id', unique=True),
        # Dashboard NPS reads filter comments by one branch and a date window (mirrors
        # appointments/financial_transactions in 0043).
        Index('ix_comments_company_date', 'company_id', 'date'),
    )


class StaffSchedule(Base):
    __tablename__ = 'staff_schedules'

    id = Column(Integer, primary_key=True, autoincrement=True)
    staff_id = Column(Integer, index=True)
    date = Column(Date, index=True)
    slot_from = Column(Time)
    slot_to = Column(Time)
    # No index=True here: every lookup goes through the composite below, which leads
    # with this same column (ix_staff_schedules_company_id sat at 0 idx_scan while the
    # composite carried 1M+; see migration 0048).
    company_id = Column(Integer, ForeignKey('companies.id'))

    __table_args__ = (
        Index(
            'ix_staff_schedules_company_staff_date_slots',
            'company_id',
            'staff_id',
            'date',
            'slot_from',
            'slot_to',
        ),
    )


class PlanMetric(Base):
    """Manually maintained branch and staff plan values for plan-vs-fact dashboards."""

    __tablename__ = 'plan_metrics'

    id = Column(Integer, primary_key=True, autoincrement=True)
    period_start = Column(Date, nullable=False, index=True)
    period_end = Column(Date, nullable=False, index=True)
    company_id = Column(Integer, ForeignKey('companies.id'), nullable=False, index=True)
    staff_id = Column(Integer, ForeignKey('staff.id'), nullable=True, index=True)
    staff_category = Column(String, index=True)
    metric_code = Column(String, nullable=False, index=True)
    value = Column(Float, nullable=False)
    source = Column(String, default='manual')
    updated_at = Column(DateTime, nullable=False)

    __table_args__ = (
        Index(
            'uq_plan_metric_period_company_metric_branch',
            'period_start',
            'period_end',
            'company_id',
            'metric_code',
            unique=True,
            sqlite_where=staff_id.is_(None),
            postgresql_where=staff_id.is_(None),
        ),
        Index(
            'uq_plan_metric_period_company_staff_metric',
            'period_start',
            'period_end',
            'company_id',
            'staff_id',
            'metric_code',
            unique=True,
            sqlite_where=staff_id.is_not(None),
            postgresql_where=staff_id.is_not(None),
        ),
    )


class PlanBranchSetting(Base):
    """Monthly branch coefficients used to calculate plan metrics."""

    __tablename__ = 'plan_branch_settings'

    id = Column(Integer, primary_key=True, autoincrement=True)
    period_start = Column(Date, nullable=False, index=True)
    period_end = Column(Date, nullable=False, index=True)
    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), nullable=False, index=True)
    cosmo_pct = Column(Float)
    opz_pct = Column(Float)
    cosmo_price = Column(Float)
    updated_at = Column(DateTime, nullable=False)

    __table_args__ = (
        Index(
            'uq_plan_branch_setting_period_company',
            'period_start',
            'period_end',
            'company_id',
            unique=True,
        ),
    )


class PlanStaffInput(Base):
    """Monthly staff inputs used to calculate plan metrics."""

    __tablename__ = 'plan_staff_inputs'

    id = Column(Integer, primary_key=True, autoincrement=True)
    period_start = Column(Date, nullable=False, index=True)
    period_end = Column(Date, nullable=False, index=True)
    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), nullable=False, index=True)
    staff_id = Column(Integer, ForeignKey('staff.id', ondelete='CASCADE'), nullable=False, index=True)
    staff_category = Column(String, nullable=False, index=True)
    clients = Column(Float)
    avg_check_total = Column(Float)
    reviews_qty = Column(Float)
    cosmo_qty = Column(Float)
    extra_services_qty = Column(Float)
    extra_services_pct = Column(Float)
    updated_at = Column(DateTime, nullable=False)

    __table_args__ = (
        Index(
            'uq_plan_staff_input_period_company_staff',
            'period_start',
            'period_end',
            'company_id',
            'staff_id',
            unique=True,
        ),
    )


class ManualFactMetric(Base):
    """Manually entered fact values for metrics unavailable from YClients."""

    __tablename__ = 'manual_fact_metrics'

    id = Column(Integer, primary_key=True, autoincrement=True)
    period_start = Column(Date, nullable=False, index=True)
    period_end = Column(Date, nullable=False, index=True)
    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), nullable=False, index=True)
    staff_id = Column(Integer, ForeignKey('staff.id', ondelete='CASCADE'), nullable=False, index=True)
    metric_code = Column(String, nullable=False, index=True)
    value = Column(Float, nullable=False)
    source = Column(String, default='dashboard')
    updated_at = Column(DateTime, nullable=False)
    # No FK: portal users live in the `system` schema, manual facts in the tenant one —
    # the same reason `Staff.portal_user_id` is a bare integer.
    updated_by_user_id = Column(Integer, nullable=True)

    __table_args__ = (
        Index(
            'uq_manual_fact_metric_period_company_staff_metric',
            'period_start',
            'period_end',
            'company_id',
            'staff_id',
            'metric_code',
            unique=True,
        ),
    )


METHOD_YANDEX_PAY = 'yandex_pay'


class ManualPaymentAmount(Base):
    """Monthly payment-method total entered by hand, for methods YClients does not report.

    Separate from `manual_fact_metrics`: that table is per staff row (`staff_id NOT NULL`),
    while a payment total belongs to a branch and a month.
    """

    __tablename__ = 'manual_payment_amounts'

    id = Column(Integer, primary_key=True, autoincrement=True)
    period_start = Column(Date, nullable=False)
    period_end = Column(Date, nullable=False)
    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), nullable=False, index=True)
    method_code = Column(String(32), nullable=False)
    amount = Column(Numeric(14, 2), nullable=False)
    # Last day the amount covers: it is entered for the month from the 1st, but possibly before the month is over.
    data_through = Column(Date, nullable=False)
    source = Column(String, default='dashboard')
    updated_at = Column(DateTime, nullable=False)
    # No FK, same reason as `ManualFactMetric.updated_by_user_id`.
    updated_by_user_id = Column(Integer, nullable=True)

    __table_args__ = (
        Index(
            'uq_manual_payment_amounts_period_company_method',
            'period_start',
            'company_id',
            'method_code',
            unique=True,
        ),
        CheckConstraint('amount >= 0', name='ck_manual_payment_amounts_amount_non_negative'),
        CheckConstraint(
            'data_through BETWEEN period_start AND period_end',
            name='ck_manual_payment_amounts_data_through_in_period',
        ),
    )


class ManualPaymentDailyAmount(Base):
    """Yandex Pay entered by hand per day and staff row, from `payment_methods.DAILY_ENTRY_FROM` on.

    Months before that are monthly branch totals in `manual_payment_amounts`.
    """

    __tablename__ = 'manual_payment_daily_amounts'

    id = Column(Integer, primary_key=True, autoincrement=True)
    day = Column(Date, nullable=False)
    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), nullable=False, index=True)
    staff_id = Column(Integer, ForeignKey('staff.id'), nullable=False, index=True)
    method_code = Column(String(32), nullable=False)
    amount = Column(Numeric(14, 2), nullable=False)
    source = Column(String, default='dashboard')
    updated_at = Column(DateTime, nullable=False)
    # No FK, same reason as `ManualFactMetric.updated_by_user_id`.
    updated_by_user_id = Column(Integer, nullable=True)

    __table_args__ = (
        Index(
            'uq_manual_payment_daily_day_company_staff_method',
            'day',
            'company_id',
            'staff_id',
            'method_code',
            unique=True,
        ),
        CheckConstraint('amount >= 0', name='ck_manual_payment_daily_amount_non_negative'),
    )


class PortalAccount(Base):
    """Logical owner account for the product portal (future multi-tenant)."""

    __tablename__ = 'portal_accounts'
    __table_args__ = {'schema': SYSTEM_SCHEMA}

    id = Column(Integer, primary_key=True, autoincrement=True)
    label = Column(String(255), nullable=False, default='default')
    is_demo = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False)


class PortalBranch(Base):
    """Maps a portal account to YClients companies (salon branches)."""

    __tablename__ = 'portal_branches'
    __table_args__ = (
        Index('ix_portal_branches_portal_account_id', 'portal_account_id'),
        Index('ix_portal_branches_company_id', 'company_id', unique=True),
        UniqueConstraint('portal_account_id', 'company_id', name='uq_portal_branch_account_company'),
        {'schema': SYSTEM_SCHEMA},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    portal_account_id = Column(
        Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_accounts.id', ondelete='CASCADE'), nullable=False
    )
    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), nullable=False)
    # Owner-chosen position in branch lists; NULL falls back to the opening-date order.
    sort_order = Column(Integer, nullable=True)


# `admin` and `barber` are one level of access under two names: the person adding the
# account picks the one that matches the job, so a front-desk login is not mistaken for
# a chair. Ranks live in auth_hierarchy.ROLE_LEVEL, where the two share a rank.
PORTAL_ROLES = ('platform_admin', 'owner', 'branch_admin', 'manager', 'admin', 'barber')
# Roles whose synthetic `staff` mirror row (`portal_staff_sync`) is an account, not a person of the branch:
# no analytics counts it as staff. `admin` and `barber` mirrors do stay staff.
PORTAL_MIRROR_POSITIONS = frozenset(PORTAL_ROLES) - {'admin', 'barber'}

# YClients keeps service rows in `staff`: the waiting list and «Администратор…» placeholders. They are nobody's chair,
# so analytics skips them and no portal account can be made for or linked to them. One rule, whatever reads it.
WAITLIST_STAFF_NAME = 'лист ожидания'
ADMIN_PLACEHOLDER_STAFF_PREFIX = 'администратор'


def is_waitlist_staff_name(value) -> bool:
    return str(value or '').strip().casefold() == WAITLIST_STAFF_NAME


def is_admin_placeholder_staff_name(value) -> bool:
    return str(value or '').strip().casefold().startswith(ADMIN_PLACEHOLDER_STAFF_PREFIX)


def is_service_staff_name(value) -> bool:
    return is_waitlist_staff_name(value) or is_admin_placeholder_staff_name(value)


class PortalMetricVisibility(Base):
    """Per-tenant owner settings of a subordinate role: visible money metrics and capability switches."""

    __tablename__ = 'portal_metric_visibility'
    __table_args__ = (
        Index('uq_portal_metric_visibility_account_role', 'portal_account_id', 'role', unique=True),
        {'schema': SYSTEM_SCHEMA},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    portal_account_id = Column(
        Integer,
        ForeignKey(f'{SYSTEM_SCHEMA}.portal_accounts.id', ondelete='CASCADE'),
        nullable=False,
    )
    role = Column(String(32), nullable=False)
    visible_codes = Column(JSON, nullable=False, default=list)
    # `{capability code: bool}` of `role_capabilities`; NULL = the role's defaults.
    capability_overrides = Column(JSON(none_as_null=True), nullable=True)
    updated_at = Column(DateTime, nullable=False)


class PortalUser(Base):
    """Product portal user account (login + role-based access)."""

    __tablename__ = 'portal_users'
    __table_args__ = {'schema': SYSTEM_SCHEMA}

    id = Column(Integer, primary_key=True, autoincrement=True)
    portal_account_id = Column(Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_accounts.id'), index=True)
    email = Column(String(255), nullable=False, unique=True)
    password_hash = Column(String(255), nullable=False)
    full_name = Column(String(255))
    role = Column(String(32), nullable=False, default='barber', index=True)
    is_active = Column(Boolean, nullable=False, default=True)
    is_demo = Column(Boolean, nullable=False, default=False)
    email_verified_at = Column(DateTime)
    password_changed_at = Column(DateTime)
    created_at = Column(DateTime, nullable=False)
    last_login_at = Column(DateTime)
    # Bumped on password change or logout-all; embedded in every JWT as the `tv`
    # claim so token comparison invalidates every live access token at once.
    token_version = Column(Integer, nullable=False, default=0)
    password_reset_sent_at = Column(DateTime)
    onboarding_completed_at = Column(DateTime)


class PortalRefreshToken(Base):
    """Long-lived refresh tokens with device metadata for the «active sessions» UI."""

    __tablename__ = 'portal_refresh_tokens'
    __table_args__ = (
        Index('ix_portal_refresh_tokens_user_state', 'user_id', 'last_used_at'),
        Index('ix_portal_refresh_tokens_previous_hash', 'previous_token_hash'),
        {'schema': SYSTEM_SCHEMA},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_users.id', ondelete='CASCADE'), nullable=False)
    token_hash = Column(String(64), nullable=False, unique=True)
    expires_at = Column(DateTime, nullable=False)
    last_used_at = Column(DateTime)
    user_agent = Column(String(500))
    device_label = Column(String(100))
    ip_hash = Column(String(64))
    created_at = Column(DateTime, nullable=False)
    # The token this session held before its last rotation, kept to tell a lost response
    # (retry within the grace window) from a replayed, possibly stolen, token.
    previous_token_hash = Column(String(64))
    rotated_at = Column(DateTime)


class PortalUserBranch(Base):
    """Branch (company) access granted to a portal user."""

    __tablename__ = 'portal_user_branches'
    __table_args__ = (
        Index('ix_portal_user_branches_user_id', 'user_id'),
        Index('ix_portal_user_branches_company_id', 'company_id'),
        UniqueConstraint('user_id', 'company_id', name='uq_portal_user_branch'),
        {'schema': SYSTEM_SCHEMA},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_users.id', ondelete='CASCADE'), nullable=False)
    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), nullable=False)


class PortalEmailToken(Base):
    """One-time tokens for email verification and password reset."""

    __tablename__ = 'portal_email_tokens'
    __table_args__ = {'schema': SYSTEM_SCHEMA}

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(
        Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_users.id', ondelete='CASCADE'), nullable=False, index=True
    )
    token_hash = Column(String(64), nullable=False, unique=True)
    purpose = Column(String(16), nullable=False)
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime)
    created_at = Column(DateTime, nullable=False)


class YClientsCredential(Base):
    """Encrypted YClients API credentials managed by portal super admins."""

    __tablename__ = 'yclients_credentials'
    __table_args__ = {'schema': SYSTEM_SCHEMA}

    id = Column(Integer, primary_key=True, autoincrement=True)
    portal_account_id = Column(Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_accounts.id'), nullable=False, index=True)
    title = Column(String(255), nullable=False)
    # The three secrets of the old scheme (partner token + a user's login); NULL on a credential made for the JWT one.
    partner_token_encrypted = Column(Text)
    login_encrypted = Column(Text)
    password_encrypted = Column(Text)
    # Application token (JWT) of the scheme YClients moves partners to on 2027-01-25. When set it is the only secret
    # read; the three above stay stored as the way back until YClients switches them off.
    app_token_encrypted = Column(Text)
    app_token_expires_at = Column(DateTime)
    is_active = Column(Boolean, nullable=False, default=True)
    last_used_at = Column(DateTime)
    last_error_at = Column(DateTime)
    last_error = Column(Text)
    needs_reauth = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)


class YClientsCredentialCompany(Base):
    """Assigns one YClients credentials set to one company/branch."""

    __tablename__ = 'yclients_credential_companies'
    __table_args__ = (
        Index('ix_yclients_credential_companies_credential_id', 'credential_id'),
        Index('ix_yclients_credential_companies_company_id', 'company_id', unique=True),
        {'schema': SYSTEM_SCHEMA},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    credential_id = Column(
        Integer,
        ForeignKey(f'{SYSTEM_SCHEMA}.yclients_credentials.id', ondelete='CASCADE'),
        nullable=False,
    )
    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), nullable=False)


# The first `system` tables were built by create_all, which put the schema in the index name
# (`ix_system_sync_runs_status`); every later `system` index was written by a migration without it. Both names exist in
# the database, so the older ones are declared by hand instead of through `index=True` (the naming convention above
# produces the shorter form).
class SyncState(Base):
    __tablename__ = 'sync_state'
    __table_args__ = (
        Index('ix_system_sync_state_updated_at', 'updated_at'),
        {'schema': SYSTEM_SCHEMA},
    )

    key = Column(String, primary_key=True)
    value = Column(String)
    updated_at = Column(DateTime)


class SyncRun(Base):
    __tablename__ = 'sync_runs'
    __table_args__ = (
        Index('ix_system_sync_runs_trigger_type', 'trigger_type'),
        Index('ix_system_sync_runs_mode', 'mode'),
        Index('ix_system_sync_runs_status', 'status'),
        Index('ix_system_sync_runs_started_at', 'started_at'),
        Index('ix_system_sync_runs_finished_at', 'finished_at'),
        {'schema': SYSTEM_SCHEMA},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    trigger_type = Column(String, nullable=False)
    mode = Column(String, nullable=False)
    status = Column(String, nullable=False)
    initiator = Column(String)
    started_at = Column(DateTime, nullable=False)
    finished_at = Column(DateTime)
    log_path = Column(String)
    message = Column(Text)


class SyncJob(Base):
    __tablename__ = 'sync_jobs'
    __table_args__ = (
        Index('ix_system_sync_jobs_mode', 'mode'),
        Index('ix_system_sync_jobs_status', 'status'),
        Index('ix_system_sync_jobs_requested_at', 'requested_at'),
        Index('ix_system_sync_jobs_started_at', 'started_at'),
        Index('ix_system_sync_jobs_finished_at', 'finished_at'),
        Index('ix_system_sync_jobs_run_id', 'run_id'),
        {'schema': SYSTEM_SCHEMA},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    mode = Column(String, nullable=False)
    initiator = Column(String)
    status = Column(String, nullable=False)
    portal_account_id = Column(Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_accounts.id'), index=True)
    credential_id = Column(
        Integer, ForeignKey(f'{SYSTEM_SCHEMA}.yclients_credentials.id', ondelete='SET NULL'), index=True
    )
    company_ids = Column(JSON)
    progress_pct = Column(Integer, nullable=False, default=0)
    current_stage = Column(String)
    step_results = Column(JSON)
    requested_at = Column(DateTime, nullable=False)
    started_at = Column(DateTime)
    finished_at = Column(DateTime)
    run_id = Column(Integer, ForeignKey(f'{SYSTEM_SCHEMA}.sync_runs.id'))
    error_message = Column(Text)


class SyncJobEvent(Base):
    __tablename__ = 'sync_job_events'
    __table_args__ = (
        Index('ix_sync_job_events_job_id_created_at', 'job_id', 'created_at'),
        {'schema': SYSTEM_SCHEMA},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(
        Integer, ForeignKey(f'{SYSTEM_SCHEMA}.sync_jobs.id', ondelete='CASCADE'), nullable=False, index=True
    )
    portal_account_id = Column(Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_accounts.id'), index=True)
    credential_id = Column(
        Integer, ForeignKey(f'{SYSTEM_SCHEMA}.yclients_credentials.id', ondelete='SET NULL'), index=True
    )
    company_id = Column(Integer, ForeignKey('companies.id'), index=True)
    stage_key = Column(String, index=True)
    status = Column(String, nullable=False, index=True)
    elapsed_seconds = Column(Float)
    message = Column(Text)
    payload = Column(JSON)
    created_at = Column(DateTime, nullable=False, index=True)


class ReportUsageEvent(Base):
    """One opening of a report by a signed-in tenant user (written by `report_usage.record_report_usage`).

    An append-only analytics log, so it carries no foreign keys: a user or account that is deleted
    later must not erase or block the history, and a failed insert must never be able to reach the
    request that produced it. `usage_day` is the branch-time business day of `created_at` (naive UTC).
    `staff_filter` records what the client asked for, before a personal role is clamped to its own row.
    """

    __tablename__ = 'report_usage_events'
    __table_args__ = (
        Index('ix_report_usage_events_account_created', 'portal_account_id', 'created_at'),
        Index('ix_report_usage_events_created', 'created_at'),
        {'schema': SYSTEM_SCHEMA},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    portal_account_id = Column(Integer, nullable=False)
    user_id = Column(Integer, nullable=False)
    role = Column(String(32), nullable=False)
    report_id = Column(String(64), nullable=False)
    requested_report_id = Column(String(64))
    created_at = Column(DateTime, nullable=False)
    usage_day = Column(Date, nullable=False)
    duration_ms = Column(Integer, nullable=False)
    status_code = Column(SmallInteger, nullable=False)
    source_status = Column(String(16))
    compare_used = Column(Boolean, nullable=False)
    staff_filter = Column(Boolean, nullable=False)
    company_filter = Column(Boolean, nullable=False)
    granularity = Column(String(8))
    period_days = Column(Integer)
    period_preset = Column(String(16))


class PortalAuditEvent(Base):
    __tablename__ = 'portal_audit_events'
    __table_args__ = (
        Index('ix_portal_audit_events_account_created', 'portal_account_id', 'created_at'),
        Index('ix_portal_audit_events_actor_created', 'actor_user_id', 'created_at'),
        {'schema': SYSTEM_SCHEMA},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    actor_user_id = Column(Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_users.id', ondelete='SET NULL'), index=True)
    portal_account_id = Column(Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_accounts.id'), index=True)
    action = Column(String, nullable=False, index=True)
    target_type = Column(String, index=True)
    target_id = Column(String, index=True)
    metadata_json = Column(JSON)
    created_at = Column(DateTime, nullable=False, index=True)


class ClientCallMark(Base):
    """How one call to a client went, marked on the «Клиенты» lists (`client_calls.py`).

    The person is stored the way `client_statuses` names one (`portal_account_id`, `solo_branch_id`, `person_key`:
    the three parts of its `PersonKey`), so a list finds its marks by plain equality. Everything else but the outcome
    is what the server itself knew at that moment. Rows are never updated: a correction is a later mark, and a
    cancelled mark is deleted (`client_call.cancelled` in the audit events keeps the trace).
    """

    __tablename__ = 'client_call_marks'
    __table_args__ = (
        Index('ix_client_call_marks_account_last_visit', 'portal_account_id', 'last_visit'),
        Index('ix_client_call_marks_company_day', 'company_id', 'mark_day'),
        {'schema': SYSTEM_SCHEMA},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    # NULL for a branch outside any network: such a branch is a network of its own, named by `solo_branch_id`.
    portal_account_id = Column(Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_accounts.id', ondelete='CASCADE'))
    solo_branch_id = Column(Integer, nullable=False, default=0)
    # The phone without its leading plus, or `card:<id>` for a card that has no usable phone.
    person_key = Column(String, nullable=False)
    # The card and branch of the person's latest visit then. No FK on the card: the sync drops cards YClients deleted.
    client_id = Column(Integer, nullable=False)
    company_id = Column(Integer, ForeignKey('companies.id', ondelete='CASCADE'), nullable=False)
    outcome = Column(String(16), nullable=False)
    # The first branch day the mark no longer hides the person; NULL — only a new visit brings them back. Stored, not
    # derived: a changed constant of the rule must not move the marks already made.
    return_on = Column(Date)
    # The person as the status rule read them on `mark_day`. `last_visit` is also the pause the mark belongs to:
    # a later visit ends it.
    status = Column(String(16), nullable=False)
    visit_days = Column(Integer, nullable=False)
    days_since = Column(Integer, nullable=False)
    rhythm_days = Column(Integer)
    last_visit = Column(Date, nullable=False)
    marked_at = Column(DateTime, nullable=False)
    mark_day = Column(Date, nullable=False)
    # The mark outlives the account of its author; the name is kept as it was, so history still says who called.
    author_user_id = Column(Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_users.id', ondelete='SET NULL'), index=True)
    author_name = Column(String(255))


class ClientCallHoldout(Base):
    """One stretch of days a network's «каждый пятый без звонка» switch was on (`client_calls.switch_call_holdout`).

    While a row is open (`ended_on` is NULL) the network leaves every `CALL_HOLDOUT_SHARE`-th pause that reaches
    «остывает» without a call (`client_statuses.is_held`). Who is left is not stored anywhere: it follows from the
    person, their latest visit and `started_on`. Closed rows stay, so the report on calls can still tell which
    pauses were watched and from which day.
    """

    __tablename__ = 'client_call_holdouts'
    __table_args__ = {'schema': SYSTEM_SCHEMA}

    id = Column(Integer, primary_key=True, autoincrement=True)
    portal_account_id = Column(
        Integer, ForeignKey(f'{SYSTEM_SCHEMA}.portal_accounts.id', ondelete='CASCADE'), nullable=False, index=True
    )
    # Branch days: the switch was turned on, and off (everybody is back in the lists on that day). Who turned it is
    # in the audit events.
    started_on = Column(Date, nullable=False)
    ended_on = Column(Date)
    started_at = Column(DateTime, nullable=False)
    ended_at = Column(DateTime)
