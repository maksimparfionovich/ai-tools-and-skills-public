#!/usr/bin/env python3
"""PreToolUse-хук Claude Code: не даёт агенту выкатить прод или UAT из shell-команды.

Claude Code передаёт в stdin JSON вызова инструмента. Если команда похожа на выкатку
прода — причина пишется в stderr, код выхода 2: вызов блокируется, причина уходит агенту.
Всё остальное пропускается (код 0). Исключение внутри проверки тоже блокирует (код 2); таймаут
хука Claude Code не блокирует, поэтому вызовы git и вся проверка ограничены общим бюджетом времени,
а вложенность разбора — пределами (MAX_NEST, MAX_DEPTH).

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
кавычек, слова без кавычек и экранирования, без комментариев, тел heredoc и арифметики. Слова ищутся
и в исходном тексте, и в разобранных словах. Подкоманды git и gh берутся из слов. Тела подстановок
(`$(…)`, обратные кавычки, `<(…)`, подстановки в арифметике и в heredoc без кавычек, `$(…)` в
PowerShell), строки исполнителей (`sh -c '…'`, `ssh host '…'` — исполнитель в любом месте части),
переменные-команды (`GIT_SEQUENCE_EDITOR`) и heredoc или текст, который по `|` уходит в оболочку,
проверяются как отдельные команды — с папкой и веткой на момент части. `git push`, который словами
не разобран (`(git push …)`, `("git" push …)`), — запрет; пуш после смены remote или настроек git в
той же команде — тоже. Пуш без явной ветки проверяется по ветке, которую назовёт
git, и по настройкам пуша репозитория; до него в команде — только белый список (`NEUTRAL`, git только
для чтения, `checkout -b X` через `&&`). Команду, которую разобрать не удалось, хук запрещает, если в
ней есть пуш, релиз, мерж или запуск workflow; команду длиннее MAX_COMMAND — всегда.

Исключения — только для простой формы команды:
  * `ref_names_safe_repos`: пуш с prod/uat в имени ветки в репозиторий, где имя ветки ничего не
    выкатывает (репозиторий автотестов). Репозиторий — по адресам remote, которые назовёт git.
  * `dispatch_safe_repos` (`owner/repo`): `gh workflow run -R owner/repo` с prod/uat/release —
    вся команда Bash одна эта команда, в репозитории workflow ничего не выкатывает.

Настройки — в `config.local.json` рядом со скриптом или в файле из `DEPLOY_GUARD_CONFIG`
(пример — `config.example.json`, описание полей — README.md). Без файла работают значения
по умолчанию.
"""
import functools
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
PUSH_WORD = re.compile(r"\bpush\b(?!\.\w)")  # `push.sh`, `push.default` — не подкоманда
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
# Те же переменные внутри слова: `export GIT_DIR=…`, `$env:GIT_DIR = …`, `Set-Item env:GIT_DIR`,
# `[Environment]::SetEnvironmentVariable('GIT_DIR', …)`. Без учёта регистра: в Windows имена переменных
# окружения регистр не различают.
GIT_ENV_NAME = re.compile(r"(?<![A-Za-z0-9_])GIT_(DIR|WORK_TREE|NAMESPACE|COMMON_DIR|INDEX_FILE|CONFIG\w*)"
                          r"(?![A-Za-z0-9_])", re.IGNORECASE)
# В слове с пробелами (`"GIT_DIR=../a b/.git"`) — только присваивание в начале слова: остальное — текст.
GIT_ENV_AT_START = re.compile(r"^(\$?\{?env:[\\/]?)?GIT_(DIR|WORK_TREE|NAMESPACE|COMMON_DIR|INDEX_FILE|CONFIG\w*)"
                              r"\}?\+?=", re.IGNORECASE)
# Переменные, значение которых git, ssh или оболочка выполнят как команду.
CMD_ENV = {"git_editor", "git_sequence_editor", "editor", "visual", "git_ssh", "git_ssh_command", "git_pager",
           "pager", "git_askpass", "ssh_askpass", "git_external_diff", "git_proxy_command", "bash_env", "env",
           "prompt_command"}
# `git … push` в тексте вне кавычек: если такой пуш не разобран словами (`(git push …)`), это запрет.
PUSH_CALL_TEXT = re.compile(r"(?<![\w.-])git(?:\.exe)?['\"]?(?:\s+-\S+(?:\s+[^-\s]\S*)?)*\s+push\b", re.IGNORECASE)
# Команды без git, после которых ветка остаётся прежней. Любая другая программа (скрипт, make, npm,
# `gh pr checkout`) могла сменить ветку.
NEUTRAL = {"", "echo", "printf", "true", "false", ":", "test", "[", "sleep", "pwd", "ls", "cat", "head", "tail",
           "wc", "grep", "date", "basename", "dirname", "whoami", "hostname", "uname", "jq", "export", "unset",
           "diff", "mkdir", "write-output", "write-host", "get-date", "get-childitem", "gci", "test-path",
           "get-content", "select-string", "get-location"}
# Частые проверки перед пушем: запуск тестов, линтера и сборки ветку не меняет.
NEUTRAL_PREFIXES = (("npm", "test"), ("npm", "run", "test"), ("npm", "run", "lint"), ("npm", "run", "build"),
                    ("npm", "run", "typecheck"), ("npm", "run", "format"), ("pnpm", "test"), ("pnpm", "lint"),
                    ("pnpm", "run", "test"), ("pnpm", "run", "lint"), ("yarn", "test"), ("npx", "playwright", "test"),
                    ("npx", "tsc"), ("npx", "prettier"), ("npx", "eslint"), ("pytest",), ("python", "-m", "pytest"),
                    ("go", "test"), ("go", "vet"), ("make", "test"), ("make", "lint"), ("ruff", "check"),
                    ("ruff", "format"))
# Пишут файлы: нейтральны, только если ни одно слово не ведёт в .git и не раскрывается оболочкой.
WRITERS = {"cp", "mv", "rm", "touch", "sed", "tee"}
# Имена файлов git: запись в них меняет ветку или настройки, даже если путь без `.git`
# (папка git вне рабочей копии — `--separate-git-dir`, или `cd .git` раньше в команде).
GIT_FILE_NAMES = {"head", "orig_head", "fetch_head", "config", "packed-refs"}
# Простая замена sed `s/…/…/флаги` (без флагов e и w, которые запускают команду или пишут файл).
SED_SIMPLE = re.compile(r"^(?:\d+(?:,\d+)?)?s(?P<d>[^\\\n\w\s])(?:\\.|(?!(?P=d)).)*(?P=d)"
                        r"(?:\\.|(?!(?P=d)).)*(?P=d)[gIip0-9]*$", re.DOTALL)
# Исполнители, которые выполняют текст не в этой папке.
REMOTE_RUNNERS = {"ssh", "docker", "podman", "kubectl", "tsh", "wsl"}
# Настройки `git -c`, которые не запускают команд и не меняют ветку и пуш.
SAFE_C_KEYS = {"core.quotepath", "core.autocrlf", "core.safecrlf", "user.name", "user.email", "commit.gpgsign",
               "init.defaultbranch", "safe.directory", "pull.rebase", "http.sslverify"}
SAFE_C_PREFIXES = ("color.", "advice.")
# Настройки, безопасные только с этими значениями: редактор `true` или `:` ничего не запускает.
SAFE_C_VALUES = {"core.editor": {"true", ":"}}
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
# Общий предел на всю проверку (разбор и git): таймаут хука — 15 с, по таймауту Claude Code выполняет
# команду без хука.
CHECK_BUDGET_S = 11.0
# Длиннее — запрет: разбор вложенных подстановок не уложится в таймаут хука.
MAX_COMMAND = 300_000
# Глубже — «не разобрать»: вложенность подстановок в одном слове и вложенность проверок тел.
MAX_NEST = 12
MAX_DEPTH = 6
_deadline = [0.0]
_check_deadline = [0.0]
_budget_out = [False]
_nest = [0]


class CheckTimeout(Exception):
    pass


def _tick():
    if _check_deadline[0] and time.monotonic() > _check_deadline[0]:
        raise CheckTimeout()




def _ps_param(token, *names, minimum=1):
    """Слово — параметр PowerShell с одним из имён names (сокращение не короче minimum, регистр не важен):
    (True, значение после `:` или None) или (False, None)."""
    if not token.startswith("-") or token.startswith("--"):
        return False, None
    name, sep, value = token[1:].partition(":")
    name = name.lower()
    if len(name) >= minimum and any(n.startswith(name) for n in names):
        return True, (value if sep else None)
    return False, None


def _ps_web_writes(tokens):
    """Invoke-RestMethod / Invoke-WebRequest пишет: -Method (или -CustomMethod, -CM) не GET/HEAD, или есть
    -Body/-InFile/-Form, или параметры из сплата (`@params`), которых не видно. По умолчанию — GET.
    PowerShell принимает и тире (`–Method`) как дефис."""
    method, body, i = None, False, 0
    tokens = [re.sub("^[\u2013\u2014\u2015]", "-", t) for t in tokens]
    while i < len(tokens):
        t = tokens[i]
        if re.match(r"^@[A-Za-z_]\w*$", t):  # сплат `@params`: параметров не видно
            return True
        hit, value = _ps_param(t, "method", minimum=2)
        if not hit:
            hit, value = _ps_param(t, "custommethod", minimum=2)
        if not hit and t.lower().partition(":")[0] == "-cm":
            hit, value = True, (t.partition(":")[2] if ":" in t else None)
        if hit:
            if value is None:
                value = tokens[i + 1] if i + 1 < len(tokens) else ""
                i += 1
            method = value.strip("'\"").upper()
        elif _ps_param(t, "body", "infile", "form")[0]:
            body = True
        i += 1
    return method not in ("GET", "HEAD") if method is not None else body


