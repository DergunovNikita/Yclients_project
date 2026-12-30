"""Request bodies of the dashboard routes."""

import re
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, Field, StrictBool, StrictInt, model_validator

from api_types import INT32_MAX, INT32_MIN, MAX_BODY_ITEMS, Int32Id
from client_statuses import CALL_OUTCOMES


class MetricVisibilityPayload(BaseModel):
    role: str
    visible_codes: list[str] = Field(max_length=MAX_BODY_ITEMS)
    # `None` leaves the stored switches alone (a client that predates them); a dict replaces them.
    capabilities: dict[str, StrictBool] | None = Field(default=None, max_length=MAX_BODY_ITEMS)


class BranchOrderPayload(BaseModel):
    # A tenant has a handful of branches; the cap only keeps an absurd body from reaching the comparison.
    company_ids: list[Int32Id] = Field(max_length=1000)


class ManualFactItem(BaseModel):
    company_id: Int32Id
    staff_id: Int32Id
    # Strict: lax float parsing turns `true` into one review.
    value: float | None = Field(None, strict=True)
    # What the last GET showed for this row: the save is an edit only where `value` differs.
    previous_value: float | None = Field(None, strict=True)


MAX_FILTER_IDS = 200


class BranchGroupPayload(BaseModel):
    """An editor's branch filter: one id as `company_id`, or `company_ids`; both together is a 400."""

    company_id: Int32Id | None = None
    company_ids: list[Int32Id] | None = Field(None, max_length=MAX_FILTER_IDS)


class ScopedEditorPayload(BranchGroupPayload):
    """The branch filter plus the staff filter, with the same one-or-list spelling."""

    staff_id: Int32Id | None = None
    staff_ids: list[Int32Id] | None = Field(None, max_length=MAX_FILTER_IDS)


class ManualFactsPayload(ScopedEditorPayload):
    day: str
    items: list[ManualFactItem] = Field(max_length=MAX_BODY_ITEMS)


ISO_DAY = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def _iso_day(value: Any) -> Any:
    """Only a 'YYYY-MM-DD' string is a day: lax date parsing would also take a number as a timestamp."""
    if value is None:
        return None
    if isinstance(value, str) and ISO_DAY.match(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError('must be an ISO date (YYYY-MM-DD)')


IsoDay = Annotated[date | None, BeforeValidator(_iso_day)]


class YandexPayItem(BaseModel):
    company_id: Int32Id
    # Strict: lax float parsing turns `true` into one rouble.
    value: float | None = Field(None, strict=True)
    previous_value: float | None = Field(None, strict=True)
    # The last day `value` covers; the optimistic lock is the pair, so the date has its previous twin.
    data_through: IsoDay = None
    previous_data_through: IsoDay = None


class YandexPayPayload(BranchGroupPayload):
    month: str
    items: list[YandexPayItem] = Field(max_length=MAX_BODY_ITEMS)


class YandexPayDailyItem(BaseModel):
    company_id: Int32Id
    staff_id: Int32Id
    # Strict: lax float parsing turns `true` into one rouble.
    value: float | None = Field(None, strict=True)
    previous_value: float | None = Field(None, strict=True)


class YandexPayDailyPayload(ScopedEditorPayload):
    day: str
    items: list[YandexPayDailyItem] = Field(max_length=MAX_BODY_ITEMS)


RETIRED_GROUP_PCT_FIELDS = frozenset({'wax_pct', 'head_care_pct', 'face_care_pct', 'camouflage_pct'})


class PlanSettingsBranchPayload(BaseModel):
    company_id: Int32Id
    # KPI group id (as a string) -> percent of the branch's visits planned for the group.
    group_pcts: dict[str, Any] = Field(default_factory=dict, max_length=MAX_BODY_ITEMS)
    cosmo_pct: Any = None
    opz_pct: Any = None
    cosmo_price: Any = None

    @model_validator(mode='before')
    @classmethod
    def reject_retired_group_percents(cls, data):
        # A stale tab still sending `wax_pct` must fail loudly, not lose the percent silently. Other unknown keys
        # (the editor posts back what GET returned) stay ignored, as in the other payloads.
        if isinstance(data, dict) and (retired := RETIRED_GROUP_PCT_FIELDS & data.keys()):
            raise ValueError(f'{sorted(retired)[0]} is replaced by group_pcts')
        return data


class PlanSettingsStaffPayload(BaseModel):
    company_id: Int32Id
    staff_id: Int32Id
    staff_category: str
    clients: Any = None
    avg_check_total: Any = None
    reviews_qty: Any = None
    cosmo_qty: Any = None
    extra_services_qty: Any = None
    extra_services_pct: Any = None


class PlanSettingsPayload(BaseModel):
    month: str
    copy_from: str | None = Field(None, pattern=r'^\d{4}-(0[1-9]|1[0-2])$')
    branches: list[PlanSettingsBranchPayload] = Field(max_length=MAX_BODY_ITEMS)
    staff: list[PlanSettingsStaffPayload] = Field(max_length=MAX_BODY_ITEMS)


class ServiceManagementRowChange(BaseModel):
    company_id: Int32Id
    service_id: Int32Id
    kpi_group_id: Int32Id | None  # required; null stores the service as reviewed without a group


class ServiceManagementPayload(BaseModel):
    row_changes: list[ServiceManagementRowChange] = Field(default_factory=list, max_length=MAX_BODY_ITEMS)

    @model_validator(mode='after')
    def validate_unique_targets(self):
        row_keys = [(item.company_id, item.service_id) for item in self.row_changes]
        if len(row_keys) != len(set(row_keys)):
            raise ValueError('duplicate service row change')
        return self


class KpiGroupCreatePayload(BaseModel):
    title: str
    counts_as_extra: StrictBool = True


class KpiGroupChange(BaseModel):
    id: Int32Id
    title: str | None = None
    counts_as_extra: StrictBool | None = None
    is_active: StrictBool | None = None
    sort_order: StrictInt | None = Field(None, ge=INT32_MIN, le=INT32_MAX)

    @model_validator(mode='before')
    @classmethod
    def reject_explicit_null(cls, data):
        if isinstance(data, dict) and any(value is None for value in data.values()):
            raise ValueError('null is not a value; omit the field to leave it unchanged')
        return data


class KpiGroupsPayload(BaseModel):
    changes: list[KpiGroupChange] = Field(default_factory=list, max_length=MAX_BODY_ITEMS)

    @model_validator(mode='after')
    def validate_unique_ids(self):
        ids = [item.id for item in self.changes]
        if len(ids) != len(set(ids)):
            raise ValueError('duplicate group id')
        return self


class ClientCallPayload(BaseModel):
    """How a call to a client of the «Клиенты» lists went. The server works out everything else about the mark."""

    # The card of the list row.
    client_id: Int32Id
    outcome: Literal[CALL_OUTCOMES]
    # The day the client asked to be called on: with «перезвонить» and only with it.
    callback_day: IsoDay = None


class ClientCallHoldoutPayload(BaseModel):
    """The network's «каждый пятый без звонка» switch. Strict: lax parsing would read `"false"` or `0` as a choice."""

    enabled: StrictBool
