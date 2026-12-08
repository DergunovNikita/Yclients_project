# 12. Модели совпадают с мигрированной схемой

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P2 | M | низкий | 01 | AU-4 |

## Проблема

Тестовая PostgreSQL-база и `scripts/bootstrap_db.py` строят схему из метаданных моделей (`create_all` + stamp head): миграция
`0001` тоже строит таблицы по **текущим** моделям, поэтому проиграть миграции с пустой базы нельзя (AGENTS.md, «Migrations»).
Значит, всё, чего в моделях нет, не попадает в тестовую БД, а то, что есть только в моделях, — не существует на проде. Сверка
`alembic.autogenerate.compare_metadata` (с `compare_type=True`, `include_schemas=True`) модели против локальной копии прода даёт
ровно **70** расхождений: 12 add_fk + 12 remove_fk + 25 add_index + 2 remove_constraint + 19 remove_index. Практический вред:
- в боевой базе FK с `ON DELETE CASCADE`, в тестовой — без; тест удаления филиала/сотрудника/тенанта проходит или не проходит
  не по тем правилам, что на проде;
- на проде есть уникальные ограничения, которых нет в моделях — тест, вставляющий дубль, проходит на тестовой БД и падает на проде;
- имена индексов расходятся, поэтому следующий `alembic revision --autogenerate` предложит удалить и пересоздать 19 индексов.

Правка — привести **модели** к проду (прод уже в целевом состоянии), миграций не нужно.

## Где

Воспроизведение: скрипт `/private/tmp/claude-501/s/708351201001/scratchpad/td/au_drift.py` (переменная `AU_URL`, read-only
подключение к локальной копии). Сверять после `./scripts/local-db-refresh.sh` и `python migrate.py`.

**1. FK `ondelete='CASCADE'` есть в БД, нет в моделях** (адреса — по имени класса, номера строк `models.py` приблизительны):
- `AccountCatalog` (~246), `GoodCategoryCatalog` (~261), `GoodCatalog` (~275), `ServiceCatalog` (~88), `ServiceCategoryCatalog` (~103) —
  `company_id`;
- `PlanBranchSetting.company_id` (~498); `PlanStaffInput` `company_id` и `staff_id` (~523-524);
  `ManualFactMetric` `company_id` и `staff_id` (~554-555);
- `PortalBranch` `portal_account_id` и `company_id` (~673-674).
Всего 12 внешних ключей. Точные строки уточнить перед правкой.

**2. Уникальные ограничения, потерянные моделями (2 remove_constraint):**
- `portal_branches`: `uq_portal_branch_account_company (portal_account_id, company_id)`;
- `portal_user_branches`: `uq_portal_user_branch (user_id, company_id)`.
Объявить в `__table_args__` как `UniqueConstraint(..., name='…')` с **теми же именами**. (`portal_branches.company_id` уже имеет
уникальный индекс `ix_portal_branches_company_id`.)

**3. 19 пар «имя индекса»:** колонки с `index=True` на таблицах `schema='system'` получают в метаданных имя
`ix_system_<таблица>_<колонка>`, а в БД — `ix_<таблица>_<колонка>`. Таблицы: `portal_users`, `portal_email_tokens`,
`portal_audit_events`, `yclients_credentials`, `sync_jobs`, `sync_job_events`. Самая маленькая правка — соглашение об именах
на уровне `Base`:
```python
Base = declarative_base(metadata=MetaData(naming_convention={'ix': 'ix_%(table_name)s_%(column_0_name)s'}))
```
Оно касается только безымянных индексов из `index=True`; явные `Index('имя', …)` сохраняют имя.

**4. 6 индексов только в моделях, ни одна миграция их не создавала** (grep по `alembic/` пуст): `ix_account_catalog_type`,
`ix_good_catalog_barcode`, `ix_good_catalog_category_id`, `ix_good_catalog_last_change_date`,
`ix_good_category_catalog_parent_category_id`, `ix_service_catalog_category_title`. Запросов, которым они нужны, нет; таблицы
крошечные (на локальной копии: `account_catalog` 16 строк, `good_catalog` 166, `good_category_catalog` 31, `service_catalog` 761).
Видимые обращения: `kpi_group_admin.py:~315, 334` (ORDER BY `category_title`), `dashboard_service.py:~1108` (join по `category_id`),
группировка по `AccountCatalog.type` (~1579-1604) — на таких объёмах индекс ничего не даёт. **Решение: убрать `index=True`
из моделей, миграцию не писать** (создавать индексы на проде ради нулевого выигрыша не нужно).

Для FK и уникальности миграции **не нужны**: прод уже такой. Поведенчески меняется только то, что строит `create_all` на тестовой
PG-базе и в `bootstrap_db` (на пустой боевой базе — чистый стенд получит каскады как на проде). Тесты на SQLite не меняются: FK там выключены.