API_PROGRAMS = (("gh", r"(^|[/\\])gh(\.exe)?$"), ("curl", r"(^|[/\\])curl(\.exe)?$"),
                ("ps", r"(^|[/\\])(invoke-restmethod|irm|invoke-webrequest|iwr)$"),
                ("http", r"(^|[/\\])(https?|xh|xhs|wget)(\.exe)?$"))
# Длинные опции, которые передают тело запроса (`--data*`, `--form*`, `--json`, `--expand-data`, `--post-data`…).
BODY_LONG = re.compile(r"^--(?!fail-with-body|post30)[\w-]*(data|form|json|upload|field|input|post|body)",
                       re.IGNORECASE)


def api_writes(tokens):
    """Запрос gh api / curl / Invoke-RestMethod пишет: метод — последний `-X`/`--method`/`--request`, любой,
    кроме GET и HEAD (и метод из переменной); без метода — POST, если есть поля или тело (так делают и gh,
    и curl). Программа — слово, похожее на gh, curl, Invoke-RestMethod или httpie; если таких слов
    несколько (`sudo -u gh curl …`), запись — по любому из них. Короткие флаги — по программе: у curl `-f` —
    это --fail, у gh — поле; склейки (`-sX POST`) разбираются; у curl `-K`/`--config` (настройки из файла) —
    запись. У неизвестной программы — только точные `-d`, `-f`, `-F`, `-T`, `-X`."""
    starts = []
    for k, t in enumerate(tokens):
        word = t.lstrip("({!&")
        kind = next((name for name, rx in API_PROGRAMS if re.search(rx, word, re.IGNORECASE)), None)
        if kind:
            starts.append((kind, k + 1))
    return any(_api_writes_as(kind, tokens[k:]) for kind, k in (starts or [(None, 0)]))


def _api_writes_as(kind, tokens):
    if kind == "ps":
        return _ps_web_writes(tokens)
    if kind == "gh":
        short_fields, short_values = "fF", "Hpqt"
    elif kind == "curl":
        short_fields, short_values = "dFT", CURL_SHORT_WITH_VALUE
        if any(t in ("-K", "--config") or t.startswith(("-K", "--config=")) for t in tokens):
            return True
    else:
        short_fields, short_values = None, ""
        if any(t.upper() in ("POST", "PUT", "PATCH", "DELETE") for t in tokens):  # httpie: `http POST …`
            return True
        if kind == "http" and any(not t.startswith("-") and re.search(r"^[^/:]+(=|:=|=@|@)", t)
                                  for t in tokens[1:]):
            return True  # httpie: поля `key=value` — это POST
    method, fields, i = None, False, 0
    while i < len(tokens):
        t, nxt = tokens[i], (tokens[i + 1] if i + 1 < len(tokens) else "")
        if t in ("--method", "--request"):
            method, i = nxt.upper(), i + 2
            continue
        if t.startswith(("--method=", "--request=")):
            method = t.split("=", 1)[1].upper()
        elif BODY_LONG.match(t):
            fields = True
        elif short_fields is None:
            if t == "-X":
                method, i = nxt.upper(), i + 2
                continue
            if t in ("-d", "-f", "-F", "-T"):
                fields = True
        elif t.startswith("-") and not t.startswith("--"):
            for k, ch in enumerate(t[1:]):
                if ch == "X":
                    rest = t[k + 2:].lstrip("=")
                    method = (rest or nxt).upper()
                    i += 0 if rest else 1
                    break
                if ch in short_fields:
                    fields = True
                    break
                if ch in short_values:
                    break
        i += 1
    return method not in ("GET", "HEAD") if method is not None else fields


def push_text(s):
    """В тексте есть `git`, а после него `push` (линейно, без регулярки с `.*`)."""
    m = GIT_WORD.search(s)
    return bool(m and PUSH_WORD.search(s, m.end()))
GIT_BIN = re.compile(r"(^|[/\\])git(\.exe)?$", re.IGNORECASE)
GIT_DASH_BIN = re.compile(r"(^|[/\\])git-([a-z][a-z-]*?)(\.exe)?$", re.IGNORECASE)
GH_BIN = re.compile(r"(^|[/\\])gh(\.exe)?$", re.IGNORECASE)
ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Опции `git push`, у которых значение идёт отдельным словом.
PUSH_OPTS_WITH_VALUE = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
REDIRECT_TOKEN = re.compile(r"(?:\d*|&)(?:>>?|<|>&|<&)\|?")
# Символы в remote или refspec, которые оболочка раскроет или подставит.
EXPANDED = set("$`{}*?[]()")
CD_WORDS = {"cd", "set-location", "sl", "chdir"}
# Программы, которые выполняют переданный им текст как команду (`sh -c '…'`, `eval`, `ssh host …`).
EXECUTORS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "eval", "exec", "xargs", "env", "nohup", "timeout",
             "watch", "ssh", "sudo", "su", "pwsh", "powershell", "cmd", "wsl", "command", "builtin", "time",
             "nice", "setsid", "script", "python", "python3", "py", "node", "perl", "ruby", "iex",
             "invoke-expression", "start-process", "docker", "kubectl", "tsh", "npx", "npm", "pnpm", "yarn",
             "bunx", "bun", "deno", "php", "lua", "awk", "gawk", "mawk", "nawk", "busybox", "stdbuf", "flock",
             "parallel", "doas", "ionice", "taskset", "chronic", "unshare", "nsenter", "invoke-command", "icm",
             "start-job", "saps"}
# Выполняют текст в этой же оболочке: переменные окружения из него действуют на следующие команды.
SAME_SHELL = {"eval", "source", ".", "iex", "invoke-expression"}
# Ключевые слова, после которых `.` и `source` — команда, а не аргумент (`find . …`).
COMMAND_POSITION = {"{", "(", "!", "then", "do", "else", "if", "elif", "while", "until", "time"}
# Подкоманды git, которые запускают переданный текст (`rebase -x`, `bisect run`, `submodule foreach`).
GIT_EXEC_SUBS = {"rebase", "bisect", "submodule", "filter-branch", "difftool", "mergetool", "for-each-repo"}
# Пишут файлы: запись в .git (HEAD, config) меняет ветку или настройки пуша.
GIT_WRITE_PROGRAMS = WRITERS | {"ln", "install", "rsync", "dd", "truncate", "set-content", "add-content", "out-file",
                                "copy-item", "move-item", "new-item", "rename-item", "cpi", "copy", "move", "mi",
                                "ni", "sc", "ac", "ren"}
SHELL_VAR = re.compile(r"^\$\{?(SHELL|BASH|ZSH_NAME|0)\}?$")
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
HEREDOC_START = re.compile(r"<<(-)?[ \t]*")
CURL_BIN = re.compile(r"(^|[/\\])curl(\.exe)?$", re.IGNORECASE)
# Однобуквенные опции curl со значением: после них в склейке (`-sH…`) дальше идёт значение.
CURL_SHORT_WITH_VALUE = set("HoOuAebcmwxrEKCYyzDhPQtUZ")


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


ANSI_C = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v",
          "\\": "\\", "'": "'", '"': '"', "?": "?"}


def _ansi_c(body):
    """Текст `$'…'` после разбора экранирования, как его прочтёт bash."""
    out, k, n = [], 0, len(body)
    while k < n:
        c = body[k]
        if c != "\\" or k + 1 >= n:
            out.append(c)
            k += 1
            continue
        e = body[k + 1]
        m = re.match(r"x([0-9a-fA-F]{1,2})|u([0-9a-fA-F]{1,4})|U([0-9a-fA-F]{1,8})|([0-7]{1,3})|c(.)", body[k + 1:])
        if e in ANSI_C:
            out.append(ANSI_C[e])
            k += 2
        elif m:
            if m.group(5) is not None:
                out.append(chr(ord(m.group(5).upper()) ^ 0x40))
            else:
                code = int(next(g for g in m.groups()[:3] if g), 16) if not m.group(4) else int(m.group(4), 8)
                out.append(chr(min(code, 0x10FFFF)))
            k += 1 + m.end()
        else:
            out.append(c + e)
            k += 2
    return "".join(out)


