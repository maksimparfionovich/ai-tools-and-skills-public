#!/usr/bin/env python3
"""Squash-мерж одного PR в репозиторий тестов от ночной задачи — и больше ничего.

Ночная задача актуализации тестов вливает без человека свои PR и проверенные ею PR
других авторов. У `gh pr merge` в настройках Claude Code стоит правило `ask`, которое
спрашивает подтверждение в любом режиме. Этот скрипт — узкое исключение: он вливает
только PR, который прошёл все проверки ниже, а для любой другой команды мержа правило
`ask` остаётся.

Использование:
  python tools/qa-test-sync/merge_pr.py <номер PR> --head-sha <SHA>   # проверить и влить
  python tools/qa-test-sync/merge_pr.py <номер PR> --head-sha <SHA> --dry-run

Отказ (код выхода 1), если хоть что-то не так:
  * PR не в репозитории из конфига, не открыт, черновик, база не `base_branch`;
  * ветка PR пришла из форка;
  * автор из `own_authors` (PR пользователя и самой задачи), а ветка не начинается с
    `branch_prefix`: свои PR пользователь вливает сам;
  * автор не из `own_authors`, а PR создан раньше `foreign_created_after`: более старые
    чужие PR задача не берёт;
  * голова PR не равна `--head-sha` (в ветку успели дописать то, что не проверялось);
  * GitHub не считает PR сливаемым без конфликтов;
  * PR трогает путь из `forbidden_paths` (CI, конфиг Playwright, гарды записи в прод, файлы
    прод-smoke); пути — из списка файлов PR и из диффа, со старым именем переименованного файла;
  * в добавленных строках есть слово из `forbidden_added_words` (например, `@smoke`);
  * в удалённых строках есть слово из `forbidden_removed_words` (удаление теста с `@smoke`
    или снятие тега убирает тест из постдеплойного гейта; изменённая строка с гардом
    записи в прод — тоже удалённая строка);
  * PR меняет smoke-тесты (маркеры `smoke_markers`, по умолчанию `@smoke`: теги и имена
    переменных с тегами вроде `prodSmokeTags`): задевает строки вызова теста с маркером или
    describe вокруг него (заголовок, хуки, условия, настройки); добавляет тест в describe с
    маркером; переименовывает файл со smoke-тестами или кладёт файл в путь с тегом; ветка
    отстала от `base_branch` в файле, где на `base_branch` есть smoke-тесты.

Сбой сети — отказ с `"retryable": true`: запуск можно повторить.
Настройки — `config.local.json` рядом со скриптом (пример — `config.example.json`).
"""
import argparse
import bisect
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
NETWORK_ERRORS = ("TLS handshake timeout", "forcibly closed", "connection reset", "EOF", "i/o timeout",
                  "Client.Timeout", "HTTP 502", "HTTP 503", "HTTP 504")
CODE_EXTENSIONS = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
CALL_START = re.compile(r"\b(?:test|describe)(?:\s*\.\s*\w+)*\s*\(")
SCOPE_HOOK = re.compile(r"\btest\s*\.\s*(?:beforeEach|beforeAll|afterEach|afterAll|use|skip|fixme|slow|fail"
                        r"|setTimeout|describe\s*\.\s*configure)\s*\(")
REGEX_MAY_FOLLOW = set("(,=:[!&|?{};+-*%<>~^")
BLOCK_START = re.compile(r"\b(?:for|if|while)\s*\(")
IMPORT_KEYWORD = re.compile(r"\b(?:import|export)\b")
IMPORT_DECL = re.compile(r"(?:import|export)\b[^;'\"`()=]*?\bfrom\s*(['\"])[^'\"\n]*\1")
ALIAS = re.compile(r"as\b")


def load_config():
    path = os.environ.get("QA_TEST_SYNC_CONFIG") or os.path.join(HERE, "config.local.json")
    if not os.path.exists(path):
        fail("нет файла настроек %s (пример — config.example.json)" % path)
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    for key in ("repo", "base_branch", "branch_prefix", "own_authors", "foreign_created_after",
                "forbidden_paths", "forbidden_added_words", "forbidden_removed_words"):
        if key not in cfg:
            fail("в %s нет ключа %s" % (path, key))
    return cfg