## Что сделать

1. (Опора — задача 01: PG-тесты в CI и защита тестовой БД.) Сначала зафиксировать список расхождений: запустить `au_drift.py`
   на локальной копии прода → 70 строк в файл-«до».
2. Править `models.py` по пунктам 1-4 одним коммитом на пункт (или двумя: FK+уникальность и индексы).
3. После каждого коммита повторять сверку: счётчик падает 70 → 46 (FK: каждая смена `ondelete` — пара remove+add, 24 записи) → 44 (уникальные) → 6 (имена: 19 remove_index + 19 add_index) → 0 (6 индексов только в моделях).
   Ожидаемый остаток — пустой, кроме явного списка допустимых отличий (если окажется, например, расхождение типов — внести в
   allow-list с комментарием, не править схему прода).
4. Прогнать `.venv/bin/python -m pytest tests/ -q` и PG-интеграцию на `yclients_pg_test`:
   `TEST_DATABASE_URL=postgresql+psycopg2://<user>@127.0.0.1:5433/yclients_pg_test .venv/bin/python -m pytest tests/test_postgres_integration.py`.
5. Защита от повторного дрейфа — вариант **A** (рекомендуется сейчас): превратить `au_drift.py` в `scripts/check_schema_drift.py`
   (allow-list внутри, ненулевой код выхода при расхождениях) и PG-тест, читающий `SCHEMA_DRIFT_DATABASE_URL`
   (read-only, пропускается без переменной). Запускать после репетиции `python migrate.py` на локальной копии; упомянуть
   в `scripts/preflight.sh` и AGENTS.md. Слабое место: в CI ценности нет.
   Вариант **B** (решение владельца): в репозитории лежит нормализованный JSON-снимок схемы мигрированной БД (колонки,
   nullability, FK с `ondelete`, уникальные ограничения, имена индексов) плюс `alembic_version`; обычный unit-тест строит то же
   из `models.Base.metadata`, сравнивает за вычетом allow-list и проверяет, что версия снимка равна head `ScriptDirectory`
   (новая миграция заставляет обновить снимок). Работает в CI на SQLite, но каждый PR с миграцией несёт ещё один файл.

## Тесты (сначала)

- Характеризация: сохранить вывод сверки «до» (70 расхождений) — это красный тест варианта A; после правки он должен стать
  пустым.
- Эндпоинтный тест на каскад (PG, `*_test`): удаление строки `companies` / `staff` / `portal_accounts` в тестовой БД
  удаляет зависимые `plan_*`, `manual_fact_metrics`, `portal_branches` (как на проде). Использовать существующую фикстуру
  `pg_session_factory` из `tests/test_postgres_integration.py` (она дропает схемы и вызывает `bootstrap_database`).
- Тест уникальности: вставка второй пары `(portal_account_id, company_id)` в `portal_branches` → `IntegrityError` (PG).
- Существующие SQLite-тесты обязаны остаться зелёными без правок.

## Подводные камни

- Нельзя «проверить миграции с нуля»: `0001` строит из моделей. Не пытаться заменить это тестом replay.
- `naming_convention` на `MetaData` меняет имена **безымянных** ограничений тоже, если вы зададите ключи `fk`/`uq`/`ck`: задавать
  **только** `ix`, иначе пересоздадутся имена FK/PK и сверка выдаст новый шум.
- После смены `ondelete` ORM-поведение при `session.delete` не меняется, но `create_all` на PG создаёт каскады — убедитесь,
  что тесты, ожидавшие `IntegrityError` при удалении родителя, не завязаны на отсутствие каскада.
- Не создавать индексы на проде ради совпадения: правка шага 4 — удалить `index=True`, а не добавлять миграцию.
- Прод-проверки (структура боевой БД) — только по явной команде владельца; сверка идёт по локальной копии.
- Таблицы в схеме `system` и `public` сравниваются с `include_schemas=True`; не забыть передать оба имени схем.

## Готово, когда

- [ ] `scripts/check_schema_drift.py` (или `au_drift.py`) на свежей локальной копии после `python migrate.py` — 0 расхождений
  вне allow-list.
- [ ] `.venv/bin/python -m pytest tests/ -q` и PG-интеграция на `yclients_pg_test` зелёные.
- [ ] `alembic revision --autogenerate` на копии не предлагает ничего (проверка вручную, ревизию не коммитить).
- [ ] AGENTS.md («Migrations») дополнен строкой про сверку моделей и боевой схемы.

## Не делать

- Не писать миграцию ради индексов или FK — прод уже в нужном состоянии.
- Не переписывать `0001`, не сквошить миграции, не пытаться сделать replay с пустой БД (см. задачу 13, пункт OP-11).
- Не вводить Alembic-check в CI поверх пустой SQLite — сверка осмысленна только против мигрированной БД.
- Не менять типы колонок «заодно».
