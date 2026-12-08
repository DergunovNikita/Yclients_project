# 11. Линтер и гигиена CI

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P2 | S | низкий | — | OP-3, OP-4, TS-10 |

## Проблема

1. `ruff.toml` включает только дефолт плюс `E501`, `DTZ005`, `DTZ011`. Пробный прогон `ruff check --select B,ASYNC,RUF100`
   находит мелочи, которые копятся: 22 устаревших `# noqa` (RUF100) — они молча гасят то, чего уже нет, — и две настоящие
   замечаний `B`. Включить эти правила дёшево, пока хитов 24.
2. В `.github/workflows/security.yml` сканеры ставятся без версий (`pip install semgrep`, `checkov`, `pip-audit`): сборка PR
   может покраснеть от нового релиза сканера, а не от изменений. И нет `concurrency`: пуш подряд в один PR запускает все
   тяжёлые сканы заново, не отменяя прежние.
3. Полный прогон `pytest` печатает 16 предупреждений — все `DeprecationWarning` от sqlite-адаптеров даты/времени из
   `tests/test_kpi_groups_migration.py`. Шум приучает не читать вывод тестов, и новое настоящее предупреждение потонет.

## Где

### 1. Правила ruff (OP-3)

Текущий `ruff.toml`: `line-length = 120`, `extend-select = ["E501", "DTZ005", "DTZ011"]`, per-file-ignores `sync_logging.py`
(DTZ005) и `tests/*` (DTZ011). `ruff check .` сейчас чист.

Прогон `ruff check --select B,ASYNC,RUF100 --ignore B008,B905 .` даёт **24** хита:
- **RUF100 × 22** (автоисправимые): `noqa BLE001` — `report_usage.py` (82, 94, 184), `reports_team.py:76`, `sync_worker.py`
  (221, 225); `noqa E402` — `scripts/bootstrap_db.py` (20-24), `scripts/seed_demo.py` (21-33), `scripts/test_smtp.py` (11-12);
  `noqa E731` — `tests/test_dashboard_api.py:~6430`, `tests/test_sync_control.py:~1208`.
- **B007** `seed_fake_data.py:~281`: `for s_idx, storage_title in enumerate([...])` — индекс не используется → убрать `enumerate`.
- **B018** `config.py:~112`: обращение `parsed.port` в `_is_exact_cors_origin` — намеренное (бросает `ValueError` на плохом
  порту), нужно `# noqa: B018` **с причиной** рядом.
- `ASYNC`: 0 хитов. `B008`: 188 (FastAPI `Depends` в значениях по умолчанию — норма) и `B905`: 12 — **игнорируются**.

Пересечение с задачей 08: `scripts/test_smtp.py` там переименовывается. Порядок зафиксирован: **шаг 6 из 08 раньше**, затем 11 (после переименования править `scripts/send_test_email.py`, а не `test_smtp.py`; если 08 ещё не влита — оставить этот файл 11-й в конец и править после).

### 2. CI (OP-4)

`.github/workflows/security.yml`: триггеры — push в `main`, `pull_request`, `workflow_dispatch`. Незакреплённые установки:
`pip install pip-audit` (~31), `pip install semgrep` (~80), `pip install checkov` (~118). На 2026-12-08 свежие: semgrep 1.188.0,
checkov 3.4.14, pip-audit 2.10.1 (сверить перед правкой; закрепить версии, с которыми джоба **зелёная**).
`concurrency` в этом файле нет. В `deploy-vm.yml` есть `concurrency: group: vm-deploy-${{ github.ref }}, cancel-in-progress: false`.

### 3. Предупреждения pytest (TS-10)

16 предупреждений = 9+5+2 записей по тест-id, все в `tests/test_kpi_groups_migration.py` (запуск одного файла показывает 250
повторений). Источники двух видов:
- на стороне теста — `NOW`, `date(...)` в bind-параметрах `text()` (`_label`, `_setting`, словарь `month`, ~196/246);
- на стороне миграции — `alembic/versions/0064_kpi_groups.py` (`_insert_group` и строки с `now`, ~126-132, ~216-221).
Миграция уже выкачена, **править её нельзя**, поэтому одними тестовыми ISO-строками до нуля не дойти.