def fail(reason, retryable=False):
    out = {"merged": False, "reason": reason}
    if retryable:
        out["retryable"] = True
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(1)


def gh(*args, attempts=3):
    for attempt in range(1, attempts + 1):
        res = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
        if res.returncode == 0:
            return res.stdout
        error = (res.stderr or res.stdout).strip()
        network = any(e in error for e in NETWORK_ERRORS)
        if not network or attempt == attempts:
            fail("gh %s: %s" % (" ".join(args[:3]), error), retryable=network)
        print("gh %s, попытка %d из %d: %s" % (" ".join(args[:3]), attempt, attempts, error), file=sys.stderr)
        time.sleep(5)


def changed_lines(diff_text, sign):
    for line in diff_text.split("\n"):
        if line.startswith(sign) and not line.startswith(sign * 3):
            yield line[1:]


def check_diff_words(diff_text, cfg, number):
    for sign, key, verb in (("+", "forbidden_added_words", "добавляет"), ("-", "forbidden_removed_words", "удаляет")):
        for line in changed_lines(diff_text, sign):
            for word in cfg[key]:
                if word.lower() in line.lower():
                    fail("PR #%s %s строку с `%s`: %s" % (number, verb, word, line.strip()[:160]))


def skip_string(text, i):
    quote = text[i]
    i += 1
    while i < len(text) and text[i] not in (quote, "\n"):
        i += 2 if text[i] == "\\" else 1
    return i + 1


def skip_regex(text, i):
    in_class = False
    j = i + 1
    while j < len(text) and text[j] != "\n":
        c = text[j]
        if c == "\\":
            j += 2
            continue
        if c == "[":
            in_class = True
        elif c == "]":
            in_class = False
        elif c == "/" and not in_class:
            return j + 1
        j += 1
    return i + 1


def lex(text):
    """Разбор исходника JS/TS: пары скобок ([{ … }]), маска комментариев и маска кода (не строка и не комментарий)."""
    pairs, stack, modes = {}, [], ["code"]
    comment = bytearray(len(text))
    code = bytearray(b"\1") * len(text)
    i, prev = 0, ""
    while i < len(text):
        c = text[i]
        if modes[-1] == "template":
            if c == "\\":
                code[i:i + 2] = b"\0" * len(code[i:i + 2])
                i += 2
            elif c == "`":
                code[i] = 0
                modes.pop()
                prev = "`"
                i += 1
            elif text.startswith("${", i):
                stack.append((i + 1, True))
                modes.append("code")
                prev = "{"
                i += 2
            else:
                code[i] = 0
                i += 1
            continue
        if text.startswith("//", i) or text.startswith("/*", i):
            if text[i + 1] == "/":
                end = text.find("\n", i)
                end = len(text) if end == -1 else end
            else:
                end = text.find("*/", i + 2)
                end = len(text) if end == -1 else end + 2
            comment[i:end] = b"\1" * (end - i)
            code[i:end] = b"\0" * (end - i)
            i = end
            continue
        if c in "'\"" or (c == "/" and (prev == "" or prev in REGEX_MAY_FOLLOW)):
            end = min(skip_string(text, i) if c != "/" else skip_regex(text, i), len(text))
            code[i:end] = b"\0" * (end - i)
            i = end
            prev = c
            continue
        if c == "`":
            code[i] = 0
            modes.append("template")
            i += 1
            continue
        if c in "([{":
            stack.append((i, False))
        elif c in ")]}" and stack:
            start, closes_template_code = stack.pop()
            pairs[start] = i
            if closes_template_code:
                modes.pop()
        if not c.isspace():
            prev = c
        i += 1
    return pairs, comment, code


def smoke_markers(cfg):
    return cfg.get("smoke_markers") or [cfg.get("smoke_tag", "@smoke")]