def _heredoc_word(s, j):
    """Разделитель heredoc с позиции j: (слово без кавычек и `\\`, закавычен ли, конец) или None.
    Как в bash: `<<\\EOF`, `<<E"OF"`, `<<'EOF'`, `<<$'EOF'` — разделитель EOF, тело без подстановок;
    `\\`+перевод строки убирается; `$(…)`, `${…}` и обратные кавычки входят в разделитель текстом."""
    out, quoted, k, n = [], False, j, len(s)
    while k < n and s[k] not in " \t\r\n;&|<>()":
        c = s[k]
        if c == "\\" and s.startswith("\n", k + 1):
            k += 2
        elif c == "\\" and s.startswith("\r\n", k + 1):
            k += 3
        elif c == "\\" and k + 1 < n:
            out.append(s[k + 1])
            quoted, k = True, k + 2
        elif c == "$" and s.startswith("'", k + 1):
            e = k + 2
            while e < n and s[e] != "'":
                e += 2 if s[e] == "\\" else 1
            if e >= n:
                return None
            out.append(_ansi_c(s[k + 2:e]))
            quoted, k = True, e + 1
        elif c == "$" and s.startswith('"', k + 1):
            k += 1
        elif c in "'\"":
            e = s.find(c, k + 1) if c == "'" else _dquote_end(s, k) - 1
            if e < 0:
                return None
            out.append(s[k + 1:e])
            quoted, k = True, e + 1
        elif (c == "$" and s.startswith("(", k + 1)) or c == "`":
            e = _subst_end(s, k)
            if e < 0:
                return None
            out.append(s[k:e])
            k = e
        elif c == "$" and s.startswith("{", k + 1):
            e = _brace_end(s, k + 1)
            if e < 0:
                return None
            out.append(s[k:e])
            k = e
        else:
            out.append(c)
            k += 1
    return ("".join(out), quoted, k) if k > j else None


