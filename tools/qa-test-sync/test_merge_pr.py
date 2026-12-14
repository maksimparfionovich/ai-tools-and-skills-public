"""Проверка разбора smoke-тестов и диффа в merge_pr.py без сети: python tools/qa-test-sync/test_merge_pr.py"""
import contextlib
import io
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import merge_pr  # noqa: E402

SHARED = """import { test } from './helpers/fixtures';

test.describe('home', () => {
    test.beforeEach(async ({ page }) => { await page.goto('/'); });

    test(`[${short}] cards`, { tag: '@smoke' }, async ({ page }) => {
        const obj = { a: '}' };
        await expect(page.locator(`[data-x="${obj.a}"]`)).toBeVisible();
        // closing } in a comment
    });

    test('regression only', async () => {
        expect(1).toBe(1);
    });

    test(
        'multi-line call',
        { tag: ['@smoke', '@search'] },
        async () => {
            expect(2).toBe(2);
        },
    );
    // a note that used to carry `@smoke`
});

test.describe('other', () => {
    test.beforeEach(async () => {});
    test('regression', async () => {});
});
"""

DEDICATED = """import { test } from './helpers/fixtures';

async function helper() {
    return 1;
}

test.describe('@smoke devops smoke', () => {
    test('home', async () => {});
});
"""

PROD_MARKERS = ["@smoke", "@prod-smoke", "prodSmokeTags"]

PROD = """import { test, expect } from '@playwright/test';
import {
    isProdSmokeTarget,
    prodSmokeTags,
} from '../../helpers/prodSmoke';
export { prodSmokeTags } from '../../helpers/prodSmoke';

test.describe('@regression healthz/readyz contract', () => {
  test('GET /healthz', async () => {
    expect(1).toBe(1);
  });

  test('GET /readyz', { tag: prodSmokeTags }, async () => {
    expect(2).toBe(2);
  });
});
"""

DIFF = """diff --git a/tests/main.spec.ts b/tests/main.spec.ts
index 1111111..2222222 100644
--- a/tests/main.spec.ts
+++ b/tests/main.spec.ts
@@ -5,3 +5,4 @@ test.describe('home', () => {
 line five
-old six
+new six
+new seven
 line eight
diff --git a/tests/gone.spec.ts b/tests/gone.spec.ts
deleted file mode 100644
--- a/tests/gone.spec.ts
+++ /dev/null
@@ -1,2 +0,0 @@
-first
--- second, starts with two dashes
diff --git a/docs/new.md b/docs/new.md
new file mode 100644
--- /dev/null
+++ b/docs/new.md
@@ -0,0 +1 @@
+hello
\\ No newline at end of file
diff --git a/tests/smoke.spec.ts b/tests/smoke.ts
similarity index 100%
rename from tests/smoke.spec.ts
rename to tests/smoke.ts
"""


