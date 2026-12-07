import os
import tempfile
import unittest
from pathlib import Path

from helpers import load_package

load_package()
from code_health import config as C  # noqa: E402
from code_health import discovery as D  # noqa: E402


class PatternTests(unittest.TestCase):
    def assert_match(self, pattern, path, expected):
        rx = D.compile_pattern(pattern)
        self.assertEqual(bool(rx.match(path)), expected, "%s vs %s" % (pattern, path))

    def test_double_star_prefix_means_zero_or_more_directories(self):
        # The exact case fnmatch and PurePath.match get wrong.
        self.assert_match("**/dist/**", "dist/a.js", True)
        self.assert_match("**/dist/**", "packages/web/dist/a.js", True)
        self.assert_match("**/node_modules/**", "node_modules/x/y.js", True)
        self.assert_match("**/node_modules/**", "a/b/node_modules/x/y.js", True)

    def test_double_star_does_not_match_a_similar_prefix(self):
        self.assert_match("**/dist/**", "distribution/a.js", False)
        self.assert_match("**/dist/**", "dist", False)

    def test_single_star_stays_inside_one_segment(self):
        self.assert_match("**/test_*.py", "pkg/test_thing.py", True)
        self.assert_match("**/test_*.py", "pkg/test_sub/thing.py", False)

    def test_bare_name_matches_at_any_depth(self):
        self.assert_match("*.spec.ts", "a/b/c.spec.ts", True)
        self.assert_match("*.spec.ts", "c.spec.ts", True)

    def test_leading_slash_anchors_at_root(self):
        self.assert_match("/dist/**", "dist/a.js", True)
        self.assert_match("/dist/**", "web/dist/a.js", False)


class EnumerateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.cfg = C.load_config(self.root)

    def write(self, rel, content="x = 1\n"):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf-8")
        return p

    def test_source_and_tests_are_separated(self):
        self.write("app/main.py")
        self.write("tests/test_main.py")
        self.write("app/thing.spec.ts")
        inv = D.enumerate_files(self.root, self.cfg)
        self.assertEqual(inv.source, ["app/main.py"])
        self.assertEqual(sorted(inv.tests), ["app/thing.spec.ts", "tests/test_main.py"])

    def test_excluded_paths_appear_in_neither_bucket(self):
        self.write("node_modules/pkg/index.js")
        self.write("packages/web/dist/bundle.js")
        self.write(".code-health/guard.py")
        self.write("app/main.py")
        inv = D.enumerate_files(self.root, self.cfg)
        self.assertEqual(inv.source, ["app/main.py"])
        self.assertEqual(inv.tests, [])

    def test_react_tests_and_vendored_tool_files_are_not_source(self):
        # resume-profile-front: the first duplicate group was the vendored
        # `.yarn/releases/yarn-3.6.0.cjs`, and TSX tests counted as source.
        self.write("src/Card.tsx")
        self.write("src/Card.test.tsx")
        self.write("src/Card.spec.jsx")
        self.write("src/__tests__/card.ts")
        self.write(".yarn/releases/yarn-3.6.0.cjs")
        self.write("coverage/lcov-report/prettify.js")
        self.write("static/vendor.min.js")
        inv = D.enumerate_files(self.root, self.cfg)
        self.assertEqual(inv.source, ["src/Card.tsx"])
        self.assertEqual(sorted(inv.tests), ["src/Card.spec.jsx", "src/Card.test.tsx",
                                             "src/__tests__/card.ts"])

    def test_binary_files_are_skipped_and_counted(self):
        # The binary probe only ever sees files that carry a source
        # extension now, so the fixture has to be one: a UTF-16-encoded
        # `.py` is the realistic case, since UTF-16 text is full of NUL
        # bytes. A `.bin` never reaches this branch -- it is counted as
        # not_source instead, one check earlier.
        self.write("app/utf16.py", "x = 1\n".encode("utf-16"))
        self.write("app/main.py")
        inv = D.enumerate_files(self.root, self.cfg)
        self.assertEqual(inv.source, ["app/main.py"])
        self.assertEqual(inv.skipped["binary"], 1)

    def test_documentation_and_config_are_not_measured_as_source(self):
        """The audit used to measure every tracked text file. On this
        repository that meant 40 Markdown files against 16 Python ones, and
        `summary.by_cut` percentages computed over design documents."""
        self.write("README.md", "# title\n")
        self.write("package-lock.json", "{}\n")
        self.write("ci.yaml", "on: push\n")
        self.write("app/main.py")
        inv = D.enumerate_files(self.root, self.cfg)
        self.assertEqual(inv.source, ["app/main.py"])
        self.assertEqual(inv.tests, [])
        self.assertEqual(inv.skipped["not_source"], 3)

    def test_oversize_files_are_skipped_and_counted(self):
        cfg = dict(self.cfg, max_file_bytes=10)
        self.write("app/big.py", "x" * 100)
        inv = D.enumerate_files(self.root, cfg)
        self.assertEqual(inv.source, [])
        self.assertEqual(inv.skipped["too_large"], 1)

    def test_symlinks_are_skipped_and_counted(self):
        self.write("app/main.py")
        os.symlink(self.root / "app" / "main.py", self.root / "app" / "link.py")
        inv = D.enumerate_files(self.root, self.cfg)
        self.assertEqual(inv.source, ["app/main.py"])
        self.assertEqual(inv.skipped["symlink"], 1)

    def test_mobile_test_targets_are_tests(self):
        # ios-apps: 735 test files (UITests, Tests, *Tests, Tuist Testing)
        # were measured as code; hh-android: 599 files under src/androidTest.
        self.write("app/src/main/java/ru/hh/Main.kt", "fun main() {}\n")
        self.write("app/src/androidTest/java/ru/hh/MainScreenTest.kt", "fun t() {}\n")
        self.write("app/src/testFixtures/kotlin/Fake.kt", "class Fake\n")
        self.write("Features/Core/Sources/Core.swift", "struct Core {}\n")
        self.write("Features/Core/Tests/CoreSpec.swift", "struct S {}\n")
        self.write("Features/Button/ButtonTests/ButtonSnapshot.swift", "struct B {}\n")
        self.write("Apps/Applicant/UITests/Pages/Login.swift", "struct L {}\n")
        self.write("Features/Core/Testing/CoreMock.swift", "struct M {}\n")
        inv = D.enumerate_files(self.root, self.cfg)
        self.assertEqual(inv.source, ["Features/Core/Sources/Core.swift",
                                      "app/src/main/java/ru/hh/Main.kt"])
        self.assertEqual(len(inv.tests), 6)

    def test_xcode_test_folder_names_do_not_capture_other_languages(self):
        # `*Tests` and `Testing` are Xcode/Tuist target names; a web feature
        # called `AbTests` or a Python package `Testing` is product code.
        self.write("src/features/AbTests/index.ts", "export const a = 1;\n")
        self.write("app/Testing/harness.py", "x = 1\n")
        self.write("Features/Core/Testing/CoreMock.m", "int f(void) { return 0; }\n")
        inv = D.enumerate_files(self.root, self.cfg)
        self.assertEqual(inv.source, ["app/Testing/harness.py",
                                      "src/features/AbTests/index.ts"])

    def test_vendored_mobile_dependencies_are_not_source(self):
        self.write("Pods/Alamofire/Source/Session.swift", "class Session {}\n")
        self.write("Carthage/Checkouts/Lib/Lib.swift", "class Lib {}\n")
        self.write("Frameworks/Sdk.xcframework/ios-arm64/Headers/Sdk.h", "int f(void);\n")
        self.write("Tuist/.build/checkouts/Pkg/Pkg.swift", "struct Pkg {}\n")
        self.write("buildSrc/.gradle/x/Gen.kt", "class Gen\n")
        # IntelliJ file templates: `${NAME}` placeholders, not code (hh-android).
        self.write(".idea/fileTemplates/internal/Kotlin Class.kt", "class ${NAME} {\n}\n")
        self.write("App/Main.swift", "struct App {}\n")
        inv = D.enumerate_files(self.root, self.cfg)
        self.assertEqual(inv.source, ["App/Main.swift"])

    def test_files_with_a_generator_header_are_skipped_and_counted(self):
        # ios-apps: 1992 tracked files (187k lines) carry a generator header;
        # they produced 716 of 1806 too_many_params findings.
        self.write("A/Event.swift", "// swiftlint:disable all\n// Generated using AnalyticsGen\n\nstruct E {}\n")
        self.write("A/Images.generated.swift",
                   "// This File is Automaticaly Generated using SwiftGen https://x\n\nenum I {}\n")
        self.write("A/Bundle.swift", "// This File is Automaticaly Generated\nimport Foundation\n")
        self.write("A/Changeable.swift", "// Generated using Sourcery 2.3.0 — https://x\n// DO NOT EDIT\n")
        self.write("A/Short.swift", "// Generated\n// swiftlint:disable all\nenum S {}\n")
        self.write("a/Api.kt", "/*\n * @generated by protoc\n */\npackage a\n")
        self.write("a/gen.py", "# This file was automatically generated by x\nX = 1\n")
        # hh-android analytics-gen: 2438 files, the statement sits in a KDoc
        # after `@file:Suppress`, the package and the imports.
        self.write("g/GenScreen.kt",
                   "@file:Suppress(\"MaxLineLength\")\n\npackage a\n\nimport b.C\nimport b.D\n"
                   "import b.E\n\n/**\n * Экран.\n * WARNING: Этот файл сгенерирован analytics-gen.\n"
                   " */\nclass GenScreen\n")
        # Not generators: the word in code, in a package name, deep in a file.
        self.write("b/Analytics.kt",
                   "package ru.hh.feature.generated_analytics.employer\n\nclass A\n")
        self.write("b/Info.kt", "internal class LastGeneratedInfo {\n}\n")
        self.write("b/Doc.kt", "/**\n * @param eventsGenerated count of generated events\n */\nclass G\n")
        self.write("b/Late.swift", "import UIKit\n\n\n\n\n\n\n\n\n// Generated using Sourcery\n")
        self.write("b/Codegen.kt", "package b\n\n/**\n * Используйте сгенерированные события.\n"
                   " * Builds the screens a generator wrote.\n */\nclass Codegen\n")
        # Review 07.12: comments that only mention generated code, a generator's
        # own template in a string, and this plugin's discovery.py itself.
        self.write("c/grpc.py", "# Thin wrapper over the auto-generated gRPC stubs.\nX = 1\n")
        self.write("c/api.ts", "// Types generated from the OpenAPI schema live in ./api.\nexport {}\n")
        self.write("c/Mapper.kt", "// Mapper for DTOs generated by Retrofit codegen\nclass M\n")
        self.write("c/order.py", "# DO NOT EDIT the order of this list: it is the wire format.\nA = 1\n")
        self.write("c/gen.py", 'HEADER = """\n# This file is generated by tools/gen.py. DO NOT EDIT.\n"""\n')
        self.write("c/RendererConstants.kt",
                   'package c\n\nconst val HEADER = """/*\n * WARNING: Этот файл сгенерирован analytics-gen.\n */"""\n')
        self.write("c/notes.py", "# the head: analytics-gen puts \"Этот файл сгенерирован\" there\nX = 1\n")
        inv = D.enumerate_files(self.root, self.cfg)
        self.assertEqual(inv.source, ["b/Analytics.kt", "b/Codegen.kt", "b/Doc.kt", "b/Info.kt",
                                      "b/Late.swift", "c/Mapper.kt", "c/RendererConstants.kt",
                                      "c/api.ts", "c/gen.py", "c/grpc.py", "c/notes.py",
                                      "c/order.py"])
        self.assertEqual(inv.skipped["generated"], 8)

    def test_android_build_tool_headers_are_generated(self):
        # Re-review 07.12: aapt's R.java, BuildConfig and a plain
        # "Generated file" header, and a block comment without leading `*`.
        self.write("a/R.java", "/* AUTO-GENERATED FILE. DO NOT MODIFY.\n *\n */\npackage a;\n")
        self.write("a/BuildConfig.java", "/**\n * Automatically generated file. DO NOT MODIFY\n */\npackage a;\n")
        self.write("a/Gen.kt", "// Generated file\npackage a\n")
        self.write("a/Block.kt", "/*\n Generated by foo\n*/\npackage a\n")
        self.write("b/Keep.kt", "// DO NOT MODIFY the order: it is the wire format.\nclass K\n")
        inv = D.enumerate_files(self.root, self.cfg)
        self.assertEqual(inv.source, ["b/Keep.kt"])
        self.assertEqual(inv.skipped["generated"], 4)

    def test_walk_fallback_never_descends_into_dot_git(self):
        self.write(".git/objects/ab/cdef", "not source")
        self.write("app/main.py")
        inv = D.enumerate_files(self.root, self.cfg)
        self.assertEqual(inv.source, ["app/main.py"])


if __name__ == "__main__":
    unittest.main()