def smoke_ranges(text, markers):
    """Строки (с 1, включительно), меняя которые PR меняет smoke-тесты файла.

    Smoke-тест — вызов теста, где есть один из маркеров (тег или имя переменной с тегами).
    Вызов целиком; describe, где лежит такой тест, — целиком, кроме тестов без маркера и
    вложенных describe без smoke-тестов (заголовок, хуки, `test.skip`, условия и настройки
    уровня describe меняют smoke-тест); хуки и настройки уровня файла, если в файле есть
    smoke-тест; маркер на describe или вне вызова теста (константа) — весь файл. Маркер в
    `import … from` и `export … from` не в счёт, кроме импорта под другим именем (`as`):
    тогда тесты с этим именем маркером не видны, и smoke — весь файл.
    """
    if not any(m.lower() in text.lower() for m in markers):
        return []
    pairs, comment, code = lex(text)
    in_import = bytearray(len(text))
    for k in IMPORT_KEYWORD.finditer(text):
        m = IMPORT_DECL.match(text, k.start())
        if code[k.start()] and m and not IMPORT_KEYWORD.search(text, k.end(), m.end()):
            in_import[m.start():m.end()] = b"\1" * (m.end() - m.start())
    line_starts = [0] + [m.end() for m in re.finditer("\n", text)]
    last = len(text) - 1

    def in_comment(pos):
        return comment[pos] == 1

    def line_of(offset):
        return bisect.bisect_right(line_starts, offset)

    def renamed(end):
        while end < len(text) and (text[end].isspace() or comment[end]):
            end += 1
        return bool(ALIAS.match(text, end))

    calls = []
    for m in CALL_START.finditer(text):
        if code[m.start()]:
            calls.append((m.start(), pairs.get(m.end() - 1, last), m.group(0)))

    def innermost(pos, exclude=None):
        owner = None
        for call in calls:
            if call is not exclude and call[0] <= pos <= call[1] and (owner is None or call[0] >= owner[0]):
                owner = call
        return owner

    whole_file = [(1, line_of(last))]
    tests = []
    marker_re = "|".join(re.escape(m) for m in markers)
    for m in re.finditer(marker_re, text, re.IGNORECASE):
        if in_comment(m.start()) or (in_import[m.start()] and not renamed(m.end())):
            continue
        owner = innermost(m.start())
        if owner is None or "describe" in owner[2]:
            return whole_file
        tests.append(owner)

    if not tests:
        return []

    def is_hook(call):
        return bool(SCOPE_HOOK.match(text, call[0]))

    def inside(inner, outer):
        return outer[0] <= inner[0] and inner[1] <= outer[1]

    def end_with_semicolon(end):
        j = end + 1
        while j < len(text) and text[j] in " \t":
            j += 1
        return j + 1 if j < len(text) and text[j] == ";" else end + 1

    def after_space(i):
        while i < len(text) and text[i].isspace():
            i += 1
        return i

    def braced_block(start, paren):
        """Блок for/if/while с фигурными скобками и цепочкой else: (начало, конец, [(открывающая, закрывающая)])."""
        end = pairs.get(paren)
        brace = after_space(end + 1) if end is not None else len(text)
        if brace >= len(text) or text[brace] != "{":
            return None
        bodies = [(brace, pairs.get(brace, last))]
        while True:
            k = after_space(bodies[-1][1] + 1)
            if not re.match(r"else\b", text[k:k + 5]):
                break
            k = after_space(k + 4)
            nested = BLOCK_START.match(text, k)
            if nested:
                inner = braced_block(k, nested.end() - 1)
                if inner is None:
                    break
                bodies += inner[2]
            elif k < len(text) and text[k] == "{":
                bodies.append((k, pairs.get(k, last)))
            else:
                break
        return (start, bodies[-1][1], bodies)

    def has_smoke(extent):
        return any(inside(t, extent) for t in tests)

    regression_calls = [(c[0], end_with_semicolon(c[1])) for c in calls
                        if "describe" not in c[2] and not is_hook(c) and not has_smoke(c)]
    nested_describes = [(c[0], end_with_semicolon(c[1])) for c in calls if "describe" in c[2] and not is_hook(c) and not has_smoke(c)]
    covered = bytearray(len(text))
    for s, e in regression_calls + nested_describes:
        covered[s:e] = b"\1" * (e - s)

    blocks = []
    for m in BLOCK_START.finditer(text):
        if code[m.start()]:
            block = braced_block(m.start(), m.end() - 1)
            if block:
                blocks.append(block)
    regression_blocks = []
    for b in sorted(blocks, key=lambda b: b[1] - b[0]):
        if has_smoke(b):
            continue
        body_code = any(not text[k].isspace() and not comment[k] and not covered[k]
                        for o, c in b[2] for k in range(o + 1, c))
        if not body_code:
            regression_blocks.append((b[0], b[1] + 1))
            covered[b[0]:b[1] + 1] = b"\1" * (b[1] + 1 - b[0])

    segments = [(s, e + 1) for s, e, _ in tests]
    for b in blocks:
        if has_smoke(b):
            pos = b[0]
            for o, c in b[2]:
                segments.append((pos, o + 1))
                pos = c
            segments.append((pos, b[1] + 1))
    for d in calls:
        if "describe" not in d[2] or is_hook(d) or not has_smoke(d):
            continue
        cuts = sorted(r for r in regression_calls + nested_describes + regression_blocks
                      if d[0] < r[0] and r[1] <= d[1] + 1)
        pos = d[0]
        for s, e in cuts:
            if s > pos:
                segments.append((pos, s))
            pos = max(pos, e)
        segments.append((pos, d[1] + 1))
    for call in calls:
        if is_hook(call) and innermost(call[0], exclude=call) is None:
            segments.append((call[0], call[1] + 1))

    ranges = []
    for s, e in segments:
        meaningful = [k for k in range(s, min(e, len(text))) if not text[k].isspace() and not comment[k]]
        if meaningful:
            ranges.append((line_of(meaningful[0]), line_of(meaningful[-1])))
    merged = []
    for s, e in sorted(ranges):
        if merged and s <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def smoke_code(text, markers):
    lines = text.split("\n")
    return ["\n".join(lines[s - 1:e]) for s, e in smoke_ranges(text, markers)]