class SmokeRanges(unittest.TestCase):
    def test_describe_of_a_smoke_test_minus_its_regression_tests(self):
        self.assertEqual(merge_pr.smoke_ranges(SHARED, ["@smoke"]), [(3, 10), (16, 24)])

    def test_tag_on_describe_covers_the_whole_file(self):
        self.assertEqual(merge_pr.smoke_ranges(DEDICATED, ["@smoke"]), [(1, 9)])

    def test_tag_case_is_ignored_like_playwright_grep(self):
        text = "test('x', { tag: '@Smoke' }, async () => {\n});\n"
        self.assertEqual(merge_pr.smoke_ranges(text, ["@smoke"]), [(1, 2)])

    def test_tag_outside_a_test_call_covers_the_whole_file(self):
        text = "const SMOKE = '@smoke';\ntest('a', { tag: SMOKE }, async () => {});\ntest('b', async () => {});\n"
        self.assertEqual(merge_pr.smoke_ranges(text, ["@smoke"]), [(1, 3)])

    def test_regex_literal_with_brace_does_not_cut_the_body(self):
        text = "test('x', { tag: '@smoke' }, async () => {\n  expect(s).toMatch(/^\\}$/);\n  expect(1);\n});\n"
        self.assertEqual(merge_pr.smoke_ranges(text, ["@smoke"]), [(1, 4)])

    def test_block_comment_before_the_call_on_the_same_line(self):
        text = "/* note */ test('x', { tag: '@smoke' }, async () => {\n});\n"
        self.assertEqual(merge_pr.smoke_ranges(text, ["@smoke"]), [(1, 2)])

    def test_loops_and_branches_of_regression_tests_are_not_smoke(self):
        text = ("test.describe('d', () => {\n"
                "    test('s', { tag: '@smoke' }, async () => {});\n"
                "    for (const size of ['a', 'b']) {\n"
                "        test(size, async () => {});\n"
                "    }\n"
                "    if (x) {\n"
                "        test('y', async () => {});\n"
                "    } else if (z) {\n"
                "        test('z', async () => {});\n"
                "    } else {\n"
                "        test.skip(true, 'reason');\n"
                "    }\n"
                "});\n")
        self.assertEqual(merge_pr.smoke_ranges(text, ["@smoke"]), [(1, 2), (6, 6), (8, 8), (10, 13)])

    def test_braced_block_with_code_and_loop_around_a_smoke_describe(self):
        text = ("for (const [short, host] of Object.entries(payloadHosts)) {\n"
                "    test.describe('d', () => {\n"
                "        if (isProd()) {\n"
                "            return;\n"
                "        }\n"
                "        test('s', { tag: '@smoke' }, async () => {});\n"
                "    });\n"
                "}\n")
        self.assertEqual(merge_pr.smoke_ranges(text, ["@smoke"]), [(1, 8)])

    def test_call_inside_a_string_is_not_a_call(self):
        text = ("test('calls test(x) and describe(y)', async () => {});\n"
                "test('x', { tag: '@smoke' }, async () => {\n});\n")
        self.assertEqual(merge_pr.smoke_ranges(text, ["@smoke"]), [(2, 3)])

    def test_file_without_tag_has_no_ranges(self):
        self.assertEqual(merge_pr.smoke_ranges("test('x', async () => {});\n", ["@smoke"]), [])

    def test_unclosed_call_runs_to_the_end_of_file(self):
        text = "test('x', { tag: '@smoke' }, async () => {\n  expect(1);\n"
        self.assertEqual(merge_pr.smoke_ranges(text, ["@smoke"]), [(1, 2)])

    def test_test_with_a_tag_variable_is_smoke_and_imports_do_not_count(self):
        self.assertEqual(merge_pr.smoke_ranges(PROD, PROD_MARKERS), [(8, 8), (13, 16)])

    def test_only_an_import_of_the_tag_variable_has_no_ranges(self):
        text = "import { prodSmokeTags } from './helpers/prodSmoke';\ntest('x', async () => {});\n"
        self.assertEqual(merge_pr.smoke_ranges(text, PROD_MARKERS), [])

    def test_tag_variable_outside_a_test_call_covers_the_whole_file(self):
        text = "const tags = prodSmokeTags;\ntest('a', { tag: tags }, async () => {});\ntest('b', async () => {});\n"
        self.assertEqual(merge_pr.smoke_ranges(text, PROD_MARKERS), [(1, 3)])

    def test_import_keyword_in_a_string_does_not_hide_the_marker(self):
        text = "test(\"import x from \", { tag: prodSmokeTags }, \"z\");\ntest('b', async () => {});\n"
        self.assertEqual(merge_pr.smoke_ranges(text, PROD_MARKERS), [(1, 1)])

    def test_import_or_reexport_under_another_name_covers_the_whole_file(self):
        text = ("import { prodSmokeTags as gate } from './helpers/prodSmoke';\n"
                "test('a', { tag: gate }, async () => {});\ntest('b', async () => {});\n")
        self.assertEqual(merge_pr.smoke_ranges(text, PROD_MARKERS), [(1, 3)])
        text = "export { prodSmokeTags as gateTags } from './prodSmoke';\nexport const x = 1;\n"
        self.assertEqual(merge_pr.smoke_ranges(text, PROD_MARKERS), [(1, 2)])
        text = "import { prodSmokeTags /* x */\n  as gate } from './helpers/prodSmoke';\ntest('b', async () => {});\n"
        self.assertEqual(merge_pr.smoke_ranges(text, PROD_MARKERS), [(1, 3)])
        text = "import { prodSmokeTagsAside } from './a';\ntest('b', async () => {});\n"
        self.assertEqual(merge_pr.smoke_ranges(text, PROD_MARKERS), [])

    def test_marker_in_an_exported_function_is_not_an_import(self):
        text = "export function g() { return prodSmokeTags } // from 'x'\ntest('b', async () => {});\n"
        self.assertEqual(merge_pr.smoke_ranges(text, PROD_MARKERS), [(1, 2)])

    def test_comment_with_the_import_keyword_before_an_import(self):
        text = ("// Tags we import from the helper\n"
                "/** Shared export */\n"
                "import { prodSmokeTags } from './helpers/prodSmoke';\n"
                "test('b', async () => {});\n"
                "test('a', { tag: prodSmokeTags }, async () => {\n});\n")
        self.assertEqual(merge_pr.smoke_ranges(text, PROD_MARKERS), [(5, 6)])

    def test_import_mask_does_not_cross_into_the_next_statement(self):
        text = "export { prodSmokeTags }\nimport { test } from './fixtures'\ntest('b', async () => {})\n"
        self.assertEqual(merge_pr.smoke_ranges(text, PROD_MARKERS), [(1, 3)])

    def test_markers_default_to_the_old_smoke_tag_key(self):
        self.assertEqual(merge_pr.smoke_markers({}), ["@smoke"])
        self.assertEqual(merge_pr.smoke_markers({"smoke_tag": "@gate"}), ["@gate"])
        self.assertEqual(merge_pr.smoke_markers({"smoke_markers": PROD_MARKERS}), PROD_MARKERS)