def _expansions(text):
    """Тела подстановок `$(…)` и обратных кавычек в тексте, где оболочка их выполняет (тело heredoc
    без кавычек у разделителя). None — подстановку не разобрать."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if (c == "$" and text.startswith("(", i + 1)) or c == "`":
            j = _subst_end(text, i)
            found = subst_bodies(text, i, j) if j >= 0 else None
            if found is None:
                return None
            out.extend(found)
            i = j
            continue
        i += 1
    return out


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


def _brace_end(s, i):
    """s[i] — `{` после `$`: индекс после парной `}` или -1. Внутри — кавычки и подстановки."""
    depth, j, n = 0, i, len(s)
    while j < n:
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if c == "'":
            k = s.find("'", j + 1)
            if k < 0:
                return -1
            j = k + 1
            continue
        if c == '"' or (c == "$" and s.startswith("(", j + 1)) or c == "`":
            j = _dquote_end(s, j) if c == '"' else _subst_end(s, j)
            if j < 0:
                return -1
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return -1


def _arith_close(s, i, close):
    """s[i] — `(` или `[`, открывающая арифметику: индекс после парной скобки или -1. В арифметике нет
    heredoc и комментариев, только вложенные подстановки; `'` — не разбираем."""
    opening, depth, j, n = s[i], 0, i, len(s)
    while j < n:
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if c == "'":
            return -1
        if c == '"' or (c == "$" and s.startswith("(", j + 1)) or c == "`":
            j = _dquote_end(s, j) if c == '"' else _subst_end(s, j)
            if j < 0:
                return -1
            continue
        if c == "$" and s.startswith("{", j + 1):
            j = _brace_end(s, j + 1)
            if j < 0:
                return -1
            continue
        if c == "$" and s.startswith("[", j + 1):
            j = _arith_close(s, j + 1, "]")
            if j < 0:
                return -1
            continue
        if c == opening:
            depth += 1
        elif c == close:
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return -1


def _arith_end(s, i):
    """s[i:] начинается с `((` (после `$` или в начале команды). Как в bash: если скобка, парная
    внутренней `(`, стоит прямо перед `)`, — это арифметика, ответ — индекс после `))`; None — не
    арифметика (`$((cmd) && (cmd))` — подстановка команды `( … )`); -1 — не разобрать."""
    k = _arith_close(s, i + 1, ")")
    if k < 0:
        return -1
    return k + 1 if s.startswith(")", k) else None


def _subst_end(s, i):
    """s[i:] начинается с `$(` или обратной кавычки: индекс после конца подстановки или -1.
    Внутри понимает кавычки, вложенные подстановки, комментарии, heredoc и арифметику; глубже MAX_NEST
    и `#` сразу после скобки (`(true)#`) — не разбираем."""
    _nest[0] += 1
    try:
        return -1 if _nest[0] > MAX_NEST else _subst_end_at(s, i)
    finally:
        _nest[0] -= 1


def _subst_end_at(s, i):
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
    if s.startswith("$((", i):
        k = _arith_end(s, i + 1)
        if k is not None:
            return k
    depth, j, pending, escaped, paren_at = 0, i + 1, [], -1, -2
    while j < n:
        c = s[j]
        if c == "(" and j > i + 1 and s.startswith("((", j) and s[j - 1] in " \t\n;&|(":
            k = _arith_end(s, j)
            if k == -1:
                return -1
            if k is not None:
                j = k
                continue
        if c == "(":
            depth += 1
            paren_at = j
        elif c == ")":
            depth -= 1
            paren_at = j
            if depth == 0:
                return j + 1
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
        elif c == "$" and s.startswith("[", j + 1):
            j = _arith_close(s, j + 1, "]")
            if j < 0:
                return -1
            continue
        elif c == "#" and j - 1 == paren_at:
            return -1
        elif c == "#" and s[j - 1] in " \t\n;&|<>" and j - 1 != escaped:
            k = s.find("\n", j)
            j = n if k < 0 else k
            continue
        elif s.startswith("case", j) and s[j - 1] in " \t\n(;&|" and s[j + 4:j + 5] in (" ", "\t", "\n"):
            return -1  # `a)` в case закрыл бы подстановку раньше времени: такую команду не разбираем
        elif s.startswith("<<<", j):
            j += 3
            continue
        elif s.startswith("<<", j):
            m = HEREDOC_START.match(s, j)
            w = _heredoc_word(s, m.end())
            if w:
                pending.append((w[0], bool(m.group(1))))
                j = w[2]
                continue
        elif c == "\n" and pending:
            j = _skip_heredoc_bodies(s, j + 1, pending)
            continue
        j += 1
    return -1


def subst_body(s, i, j):
    """Текст команды внутри подстановки s[i:j]."""
    if s[i] == "`":
        return s[i + 1:j - 1].replace("\\`", "`")
    return s[i + 2:j - 1]


def subst_bodies(s, i, j):
    """Команды подстановки s[i:j]. У арифметики `$((…))` (правило — `_arith_end`) — только вложенные
    подстановки: само выражение командой не выполняется. None — не разобрать."""
    if s.startswith("$((", i) and _arith_end(s, i + 1) == j:
        return _expansions(s[i + 3:j - 2])
    return [subst_body(s, i, j)]


def _scan_bash(s):
    parts, part, pending, i, n, paren_at = [], _Part(None), [], 0, len(s), -2
    while i < n:
        c = s[i]
        if (c == "$" and s.startswith("(", i + 1)) or c == "`":
            j = _subst_end(s, i)
            bodies = subst_bodies(s, i, j) if j >= 0 else None
            if bodies is None:
                return None
            part.substs.extend(bodies)
            part.add(s[i:j], s[i:j], "$()")
            i = j
            continue
        if c in "<>" and s.startswith("(", i + 1):  # подстановка процесса `<(…)`, `>(…)`
            j = _subst_end(s, i)
            if j < 0:
                return None
            part.substs.append(s[i + 2:j - 1])
            part.add(s[i:j], s[i:j], "$()")
            i = j
            continue
        # Арифметика `(( … ))` в начале слова и `$[ … ]`: `<<` и `#` в ней — не heredoc и не комментарий.
        arith = None
        if c == "(" and part.tok is None and s.startswith("((", i):
            k = _arith_end(s, i)
            if k == -1:
                return None
            arith = (k, s[i + 2:k - 2], "(())") if k is not None else None
        elif c == "$" and s.startswith("[", i + 1):
            k = _arith_close(s, i + 1, "]")
            if k < 0:
                return None
            arith = (k, s[i + 2:k - 1], "$[]")
        if arith:
            found = _expansions(arith[1])
            if found is None:
                return None
            part.substs.extend(found)
            part.add(s[i:arith[0]], s[i:arith[0]], arith[2])
            i = arith[0]
            continue
        if c == "#" and i - 1 == paren_at:
            return None  # `(true)#`: комментарий ли это, зависит от разбора скобок — не разбираем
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
                    bodies = subst_bodies(s, j, k) if k >= 0 else None
                    if bodies is None:
                        return None
                    part.substs.extend(bodies)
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
            m = HEREDOC_START.match(s, i)
            w = _heredoc_word(s, m.end())
            if w:
                pending.append((w[0], bool(m.group(1)), len(parts), not w[1]))
                part.add(s[i:w[2]], s[i:w[2]], s[i:w[2]])
                i = w[2]
                continue
        if c == "\n":
            part = _split(parts, part, "\n")
            bodies = []
            i = _skip_heredoc_bodies(s, i + 1, [(d, st) for d, st, _, _ in pending], bodies)
            for (_, _, idx, expand), body in zip(pending, bodies):
                parts[idx]["heredocs"].append(body)
                if expand:  # без кавычек у разделителя оболочка выполняет подстановки в теле
                    found = _expansions(body)
                    if found is None:
                        return None
                    parts[idx]["substs"].extend(found)
            pending = []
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
        if c in "()":
            paren_at = i
        part.add(c, c, c)
        i += 1
    parts.append(part.done())
    return parts


PS_SINGLE = "'\u2018\u2019\u201a\u201b"
PS_DOUBLE = '"\u201c\u201d\u201e'


def _ps_squote_end(s, i):
    """s[i] — одинарная кавычка PowerShell: индекс после закрывающей или -1 (`''` внутри — кавычка)."""
    j, n = i + 1, len(s)
    while j < n:
        if s[j] in PS_SINGLE:
            if j + 1 < n and s[j + 1] in PS_SINGLE:
                j += 2
                continue
            return j + 1
        j += 1
    return -1


PS_HERE_START = re.compile(r"@([%s%s])[ \t]*\r?\n" % (PS_SINGLE, PS_DOUBLE))
PS_HERE_END = {q: re.compile(r"\r?\n[%s]@" % quotes) for quotes in (PS_SINGLE, PS_DOUBLE) for q in quotes}
# Перед `#` начинается новое слово — значит, это комментарий (проверено в pwsh 7). После буквы или цифры
# `#` в аргументе команды — часть слова (`Write-Output a#`), а в выражении — комментарий (`$y = 5#`).
PS_COMMENT_AFTER = set(" \t\r\n;|(){},=&")
PS_WORD_BEFORE_HASH = set("_-./\\:")


def _ps_hash(s, i):
    """`#` в s[i] у PowerShell: "comment", "word" или None — не понять. После буквы или цифры — "word",
    только если до конца строки нет кавычек и `<#`: тогда оба прочтения прячут одно и то же."""
    if i == 0 or s[i - 1] in PS_COMMENT_AFTER:
        return "comment"
    if s[i - 1].isalnum() or s[i - 1] in PS_WORD_BEFORE_HASH:
        end = s.find("\n", i)
        rest = s[i + 1:] if end < 0 else s[i + 1:end]
        if not (set(rest) & set(PS_SINGLE + PS_DOUBLE)) and "<#" not in rest and "#>" not in rest:
            return "word"
    return None


def _ps_herestring(s, i):
    """s[i] — `@` перед кавычкой: (начало тела, конец тела, индекс после `'@`) для here-string, None —
    не here-string, -1 — нет конца."""
    m = PS_HERE_START.match(s, i)
    if not m:
        return None
    end = PS_HERE_END[s[i + 1]].search(s, m.end())
    return (m.end(), end.start(), end.end()) if end else -1


def _ps_subexpr_end(s, i):
    """s[i:] начинается с `$(`/`@(`: индекс после закрывающей скобки или -1. Внутри понимает кавычки,
    here-string и комментарии, как верхний разбор; глубже MAX_NEST — не разбираем."""
    _nest[0] += 1
    try:
        return -1 if _nest[0] > MAX_NEST else _ps_subexpr_end_at(s, i)
    finally:
        _nest[0] -= 1


def _ps_subexpr_end_at(s, i):
    depth, j, n = 0, i + 1, len(s)
    while j < n:
        c = s[j]
        if c == "`":
            j += 2
            continue
        if c == "@" and j + 1 < n and (s[j + 1] in PS_SINGLE or s[j + 1] in PS_DOUBLE):
            here = _ps_herestring(s, j)
            if here == -1:
                return -1
            if here:
                if s[j + 1] in PS_DOUBLE and _ps_expansions(s[here[0]:here[1]]) is None:
                    return -1
                j = here[2]
                continue
        if c in PS_SINGLE or c in PS_DOUBLE:
            j = _ps_squote_end(s, j) if c in PS_SINGLE else _ps_dquote_end(s, j, None)
            if j < 0:
                return -1
            continue
        if s.startswith("<#", j):
            k = s.find("#>", j + 2)
            if k < 0:
                return -1
            j = k + 2
            continue
        if c == "#":
            kind = _ps_hash(s, j)
            if kind is None:
                return -1
            if kind == "comment":
                k = s.find("\n", j)
                if k < 0:
                    return -1
                j = k
                continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return -1


def _ps_dquote_end(s, i, substs):
    """s[i] — двойная кавычка PowerShell: индекс после закрывающей или -1; тела `$(…)` — в substs."""
    j, n = i + 1, len(s)
    while j < n:
        c = s[j]
        if c == "`":
            j += 2
            continue
        if c in PS_DOUBLE:
            if j + 1 < n and s[j + 1] in PS_DOUBLE:
                j += 2
                continue
            return j + 1
        if c == "$" and s.startswith("(", j + 1):
            k = _ps_subexpr_end(s, j)
            if k < 0:
                return -1
            if substs is not None:
                substs.append(s[j + 2:k - 1])
            j = k
            continue
        j += 1
    return -1


def _ps_expansions(text):
    """Тела `$(…)` в here-string `@"…"@`; None — не разобрать."""
    out, i = [], 0
    while True:
        i = text.find("$(", i)
        if i < 0:
            return out
        if i and text[i - 1] == "`":
            i += 2
            continue
        k = _ps_subexpr_end(text, i)
        if k < 0:
            return None
        out.append(text[i + 2:k - 1])
        i = k


def _ps_unescape(body, quotes):
    out, j = [], 0
    while j < len(body):
        if body[j] in quotes and j + 1 < len(body) and body[j + 1] in quotes:
            out.append(body[j])
            j += 2
        elif quotes is PS_DOUBLE and body[j] == "`" and j + 1 < len(body):
            out.append(body[j + 1])
            j += 2
        else:
            out.append(body[j])
            j += 1
    return "".join(out)


def _scan_powershell(s):
    parts, part, i, n = [], _Part(None), 0, len(s)
    while i < n:
        c = s[i]
        if c in "$@" and s.startswith("(", i + 1):
            j = _ps_subexpr_end(s, i)
            if j < 0:
                return None
            part.substs.append(s[i + 2:j - 1])
            part.add(s[i:j], s[i:j], "$()")
            i = j
            continue
        if c == "`":
            if s.startswith("\n", i + 1) or s.startswith("\r\n", i + 1):
                i += 2 if s[i + 1] == "\n" else 3
                continue
            nxt = s[i + 1] if i + 1 < n else ""
            part.add(c + nxt, nxt, nxt)
            i += 2
            continue
        if c == "@" and i + 1 < n and (s[i + 1] in PS_SINGLE or s[i + 1] in PS_DOUBLE):
            here = _ps_herestring(s, i)
            if here == -1:
                return None
            if here:
                body_start, body_end, stop = here
                if s[i + 1] in PS_DOUBLE:
                    found = _ps_expansions(s[body_start:body_end])
                    if found is None:
                        return None
                    part.substs.extend(found)
                part.add(s[i:stop], s[body_start:body_end], "''")
                i = stop
                continue
        if c in PS_SINGLE or c in PS_DOUBLE:
            quotes = PS_SINGLE if c in PS_SINGLE else PS_DOUBLE
            j = _ps_squote_end(s, i) if quotes is PS_SINGLE else _ps_dquote_end(s, i, part.substs)
            if j < 0:
                return None
            part.add(s[i:j], _ps_unescape(s[i + 1:j - 1], quotes), "''")
            i = j
            continue
        if s.startswith("<#", i):
            j = s.find("#>", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c == "#":
            kind = _ps_hash(s, i)
            if kind is None:
                return None
            if kind == "comment":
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
        return [{"sep": None, "raw": command, "bare": command, "tokens": command.split(), "heredocs": [],
                 "substs": []}], False
    return parts, True


# ---------- git ----------

def git_call(tokens):
    """(индекс git, опции git до подкоманды, подкоманда, её аргументы) или None."""
    def dashed_git(t):
        m = GIT_DASH_BIN.search(t)
        return m if m and m.group(2).lower() in GIT_BUILTINS else None

    at = next((i for i, t in enumerate(tokens) if GIT_BIN.search(t) or dashed_git(t)), None)
    if at is None:
        return None
    dashed = dashed_git(tokens[at])
    if dashed:  # `/usr/lib/git-core/git-push origin x` — та же подкоманда без `git`
        return at, [], dashed.group(2).lower(), tokens[at + 1:]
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


def safe_c_value(value):
    """`git -c key=value`: настройка из белого списка — не запускает команд и не меняет ветку и пуш."""
    key, _, val = value.partition("=")
    key = key.lower()
    if key in SAFE_C_VALUES:
        return val.strip() in SAFE_C_VALUES[key]
    return key in SAFE_C_KEYS or key.startswith(SAFE_C_PREFIXES)


CONFIG_READ_FLAGS = {"--get", "--get-all", "--get-regexp", "--list", "-l", "--local", "--global", "--system",
                     "--show-origin", "--show-scope", "--null", "-z", "--name-only"}


def reads_only(sub, args):
    """Формы команд git только для чтения вне GIT_KEEPS_BRANCH: `remote get-url`, `config --get`,
    `symbolic-ref HEAD`, `worktree list`."""
    pos = [a for a in args if not a.startswith("-")]
    flags = [a.split("=", 1)[0] for a in args if a.startswith("-")]
    if sub == "remote":
        if not pos:
            return all(a in ("-v", "--verbose") for a in args)
        return pos[0] in ("get-url", "show") and len(pos) <= 2 and args[0] in ("-v", "--verbose", pos[0])
    if sub == "config":
        return all(f in CONFIG_READ_FLAGS for f in flags) and (
            len(pos) <= 1 or (len(pos) <= 2 and any(f.startswith("--get") for f in flags)))
    if sub == "symbolic-ref":
        return len(pos) == 1 and all(f in ("--short", "-q", "--quiet") for f in flags)
    if sub == "worktree":
        return args[:1] == ["list"]
    return False


def keeps_branch(call):
    """Команда git не меняет текущую ветку и папку: из опций только `-C`, `--no-pager` и `-c` с
    настройкой из белого списка."""
    at, opts, sub, args = call
    plain_opts = [o for o in opts if o not in ("--no-pager", "-P")]
    if len(plain_opts) % 2:
        return False
    for k in range(0, len(plain_opts), 2):
        name, value = plain_opts[k], plain_opts[k + 1]
        if not (name == "-C" or (name == "-c" and safe_c_value(value))):
            return False
    if sub == "branch":  # только просмотр веток
        return all(a.split("=", 1)[0] in BRANCH_LISTING for a in args if a.startswith("-")) and \
            (not [a for a in args if not a.startswith("-")] or any(a in ("--list", "-l") for a in args))
    if reads_only(sub, args):
        return True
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
        if REDIRECT_TOKEN.match(t):  # `2>&1`, `> log`: не remote и не ветка
            i += 2 if REDIRECT_TOKEN.fullmatch(t) else 1
            continue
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


def _has_insteadof(path):
    """В config есть правила insteadOf/pushInsteadOf (адрес в команде git может подменить) или git не ответил."""
    if not path:
        return True
    rules = git_out(path, "config", "--get-regexp", r"^url\..*insteadof$", ok_codes=(0, 1))
    return rules is None or bool(rules.strip())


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
    executor = exec_at(part, ctx["tool_name"])
    # Текст команды внутри строки выполняется, только если он вне кавычек или отдан исполнителю
    # (`sh -c '…'`); в кавычках у `grep` или `echo` — это данные.
    exec_text = part["bare"].lower() + " \n " + (low if executor is not None else "")
    xargs_at = next((k for k, t in enumerate(tokens) if not re.search(r"\s", t) and _word(t) == "xargs"), None)
    if xargs_at is not None:
        after = [t.lower() for t in tokens[xargs_at + 1:]]
        launched = next((re.split(r"[/\\]", t)[-1].removesuffix(".exe") for t in after if not t.startswith("-")), "")
        risky = launched in ({"git", "gh", "curl"} | EXECUTORS) or "{}" in launched
        if risky and (deploy_word or push_text(low) or GH_RELEASE_TEXT.search(low)):
            return ("xargs запускает git, gh, curl или оболочку с пушем, релизом или prod/uat/release: аргументы "
                    "приходят из stdin, хук их не видит. Запусти команду явно.")
    if push is None and push_text(exec_text) and (deploy_word or gitops or executor is not None):
        return ("git push внутри другой команды или строки (sh -c, ssh, python -c…): хук не разбирает, что уходит. "
                "Запусти git push отдельной командой.")
    if push is None and (PUSH_CALL_TEXT.search(part["bare"]) or _git_push_words(tokens)):
        return ("git push в скобках, группе или подоболочке (`(git push …)`, `Write-Output (git push …)`): хук "
                "такую форму не разбирает. Запусти git push отдельной простой командой.")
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
        if ctx["config_dirty"]:
            return ("раньше в этой же команде меняют (или могут менять — хук не разобрал вложенный текст) remote, "
                    "настройки или файлы git (git remote set-url, git config, запись в .git): хук читает их до команды "
                    "и не видит, куда и что уйдёт. Пушь отдельной командой.")
        if flags & {"--tags", "--mirror", "--follow-tags"}:
            return ("git push --tags/--mirror/--follow-tags запрещён: уходит сразу пачка тегов, "
                    "среди них могут быть релизные. Тег на стенд пушится по одному: "
                    "git push origin <sha>:refs/tags/<тег>.")
        if flags & {"--all", "--branches"}:
            return "git push --all запрещён: уходят все ветки, среди них могут быть релизные. Пушь одну ветку."
        if any(opts[k] == "-c" and not safe_c_value(opts[k + 1]) for k in range(len(opts) - 1)):
            return ("в git push есть настройка через -c не из белого списка (push.*, remote.*, core.* и другие "
                    "меняют, куда и что уйдёт, или запускают команды): хук этого не видит. Пушь без неё.")
        path = push_path(opts, ctx["seg_cwd"])
        refspecs = positional[1:]
        dsts = [s.lstrip("+").split(":", 1)[-1] for s in refspecs]
        implicit = not refspecs or any(d.upper() in ("HEAD", "@") for d in dsts)
        to_protected = any(d.lower().removeprefix("refs/heads/") in (p.lower() for p in protected) for d in dsts)
        remote = push_remote(path, positional) if path else (positional[0] if positional else "origin")
        urls = [remote] if re.search(r"[/:]", remote) else (remote_push_urls(path, remote) if path else None)
        if "--repo" in flags or (urls == [remote] and _has_insteadof(path)):
            urls = None  # адрес из --repo или переписанный insteadOf хук не проверяет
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
            if known and ctx["renamed"]:
                if not refspecs or opts:
                    return ("ветку сменили в этой же команде (checkout -b, switch, branch -m), а git push без явной "
                            "ветки или с опциями git: уйдёт upstream новой ветки или другой репозиторий, хук этого "
                            "не видит. Укажи ветку явно: git push -u origin <ветка>.")
                names = list(ctx["renamed"])
                if ctx["orig_possible"]:  # смена ветки могла не удаться, а пуш всё равно выполнится
                    orig = pushed_branch_names(path)
                    names = None if orig is None else names + orig
            else:
                names = pushed_branch_names(path) if known else None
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
        repos = [tokens[k + 1] for k in range(len(tokens) - 1) if tokens[k] in ("-R", "--repo")]
        repos += [t.split("=", 1)[1] if t.startswith("--repo=") else t[2:] for t in tokens
                  if t.startswith("--repo=") or (t.startswith("-R") and len(t) > 2)]
        for selector in (_merge_selectors(gh[2]) if sub == ("pr", "merge") else []):
            if set(selector) & set("$`()"):
                return ("мерж PR: номер или адрес PR задан переменной или подстановкой, хук не видит, не gitops ли "
                        "репозиторий. Укажи номер PR и -R owner/repo явно.")
            if "/pull/" in selector:  # адрес PR: gh берёт репозиторий из него
                repos.append(selector)
        if ctx["gh_repo_unknown"]:
            return ("мерж PR, а GH_REPO в команде задан не простым присваиванием GH_REPO=owner/repo: хук не видит, "
                    "не gitops ли репозиторий. Укажи -R owner/repo явно.")
        repos += ctx["gh_repos"]
        repos += [os.environ["GH_REPO"]] if os.environ.get("GH_REPO") else []
        if repos:
            if any(set(r) & EXPANDED for r in repos):
                return ("мерж PR: репозиторий задан переменной или подстановкой, хук не видит, не gitops ли он. "
                        "Укажи -R owner/repo явно.")
            gitops = any(g in r.lower() for r in repos for g in markers)
        elif ctx["config_dirty"]:
            return ("мерж PR после смены remote или настроек git в этой же команде: хук не видит, какой репозиторий "
                    "возьмёт gh. Укажи -R owner/repo.")
        elif ctx["seg_cwd"] is None:
            return ("мерж PR из папки, которую хук не определил: не видно, не gitops ли репозиторий. "
                    "Укажи -R owner/repo.")
        else:  # gh может взять любой remote (gh repo set-default, upstream): смотрим все
            out = git_out(ctx["seg_cwd"], "remote", "-v")
            if out is None:
                return ("мерж PR: хук не прочитал remote репозитория (git не ответил или кончилось время), "
                        "не видно, не gitops ли он. Укажи -R owner/repo.")
            gitops = any(g in out.lower() for g in markers)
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
        if "$" in raw or "`" in raw or xargs_at is not None:
            return ("в ручном запуске workflow есть переменная, подстановка или xargs: хук не видит, нет ли там "
                    "prod/uat/release. Запиши входы явно.")
        if any(t == "--json" or "=@" in t for t in tokens):
            return ("входы workflow из stdin или файла (--json, -F key=@…) хук не видит: нет ли там "
                    "prod/uat/release. Передай входы флагами -f.")

    if "api.github.com" in low or (sub[:1] == ("api",)) or re.search(GH + r"api\b", low):
        writes = api_writes(tokens) or (not tokens and bool(API_WRITE.search(low))) \
            or "psdefaultparametervalues" in ctx["whole"].lower()  # `-Method` по умолчанию из переменной
        if cfg["block_github_release"] and "/releases" in low and writes:
            return "создание или правка GitHub Release через API запрещены: релиз может уехать на прод."
        if "/dispatches" in low and (deploy_word or "=@" in low):
            return "workflow_dispatch с prod/uat/release (или входами из файла) через API запрещён — прод катит человек."
        if "/git/refs" in low and writes and deploy_word:
            return "создание тега с release/prod/uat через API запрещено — такой тег катит прод."
        if gitops and writes and (
                re.search(r"/pulls/\d+/merge|/merges\b|mergepullrequest|enablepullrequestautomerge", low)
                or any(re.search(r"(heads/|[?&]branch=|\"branch\"\s*:\s*\")%s\b" % re.escape(b.lower()), low)
                       for b in protected)):
            return "запись в %s gitops-репозитория через API запрещена — мержит человек." % "/".join(protected)

    return None


# Флаги `gh pr merge` со значением: значение — не номер и не адрес PR.
MERGE_VALUE_FLAGS = {"-R", "--repo", "-t", "--subject", "-b", "--body", "-F", "--body-file", "-A", "--author-email",
                     "--match-head-commit"}


def _merge_selectors(args):
    """Позиционные аргументы `gh pr merge` (номер, адрес или ветка PR)."""
    out, i = [], 0
    while i < len(args):
        t = args[i]
        if t in MERGE_VALUE_FLAGS:
            i += 2
            continue
        if not t.startswith("-"):
            out.append(t)
        i += 1
    return out


def _git_push_words(tokens):
    """В словах есть git (в том числе в скобках и кавычках: `("git"`, `(g''it`), а за ним, после опций git,
    слово push. Слова-строки с пробелами (сообщение коммита) не в счёт."""
    for k, t in enumerate(tokens):
        if re.search(r"\s", t) or not GIT_BIN.search(t.lstrip("({!&")):
            continue
        j = k + 1
        while j < len(tokens) and tokens[j].startswith("-"):
            j += 2 if tokens[j] in GIT_OPTS_WITH_VALUE else 1
        if j < len(tokens) and tokens[j].rstrip(")};&").lower() == "push":
            return True
    return False


SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "pwsh", "powershell", "cmd", "python", "python3", "py",
          "node", "perl", "ruby", "eval", "source", "."}
PS_RUNNERS = {"pwsh", "powershell", "iex", "invoke-expression", "invoke-command", "icm", "start-job", "scriptblock"}


def runner_of(part):
    runner = next((t for t in part["tokens"] if not ENV_ASSIGN.match(t)), "")
    return re.split(r"[/\\]", runner.lower())[-1].removesuffix(".exe")


def _word(t):
    """Слово как имя программы: без `({!&` в начале и `)};&` в конце, без пути и `.exe`."""
    w = t.lower().lstrip("({!&").rstrip(")};&")
    return re.split(r"[/\\]", w)[-1].removesuffix(".exe")


def _sed_simple(args):
    """Аргументы sed → (все скрипты — простые замены `s/…/…/` без e и w, файлы). (False, []) — скрипт из
    файла (`-f`) или не найден."""
    scripts, files, i = [], [], 0
    while i < len(args):
        t = args[i]
        if t == "--":
            files += args[i + 1:]
            break
        if t.startswith("--expression="):
            scripts.append(t.split("=", 1)[1])
        elif t == "--expression":
            if i + 1 >= len(args):
                return False, []
            scripts.append(args[i + 1])
            i += 1
        elif t.startswith("--file"):
            return False, []
        elif t.startswith("-") and not t.startswith("--") and len(t) > 1:
            for k, ch in enumerate(t[1:]):
                if ch == "f":
                    return False, []
                if ch in "el":
                    rest = t[k + 2:]
                    if not rest:
                        if i + 1 >= len(args):
                            return False, []
                        rest = args[i + 1]
                        i += 1
                    if ch == "e":
                        scripts.append(rest)
                    break
                if ch == "i":
                    break  # -i.bak: дальше суффикс
        elif not t.startswith("-"):
            files.append(t)
        i += 1
    if not scripts:
        if not files:
            return False, []
        scripts.append(files.pop(0))
    return all(SED_SIMPLE.match(x) for x in scripts), files


def exec_at(part, tool_name=None):
    """(индекс, имя) первого слова части, которое выполняет текст как команду, или None: исполнитель или
    оболочка в любом месте части (`{ sh -c …`, `if bash -c …`, `! sh -c`, `find -exec sh -c`, `$x = iex …`),
    `$SHELL`, sed не только с простыми заменами, git rebase -x и подобные, [scriptblock] в PowerShell."""
    tokens = part["tokens"]
    first = next((k for k, t in enumerate(tokens) if not ENV_ASSIGN.match(t)), None)
    for k, t in enumerate(tokens):
        if re.search(r"\s", t):
            continue
        w = _word(t)
        if w in (".", "source"):
            if k == first or (k and tokens[k - 1].lower() in COMMAND_POSITION):
                return k, w
            continue
        if w in EXECUTORS or w in SHELLS or SHELL_VAR.match(t.lstrip("({!")):
            return k, w
        if w in ("sed", "gsed") and not _sed_simple(tokens[k + 1:])[0]:
            return k, w
    call = git_call(tokens)
    if call is not None and call[2] in GIT_EXEC_SUBS and any(
            a in ("-x", "--exec", "run", "foreach", "--extcmd", "-t", "--tool")
            or a.startswith(("--exec=", "--extcmd="))
            or a.endswith("-filter") or re.search(r"\s", a) for a in call[3]):
        return call[0], "git"
    if tool_name == "PowerShell" and re.search(r"\[scriptblock\]|\.invoke(returnasis)?\(", part["raw"], re.I):
        return 0, "scriptblock"
    return None


def _pipe_chain(parts, k):
    """Части после k, связанные с ней через `|`."""
    out = []
    for q in parts[k + 1:]:
        if q["sep"] != "|":
            break
        out.append(q)
    return out


def pipe_runs_text(parts, k, tool_name):
    """Вывод части k по `|` уходит исполнителю: `… | bash`, `| (bash)`, `| $SHELL`, `| $X`, `| xargs sh -c`."""
    for q in _pipe_chain(parts, k):
        if exec_at(q, tool_name) is not None:
            return True
        first = next((t for t in q["tokens"] if not ENV_ASSIGN.match(t)), "")
        if first.lstrip("({!").startswith("$"):
            return True
    return False


API_PATHS = re.compile(r"/releases|/git/refs|/dispatches|/pulls/\d+/merge|mergepullrequest|enablepullrequestautomerge")


def acts_text(low):
    """В тексте есть git push, gh release, запуск workflow или запись через API (по адресу)."""
    return bool(push_text(low) or GH_RELEASE_TEXT.search(low) or GH_WORKFLOW_RUN_TEXT.search(low)
                or API_PATHS.search(low))


def unparsed_problem(command, cfg):
    """Команду не разобрать (незакрытая кавычка, case или комментарий после скобки внутри подстановки,
    вложенность глубже MAX_DEPTH): запрет, если в тексте есть git push, gh release, запуск workflow, запись
    через API или мерж PR в gitops — что именно уйдёт, хук не видит."""
    low = command.lower()
    if acts_text(low) or (GH_PR_MERGE_TEXT.search(low) and any(g and g.lower() in low for g in cfg["gitops_markers"])):
        return ("команду не удалось разобрать (незакрытая кавычка, case или комментарий после скобки внутри "
                "подстановки, слишком глубокая вложенность), а в ней git push, gh release, мерж, запуск workflow или "
                "запись через API: что уйдёт, хук не видит. Разбей команду или поправь кавычки.")
    return None


REDIRECT = re.compile(r"(?:\d|&)?>>?\|?\s*(&\d|&-|[^\s;&|<>]*)")


def touches_git_path(word):
    """Слово ведёт в папку git или называет её файл: часть пути `.git`, `x.git`, `refs`, последняя часть —
    HEAD, config… (`.gitignore` и `.github` — нет). Windows отбрасывает точки и пробелы в конце имени
    и понимает короткие имена (`GIT~1`), поэтому `.git.` и `git~1` — тоже `.git`."""
    comps = [c.split(":")[0].rstrip(". ") for c in word.lower().replace("\\", "/").split("/")]
    comps = [c for c in comps if c]
    return any(c == ".git" or c.endswith(".git") or c == "refs" or re.match(r"^git~\d+$", c) for c in comps) \
        or bool(comps and comps[-1] in GIT_FILE_NAMES)


def unsafe_redirect(bare):
    """Вывод перенаправлен в файл, который может оказаться `.git/HEAD` (путь с .git, файл с именем HEAD или
    config, в кавычках, из переменной или подстановки); /dev/null, `&1` и обычные файлы — нет."""
    for m in REDIRECT.finditer(bare):
        target = m.group(1)
        if target.startswith("&") or target.lower() in ("/dev/null", "$null", "nul"):
            continue
        if not target or touches_git_path(target) or set(target) & set("$`*?[{~'\"()"):
            return True
    return False


def writes_git_config(part):
    """Часть меняет настройки или файлы git: git config/remote не только для чтения (кроме настроек из
    белого списка), запись программой или перенаправлением в .git или в файл HEAD, config…"""
    call = git_call(part["tokens"])
    if call is not None and call[2] in ("config", "remote") and not reads_only(call[2], call[3]):
        pos = [a for a in call[3] if not a.startswith("-")]
        flags = {a for a in call[3] if a.startswith("-")}
        safe = call[2] == "config" and flags <= {"--local", "--global", "--unset", "--add", "--replace-all"} \
            and 1 <= len(pos) <= 2 and safe_c_value(pos[0] + "=" + (pos[1] if len(pos) > 1 else ""))
        if not safe:
            return True
    for m in REDIRECT.finditer(part["bare"]):
        if touches_git_path(m.group(1)):
            return True
    tokens = [t for t in part["tokens"] if not ENV_ASSIGN.match(t)]
    return bool(tokens) and _word(tokens[0]) in GIT_WRITE_PROGRAMS and any(touches_git_path(t) for t in tokens[1:])


def _writes_safely(part):
    """cp/mv/rm/touch/sed/tee, после которых ветка точно прежняя: sed — только простые замены, cp и mv — без
    рекурсии (`-r`, `-a`, `-T`) и шаблонов, ни одно слово не ведёт в .git и не называет её файл, без `$` и
    обратных кавычек вне '…', без `~` и шаблонов с путём."""
    tokens = [t for t in part["tokens"] if not ENV_ASSIGN.match(t)]
    unquoted = re.sub(r"'[^']*'", "", part["raw"])
    if "$" in unquoted or "`" in unquoted:
        return False
    args = tokens[1:]
    if _word(tokens[0]) == "sed":
        simple, args = _sed_simple(args)
        if not simple:
            return False
    program = _word(tokens[0])
    for t in args:
        low = t.lower()
        if touches_git_path(low) or "~" in low:
            return False
        if program in ("cp", "mv") and (low.startswith("--recursive") or low.startswith("--archive")
                                         or low.startswith("--target") or low.startswith("--no-target")
                                         or re.match(r"^-[^-]*[raRT]", t)):
            return False  # `cp -r ../other/. .` принесёт чужую папку .git
        if set(low) & set("*?[{") and (program in ("cp", "mv", "tee") or "/" in low or "\\" in low
                                       or low.startswith(".")):
            return False
    return True


def neutral_part(part, tool_name="Bash"):
    """Часть без git, после которой ветка точно прежняя: команда из NEUTRAL или NEUTRAL_PREFIXES, запись
    из WRITERS по правилам `_writes_safely`, в PowerShell — присваивание `$x = 'значение'`; и вывод не
    уходит в файл, который может быть `.git/HEAD`."""
    bare = re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}", "", part["bare"]).replace("$()", "")
    if unsafe_redirect(part["bare"]) or set(bare) & set("(){}"):
        return False  # `Write-Output (git switch x)`: скобки выполняют команду
    tokens = part["tokens"]
    runner = runner_of(part)
    if runner in NEUTRAL:
        return True
    words = [t.lower() for t in tokens if not ENV_ASSIGN.match(t)]
    if words:
        words[0] = re.split(r"[/\\]", words[0])[-1].removesuffix(".exe").removesuffix(".cmd")
        if any(tuple(words[:len(p)]) == p for p in NEUTRAL_PREFIXES):
            return True
    if runner in WRITERS:
        return _writes_safely(part)
    if tool_name != "PowerShell":
        return False
    m = re.match(r"\s*\$[\w:]+\s*\+?=\s*", part["raw"])  # PowerShell: `$x = 'a'`, `$env:X=0`
    if m:
        value = part["raw"][m.end():]
        rest = scan(value, powershell=True)
        return rest is not None and len(rest) == 1 and len(rest[0]["tokens"]) <= 1 \
            and value[:1] in PS_SINGLE + PS_DOUBLE + "$@0123456789"
    return False


@functools.lru_cache(maxsize=4096)
def body_effects(text, powershell=False, depth=0):
    """(может сменить ветку или папку, может сменить настройки или файлы git) для текста, который выполнится
    (тело подстановки, строка исполнителя, heredoc). Ветку — git не только для чтения, программа не из
    NEUTRAL, перенаправление в файл, который может быть `.git/HEAD`; настройки — `writes_git_config`.
    Глубже MAX_DEPTH или не разобрать — (True, True)."""
    if depth > MAX_DEPTH:
        return True, True
    parts = scan(text, powershell)
    if parts is None:
        return True, True
    tool = "PowerShell" if powershell else "Bash"
    branch = config = False
    for k, p in enumerate(parts):
        _tick()
        if not p["raw"].strip():
            continue
        nested = list(p["substs"])
        executor = exec_at(p, tool)
        if executor is not None:
            branch = True
            nested += [t for t in p["tokens"][executor[0] + 1:] if re.search(r"[\s;&|]", t)]
        if p["heredocs"] and (executor is not None or pipe_runs_text(parts, k, tool)):
            nested += p["heredocs"]
        for body in nested:
            b, c = body_effects(body, powershell, depth + 1)
            branch, config = branch or b, config or c
        if writes_git_config(p):
            branch = config = True
        call = git_call(p["tokens"])
        if call is not None:
            if not (env_prefix_ok(p["tokens"], call[0]) and keeps_branch(call)) or unsafe_redirect(p["bare"]):
                branch = True
        elif not neutral_part(p, tool):
            branch = True
        if branch and config:
            break
    return branch, config


def git_env_danger(parts, powershell):
    """В команде меняют GIT_DIR, GIT_CONFIG* и подобные: в словах (`export GIT_DIR=…`, `$env:GIT_DIR = …`,
    `Set-Item env:GIT_DIR`) или в тексте, который выполнит эта же оболочка (eval, source, iex; `$( )` в
    PowerShell). Слова-строки с пробелами (сообщение коммита) — данные."""
    for p in parts:
        words = [t for t in p["tokens"] if not re.search(r"\s", t)]
        if any(GIT_ENV_NAME.search(t) for t in words) or any(GIT_ENV_AT_START.match(t) for t in p["tokens"]):
            return True
        first = next((t for t in p["tokens"] if not ENV_ASSIGN.match(t)), "")
        same = any(_word(t) in SAME_SHELL - {"."} for t in words) or _word(first) == "."
        if same and (GIT_ENV_NAME.search(p["raw"]) or any(GIT_ENV_NAME.search(h) for h in p["heredocs"])):
            return True
        if powershell and any(GIT_ENV_NAME.search(b) for b in p["substs"]):
            return True
    return False


def env_commands(tokens):
    """Значения переменных из CMD_ENV в словах части (`GIT_EDITOR=…`, `export EDITOR=…`, `$env:GIT_SSH = …`),
    кроме `true` и `:`, которые ничего не запускают."""
    out = []
    for k, t in enumerate(tokens):
        value = None
        m = re.match(r"^(?:\$env:)?([A-Za-z_]\w*)=(.*)$", t, re.DOTALL | re.IGNORECASE)
        if m:
            value = m.group(2)
        elif re.match(r"^\$env:[A-Za-z_]\w*$", t, re.IGNORECASE) and tokens[k + 1:k + 2] == ["="]:
            m = re.match(r"^\$env:(\w+)$", t, re.IGNORECASE)
            value = tokens[k + 2] if k + 2 < len(tokens) else ""
        if m and m.group(1).lower() in CMD_ENV and value.strip() not in ("true", ":"):
            out.append(value)
    return out


def in_git_dir(path):
    """Папка — внутри папки git (`.git`, `x.git`): там `> HEAD` или `cp x config` меняют ветку и настройки."""
    return bool(path) and bool(re.search(r"\.git([/\\]|$)", path, re.IGNORECASE))


CHECKOUT_EXTRA_FLAGS = {"-q", "--quiet", "-t", "--track", "--no-track", "--guess", "--no-guess"}


def branch_after(call):
    """Имя ветки после команды git, которая её явно задаёт (`checkout -b X`, `switch -c X`, `switch X`,
    `branch -m X`), или None. У новой ветки со стартовой точкой (`-c X origin/release-1`) — оба имени:
    upstream ветки — стартовая точка. Опции git до подкоманды (`-C`) — None: ветка другого репозитория."""
    at, opts, sub, args = call
    if opts:
        return None
    pos = [a for a in args if not a.startswith("-")]
    flags = [a.split("=", 1)[0] for a in args if a.startswith("-")]
    if any(set(p) & EXPANDED for p in pos):
        return None
    create = [f for f in flags if f in ("-b", "-B", "-c", "-C")]
    if sub in ("checkout", "switch") and len(create) == 1 and 1 <= len(pos) <= 2 \
            and all(f in CHECKOUT_EXTRA_FLAGS for f in flags if f not in create):
        return " ".join(pos)
    if sub == "switch" and len(pos) == 1 and all(f in ("-q", "--quiet") for f in flags):
        return pos[0]
    if sub == "branch" and flags in (["-m"], ["-M"]) and len(pos) == 1:
        return pos[0]
    return None


def _snapshot(ctx, remote=False):
    """Состояние для тела подстановки, heredoc или строки исполнителя: папка (None — неизвестна) и
    ветка на момент части. remote — текст выполняется не здесь (ssh, docker): папка и ветка неизвестны."""
    shared = {"git_env_danger": ctx["git_env_danger"], "config_dirty": ctx["config_dirty"],
              "gh_repos": list(ctx["gh_repos"]), "gh_repo_unknown": ctx["gh_repo_unknown"]}
    if remote:
        return dict(shared, seg_cwd=None, branch_known=False, renamed=[], orig_possible=True)
    return dict(shared, seg_cwd=ctx["seg_cwd"], branch_known=ctx["branch_known"], renamed=list(ctx["renamed"]),
                orig_possible=ctx["orig_possible"])


def is_remote(tokens):
    return any(_word(t) in REMOTE_RUNNERS for t in tokens if not re.search(r"\s", t))


def check_command(command, cwd, tool_name, cfg, depth=0, outer=None):
    """Проверка команды. outer — состояние снаружи (`_snapshot`) для тел подстановок, heredoc и строк
    исполнителей. В ctx:
      chain_ok — до части только `cd` в существующую папку и безопасные команды git, через `&&`, `;` или
        перевод строки (условие исключения ref_names_safe_repos; во вложенных телах — никогда);
      branch_known — ветку пуша можно узнать: до части только `cd`, команды git, которые не меняют ветку
        или задают её имя явно (renamed), и части из NEUTRAL (`neutral_part`);
      renamed — имена, на которые в команде переключали ветку; orig_possible — может уйти и ветка, что
        была до команды (после смены ветки был `;` или перевод строки: смена могла не удаться);
      config_dirty — раньше в команде меняли remote, настройки или файлы git (`writes_git_config`);
      gh_repos, gh_repo_unknown — значения GH_REPO= из слов команды и есть ли GH_REPO в другой форме.
    Вся проверка — не дольше CHECK_BUDGET_S: дольше — запрет."""
    if depth:
        return _check_command(command, cwd, tool_name, cfg, depth, outer)
    start = time.monotonic()
    _deadline[0] = start + GIT_BUDGET_S
    _check_deadline[0] = start + CHECK_BUDGET_S
    _budget_out[0] = False
    _nest[0] = 0
    if len(command) > MAX_COMMAND:
        return ("команда длиннее %d КБ: хук не успеет её проверить за свой таймаут. Разбей команду, большие "
                "тексты пиши в файл." % (MAX_COMMAND // 1000))
    try:
        return _check_command(command, cwd, tool_name, cfg, 0, outer)
    except (CheckTimeout, RecursionError):
        return ("хук не успел разобрать команду за отведённое время (слишком много вложенных подстановок или "
                "частей): проверить её нельзя. Разбей команду на простые.")


def _check_command(command, cwd, tool_name, cfg, depth, outer):
    if depth > MAX_DEPTH:  # слишком глубокая вложенность подстановок и heredoc
        return unparsed_problem(command, cfg)
    parts, parsed = parts_of(command, tool_name)
    if not parsed:
        reason = unparsed_problem(command, cfg)
        if reason:
            return reason
    powershell = tool_name == "PowerShell"
    all_tokens = [t for p in parts for t in p["tokens"]]
    words = [t for t in all_tokens if not re.search(r"\s", t)]
    o = outer or {}
    ctx = {
        "whole": command, "cwd": cwd, "tool_name": tool_name,
        "parts": [p for p in parts if p["raw"].strip()],
        "bare": " ".join(p["bare"] for p in parts) if parsed else command,
        "plain": " ".join(all_tokens),
        "all_tokens": all_tokens,
        "git_env_danger": o.get("git_env_danger", False) or git_env_danger(parts, powershell),
        "seg_cwd": o["seg_cwd"] if outer else (cwd or None),
        "chain_ok": parsed and outer is None,
        "branch_known": parsed and o.get("branch_known", True),
        "renamed": list(o.get("renamed", [])), "orig_possible": o.get("orig_possible", True),
        "config_dirty": o.get("config_dirty", False),
        "gh_repos": list(o.get("gh_repos", [])) + [t.split("=", 1)[1] for t in all_tokens if t.startswith("GH_REPO=")],
        "gh_repo_unknown": o.get("gh_repo_unknown", False)
        or any("gh_repo" in t.lower() and not t.startswith("GH_REPO=") for t in words),
    }
    if in_git_dir(ctx["seg_cwd"]):
        ctx["branch_known"] = False
    strict = dict(cfg, ref_names_safe_repos=[], dispatch_safe_repos=[])  # тело могли переписать (sed)
    inner_tool = "PowerShell" if powershell else "Bash"
    states = []
    for idx, part in enumerate(parts):
        _tick()
        if part["sep"] not in (None, "&&", ";", "\n"):
            ctx["chain_ok"] = False
            ctx["branch_known"] = False
        if part["sep"] in (";", "\n") and ctx["renamed"]:
            ctx["orig_possible"] = True
        states.append(_snapshot(ctx))
        if not part["raw"].strip():
            continue
        # Подстановки `$(…)` и обратные кавычки выполняются раньше самой команды.
        for body in part.get("substs", []):
            reason = _check_command(body, cwd, inner_tool, strict, depth + 1, _snapshot(ctx))
            if reason:
                return reason
            changes_branch, changes_config = body_effects(body, powershell, depth + 1)
            if changes_branch:
                ctx["branch_known"] = False
                ctx["chain_ok"] = False
            if changes_config:
                ctx["config_dirty"] = True
        # Строки, которые исполнитель выполнит как команду (`sh -c '…'`, `ssh host '…'`, `eval "…"`), — после
        # исполнителя в любом месте части.
        executor = exec_at(part, tool_name)
        if executor is not None:
            at, name = executor
            sub_tool = "PowerShell" if name in PS_RUNNERS or (powershell and name in ("start-process", "saps")) \
                else "Bash"
            state = _snapshot(ctx, is_remote(part["tokens"]))
            if name == "git":  # `git rebase -x`: текст выполняется на другой ветке
                state["branch_known"] = False
            for t in part["tokens"][at + 1:]:
                if re.search(r"[\s;&|]", t):
                    reason = _check_command(t, cwd, sub_tool, strict, depth + 1, state)
                    if reason:
                        return reason
                    if body_effects(t, sub_tool == "PowerShell", depth + 1)[1]:
                        ctx["config_dirty"] = True
        # Переменные, которые выполнят как команду (`GIT_SEQUENCE_EDITOR='sh -c …' git rebase -i`).
        for value in env_commands(part["tokens"]):
            if push_text(value.lower()):
                return ("git push в переменной окружения, которую выполнят как команду (GIT_EDITOR, GIT_SSH_COMMAND, "
                        "EDITOR…): хук не разбирает, что уходит. Запусти git push отдельной командой.")
            reason = _check_command(value, cwd, inner_tool, strict, depth + 1, dict(_snapshot(ctx), branch_known=False))
            if reason:
                return reason
            ctx["branch_known"] = False
        # Текст уходит по `|` в оболочку (`echo 'git push …' | bash`): что выполнится, хук не видит.
        piped = pipe_runs_text(parts, idx, tool_name)
        if piped and parse_push(part["tokens"]) is None \
                and any(acts_text(x.lower()) for x in [part["raw"]] + part["heredocs"]):  # вывод самого пуша — не текст
            return ("текст с git push, gh release, запуском workflow или записью через API уходит по `|` в оболочку "
                    "или исполнитель (`… | bash`): хук не видит, что выполнится. Запусти команду явно.")
        if part["heredocs"] and (executor is not None or piped):
            if any(body_effects(h, False, depth + 1)[1] for h in part["heredocs"]):
                ctx["config_dirty"] = True
        reason = check_part(part, ctx, cfg)
        if reason:
            return reason
        if writes_git_config(part):
            ctx["config_dirty"] = True
        is_cd, after = cd_target(part, ctx["seg_cwd"])
        if is_cd:
            if ctx["renamed"] or in_git_dir(after):  # новая ветка — в прежней папке; в .git `> HEAD` меняет ветку
                ctx["branch_known"] = False
            ctx["seg_cwd"] = after
            continue
        call = git_call(part["tokens"])
        prefix_ok = call is not None and env_prefix_ok(part["tokens"], call[0])
        git_ok = prefix_ok and keeps_branch(call) and not unsafe_redirect(part["bare"])
        if not (git_ok and call[2] in GIT_BEFORE_PUSH and not call[1]):
            ctx["chain_ok"] = False
        if call is not None and not git_ok:
            renamed = branch_after(call) if prefix_ok and not unsafe_redirect(part["bare"]) else None
            if renamed and ctx["branch_known"]:
                if not ctx["renamed"]:
                    ctx["orig_possible"] = False  # дальше через `&&`: пуш — только если смена удалась
                ctx["renamed"].append(renamed)
            else:
                ctx["branch_known"] = False
        elif call is None and not neutral_part(part, tool_name):
            ctx["branch_known"] = False
    # Тело heredoc — данные, пока его не выполнит оболочка или исполнитель: сама команда с heredoc
    # (`bash <<EOF`, `ssh host <<EOF`) или та, в которую её вывод уходит по `|` (`cat <<EOF | bash`).
    executed = []
    for k, p in enumerate(parts):
        if not p.get("heredocs"):
            continue
        chain = [p] + _pipe_chain(parts, k)
        if exec_at(p, tool_name) is not None or pipe_runs_text(parts, k, tool_name):
            state = dict(states[k], branch_known=False) if len(chain) > 1 else states[k]
            if any(is_remote(q["tokens"]) for q in chain):
                state = _snapshot(ctx, remote=True)
            executed += [(body, state) for body in p["heredocs"]]
    if executed:
        release = (cfg["release_substring"] or "").lower()
        prod_word = word_re(cfg["prod_words"])
        low = command.lower()
        words_in_command = bool(release and release in low) or bool(prod_word and prod_word.search(low))
        for body, state in executed:
            _tick()
            reason = _check_command(body, cwd, "Bash", strict, depth + 1, state)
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