def diff_path(raw):
    raw = raw.rstrip("\t")
    if raw == "/dev/null":
        return None
    if raw.startswith('"'):
        return "\0" + raw
    return raw[2:]


def header_paths(raw):
    """Пути из `diff --git a/X b/Y`; None, если однозначно не разобрать (кавычки, « b/» в имени)."""
    if raw.startswith('"') or not raw.startswith("a/") or raw.count(" b/") != 1:
        return None
    return raw[2:].split(" b/")


def check_paths(pr, diff_text, cfg, number):
    """Запрещённые пути — по списку файлов PR и по диффу: в списке GitHub нет старого имени
    переименованного файла и не больше 100 файлов."""
    touched = [f["path"] for f in pr["files"]]
    paths = set(touched)
    for f in diff_files(diff_text):
        if not (f["old"] or f["new"] or f["header"]):
            fail("PR #%s: путь файла в диффе не разобран — проверь вручную" % number)
        paths.update(p for p in [f["old"], f["new"]] + (f["header"] or []) if p and not p.startswith("\0"))
    blocked = sorted(p for p in paths if any(fnmatch.fnmatch(p, pat) for pat in cfg["forbidden_paths"]))
    if blocked:
        fail("PR #%s трогает запрещённые для автомержа пути: %s" % (number, ", ".join(blocked)))
    return touched