class DiffFiles(unittest.TestCase):
    def test_line_numbers_paths_renames_and_deleted_or_new_files(self):
        files = merge_pr.diff_files(DIFF)
        self.assertEqual([(f["old"], f["new"], f["removed"], f["added"]) for f in files], [
            ("tests/main.spec.ts", "tests/main.spec.ts", [6], [6, 7]),
            ("tests/gone.spec.ts", None, [1, 2], []),
            (None, "docs/new.md", [], [1]),
            ("tests/smoke.spec.ts", "tests/smoke.ts", [], []),
        ])

    def test_trailing_tab_and_quoted_path(self):
        files = merge_pr.diff_files('diff --git a/x b/x\n--- a/a b.ts\t\n+++ "b/\\321\\216.ts"\n')
        self.assertEqual((files[0]["old"], files[0]["new"]), ("a b.ts", '\0"b/\\321\\216.ts"'))


class CheckSmokeTests(unittest.TestCase):
    def run_check(self, diff_text, contents, main_tip="base", markers=None):
        original = merge_pr.file_at
        self.addCleanup(setattr, merge_pr, "file_at", original)

        def fake_file_at(repo, path, ref, missing_ok=False):
            if (path, ref) in contents:
                return contents[(path, ref)]
            if missing_ok:
                return ""
            merge_pr.fail("HTTP 404 %s@%s" % (path, ref))

        merge_pr.file_at = fake_file_at
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                cfg = {"repo": "o/r", "base_branch": "main"}
                if markers:
                    cfg["smoke_markers"] = markers
                merge_pr.check_smoke_tests(diff_text, cfg, 1, "base", "head", main_tip)
        except SystemExit:
            return False
        return True

    def diff_adding(self, line_no, path="tests/main.spec.ts"):
        return ("diff --git a/%s b/%s\n--- a/%s\n+++ b/%s\n@@ -%d,0 +%d,1 @@\n+    added\n"
                % (path, path, path, path, line_no - 1, line_no))

    def both(self, text, path="tests/main.spec.ts"):
        return {(path, "base"): text, (path, "head"): text}

    def test_line_inside_a_smoke_test_is_refused(self):
        self.assertFalse(self.run_check(self.diff_adding(8), self.both(SHARED)))

    def test_hook_of_a_describe_with_a_smoke_test_is_refused(self):
        self.assertFalse(self.run_check(self.diff_adding(4), self.both(SHARED)))

    def test_regression_test_and_hook_of_another_describe_pass(self):
        self.assertTrue(self.run_check(self.diff_adding(13), self.both(SHARED)))
        self.assertTrue(self.run_check(self.diff_adding(27), self.both(SHARED)))

    def test_describe_header_and_describe_level_code_are_refused(self):
        diff_text = ("diff --git a/tests/main.spec.ts b/tests/main.spec.ts\n--- a/tests/main.spec.ts\n"
                     "+++ b/tests/main.spec.ts\n@@ -3,1 +3,1 @@\n-test.describe('home', () => {\n"
                     "+test.describe.skip('home', () => {\n")
        head = SHARED.replace("test.describe('home'", "test.describe.skip('home'")
        self.assertFalse(self.run_check(diff_text, {("tests/main.spec.ts", "base"): SHARED,
                                                    ("tests/main.spec.ts", "head"): head}))
        head = SHARED.replace("    test.beforeEach(async ({ page })", "    if (isProd()) return;\n    test.beforeEach(async ({ page })")
        self.assertFalse(self.run_check(self.diff_adding(4), {("tests/main.spec.ts", "base"): SHARED,
                                                              ("tests/main.spec.ts", "head"): head}))

    def test_new_regression_test_with_a_comment_in_a_smoke_describe_passes(self):
        new_test = "\n    // payload-back #1\n    test('new regression', async () => {\n        expect(3).toBe(3);\n    });\n"
        head = SHARED.replace("    test(\n        'multi-line call'", new_test.lstrip("\n") + "\n    test(\n        'multi-line call'")
        diff_text = ("diff --git a/tests/main.spec.ts b/tests/main.spec.ts\n--- a/tests/main.spec.ts\n"
                     "+++ b/tests/main.spec.ts\n@@ -15,0 +16,5 @@\n" + "".join("+x\n" for _ in range(5)))
        self.assertTrue(self.run_check(diff_text, {("tests/main.spec.ts", "base"): SHARED,
                                                   ("tests/main.spec.ts", "head"): head}))

    def test_new_test_in_a_tagged_describe_is_refused(self):
        self.assertFalse(self.run_check(self.diff_adding(8), self.both(DEDICATED)))

    def test_deleting_a_smoke_file_is_refused(self):
        diff_text = ("diff --git a/tests/x.spec.ts b/tests/x.spec.ts\n--- a/tests/x.spec.ts\n+++ /dev/null\n"
                     "@@ -1,1 +0,0 @@\n-import { test } from './helpers/fixtures';\n")
        self.assertFalse(self.run_check(diff_text, {("tests/x.spec.ts", "base"): DEDICATED}))

    def test_pure_rename_of_a_smoke_file_is_refused(self):
        diff_text = ("diff --git a/tests/smoke.spec.ts b/tests/smoke.ts\nsimilarity index 100%\n"
                     "rename from tests/smoke.spec.ts\nrename to tests/smoke.ts\n")
        self.assertFalse(self.run_check(diff_text, {("tests/smoke.spec.ts", "base"): DEDICATED}))

    def test_path_with_the_tag_is_refused(self):
        self.assertFalse(self.run_check(self.diff_adding(1, "tests/@Smoke/a.spec.ts"), {}))
        self.assertFalse(self.run_check(self.diff_adding(1, "tests/@prod-smoke/a.md"), {}, markers=PROD_MARKERS))
        self.assertTrue(self.run_check(self.diff_adding(1, "docs/prodSmokeTags.md"), {}, markers=PROD_MARKERS))

    def test_tag_variable_test_is_refused_and_its_regression_neighbour_passes(self):
        self.assertFalse(self.run_check(self.diff_adding(14), self.both(PROD), markers=PROD_MARKERS))
        self.assertFalse(self.run_check(self.diff_adding(8), self.both(PROD), markers=PROD_MARKERS))
        self.assertTrue(self.run_check(self.diff_adding(10), self.both(PROD), markers=PROD_MARKERS))
        self.assertTrue(self.run_check(self.diff_adding(14), self.both(PROD)))

    def test_new_test_with_the_tag_variable_is_refused(self):
        head = PROD[:-len("});\n")] + "\n  test('new', { tag: prodSmokeTags }, async () => {});\n});\n"
        diff_text = ("diff --git a/tests/main.spec.ts b/tests/main.spec.ts\n--- a/tests/main.spec.ts\n"
                     "+++ b/tests/main.spec.ts\n@@ -15,0 +16,2 @@\n+\n+x\n")
        self.assertFalse(self.run_check(diff_text, {("tests/main.spec.ts", "base"): PROD,
                                                    ("tests/main.spec.ts", "head"): head}, markers=PROD_MARKERS))

    def test_unreadable_file_is_refused(self):
        self.assertFalse(self.run_check(self.diff_adding(1), {}))

    def test_smoke_tests_changed_on_main_after_the_branch_point_are_refused(self):
        plain = "test('a', async () => {\n});\n"
        tagged = "test('a', { tag: '@smoke' }, async () => {\n});\n"
        contents = {("tests/main.spec.ts", "base"): plain, ("tests/main.spec.ts", "head"): plain + "// x\n",
                    ("tests/main.spec.ts", "tip"): tagged}
        self.assertFalse(self.run_check(self.diff_adding(3), contents, main_tip="tip"))
        contents[("tests/main.spec.ts", "tip")] = plain + "test('b', async () => {});\n"
        self.assertTrue(self.run_check(self.diff_adding(3), contents, main_tip="tip"))


