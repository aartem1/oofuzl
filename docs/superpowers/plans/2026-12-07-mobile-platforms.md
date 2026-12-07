# План: аудит Android и iOS

Спецификация: `docs/superpowers/specs/2026-12-07-mobile-platforms-design.md`.
Тесты: `python3 -m unittest discover -s tests -t tests`. Новый тест сначала падает.

1. **Тесты и сгенерированный код** — `config.py` (шаблоны тестов, исключения), `discovery.py`
   (маркер генератора в первых строках → `skipped.generated`). Тесты в `test_discovery.py`.
2. **Честные статусы `imports`/`dead`** — языки кода без измерения понижают статус до `partial`
   с причиной; без измеренных языков — `not_measured` с той же причиной. `test_measure.py`.
3. **Объявления Kotlin/Swift** — `comments.py` (`declarations_brace`), строки пробы в
   `test_comments.py`, таблица в `references/tools.md`; там же проба вложенности `switch`/`when`.
4. **Слой `lint`** — SwiftLint и detekt по конфигу репозитория, подавления и baseline, находки
   `lint_issue`; инструменты ставятся в данные плагина. `test_lint.py`.
5. **Языки, которые Sonar не анализирует** — `summary.by_language` в `measure.py`,
   `sonar_ratings.py --measure` → `unanalyzed`. `test_sonar_ratings.py`.
6. **Документы** — навык `audit` (строки отчёта, группировка по модулям), `references/*`,
   `DESIGN.md`, `README.md`, `CHANGELOG.md`, версия 0.8.0.
7. **Доказательство** — аудит `hh-android` и `ios-apps` до и после, ревью opus, релиз.
