#!/usr/bin/env python3
"""PreToolUse-хук Claude Code: не даёт агенту выкатить прод или UAT из shell-команды.

Claude Code передаёт в stdin JSON вызова инструмента. Если команда похожа на выкатку
прода — причина пишется в stderr, код выхода 2: вызов блокируется, причина уходит агенту.
Всё остальное пропускается (код 0). Исключение внутри проверки тоже блокирует (код 2); таймаут
хука Claude Code не блокирует, поэтому вызовы git ограничены общим бюджетом времени.

Что считается выкаткой прода — типичные схемы CI на тегах и gitops:
  * тег или ветка с подстрокой `release` (даже внутри слова) катит прод;
  * слово `prod`/`uat` в теге или ветке катит прод/UAT;
  * `git push --tags/--mirror/--follow-tags/--all`, refspec с `*` уносят пачку веток или тегов;
  * в gitops-репозитории (`argocd`/`gitops` в команде, рабочей папке или адресе remote)
    выкатывает то, что лежит в main: прямой пуш в main/master, пуш без явной ветки и мерж PR
    запрещены; ветки пушить можно — изменения в main попадают через PR, его мержит человек;
  * опубликованный GitHub Release катит прод;
  * ручной запуск workflow / dispatch / создание тега через API с prod/uat/release.

Команда разбирается, как её прочтёт bash или PowerShell (`scan`): части по разделителям вне
кавычек, слова без кавычек и экранирования, без комментариев и тел heredoc. Слова ищутся и в
исходном тексте, и в разобранных словах. Подкоманды git и gh берутся из слов. Пуш без явной
ветки проверяется по ветке, которую назовёт git, и по настройкам пуша репозитория. Команду, которую
разобрать не удалось, хук запрещает, если в ней есть пуш, релиз или запуск workflow рядом с
prod/uat/release или пачкой тегов.

Исключения — только для простой формы команды:
  * `ref_names_safe_repos`: пуш с prod/uat в имени ветки в репозиторий, где имя ветки ничего не
    выкатывает (репозиторий автотестов). Репозиторий — по адресам remote, которые назовёт git.
  * `dispatch_safe_repos` (`owner/repo`): `gh workflow run -R owner/repo` с prod/uat/release —
    вся команда Bash одна эта команда, в репозитории workflow ничего не выкатывает.

Настройки — в `config.local.json` рядом со скриптом или в файле из `DEPLOY_GUARD_CONFIG`
(пример — `config.example.json`, описание полей — README.md). Без файла работают значения
по умолчанию.
"""
import json
import os
import re
import subprocess
import sys
import time

DEFAULTS = {
    "release_substring": "release",
    "prod_words": ["prod", "uat"],
    "gitops_markers": ["argocd", "gitops"],
    "gitops_protected_branches": ["main", "master"],
    "block_github_release": True,
    "ref_names_safe_repos": [],
    "dispatch_safe_repos": [],
}

# Поиск в тексте — для команд внутри строк других команд (`sh -c '…'`), которые словами не разобрать.
GH = r"\bgh(?:\.exe)?[\"']?\s+"
GH_RELEASE_TEXT = re.compile(GH + r"release\s+(create|new|edit|upload)\b")
GH_WORKFLOW_RUN_TEXT = re.compile(GH + r"workflow\s+run\b")
GH_PR_MERGE_TEXT = re.compile(GH + r"pr\s+merge\b")
GIT_WORD = re.compile(r"\bgit\b")
PUSH_WORD = re.compile(r"\bpush\b")
API_WRITE = re.compile(
    r"(-x\s*['\"]?(post|patch|put)\b|--request[=\s]+['\"]?(post|patch|put)\b|--method[=\s]+['\"]?(post|patch|put)\b"
    r"|(?<!\S)(-d|--data\S*|-f|-F|--field|--raw-field|--input)(?=\s|=))",
    re.IGNORECASE,
)
# Опции git до подкоманды, у которых значение идёт отдельным словом.
GIT_OPTS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}
# Переменные окружения, которые меняют репозиторий или настройки git.
GIT_ENV_DANGER = re.compile(r"^(\$env:)?GIT_(DIR|WORK_TREE|NAMESPACE|COMMON_DIR|INDEX_FILE|CONFIG\w*)=",
                            re.IGNORECASE)
# Команды git, которые не меняют текущую ветку (до пуша без явной ветки). Отдельно: rebase — без
# --onto и с одним аргументом, stash — кроме `stash branch`.
GIT_KEEPS_BRANCH = {"add", "commit", "status", "log", "diff", "show", "fetch", "pull", "merge", "cherry-pick",
                    "reset", "restore", "rm", "mv", "tag", "rebase", "stash", "rev-parse", "ls-files", "blame",
                    "grep", "describe", "shortlog", "notes", "format-patch", "am", "apply", "clean", "revert",
                    "merge-base", "rev-list", "ls-remote", "ls-tree", "cat-file", "for-each-ref", "show-ref",
                    "name-rev", "cherry", "range-diff", "count-objects", "check-ignore", "var", "version", "help"}
BRANCH_LISTING = {"--show-current", "-a", "--all", "-r", "--remotes", "--list", "-l", "-v", "-vv", "--contains",
                  "--merged", "--no-merged", "--format"}
# Встроенные подкоманды git: неизвестная подкоманда — возможно, алиас.
GIT_BUILTINS = GIT_KEEPS_BRANCH | {
    "push", "branch", "checkout", "switch", "clone", "config", "init", "remote", "worktree", "submodule",
    "bisect", "ls-remote", "ls-tree", "reflog", "rev-list", "show-ref", "symbolic-ref", "update-ref", "cat-file",
    "for-each-ref", "archive", "bundle", "help", "version", "var", "check-ignore", "name-rev", "cherry",
    "range-diff", "maintenance", "sparse-checkout", "lfs", "gc", "fsck", "prune", "repack", "count-objects",
    "merge-base", "hash-object", "difftool", "mergetool", "whatchanged", "annotate", "verify-commit",
    "credential", "update-index", "diff-tree", "diff-files", "diff-index", "write-tree", "read-tree"}
# Общий бюджет на вызовы git за одну проверку: хук должен уложиться в свой таймаут (15 с).
GIT_BUDGET_S = 8.0
_deadline = [0.0]
_budget_out = [False]


API_FIELD_FLAGS = ("-f", "-F", "--field", "--raw-field", "--input", "-d", "--data", "--data-raw", "--data-binary",
                   "--data-urlencode", "--json")


