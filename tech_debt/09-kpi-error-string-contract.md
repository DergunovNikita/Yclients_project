# 09. Тексты ошибок KPI-групп — контракт с фронтом

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P2 | S | низкий | — | RP-5 |

## Проблема

AGENTS.md («KPI-группы услуг», «Английские тексты ошибок — контракт с фронтом») прямо говорит: фронт ветвится по английским
строкам `detail`, и правка строки требует правки `web/`. Но строки живут литералами в трёх файлах, а тест проверяет только одну
из них. Опечатка или «причёсывание» формулировки в `kpi_group_admin.py` / `dashboard_service.py` ничего не уронит в CI, а на
сайте тихо сломает ветку фронта: вместо «перечитать каталог» человек увидит общий баннер, а устаревшая вкладка продолжит слать
запрос. Одна константа (`KPI_GROUPS_CONFLICT_DETAIL`) уже вынесена — остальные нужно довести до того же вида и закрыть тестом.

## Где

Строки (бэкенд):
- `'an active group with this title already exists'` — `kpi_group_admin.py` (`_assert_title_free`, ~104; ещё ~220). Бросается как
  `ValueError`, роутер превращает в 400 через `_value_error_as_400`.
- `'unknown or inactive KPI group for this branch'` — `kpi_group_admin.py` (~472). Уже проверяется в
  `tests/test_kpi_group_api.py:~281`.
- `'KPI group not found'` — `dashboard_routes.py` (`dashboard_kpi_groups_save`, ветка `except KpiGroupNotFound`, ~856). Само
  исключение несёт текст `'unknown KPI group'` (`kpi_group_admin.py:~192`) — он нигде не читается.
- `f'unknown KPI group {group_id} for company {row["company_id"]}'` — `dashboard_service.py` (сохранение плана, ~7611).
- `KPI_GROUPS_CONFLICT_DETAIL` — `kpi_group_admin.py:~32`; уже константа, фронт ветвится по самому статусу 409.

Где читает фронт (`web/src/kpiGroups.js`): `kpiGroupsStateStale`, `kpiGroupErrorKey`, `planSettingsGroupGone`; для плана —
регулярка `STALE_PLAN_GROUP_DETAIL = /^unknown KPI group \d+ for company \d+$/`.

Тесты, которые проходят эти ветки, но `detail` не сверяют (кроме одной строки):
`tests/test_kpi_group_api.py` (~350 `test_an_empty_too_long_or_duplicate_title_is_a_400`, ~421 коллизия при возврате из архива,
~435 группа другого тенанта → 404), `tests/test_kpi_group_plan.py` (~300 чужая группа → 400).

## Что сделать

1. Завести константы в `kpi_groups.py`: этот модуль уже импортируют и `dashboard_service.py` (~89), и `kpi_group_admin.py` (~27), а сам
   он не импортирует ни одного из них — цикла не будет. Для плана — шаблон с `.format(group_id=…, company_id=…)`:
   ```python
   KPI_GROUP_TITLE_TAKEN_DETAIL = 'an active group with this title already exists'
   KPI_GROUP_UNAVAILABLE_DETAIL = 'unknown or inactive KPI group for this branch'
   KPI_GROUP_NOT_FOUND_DETAIL = 'KPI group not found'
   PLAN_KPI_GROUP_GONE_DETAIL = 'unknown KPI group {group_id} for company {company_id}'
   ```
   `KPI_GROUPS_CONFLICT_DETAIL` перенести туда же (и оставить реэкспорт в `kpi_group_admin`, если на него ссылаются тесты).
2. Заменить литералы константами во всех местах выше. Тексты **не менять**.
3. Тесты (см. ниже). Дополнительно — один «страж контракта»: питоновский тест читает исходник `web/src/kpiGroups.js` и проверяет,
   что каждая из констант встречается в нём (для шаблона — по префиксу `unknown KPI group`). Он ловит правку одной стороны.
   Это единственный тест, читающий исходник фронта; он проверяет договорённость между слоями, а не оформление.
4. В AGENTS.md («Английские тексты ошибок — контракт с фронтом») назвать константы и модуль `kpi_groups.py`; строки как были.

## Тесты (сначала)

До правки — эндпоинт-тесты на `detail` (проходят и до, и после, потому что текст не меняется):
- `test_duplicate_title_detail_is_the_contract` — POST и PATCH `/dashboard/kpi-groups` с повторным названием → 400 и
  `detail == KPI_GROUP_TITLE_TAKEN_DETAIL` (оба пути: создание и переименование/возврат из архива).
- `test_foreign_tenant_group_patch_is_404_with_contract_detail` — PATCH группы чужого тенанта → 404 и
  `detail == KPI_GROUP_NOT_FOUND_DETAIL`.
- `test_plan_save_with_gone_group_detail_matches_the_frontend_pattern` — сохранение плана с процентом несуществующей/чужой
  группы → 400; `detail` совпадает с `PLAN_KPI_GROUP_GONE_DETAIL.format(...)` **и** с регулярным выражением фронта
  (регулярку держать в тесте копией, плюс страж из шага 3).
- Существующий тест `unknown or inactive` переключить на константу.

## Подводные камни

- Константа должна оставаться значением строки, а не «понятной» формулировкой: SPA печатает `detail` дословно в других ветках,
  а в этих ветвится по тексту.
- Тесты не должны сверять `detail` литералом, если рядом есть константа: иначе правка константы снова потребует двух мест.
- 409 `KPI_GROUPS_CONFLICT_DETAIL` фронт читает только по статусу; не превращать эту ветку в проверку по тексту.
- Исключение `KpiGroupNotFound('unknown KPI group')` — внутренний текст; роутер подменяет его константой. Не пробрасывать его
  наружу «заодно».
- Если во время правки меняется любой текст — это уже изменение `web/` и AGENTS.md; в рамках этой задачи так не делаем.

## Готово, когда

- [ ] `grep -rn "unknown or inactive KPI group\|KPI group not found\|an active group with this title" --include=*.py .` находит
  литералы только в `kpi_groups.py` (и тестах-регулярках, если есть).
- [ ] `.venv/bin/python -m pytest tests/test_kpi_group_api.py tests/test_kpi_group_plan.py -q` зелёный.
- [ ] `cd web && npm test` зелёный (фронт не менялся).
- [ ] `.venv/bin/ruff check .` чисто; AGENTS.md обновлён.

## Не делать

- Не вводить коды ошибок/enum вместо строк и не менять формат ответа: это изменение контракта с фронтом.
- Не переводить тексты на русский и не «унифицировать» формулировки.
- Не выносить в константы все `detail` проекта — только контракт этих четырёх строк.