def diff_files(diff_text):
    """Файлы unified-диффа: старый и новый путь, номера удалённых (в старой версии) и добавленных (в новой) строк."""
    files = []
    cur = None
    old_no = new_no = 0
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            cur = {"old": None, "new": None, "header": header_paths(line[11:]), "removed": [], "added": [],
                   "in_hunk": False}
            files.append(cur)
            continue
        if cur is None:
            continue
        hunk = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if hunk:
            old_no, new_no = int(hunk.group(1)), int(hunk.group(2))
            cur["in_hunk"] = True
            continue
        if not cur["in_hunk"]:
            if line.startswith("--- "):
                cur["old"] = diff_path(line[4:])
            elif line.startswith("+++ "):
                cur["new"] = diff_path(line[4:])
            elif line.startswith(("rename from ", "rename to ")):
                raw = line.split(" ", 2)[2]
                cur["old" if line.startswith("rename from ") else "new"] = "\0" + raw if raw.startswith('"') else raw
            continue
        if line.startswith("+"):
            cur["added"].append(new_no)
            new_no += 1
        elif line.startswith("-"):
            cur["removed"].append(old_no)
            old_no += 1
        elif line.startswith(" "):
            old_no += 1
            new_no += 1
    return files


def file_at(repo, path, ref, missing_ok=False):
    url = "repos/%s/contents/%s?ref=%s" % (repo, urllib.parse.quote(path), ref)
    res = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github.raw", url],
                         capture_output=True, text=True, encoding="utf-8")
    if res.returncode != 0 and missing_ok and "HTTP 404" in (res.stderr or ""):
        return ""
    if res.returncode != 0:
        return gh("api", "-H", "Accept: application/vnd.github.raw", url)
    return res.stdout


def check_smoke_tests(diff_text, cfg, number, merge_base, head, main_tip):
    repo, markers = cfg["repo"], smoke_markers(cfg)
    cache = {}

    def text_at(path, ref, missing_ok=False):
        if (path, ref) not in cache:
            cache[(path, ref)] = file_at(repo, path, ref, missing_ok)
        return cache[(path, ref)]

    for f in diff_files(diff_text):
        paths = [p for p in (f["old"], f["new"]) if p]
        for p in paths:
            if p.startswith("\0"):
                fail("PR #%s: путь %s в диффе не разобран — проверь вручную" % (number, p[1:]))
            for tag in markers:
                if tag.startswith("@") and tag.lower() in p.lower():
                    fail("PR #%s трогает путь с `%s`: %s — путь попадает в `--grep %s`" % (number, tag, p, tag))
        if f["old"] and f["old"] != f["new"] and f["old"].endswith(CODE_EXTENSIONS):
            if smoke_ranges(text_at(f["old"], merge_base), markers):
                fail("PR #%s переименовывает или удаляет %s со smoke-тестами: состав гейта меняет только человек"
                     % (number, f["old"]))
        for path, ref, lines, verb in ((f["old"], merge_base, f["removed"], "удаляет или меняет"),
                                       (f["new"], head, f["added"], "добавляет")):
            if not path or not lines or not path.endswith(CODE_EXTENSIONS):
                continue
            for start, end in smoke_ranges(text_at(path, ref), markers):
                hit = [n for n in lines if start <= n <= end]
                if hit:
                    fail("PR #%s %s строки %s в %s внутри smoke-теста или его хука (строки %d–%d): "
                         "состав и тела smoke-тестов меняет только человек"
                         % (number, verb, ", ".join(map(str, hit[:5])), path, start, end))
        if main_tip != merge_base and f["new"] and f["new"].endswith(CODE_EXTENSIONS):
            tip_text = text_at(f["new"], main_tip, missing_ok=True)
            base_text = text_at(f["old"], merge_base) if f["old"] else ""
            if smoke_code(tip_text, markers) != smoke_code(base_text, markers):
                fail("PR #%s: smoke-тесты в %s изменились в %s после ответвления ветки — "
                     "подтяни %s в ветку и проверь заново" % (number, f["new"], cfg["base_branch"], cfg["base_branch"]))