def api_writes(tokens):
    """Запрос gh api / curl пишет: метод — последний `-X`/`--method`/`--request`; без метода —
    POST, если есть поля или тело (так делают и gh, и curl)."""
    method, fields, i = None, False, 0
    while i < len(tokens):
        t = tokens[i]
        if t in ("-X", "--method", "--request") and i + 1 < len(tokens):
            method = tokens[i + 1].upper()
            i += 2
            continue
        if t.startswith(("--method=", "--request=")):
            method = t.split("=", 1)[1].upper()
        elif t.startswith("-X") and len(t) > 2:
            method = t[2:].lstrip("=").upper()
        elif t in API_FIELD_FLAGS or t.startswith(tuple(f + "=" for f in API_FIELD_FLAGS if f.startswith("--"))) \
                or (t[:2] in ("-f", "-F", "-d") and len(t) > 2):
            fields = True
        i += 1
    return method in ("POST", "PUT", "PATCH", "DELETE") if method else fields


def push_text(s):
    """В тексте есть `git`, а после него `push` (линейно, без регулярки с `.*`)."""
    m = GIT_WORD.search(s)
    return bool(m and PUSH_WORD.search(s, m.end()))
GIT_BIN = re.compile(r"(^|[/\\])git(\.exe)?$", re.IGNORECASE)
GH_BIN = re.compile(r"(^|[/\\])gh(\.exe)?$", re.IGNORECASE)
ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Опции `git push`, у которых значение идёт отдельным словом.
PUSH_OPTS_WITH_VALUE = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
# Символы в remote или refspec, которые оболочка раскроет или подставит.
EXPANDED = set("$`{}*?[]()")
CD_WORDS = {"cd", "set-location", "sl", "chdir"}
# Программы, которые выполняют переданный им текст как команду (`sh -c '…'`, `eval`, `ssh host …`).
EXECUTORS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "eval", "exec", "xargs", "env", "nohup", "timeout",
             "watch", "ssh", "sudo", "su", "pwsh", "powershell", "cmd", "wsl", "command", "builtin", "time",
             "nice", "setsid", "script", "python", "python3", "py", "node", "perl", "ruby", "iex",
             "invoke-expression", "start-process", "docker", "kubectl", "tsh"}
# Команды git, которые можно ставить перед пушем в репозиторий из ref_names_safe_repos: ни папку,
# ни remote они не меняют.
GIT_BEFORE_PUSH = {"add", "commit", "status", "log", "diff", "show", "fetch", "pull", "rebase", "stash"}
# Что меняет папку или репозиторий пуша так, что хук этого не повторит.
INDIRECTION = re.compile(
    r"[(){}`]|\b(?:pushd|popd|eval|exec|source|builtin|command|iex|invoke-expression|xargs)\b|(?:^|[\s;&|])\.\s"
    r"|\benv\b|--chdir|-execdir|\bCDPATH\b|\b(?:ba|z|da|k|c|tc)?sh(?:\.exe)?\b|\bpwsh\b|\bpowershell\b"
    r"|\bGIT_[A-Z_]+\b", re.IGNORECASE)
GIT_ENV_OVERRIDES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_CONFIG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
                     "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")
# Исключение dispatch_safe_repos: команда, в которой оболочка может сделать что-то кроме одной
# команды с этими аргументами (несколько команд, продолжение строки, комментарий, подстановка, glob).
SHELL_SPECIAL = re.compile(r"[#&(){}$`<>;|\\*?\[\]~!\x00\r\n]")
GH_EXACT = re.compile(r"^(?:gh|gh\.exe|(?:/c|c:)/program files/github cli/gh\.exe)$", re.IGNORECASE | re.ASCII)
OWNER_REPO = re.compile(r"^(?:(?:https://)?github\.com/)?([a-z0-9-]+/[a-z0-9._-]+?)(?:\.git)?/?$",
                        re.IGNORECASE | re.ASCII)
WORKFLOW_RUN_VALUE_FLAGS = {"-f", "-F", "-r", "--field", "--raw-field", "--ref"}
HEREDOC = re.compile(r"<<(-)?[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|([^\s;&|<>()'\"]+))")


def load_config():
    """Значения по умолчанию, поверх — config.local.json или DEPLOY_GUARD_CONFIG. Битый файл или поле
    не того типа не ломают хук: остаются значения по умолчанию, предупреждение — в stderr."""
    cfg = dict(DEFAULTS)
    path = os.environ.get("DEPLOY_GUARD_CONFIG") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "config.local.json")
    if not os.path.isfile(path):
        return cfg
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("в файле не объект JSON")
    except Exception as exc:
        sys.stderr.write("deploy-guard: не прочитал %s (%s), работаю со значениями по умолчанию\n" % (path, exc))
        return cfg
    for key, value in data.items():
        if key not in DEFAULTS:
            continue
        default = DEFAULTS[key]
        ok = (isinstance(value, list) and all(isinstance(v, str) for v in value)) if isinstance(default, list) \
            else isinstance(value, type(default))
        if ok:
            cfg[key] = value
        else:
            sys.stderr.write("deploy-guard: поле %s в %s не того типа, беру значение по умолчанию\n" % (key, path))
    return cfg


def word_re(words):
    words = [re.escape(w.lower()) for w in words if w]
    if not words:
        return None
    return re.compile(r"(?<![a-z0-9])(%s)(?![a-z0-9])" % "|".join(words))


# ---------- разбор команды ----------

class _Part:
    def __init__(self, sep):
        self.sep, self.raw, self.bare, self.tokens, self.tok = sep, [], [], [], None
        self.substs = []

    def add(self, raw, plain, bare):
        self.raw.append(raw)
        self.bare.append(bare)
        if self.tok is None:
            self.tok = []
        self.tok.append(plain)

    def space(self, ch):
        self.raw.append(ch)
        self.bare.append(ch)
        if self.tok is not None:
            self.tokens.append("".join(self.tok))
            self.tok = None

    def done(self):
        self.space("")
        return {"sep": self.sep, "raw": "".join(self.raw), "bare": "".join(self.bare), "tokens": self.tokens,
                "heredocs": [], "substs": self.substs}


def scan(command, powershell=False):
    """Команда → части [{sep, raw, bare, tokens}] или None, если синтаксис не разобрать (незакрытая
    кавычка). sep — разделитель перед частью; raw — её текст с кавычками; bare — текст вне кавычек;
    tokens — слова, как их получит программа: без кавычек и экранирования. Комментарии и тела heredoc
    в части не входят."""
    return _scan_powershell(command) if powershell else _scan_bash(command)


def _split(parts, part, sep):
    parts.append(part.done())
    return _Part(sep)


def _skip_heredoc_bodies(s, i, pending, bodies=None):
    """С начала строки i пропускает тела heredoc из pending; возвращает индекс после них."""
    n = len(s)
    while pending:
        delim, strip = pending.pop(0)
        body = []
        while i < n:
            j = s.find("\n", i)
            line = s[i:] if j < 0 else s[i:j]
            i = n if j < 0 else j + 1
            if (line.lstrip("\t") if strip else line).rstrip("\r") == delim:
                break
            body.append(line)
        if bodies is not None:
            bodies.append("\n".join(body))
    return i