Почему не срабатывает `pytest.ini`: `filterwarnings = error::DeprecationWarning:test_.*` сопоставляет **модуль, которому
приписано предупреждение** (`sqlalchemy.engine.default`), а не имя тестового файла.

## Что сделать

Коммиты по порядку:

1. **ruff — чистка.** `ruff check --select RUF100 --fix .` (22 хита), `enumerate` в `seed_fake_data.py` убрать, `config.py:~112`
   получает `# noqa: B018` с коротким «почему» (доступ вызывает проверку порта). Проверить `git diff`: правятся только `noqa`-комментарии.
2. **ruff — правила.** В `ruff.toml` расширить `extend-select`: `"B"`, `"ASYNC"`, `"RUF100"`; добавить в `ignore` `B008`
   (комментарий: FastAPI `Depends`) и `B905` (комментарий: `zip` без `strict` — стиль проекта, пересмотреть при переходе на 3.13).
   Комментарии в конфиге — о причинах, не о «что».
3. **CI.** Закрепить версии сканеров (`pip install 'semgrep==…'` и т. д.; значения подтвердить успешной зелёной джобой на ветке).
   Добавить в `security.yml`:
   ```yaml
   concurrency:
     group: security-${{ github.ref }}
     cancel-in-progress: ${{ github.event_name == 'pull_request' }}
   ```
   Опционально такую же схему в `deploy-vm.yml`, но **деплой на `main` никогда не отменять**: только PR-запуски, если там вообще
   есть PR-триггер.
4. **pytest — предупреждения.** В `tests/test_kpi_groups_migration.py` добавить модульный
   `pytestmark = pytest.mark.filterwarnings('ignore:The default (date|datetime) adapter:DeprecationWarning')` с комментарием-причиной
   (адаптеры sqlite вызывает уже выкаченная миграция). По желанию — перевести test-side bind-параметры на ISO-строки: тогда
   шум от самого теста исчезает, а марка гасит только миграционную часть.

## Тесты

Новых тестов нет; сам линтер и сборка — проверка. До правки зафиксировать базовую линию:
- `.venv/bin/ruff check --select B,ASYNC,RUF100 --ignore B008,B905 . | tail -3` — 24 хита;
- `.venv/bin/python -m pytest tests/ -q 2>&1 | tail -5` — 1522 passed, 13 skipped, 16 warnings (на коммите `44b924a`).
После — 0 хитов и 0 warnings, число тестов то же.

## Подводные камни

- `--fix` для RUF100 убирает `noqa` и в `tests/`; убедитесь, что соответствующие правила действительно не срабатывают
  (`E731`: `lambda`-присваивание в тестах — если `ruff check .` после удаления красный, комментарий нужен — вернуть и оставить).
- `B008` нельзя «исправить»: FastAPI требует `Depends(...)` в значении по умолчанию. Игнор — в конфиге, не `noqa` на 188 строк.
- Версии сканеров: semgrep и checkov тянут много зависимостей; закрепляйте **точную** версию, проверенную в CI, а не «последнюю».
- `cancel-in-progress` для `push` в `main` включать нельзя: прервётся проверка уже слитого коммита.
- Не добавлять фильтры `error::DeprecationWarning` на модули первой стороны построчно — один шум превратится в десятки правил.
- `scripts/test_smtp.py` (E402) — см. пересечение с 08.

## Готово, когда

- [ ] `.venv/bin/ruff check .` чисто с новыми правилами.
- [ ] `.venv/bin/python -m pytest tests/ -q` — без блока warnings, прежнее число прошедших.
- [ ] Workflow `Security Checks` на ветке зелёный с закреплёнными версиями; повторный пуш в PR отменяет предыдущий запуск.
- [ ] `ruff.toml` содержит комментарии-причины у двух игнорируемых правил.

## Не делать

- Не включать `ALL`, `UP`, `SIM` и другие большие наборы — это отдельное решение владельца и сотни хитов.
- Не править `0064_kpi_groups.py` ради предупреждений.
- Не снимать глобальный `error::DeprecationWarning:test_.*` и не заводить общий фильтр «игнорировать всё».
- Не менять `deploy-vm.yml` так, чтобы деплой мог быть отменён.