def check(pr, cfg, number, head_sha):
    repo = cfg["repo"]
    owner = repo.split("/")[0]
    if pr["state"] != "OPEN":
        fail("PR #%s не открыт: %s" % (number, pr["state"]))
    if pr["isDraft"]:
        fail("PR #%s — черновик" % number)
    if pr["baseRefName"] != cfg["base_branch"]:
        fail("база PR #%s — %s, а не %s" % (number, pr["baseRefName"], cfg["base_branch"]))
    if pr.get("isCrossRepository") or (pr.get("headRepositoryOwner") or {}).get("login") != owner:
        fail("ветка PR #%s пришла не из %s" % (number, repo))
    if pr["headRefName"] == cfg["base_branch"]:
        fail("ветка PR #%s — сама %s" % (number, cfg["base_branch"]))
    author = (pr.get("author") or {}).get("login") or ""
    if author in cfg["own_authors"] and not pr["headRefName"].startswith(cfg["branch_prefix"]):
        fail("PR #%s автора %s из ветки %s: свои PR не из %s вливает пользователь"
             % (number, author, pr["headRefName"], cfg["branch_prefix"]))
    if author not in cfg["own_authors"] and pr["createdAt"] < cfg["foreign_created_after"]:
        fail("PR #%s автора %s создан %s, раньше %s: старые чужие PR вливает пользователь"
             % (number, author, pr["createdAt"], cfg["foreign_created_after"]))
    if not pr["headRefOid"].startswith(head_sha) or len(head_sha) < 7:
        fail("голова PR #%s — %s, а проверялся %s" % (number, pr["headRefOid"], head_sha))
    if pr["mergeable"] != "MERGEABLE":
        fail("GitHub не даёт влить PR #%s без конфликтов: mergeable=%s" % (number, pr["mergeable"]))

    diff_text = gh("pr", "diff", str(number), "--repo", repo)
    touched = check_paths(pr, diff_text, cfg, number)
    check_diff_words(diff_text, cfg, number)
    main_tip = gh("api", "repos/%s/commits/%s" % (repo, cfg["base_branch"]), "--jq", ".sha").strip()
    merge_base = gh("api", "repos/%s/compare/%s...%s" % (repo, main_tip, pr["headRefOid"]),
                    "--jq", ".merge_base_commit.sha").strip()
    check_smoke_tests(diff_text, cfg, number, merge_base, pr["headRefOid"], main_tip)
    return touched


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Squash-мерж PR в репозиторий тестов от ночной задачи")
    ap.add_argument("number", type=int)
    ap.add_argument("--head-sha", required=True, help="SHA головы, которую проверяли прогоном")
    ap.add_argument("--dry-run", action="store_true", help="только проверки, без мержа")
    a = ap.parse_args()

    cfg = load_config()
    repo = cfg["repo"]
    fields = ("state,isDraft,baseRefName,headRefName,headRefOid,isCrossRepository,headRepositoryOwner,"
              "author,createdAt,mergeable,files,url")
    for _ in range(6):
        pr = json.loads(gh("pr", "view", str(a.number), "--repo", repo, "--json", fields))
        # GitHub считает mergeable лениво: сразу после push отвечает UNKNOWN.
        if pr["mergeable"] != "UNKNOWN":
            break
        time.sleep(5)
    touched = check(pr, cfg, a.number, a.head_sha)

    if a.dry_run:
        print(json.dumps({"merged": False, "dry_run": True, "url": pr["url"], "files": touched}, ensure_ascii=False))
        return

    res = subprocess.run(["gh", "pr", "merge", str(a.number), "--repo", repo, "--squash",
                          "--match-head-commit", pr["headRefOid"]], capture_output=True, text=True, encoding="utf-8")
    merged = json.loads(gh("pr", "view", str(a.number), "--repo", repo, "--json", "state,mergeCommit"))
    if merged["state"] != "MERGED":
        error = (res.stderr or res.stdout).strip()
        fail("PR #%s не влит, состояние %s: %s" % (a.number, merged["state"], error),
             retryable=res.returncode != 0 and any(e in error for e in NETWORK_ERRORS))
    print(json.dumps({"merged": True, "url": pr["url"], "mergeCommit": (merged.get("mergeCommit") or {}).get("oid"),
                      "files": touched}, ensure_ascii=False))


if __name__ == "__main__":
    main()
