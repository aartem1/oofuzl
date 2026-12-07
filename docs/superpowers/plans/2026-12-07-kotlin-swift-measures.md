# План: Kotlin и Swift — вложенность, импорты, мёртвый код, сборка

Спецификация: `docs/superpowers/specs/2026-12-07-kotlin-swift-measures-design.md`.
Тесты: `python3 -m unittest discover -s tests -t tests`. Новый тест сначала падает.
Прототипы проб: `$CLAUDE_JOB_DIR/tmp/scripts/` (`graph_probe.py`, `dead_probe.py`).

1. **Провижининг и запуск tree-sitter** — `code_health/treesitter.py`:
   - `TS_VERSIONS`, путь venv `tools_dir()/tree-sitter-0.25.2-kt1.1.0-sw0.7.4/`;
   - `resolve(install_missing)` → состояние инструмента как у других (`available`, `version`,
     `reason`, `bin` = python venv, `installed_by_us`): нет venv и нет `--install-missing` —
     причина; Python < 3.10 — причина; установка `python -m venv` во временную папку рядом +
     `pip install --require-hashes --only-binary :all: -r ts_requirements.txt` + проверка
     импорта, затем `os.replace`;
   - `scan(repo_root, relpaths, state)` → `{rel: row}` или `(None, reason)`: `python -I
     ts_scan.py <repo>` с путями на stdin, по одной строке JSON; ошибка процесса — причина.
   Тесты: `test_treesitter.py` — состояние без venv; разбор вывода; реальный скан образцов
   (Kotlin и Swift), когда venv есть (`skipUnless`).
2. **Правила сканера** — тесты на `ts_scan.py` через реальный venv: вложенность Kotlin и Swift
   по таблице спеки, `else if`, `when`/`switch` один уровень, лямбда прозрачна, вложенная функция
   отдельно, функция без тела в интерфейсе не строка, `"$NAME"` в идентификаторах, файл с ошибкой
   — все слова.
3. **Слой `size`** — `sizes.py`: Kotlin-строки из скана (поля `FUNC_FIELDS`), Swift — вложенность
   по `(файл, начало)`; `nesting_source` по языкам. Без скана — как раньше.
4. **Граф и циклы** — `code_health/mobile.py`: `kotlin_graph`, `swift_graph`, итеративный
   Tarjan; `measure_imports` дополняется (`languages_measured`, `cycles`, `degree`,
   `cycle_min_files`); `findings.cycle_findings` — Kotlin/Swift от `cycle_min_files` (10).
5. **Мёртвый код** — `mobile.dead_symbols(rows, repo_root, lang)` по правилам спеки;
   `run_dead` получает строки `symbols` с `tool: "tree-sitter"`, языки в `languages_measured`.
6. **Слой сборки** — `code_health/build.py` и `measure.py --build`: временный клон, Android Lint
   (`--continue`, JDK 17, SDK, `--no-scan`, разбор `lint-results-*.xml`, упавшие модули),
   Periphery (Mintfile, mint, Tuist, `Carthage/Build`, `--format json`); проблемы в слой `lint`
   (`linters.android_lint`, `linters.periphery`) вместо строк «не запущено».
7. **Документы и версия** — `references/metrics.md`, `references/tools.md`, `DESIGN.md`, навык
   `audit` (флаг `--build`), `README.md`, `CHANGELOG.md`, 0.9.0 в манифестах.
8. **Доказательство** — аудит 0.8.0 и 0.9.0 на hh-android и ios-apps (с `--build`), выборка
   мёртвого кода руками, ревью opus, релиз.
