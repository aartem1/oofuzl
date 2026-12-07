# Kotlin/Swift: вложенность, импорты, мёртвый код, слой сборки — рабочие заметки

Состояние на 2026-12-07, работа прервана лимитом. Спецификации ещё нет, это факты проб.

## Факты

- tree-sitter 0.25.2 + tree-sitter-kotlin 1.1.0 + tree-sitter-swift 0.7.4 (колёса PyPI, macOS arm64):
  hh-android 22 433 `.kt`, ошибки разбора в 124 файлах, 4,3 с; ios-apps 15 693 `.swift`, ошибки в 121, 2,6 с.
- Прототип `scripts/code_health/ts_scan.py` считает вложенность: `when`/`switch` — один уровень,
  ветки нет, `else if` продолжает цепочку, лямбды/замыкания прозрачны, вложенные функции и классы
  отдельно; функция с ошибкой разбора — `null`. Проверено на образцах.
- Сравнение с lizard на 1500 файлах каждого репозитория:
  - Swift: 5882 из 5897 строк lizard совпали по началу и концу; 15 без пары (`lazy var x = { }()`).
    Решение: строки lizard оставить, вложенность брать из tree-sitter по строке начала.
  - Kotlin: 636 из 2925 строк lizard — «(anonymous)» (лямбды как отдельные функции), у 737 из 2289
    совпавших конец сдвинут (функции с телом-выражением захватывают скобку класса).
    Решение: для Kotlin строки функций (длина, nloc, CCN по правилам lizard, параметры, вложенность)
    строить из tree-sitter, лямбды внутри функции.
- Мёртвый код (план): объявления из tree-sitter, использование — по именам во всём репозитории
  (код, XML, proguard, storyboard/xib, plist); исключения: override, точки входа по аннотациям,
  Swift-хранимые свойства; уверенность ниже для Swift-функций в типах с внешними протоколами.
- Граф импортов (план): Kotlin — файл → файл по import + тот же пакет; Swift — по именам типов.
  Сначала замерить размер SCC, потом решать уровень циклов (файл или пакет).
- Сборка:
  - hh-android: Gradle 8.13, JDK 17 (CI), учётные данные Nexus — `systemProp.hhNexus*` в
    отслеживаемом gradle.properties. Свой lint: `:headhunter-applicant:lintHhruGmsDebug`
    (checkDependencies), baseline `build-logic/static-analysis-convention/rules/lint/lint-baseline.xml`.
    Пробная сборка запущена во временном клоне, лог `$CLAUDE_JOB_DIR/tmp/android_lint_probe.log`.
  - ios-apps: Periphery 3.2.0 (Mintfile), `.periphery.yml` (HH.xcworkspace, схема AppsHH,
    симулятор iPhone 11 iOS 26.2), Tuist 4.49.1, Xcode 26.2 по `.xcode-version` (на машине 27.2),
    Carthage (не установлен, есть в Mintfile). `Tools/up.sh` ставит пакеты brew — плагину его
    запускать нельзя; подготовка своя: mint carthage bootstrap, tuist install, tuist generate.

## Осталось

Спецификация и план; провижининг tree-sitter с проверкой хэшей; встраивание в sizes/imports/dead;
слой сборки (опция `--build`); прогоны до/после, проверка ложных срабатываний; ревью opus; релиз 0.9.0.