class CheckPaths(unittest.TestCase):
    CFG = {"forbidden_paths": ["tests/helpers/i18nHosts.ts", "scripts/*"]}

    def passes(self, files, diff_text):
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                merge_pr.check_paths({"files": [{"path": p} for p in files]}, diff_text, self.CFG, 1)
        except SystemExit:
            return False
        return True

    def test_old_name_of_a_renamed_file_is_checked(self):
        diff_text = ("diff --git a/tests/helpers/i18nHosts.ts b/tests/helpers/localeHosts.ts\nsimilarity index 90%\n"
                     "rename from tests/helpers/i18nHosts.ts\nrename to tests/helpers/localeHosts.ts\n")
        self.assertFalse(self.passes(["tests/helpers/localeHosts.ts"], diff_text))
        diff_text = ("diff --git a/tests/helpers/i18nHosts.ts b/tests/x b/y.ts\nsimilarity index 90%\n"
                     "rename from tests/helpers/i18nHosts.ts\nrename to tests/x b/y.ts\n")
        self.assertFalse(self.passes(["tests/x b/y.ts"], diff_text))

    def test_header_with_an_ambiguous_b_slash_is_not_parsed(self):
        self.assertIsNone(merge_pr.header_paths("a/x b/y b/z"))
        self.assertEqual(merge_pr.header_paths("a/x.ts b/y.ts"), ["x.ts", "y.ts"])

    def test_file_beyond_the_github_list_and_binary_file_are_checked(self):
        self.assertFalse(self.passes([], "diff --git a/scripts/x.ts b/scripts/x.ts\n--- a/scripts/x.ts\n"
                                         "+++ b/scripts/x.ts\n@@ -1 +1 @@\n-a\n+b\n"))
        self.assertFalse(self.passes([], "diff --git a/scripts/a.bin b/scripts/a.bin\nnew file mode 100644\n"
                                         "Binary files /dev/null and b/scripts/a.bin differ\n"))

    def test_unparsed_header_is_refused_and_ordinary_files_pass(self):
        self.assertFalse(self.passes([], 'diff --git "a/\\321.bin" "b/\\321.bin"\nBinary files differ\n'))
        self.assertTrue(self.passes(["tests/a.spec.ts"], "diff --git a/tests/a.spec.ts b/tests/a.spec.ts\n"
                                                         "--- a/tests/a.spec.ts\n+++ b/tests/a.spec.ts\n"))


class DiffWords(unittest.TestCase):
    def test_word_case_is_ignored(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
            merge_pr.check_diff_words("+test('x', { tag: '@Smoke' })\n", {"forbidden_added_words": ["@smoke"],
                                                                          "forbidden_removed_words": []}, 1)


if __name__ == "__main__":
    unittest.main()