def _dquote_end(s, i):
    """s[i] — открывающая `"`: индекс после закрывающей или -1. Подстановки внутри — целиком."""
    j, n = i + 1, len(s)
    while j < n:
        c = s[j]
        if c == "\\":
            j += 2
        elif c == '"':
            return j + 1
        elif (c == "$" and s.startswith("(", j + 1)) or c == "`":
            j = _subst_end(s, j)
            if j < 0:
                return -1
        else:
            j += 1
    return -1


def _subst_end(s, i):
    """s[i:] начинается с `$(` или обратной кавычки: индекс после конца подстановки или -1.
    Внутри `$(…)` понимает кавычки, вложенные подстановки, комментарии и heredoc; `$((…))` — по скобкам."""
    n = len(s)
    if s[i] == "`":
        j = i + 1
        while j < n:
            if s[j] == "\\":
                j += 2
            elif s[j] == "`":
                return j + 1
            else:
                j += 1
        return -1
    arithmetic = s.startswith("$((", i)
    depth, j, pending, escaped = 0, i + 1, [], -1
    while j < n:
        c = s[j]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        elif arithmetic:
            pass
        elif c == "\\":
            escaped = j + 1
            j += 2
            continue
        elif c == "$" and s.startswith("'", j + 1):
            k = j + 2
            while k < n and s[k] != "'":
                k += 2 if s[k] == "\\" else 1
            if k >= n:
                return -1
            j = k + 1
            continue
        elif c == "'":
            k = s.find("'", j + 1)
            if k < 0:
                return -1
            j = k + 1
            continue
        elif c == '"':
            j = _dquote_end(s, j)
            if j < 0:
                return -1
            continue
        elif (c == "$" and s.startswith("(", j + 1)) or c == "`":
            j = _subst_end(s, j)
            if j < 0:
                return -1
            continue
        elif c == "#" and s[j - 1] in " \t\n(;&|" and j - 1 != escaped:
            k = s.find("\n", j)
            j = n if k < 0 else k
            continue
        elif s.startswith("case", j) and s[j - 1] in " \t\n(;&|" and s[j + 4:j + 5] in (" ", "\t", "\n"):
            return -1  # `a)` в case закрыл бы подстановку раньше времени: такую команду не разбираем
        elif s.startswith("<<<", j):
            j += 3
            continue
        elif s.startswith("<<", j):
            m = HEREDOC.match(s, j)
            if m:
                pending.append((next(g for g in m.group(2, 3, 4) if g is not None), bool(m.group(1))))
                j = m.end()
                continue
        elif c == "\n" and pending:
            j = _skip_heredoc_bodies(s, j + 1, pending)
            continue
        j += 1
    return -1


def subst_body(s, i, j):
    """Текст команды внутри подстановки s[i:j] или None для арифметики `$((…))`."""
    if s[i] == "`":
        return s[i + 1:j - 1].replace("\\`", "`")
    if s.startswith("$((", i):
        return None
    return s[i + 2:j - 1]


def _scan_bash(s):
    parts, part, pending, i, n = [], _Part(None), [], 0, len(s)
    while i < n:
        c = s[i]
        if (c == "$" and s.startswith("(", i + 1)) or c == "`":
            j = _subst_end(s, i)
            if j < 0:
                return None
            body = subst_body(s, i, j)
            if body is not None:
                part.substs.append(body)
            part.add(s[i:j], s[i:j], "$()")
            i = j
            continue
        if s.startswith("<<<", i):
            part.add("<<<", "<<<", "<<<")
            i += 3
            continue
        if c == "\\":
            if s.startswith("\n", i + 1) or s.startswith("\r\n", i + 1):
                i += 2 if s[i + 1] == "\n" else 3
                continue
            nxt = s[i + 1] if i + 1 < n else ""
            part.add(c + nxt, nxt, nxt)
            i += 2
            continue
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                return None
            part.add(s[i:j + 1], s[i + 1:j], "''")
            i = j + 1
            continue
        if c == "$" and s.startswith("'", i + 1):
            j, out = i + 2, []
            while j < n and s[j] != "'":
                if s[j] == "\\" and j + 1 < n:
                    out.append(s[j + 1])
                    j += 2
                else:
                    out.append(s[j])
                    j += 1
            if j >= n:
                return None
            part.add(s[i:j + 1], "".join(out), "''")
            i = j + 1
            continue
        if c == '"':
            j, out = i + 1, []
            while j < n and s[j] != '"':
                if s[j] == "\\" and j + 1 < n and s[j + 1] == "\n":
                    j += 2
                elif s[j] == "\\" and j + 1 < n and s[j + 1] in '"\\$`':
                    out.append(s[j + 1])
                    j += 2
                elif (s[j] == "$" and s.startswith("(", j + 1)) or s[j] == "`":
                    k = _subst_end(s, j)
                    if k < 0:
                        return None
                    body = subst_body(s, j, k)
                    if body is not None:
                        part.substs.append(body)
                    out.append(s[j:k])
                    j = k
                else:
                    out.append(s[j])
                    j += 1
            if j >= n:
                return None
            part.add(s[i:j + 1], "".join(out), '""')
            i = j + 1
            continue
        if c == "#" and part.tok is None and (i == 0 or s[i - 1] in " \t\n;&|()<>"):
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        if s.startswith("<<", i) and not s.startswith("<<<", i):
            m = HEREDOC.match(s, i)
            if m:
                pending.append((next(g for g in m.group(2, 3, 4) if g is not None), bool(m.group(1)), len(parts)))
                part.add(m.group(0), m.group(0), m.group(0))
                i = m.end()
                continue
        if c == "\n":
            part = _split(parts, part, "\n")
            owners = [idx for _, _, idx in pending]
            bodies = []
            i = _skip_heredoc_bodies(s, i + 1, [(d, st) for d, st, _ in pending], bodies)
            pending = []
            for idx, body in zip(owners, bodies):
                parts[idx]["heredocs"].append(body)
            continue
        two = s[i:i + 2]
        if two in ("&&", "||"):
            part = _split(parts, part, two)
            i += 2
            continue
        if two == "|&":
            part = _split(parts, part, "|")
            i += 2
            continue
        if c in ";|":
            part = _split(parts, part, c)
            i += 1
            continue
        if c == "&":
            if (i and s[i - 1] in "<>") or s.startswith(">", i + 1):
                part.add(c, c, c)
            else:
                part = _split(parts, part, "&")
            i += 1
            continue
        if c in " \t\r":
            part.space(c)
            i += 1
            continue
        part.add(c, c, c)
        i += 1
    parts.append(part.done())
    return parts


PS_SINGLE = "'\u2018\u2019\u201a\u201b"
PS_DOUBLE = '"\u201c\u201d\u201e'


def _scan_powershell(s):
    parts, part, i, n = [], _Part(None), 0, len(s)
    while i < n:
        c = s[i]
        if c == "`":
            if s.startswith("\n", i + 1) or s.startswith("\r\n", i + 1):
                i += 2 if s[i + 1] == "\n" else 3
                continue
            nxt = s[i + 1] if i + 1 < n else ""
            part.add(c + nxt, nxt, nxt)
            i += 2
            continue
        if c == "@" and i + 1 < n and (s[i + 1] in PS_SINGLE or s[i + 1] in PS_DOUBLE):
            m = re.match(r"@(['\"\u2018\u2019\u201a\u201b\u201c\u201d\u201e])[ \t]*\r?\n", s[i:])
            if m:
                end = re.search(r"\r?\n[" + re.escape(PS_SINGLE + PS_DOUBLE) + r"]@", s[i + m.end():])
                if not end:
                    return None
                body_end = i + m.end() + end.start()
                stop = i + m.end() + end.end()
                part.add(s[i:stop], s[i + m.end():body_end], "''")
                i = stop
                continue
        if c in PS_SINGLE or c in PS_DOUBLE:
            quotes = PS_SINGLE if c in PS_SINGLE else PS_DOUBLE
            j, out = i + 1, []
            while j < n:
                if s[j] in quotes:
                    if j + 1 < n and s[j + 1] in quotes:
                        out.append(s[j])
                        j += 2
                        continue
                    break
                if quotes is PS_DOUBLE and s[j] == "`" and j + 1 < n:
                    out.append(s[j + 1])
                    j += 2
                    continue
                out.append(s[j])
                j += 1
            if j >= n:
                return None
            part.add(s[i:j + 1], "".join(out), "''")
            i = j + 1
            continue
        if s.startswith("<#", i):
            j = s.find("#>", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c == "#" and (i == 0 or s[i - 1] in " \t\n;|"):
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        two = s[i:i + 2]
        if two in ("&&", "||"):
            part = _split(parts, part, two)
            i += 2
            continue
        if c in ";|\n":
            part = _split(parts, part, c)
            i += 1
            continue
        if c in " \t\r":
            part.space(c)
            i += 1
            continue
        part.add(c, c, c)
        i += 1
    parts.append(part.done())
    return parts


def parts_of(command, tool_name):
    parts = scan(command, tool_name == "PowerShell")
    if parts is None:  # не разобрать: вся команда одной частью, слова — по пробелам
        return [{"sep": None, "raw": command, "bare": command, "tokens": command.split()}], False
    return parts, True


# ---------- git ----------

def git_call(tokens):
    """(индекс git, опции git до подкоманды, подкоманда, её аргументы) или None."""
    at = next((i for i, t in enumerate(tokens) if GIT_BIN.search(t)), None)
    if at is None:
        return None
    opts, i = [], at + 1
    while i < len(tokens) and tokens[i].startswith("-"):
        opts.append(tokens[i])
        if tokens[i] in GIT_OPTS_WITH_VALUE and i + 1 < len(tokens):
            opts.append(tokens[i + 1])
            i += 2
            continue
        i += 1
    if i >= len(tokens):
        return None
    return at, opts, tokens[i].lower(), tokens[i + 1:]


def env_prefix_ok(tokens, at):
    """Перед программой только присваивания переменных, и ни одна не меняет репозиторий git."""
    return all(ENV_ASSIGN.match(t) and not GIT_ENV_DANGER.match(t) for t in tokens[:at])


def keeps_branch(call):
    """Команда git не меняет текущую ветку и папку: только `-C` и `--no-pager` из опций."""
    at, opts, sub, args = call
    plain_opts = [o for o in opts if o not in ("--no-pager", "-P")]
    if len(plain_opts) % 2:
        return False
    for k in range(0, len(plain_opts), 2):
        name, value = plain_opts[k], plain_opts[k + 1].lower()
        if name == "-c" and not value.startswith(("alias.", "include", "push.", "remote.", "branch.", "url.",
                                                  "core.hookspath", "core.worktree")):
            continue
        if name != "-C":
            return False
    if sub == "branch":  # только просмотр веток
        return all(a.split("=", 1)[0] in BRANCH_LISTING for a in args if a.startswith("-")) and \
            (not [a for a in args if not a.startswith("-")] or any(a in ("--list", "-l") for a in args))
    if sub not in GIT_KEEPS_BRANCH:
        return False
    if sub == "rebase":
        return "--onto" not in args and len([a for a in args if not a.startswith("-")]) <= 1
    if sub == "stash":
        return args[:1] != ["branch"]
    return True


def parse_push(tokens):
    """{at, opts, positional, flags} для `git … push …` или None."""
    call = git_call(tokens)
    if call is None or call[2] != "push":
        return None
    at, opts, _, args = call
    positional, flags, i = [], set(), 0
    while i < len(args):
        t = args[i]
        if t == "--":
            positional += args[i + 1:]
            break
        if t.startswith("-"):
            flags.add(t.split("=", 1)[0])
            if t in PUSH_OPTS_WITH_VALUE:
                i += 1
        else:
            positional.append(t)
        i += 1
    return {"at": at, "opts": opts, "positional": positional, "flags": flags}


def git_out(path, *args, ok_codes=(0,)):
    """Вывод `git -C path …` или None, если git не ответил или кончился общий бюджет времени."""
    left = _deadline[0] - time.monotonic()
    if not path:
        return None
    if left <= 0.2:
        _budget_out[0] = True
        return None
    try:
        r = subprocess.run(["git", "-C", path] + list(args), capture_output=True, timeout=min(5.0, left),
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if r.returncode not in ok_codes:
        return None
    return r.stdout.decode("utf-8", "replace")


def push_config_problem(path, remote, implicit):
    """Причина отказа из настроек пуша в config репозитория (они действуют без слов в команде) или None.
    None и когда git не ответил — тогда решают другие проверки."""
    out = git_out(path, "config", "--get-regexp",
                  r"^(push\.(followtags|default|recursesubmodules)|remote\.[^ ]+\.(push|mirror))$", ok_codes=(0, 1))
    if out is None and _budget_out[0]:
        return "хук не успел прочитать настройки пуша (кончилось время на вызовы git)."
    for line in (out or "").splitlines():
        key, _, value = line.strip().partition(" ")
        key, value = key.lower(), value.strip().lower()
        if key == "push.followtags" and value in ("true", "yes", "on", "1"):
            return "в config репозитория push.followTags: с пушем уходят теги, среди них могут быть релизные."
        if key == "push.recursesubmodules" and value in ("on-demand", "only"):
            return "в config репозитория push.recurseSubmodules: с пушем уходят ветки подмодулей, их хук не видит."
        if key == "remote.%s.mirror" % remote.lower() and value in ("true", "yes", "on", "1"):
            return "remote %s в config — зеркало (mirror): пуш уносит все ветки и теги." % remote
        if implicit and key == "remote.%s.push" % remote.lower():
            return "у remote %s в config свой refspec пуша (remote.*.push): без явной ветки уйдёт он." % remote
        if implicit and key == "push.default" and value == "matching":
            return "в config push.default=matching: без явной ветки уходят все совпадающие ветки."
    return None


def push_remote(path, positional):
    """Remote пуша: из команды, иначе тот, куда отправит git (@{push}, remote.pushDefault), иначе origin."""
    if positional:
        return positional[0]
    target = git_out(path, "rev-parse", "--abbrev-ref", "@{push}")
    if target and "/" in target:
        return target.strip().split("/", 1)[0]
    default = git_out(path, "config", "remote.pushDefault")
    return default.strip() if default and default.strip() else "origin"


def push_path(opts, cwd):
    """Папка, из которой идёт пуш: рабочая папка части и `git -C`. None — не определить
    (опции git, кроме `-C`, могут сменить и папку, и настройки пуша)."""
    path, i = cwd, 0
    while i < len(opts):
        if opts[i] != "-C" or i + 1 >= len(opts):
            return None
        path = local_path(opts[i + 1], path)
        i += 2
    return path


def pushed_branch_names(path):
    """Текущая ветка и ветка, в которую её отправит git (`@{push}`), или None, если не узнать."""
    head = git_out(path, "symbolic-ref", "--short", "-q", "HEAD")
    if not head or not head.strip():
        return None
    names = [head.strip()]
    target = git_out(path, "rev-parse", "--symbolic-full-name", "@{push}")
    if target and target.strip():
        names.append(target.strip())
    return names


def remote_push_urls(path, remote):
    """Адреса, куда git отправит пуш в remote (с pushurl и insteadOf/pushInsteadOf), или None."""
    out = git_out(path, "remote", "get-url", "--push", "--all", remote)
    urls = [u.strip() for u in (out or "").splitlines() if u.strip()]
    return urls or None


def repo_name(url):
    """git@github.com:org/e2e-tests.git, https://…/e2e-tests, /path/e2e-tests → e2e-tests."""
    url = url.strip().strip("\"'").replace("\\", "/").rstrip("/")
    url = re.sub(r"\.git$", "", url, flags=re.IGNORECASE)
    return re.split(r"[/:]", url)[-1].lower()


def local_path(p, base):
    """Путь из команды → путь в ОС относительно base; None, если не угадать (переменные, опции, glob)."""
    p = p.strip().strip("\"'").replace("\\", "/")
    if not p or p.startswith("-") or set(p) & set("$%*?[{~`"):
        return None
    if os.name == "nt":  # Git Bash: /c/Users/… → C:/Users/…
        m = re.match(r"^/([a-zA-Z])(/|$)", p)
        if m:
            p = m.group(1) + ":/" + p[3:]
    if os.path.isabs(p):
        return p
    return os.path.join(base, p) if base else None


PUSHD_WORDS = {"pushd", "push-location"}
POPD_WORDS = {"popd", "pop-location"}


def cd_target(part, cur):
    """(меняет ли часть папку, папка после неё): папка — только существующая после простого `cd X`
    или `pushd X`; popd, `cd` не первым словом (`{ cd`, `(cd`, `then cd`) — папка неизвестна (None)."""
    tokens = part["tokens"]
    words = [t.lstrip("({!").lower() for t in tokens]
    moving = CD_WORDS | PUSHD_WORDS | POPD_WORDS
    if any(w in moving for w in words[1:]) or (words and words[0] in POPD_WORDS) \
            or (tokens and words[0] in moving and tokens[0].lower() != words[0]):
        return True, None
    if not tokens or tokens[0].lower() not in CD_WORDS | PUSHD_WORDS:
        return False, cur
    args = [t for t in tokens[1:] if t.lower() not in ("-path", "-literalpath")]
    if len(args) != 1:
        return True, None
    path = local_path(args[0], cur)
    return True, path if path and os.path.isdir(path) else None


def push_to_safe_repo(push, part, ctx, safe):
    """True, только если пуш точно уходит в репозиторий из `safe`. Только простая форма: git первым
    словом, из опций git — только `-C`, до пуша — `cd` в существующую папку и безопасные команды git
    (`check_command`, chain_ok), без подоболочек и обёрток; адреса — те, что назовёт git."""
    safe = {s.lower() for s in safe if s}
    if not safe or not ctx["chain_ok"] or not env_prefix_ok(part["tokens"], push["at"]) \
            or any(os.environ.get(v) for v in GIT_ENV_OVERRIDES):
        return False
    if INDIRECTION.search(ctx["bare"].replace(part["bare"], " ", 1)) or INDIRECTION.search(
            " ".join(t for t in part["bare"].split() if not ENV_ASSIGN.match(t))) \
            or ctx["git_env_danger"]:
        return False
    path = push_path(push["opts"], ctx["seg_cwd"])
    if path is None or "--repo" in push["flags"]:
        return False
    remote = push["positional"][0] if push["positional"] else None
    if remote and re.search(r"[/:]", remote):
        rules = git_out(path, "config", "--get-regexp", r"^url\..*insteadof$", ok_codes=(0, 1))
        if rules is None or rules.strip():
            return False  # адрес в команде git может подменить по insteadOf
        urls = [remote]
    else:
        urls = remote_push_urls(path, push_remote(path, push["positional"]))
    return bool(urls) and all(repo_name(u) in safe for u in urls)


def gitops_push_problem(push, protected):
    """Причина отказа для пуша в gitops-репозиторий или None: ветки можно, main/master — нет."""
    refspecs, flags = push["positional"][1:], push["flags"]
    names = "/".join(protected) or "main"
    if not refspecs:
        return ("git push в gitops-репозиторий без явной ветки запрещён: пушится текущая ветка, а она может "
                "оказаться %s. Укажи ветку: git push origin <ветка>." % names)
    for spec in refspecs:
        spec = spec.lstrip("+")
        dst = spec.split(":", 1)[1] if ":" in spec else spec
        if dst.startswith("refs/tags/"):
            continue
        branch = dst[len("refs/heads/"):] if dst.startswith("refs/heads/") else dst
        if branch.upper() in ("HEAD", "@"):
            return ("git push в gitops-репозиторий с HEAD запрещён: HEAD может указывать на %s. "
                    "Укажи ветку явно: git push origin <ветка>." % names)
        if branch.lower() in (p.lower() for p in protected):
            return ("git push в %s gitops-репозитория запрещён: то, что лежит в %s, выкатывается. "
                    "Пушь ветку и открывай PR — мержит человек." % (branch, branch))
    return None


# ---------- gh ----------

def gh_call(tokens):
    """(индекс gh, первые два слова команды после флагов, остальные слова) или None."""
    at = next((i for i, t in enumerate(tokens) if GH_BIN.search(t)), None)
    if at is None:
        return None
    words, i = [], at + 1
    while i < len(tokens) and len(words) < 2:
        t = tokens[i]
        if t in ("-R", "--repo"):
            i += 2
            continue
        if not t.startswith("-"):
            words.append(t.lower())
        i += 1
    return at, tuple(words), tokens[i:]


def workflow_run_repo(tokens):
    """owner/repo из `gh workflow run … -R owner/repo`, если слова — ровно эта команда: gh первым
    словом, ровно один `-R`/`--repo`, все флаги известны. Иначе None."""
    if len(tokens) < 3 or not GH_EXACT.match(tokens[0]) or tokens[1:3] != ["workflow", "run"]:
        return None
    repos, positional, i = [], 0, 3
    while i < len(tokens):
        t = tokens[i]
        if t in ("-R", "--repo"):
            if i + 1 >= len(tokens):
                return None
            repos.append(tokens[i + 1])
            i += 2
            continue
        if t in WORKFLOW_RUN_VALUE_FLAGS:
            if i + 1 >= len(tokens):
                return None
            i += 2
            continue
        if t.startswith("--repo="):
            repos.append(t[len("--repo="):])
        elif t.startswith("-R"):
            repos.append(t[2:])
        elif t in ("-h", "--help") or t.startswith(("--field=", "--raw-field=", "--ref=")):
            pass
        elif t[:2] in ("-f", "-F", "-r") and len(t) > 2:
            pass
        elif t.startswith("-"):
            return None  # неизвестный флаг (и `--json`: входы из stdin)
        else:
            positional += 1
        i += 1
    if len(repos) != 1 or positional > 1:
        return None
    m = OWNER_REPO.match(repos[0])
    return m.group(1).lower() if m else None


def dispatch_to_safe_repo(command, parts, tool_name, safe):
    """True, только если вся команда Bash — один `gh workflow run` с явным `-R owner/repo` из `safe`,
    без спецсимволов оболочки, с `GH_HOST` github.com, без входов из файла или stdin."""
    safe = {s.strip().lower() for s in safe if s and s.strip()}
    if not safe or tool_name != "Bash" or len(parts) != 1 or SHELL_SPECIAL.search(command):
        return False
    if os.environ.get("GH_HOST", "github.com").strip().lower() not in ("", "github.com"):
        return False  # owner/repo без хоста gh отправит на другой хост
    if any("=@" in t for t in parts[0]["tokens"]):
        return False
    repo = workflow_run_repo(parts[0]["tokens"])
    return repo is not None and repo in safe


# ---------- проверка ----------

def check_part(part, ctx, cfg):
    raw, tokens = part["raw"], part["tokens"]
    plain = " ".join(tokens)
    low = (raw + " \n " + plain).lower()
    release = (cfg["release_substring"] or "").lower()
    prod_word = word_re(cfg["prod_words"])
    deploy_word = bool(release and release in low) or bool(prod_word and prod_word.search(low))
    where = (raw + " " + plain + " " + (ctx["seg_cwd"] or "") + " " + ctx["cwd"]).lower()
    markers = [g.lower() for g in cfg["gitops_markers"] if g]
    gitops = any(g in where for g in markers)
    protected = [b for b in cfg["gitops_protected_branches"] if b]

    push = parse_push(tokens)
    call = git_call(tokens)
    runner = runner_of(part)
    # Текст команды внутри строки выполняется, только если он вне кавычек или отдан исполнителю
    # (`sh -c '…'`); в кавычках у `grep` или `echo` — это данные.
    exec_text = part["bare"].lower() + " \n " + (low if runner in EXECUTORS else "")
    if runner == "xargs":
        after = [t.lower() for t in tokens[tokens.index(next(t for t in tokens if not ENV_ASSIGN.match(t))) + 1:]]
        launched = next((re.split(r"[/\\]", t)[-1].removesuffix(".exe") for t in after if not t.startswith("-")), "")
        risky = launched in ({"git", "gh", "curl"} | EXECUTORS) or "{}" in launched
        if risky and (deploy_word or push_text(low) or GH_RELEASE_TEXT.search(low)):
            return ("xargs запускает git, gh, curl или оболочку с пушем, релизом или prod/uat/release: аргументы "
                    "приходят из stdin, хук их не видит. Запусти команду явно.")
    if push is None and push_text(exec_text) and (deploy_word or gitops):
        return ("git push внутри другой команды или строки: хук не разбирает, что уходит, а в тексте есть "
                "prod/uat/release или gitops. Запусти git push отдельной командой.")
    if call is not None and call[2] != "push":
        sub, opts_any = call[2], call[1]
        if set(sub) & EXPANDED:
            return "подкоманда git задана подстановкой или шаблоном (`git {push,} …`): хук её не видит."
        if any(o.lower().startswith("alias.") for o in opts_any):
            return "алиас git через -c прячет настоящую подкоманду от хука. Запускай команду git без алиаса."
        if deploy_word and sub not in GIT_BUILTINS:
            return ("неизвестная подкоманда git '%s' (алиас?) рядом с prod/uat/release: хук не видит, что она "
                    "делает. Запусти команду git без алиаса." % sub)
    if push is not None:
        positional, flags, opts = push["positional"], push["flags"], push["opts"]
        if any(set(t) & EXPANDED for t in positional):
            return ("в git push remote или ветка заданы переменной, подстановкой или шаблоном: хук не видит, что "
                    "уходит. Укажи remote и ветку явно.")
        if any(t.lower() == "xargs" for t in tokens[:push["at"]]):
            return "git push через xargs: ветка приходит из stdin, хук её не видит. Укажи ветку явно."
        if ctx["git_env_danger"] or any(
                o.startswith("--config-env") for o in opts):
            return ("в команде с git push есть переменные или --config-env, которые меняют репозиторий или настройки "
                    "git (GIT_DIR, GIT_CONFIG_*…): хук не видит, куда и что уйдёт. Пушь без них.")
        if flags & {"--tags", "--mirror", "--follow-tags"}:
            return ("git push --tags/--mirror/--follow-tags запрещён: уходит сразу пачка тегов, "
                    "среди них могут быть релизные. Тег на стенд пушится по одному: "
                    "git push origin <sha>:refs/tags/<тег>.")
        if flags & {"--all", "--branches"}:
            return "git push --all запрещён: уходят все ветки, среди них могут быть релизные. Пушь одну ветку."
        if any(o.lower().startswith(("push.", "remote.", "branch.", "url.", "alias.")) for o in opts if "=" in o):
            return ("в git push есть настройка пуша через -c (push.*, remote.*, branch.*, url.*): хук не видит, "
                    "куда и что уйдёт. Пушь без неё.")
        path = push_path(opts, ctx["seg_cwd"])
        refspecs = positional[1:]
        dsts = [s.lstrip("+").split(":", 1)[-1] for s in refspecs]
        implicit = not refspecs or any(d.upper() in ("HEAD", "@") for d in dsts)
        to_protected = any(d.lower().removeprefix("refs/heads/") in (p.lower() for p in protected) for d in dsts)
        remote = push_remote(path, positional) if path else (positional[0] if positional else "origin")
        urls = [remote] if re.search(r"[/:]", remote) else (remote_push_urls(path, remote) if path else None)
        if not gitops:
            if urls is None and (implicit or to_protected):
                return ("git push в %s или без явной ветки, а хук не видит репозиторий (папка не определилась или "
                        "git не ответил) и не может проверить, не gitops ли это. Укажи папку и ветку явно."
                        % "/".join(protected))
            gitops = any(g in u.lower() for u in (urls or []) for g in markers)
        problem = push_config_problem(path, remote, implicit) if path else None
        if problem:
            return problem + " Такие пуши делает человек."
        branches = []
        if implicit and not gitops:
            known = path and ctx["branch_known"] and env_prefix_ok(tokens, push["at"])
            names = ([ctx["branch"]] if ctx["branch"] else pushed_branch_names(path)) if known else None
            if names is None:
                return ("git push без явной ветки (или с HEAD), а хук не может узнать, какая ветка уйдёт: "
                        "папка не определилась или раньше в команде ветку могли сменить. Укажи ветку явно: "
                        "git push origin <ветка>.")
            branches = names
        text = low + " " + " ".join(branches).lower()
        if release and release in text:
            return ("в git push есть '%s' (в команде или в имени ветки, которая уйдёт): в CI тег или ветка с "
                    "этой подстрокой (даже внутри слова) катит ПРОД. Такие пуши делает человек." % release)
        m = prod_word.search(text) if prod_word else None
        if m and not push_to_safe_repo(push, part, ctx, cfg["ref_names_safe_repos"]):
            return ("в git push есть слово '%s' (в команде или в имени ветки, которая уйдёт): в CI оно в теге "
                    "или ветке катит прод/UAT. Такие пуши делает человек. Выкатка не нужна — переименуй ветку "
                    "без этого слова." % m.group(1))
        if gitops:
            reason = gitops_push_problem(push, protected)
            if reason:
                return reason

    gh = gh_call(tokens)
    sub = gh[1] if gh else ()
    is_run = sub == ("workflow", "run") or bool(GH_WORKFLOW_RUN_TEXT.search(exec_text))

    if any(set(w) & EXPANDED for w in sub):
        return "подкоманда gh задана подстановкой или шаблоном (`gh {release,create} …`): хук её не видит."

    if sub[:1] == ("alias",) and sub[1:] in (("set",), ("import",)):
        return "алиасы gh прячут настоящую команду от хука. Запускай команду gh без алиаса."

    is_merge = sub == ("pr", "merge") or bool(GH_PR_MERGE_TEXT.search(exec_text))
    if is_merge and not gitops:
        if ctx["seg_cwd"] is None:  # папка неизвестна: признак gitops ищем во всей команде
            gitops = any(g in ctx["whole"].lower() for g in markers)
        elif not any(t in ("-R", "--repo") or t.startswith("--repo=") for t in tokens):
            urls = remote_push_urls(ctx["seg_cwd"], "origin") or []
            gitops = any(g in u.lower() for u in urls for g in markers)
    if gitops and is_merge:
        return ("мерж PR в gitops-репозиторий запрещён: после мержа main выкатывается. "
                "PR открыт — мержит человек.")

    if cfg["block_github_release"] and (
            (len(sub) == 2 and sub[0] == "release" and sub[1] in ("create", "new", "edit", "upload"))
            or GH_RELEASE_TEXT.search(exec_text)):
        return ("публикация или правка GitHub Release запрещена: в части CI опубликованный релиз "
                "уезжает на ПРОД.")

    if is_run and not dispatch_to_safe_repo(ctx["whole"], ctx["parts"], ctx["tool_name"], cfg["dispatch_safe_repos"]):
        if deploy_word:
            return "ручной запуск workflow с prod/uat/release запрещён — прод катит человек."
        if "$" in raw or "`" in raw or any(t.lower() == "xargs" for t in tokens):
            return ("в ручном запуске workflow есть переменная, подстановка или xargs: хук не видит, нет ли там "
                    "prod/uat/release. Запиши входы явно.")
        if any(t == "--json" or "=@" in t for t in tokens):
            return ("входы workflow из stdin или файла (--json, -F key=@…) хук не видит: нет ли там "
                    "prod/uat/release. Передай входы флагами -f.")

    if "api.github.com" in low or (sub[:1] == ("api",)) or re.search(GH + r"api\b", low):
        writes = api_writes(tokens) or (not tokens and bool(API_WRITE.search(low)))
        if cfg["block_github_release"] and "/releases" in low and writes:
            return "создание или правка GitHub Release через API запрещены: релиз может уехать на прод."
        if "/dispatches" in low and (deploy_word or "=@" in low):
            return "workflow_dispatch с prod/uat/release (или входами из файла) через API запрещён — прод катит человек."
        if "/git/refs" in low and writes and deploy_word:
            return "создание тега с release/prod/uat через API запрещено — такой тег катит прод."
        if gitops and writes and (
                re.search(r"/pulls/\d+/merge|/merges\b", low)
                or any(re.search(r"(heads/|[?&]branch=|\"branch\"\s*:\s*\")%s\b" % re.escape(b.lower()), low)
                       for b in protected)):
            return "запись в %s gitops-репозитория через API запрещена — мержит человек." % "/".join(protected)

    return None


SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "pwsh", "powershell", "cmd", "python", "python3", "py",
          "node", "perl", "ruby", "eval", "source", "."}


def runner_of(part):
    runner = next((t for t in part["tokens"] if not ENV_ASSIGN.match(t)), "")
    return re.split(r"[/\\]", runner.lower())[-1].removesuffix(".exe")


def _pipe_chain(parts, k):
    """Части после k, связанные с ней через `|`."""
    out = []
    for q in parts[k + 1:]:
        if q["sep"] != "|":
            break
        out.append(q)
    return out


def unparsed_problem(command, cfg):
    """Команду не разобрать (незакрытая кавычка): запрет, если в тексте есть пуш, релиз или запуск
    workflow рядом с prod/uat/release или пачкой тегов — что именно уйдёт, хук не видит."""
    low = command.lower()
    acts = push_text(low) or GH_RELEASE_TEXT.search(low) or GH_WORKFLOW_RUN_TEXT.search(low) or "/dispatches" in low
    if acts or (GH_PR_MERGE_TEXT.search(low) and any(g and g.lower() in low for g in cfg["gitops_markers"])):
        return ("команду не удалось разобрать (незакрытая кавычка или case внутри подстановки), а в ней git push, "
                "gh release, мерж или запуск workflow: что уйдёт, хук не видит. Разбей команду или поправь кавычки.")
    return None


def git_changes_branch(text):
    """В тексте (теле подстановки) есть команда git, которая может сменить ветку или папку."""
    parts = scan(text) or [{"tokens": text.split()}]
    for p in parts:
        call = git_call(p["tokens"])
        if call is not None and not keeps_branch(call):
            return True
    return False


def branch_after(call, current):
    """Ветка после команды git, если она её явно задаёт (`checkout -b X`, `switch -c X`, `branch -m X`),
    иначе current; None — ветку сменили так, что имя не узнать."""
    at, opts, sub, args = call
    pos = [a for a in args if not a.startswith("-")]
    flags = [a for a in args if a.startswith("-")]
    if sub in ("checkout", "switch") and flags[:1] and flags[0] in ("-b", "-B", "-c", "-C") and pos:
        return pos[0] if not set(pos[0]) & EXPANDED else None
    if sub == "switch" and not flags and len(pos) == 1:
        return pos[0] if not set(pos[0]) & EXPANDED else None
    if sub == "branch" and flags[:1] in (["-m"], ["-M"]) and len(pos) == 1:
        return pos[0] if not set(pos[0]) & EXPANDED else None
    return None


def check_command(command, cwd, tool_name, cfg, depth=0):
    """chain_ok — до этой части только `cd` в существующую папку и безопасные команды git, через `&&`,
    `;` или перевод строки (условие исключения ref_names_safe_repos); branch_known — ветку пуша ещё не
    могли сменить и папка известна: до части только `cd`, команды git, которые не меняют ветку, и
    `echo`/`printf`/`true`."""
    if depth == 0:
        _deadline[0] = time.monotonic() + GIT_BUDGET_S
        _budget_out[0] = False
    if depth > 6:  # слишком глубокая вложенность подстановок и heredoc
        return unparsed_problem(command, cfg)
    parts, parsed = parts_of(command, tool_name)
    if not parsed:
        reason = unparsed_problem(command, cfg)
        if reason:
            return reason
    all_tokens = [t for p in parts for t in p["tokens"]]
    ctx = {
        "whole": command, "cwd": cwd, "tool_name": tool_name,
        "parts": [p for p in parts if p["raw"].strip()],
        "bare": " ".join(p["bare"] for p in parts) if parsed else command,
        "plain": " ".join(all_tokens),
        "all_tokens": all_tokens,
        "git_env_danger": any(GIT_ENV_DANGER.match(t) for t in all_tokens),
        "seg_cwd": cwd or None, "chain_ok": parsed, "branch_known": parsed, "branch": None,
    }
    strict = dict(cfg, ref_names_safe_repos=[], dispatch_safe_repos=[])  # тело могли переписать (sed)
    for part in parts:
        if part["sep"] not in (None, "&&", ";", "\n"):
            ctx["chain_ok"] = False
            ctx["branch_known"] = False
        if not part["raw"].strip():
            continue
        # Подстановки `$(…)` и обратные кавычки выполняются раньше самой команды.
        for body in part.get("substs", []):
            reason = check_command(body, ctx["seg_cwd"] or cwd, "Bash", strict, depth + 1)
            if reason:
                return reason
            if git_changes_branch(body):
                ctx["branch_known"] = False
                ctx["chain_ok"] = False
        reason = check_part(part, ctx, cfg)
        if reason:
            return reason
        is_cd, after = cd_target(part, ctx["seg_cwd"])
        call = git_call(part["tokens"]) if not is_cd else None
        if is_cd:
            ctx["seg_cwd"] = after
            continue
        prefix_ok = call is not None and env_prefix_ok(part["tokens"], call[0])
        git_ok = prefix_ok and keeps_branch(call)
        if not (git_ok and call[2] in GIT_BEFORE_PUSH and not call[1]):
            ctx["chain_ok"] = False
        if call is not None and not git_ok:
            renamed = branch_after(call, ctx["branch"]) if prefix_ok else None
            if renamed and ctx["branch_known"]:
                ctx["branch"] = renamed  # `git checkout -b X && git push -u origin HEAD` — уйдёт X
            else:
                ctx["branch_known"] = False
        elif call is None and runner_of(part) in EXECUTORS | SHELLS:
            ctx["branch_known"] = False
    # Тело heredoc — данные, пока его не выполнит оболочка или исполнитель: сама команда с heredoc
    # (`bash <<EOF`, `ssh host <<EOF`) или та, в которую её вывод уходит по `|` (`cat <<EOF | bash`).
    executed = []
    for k, p in enumerate(parts):
        if not p.get("heredocs"):
            continue
        chain = [p] + [q for q in _pipe_chain(parts, k)]
        if any(runner_of(q) in SHELLS | EXECUTORS for q in chain):
            executed += p["heredocs"]
    bodies = executed
    if bodies:
        release = (cfg["release_substring"] or "").lower()
        prod_word = word_re(cfg["prod_words"])
        low = command.lower()
        words_in_command = bool(release and release in low) or bool(prod_word and prod_word.search(low))
        for body in bodies:
            reason = check_command(body, cwd, "Bash", strict, depth + 1)
            if reason:
                return reason
            b = body.lower()
            if words_in_command and (push_text(b) or GH_RELEASE_TEXT.search(b) or GH_WORKFLOW_RUN_TEXT.search(b)
                                     or "/dispatches" in b):
                return ("heredoc с git push, gh release или запуском workflow выполняется оболочкой, а в команде есть "
                        "prod/uat/release: что выполнится после подстановок, хук не видит. Запусти команду явно.")
    return None


def main():
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", "replace")
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        return 0  # не наш формат — не мешаем
    if not isinstance(payload, dict) or not isinstance(payload.get("tool_input"), dict):
        return 0
    command = payload["tool_input"].get("command")
    if not isinstance(command, str) or not command.strip():
        return 0
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
    tool_name = payload.get("tool_name") if isinstance(payload.get("tool_name"), str) else None
    try:
        reason = check_command(command, cwd, tool_name, load_config())
    except Exception as exc:  # сбой хука не должен пропускать команду
        reason = "внутренняя ошибка deploy-guard (%s: %s) — команда не проверена." % (type(exc).__name__, exc)
    if reason:
        # bytes в UTF-8: на Windows sys.stderr по умолчанию в кодировке консоли, Claude Code читает UTF-8
        sys.stderr.buffer.write((
            "deploy-guard: команда заблокирована — " + reason +
            "\nЗапрет выкатки прода задан владельцем проекта (tools/deploy-guard). "
            "Не обходить; сообщить пользователю.\n"
        ).encode("utf-8"))
        sys.stderr.flush()
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
