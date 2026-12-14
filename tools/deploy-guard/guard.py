#!/usr/bin/env python3
"""PreToolUse-хук Claude Code: не даёт агенту выкатить прод или UAT из shell-команды.

Claude Code передаёт в stdin JSON вызова инструмента. Если команда похожа на выкатку
прода — причина пишется в stderr, код выхода 2: вызов блокируется, причина уходит агенту.
Всё остальное пропускается (код 0).

Что считается выкаткой прода — типичные схемы CI на тегах и gitops:
  * тег или ветка с подстрокой `release` (даже внутри слова) катит прод;
  * слово `prod`/`uat` в теге или ветке катит прод/UAT;
  * `git push --tags/--mirror/--follow-tags` уносит пачку тегов, среди них могут быть релизные;
  * в gitops-репозитории (по умолчанию в команде или рабочей папке есть `argocd`/`gitops`)
    выкатывает то, что лежит в main: прямой пуш в main/master, пуш без явной ветки, `--all`
    и мерж PR запрещены; ветки пушить можно — изменения в main попадают через PR, его мержит человек;
  * опубликованный GitHub Release катит прод;
  * ручной запуск workflow / dispatch / создание тега через API с prod/uat/release.

Слово prod/uat не проверяется в пуше в репозиторий из `ref_names_safe_repos` — там имя ветки
или тега ничего не выкатывает (например, репозиторий автотестов). Репозиторий определяется
по адресу remote: из команды, если remote задан адресом, иначе из .git/config папки пуша
(`git -C`, `cd` в той же команде, рабочая папка хука). Не определился — слово проверяется.

`gh workflow run` в репозиторий из `dispatch_safe_repos` (`owner/repo`) не проверяется ни на
prod/uat, ни на release — там workflow ничего не выкатывает (например, smoke автотестов против
прода). Только когда вся команда Bash — одна эта команда без спецсимволов оболочки, сам gh первым
словом, ровно один `-R`/`--repo` в форме owner/repo, все флаги известны и `GH_HOST` — github.com.
Репозиторий по папке, через `GH_REPO`, PowerShell и POST в `/dispatches` (gh api, curl) исключения
не получают — слова проверяются.

Настройки — в `config.local.json` рядом со скриптом или в файле из `DEPLOY_GUARD_CONFIG`
(пример — `config.example.json`, описание полей — README.md). Без файла работают значения
по умолчанию.
"""
import json
import os
import re
import shlex
import sys

DEFAULTS = {
    "release_substring": "release",
    "prod_words": ["prod", "uat"],
    "gitops_markers": ["argocd", "gitops"],
    "gitops_protected_branches": ["main", "master"],
    "block_github_release": True,
    "ref_names_safe_repos": [],
    "dispatch_safe_repos": [],
}

PUSH = re.compile(r"\bgit\b.*\bpush\b")
PUSH_ALL_TAGS = re.compile(r"(?<!\S)--(tags|mirror|follow-tags)\b")
# `gh`, `gh.exe` и вызов по полному пути (`"/c/Program Files/GitHub CLI/gh.exe" release …`).
GH = r"\bgh(?:\.exe)?[\"']?\s+"
GH_RELEASE = re.compile(GH + r"release\s+(create|edit|upload)\b")
GH_WORKFLOW_RUN = re.compile(GH + r"workflow\s+run\b")
GH_PR_MERGE = re.compile(GH + r"pr\s+merge\b")
API_WRITE = re.compile(
    r"(-x\s*(post|patch|put)\b|--request\s+(post|patch|put)\b|--method\s+(post|patch|put)\b"
    r"|(?<!\S)(-d|--data\S*|-f|-F|--field|--raw-field|--input)(?=\s|=))",
    re.IGNORECASE,
)
SEGMENT_SPLIT = re.compile(r"&&|\|\||[;|\n]")
# Опции `git push`, у которых значение идёт отдельным словом.
PUSH_OPTS_WITH_VALUE = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}


def load_config():
    """Значения по умолчанию, поверх — config.local.json или DEPLOY_GUARD_CONFIG.
    Битый файл не ломает хук: остаются значения по умолчанию, предупреждение — в stderr."""
    cfg = dict(DEFAULTS)
    path = os.environ.get("DEPLOY_GUARD_CONFIG") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "config.local.json")
    if not os.path.isfile(path):
        return cfg
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        cfg.update({k: v for k, v in data.items() if k in DEFAULTS})
    except Exception as exc:
        sys.stderr.write("deploy-guard: не прочитал %s (%s), работаю со значениями по умолчанию\n" % (path, exc))
    return cfg


def word_re(words):
    words = [re.escape(w.lower()) for w in words if w]
    if not words:
        return None
    return re.compile(r"(?<![a-z0-9])(%s)(?![a-z0-9])" % "|".join(words))


def parse_push(seg):
    """(опции git до `push`, позиционные аргументы push, флаги push) или None, если это не git push.
    Обратные слеши заменяются прямыми до разбора: shlex иначе съест их в пути `C:\\…`."""
    seg = seg.replace("\\", "/")
    try:
        toks = shlex.split(seg)
    except ValueError:
        toks = seg.split()
    low = [t.lower() for t in toks]
    git_at = next((i for i, t in enumerate(low) if re.search(r"(^|/)git(\.exe)?$", t)), None)
    if git_at is None or "push" not in low[git_at + 1:]:
        return None
    push_at = low.index("push", git_at + 1)
    i = push_at + 1
    positional, flags = [], set()
    while i < len(toks):
        t = toks[i]
        if t == "--":
            positional += toks[i + 1:]
            break
        if t.startswith("-"):
            flags.add(t.split("=", 1)[0])
            if t in PUSH_OPTS_WITH_VALUE:
                i += 1
        else:
            positional.append(t)
        i += 1
    return toks[git_at + 1:push_at], positional, flags


def push_args(seg):
    """(refspecs, флаги) из `git … push …` в сегменте или None, если это не git push.
    Первый позиционный аргумент — remote, остальные — refspec."""
    parsed = parse_push(seg)
    if parsed is None:
        return None
    _, positional, flags = parsed
    return positional[1:], flags


CD = re.compile(r"^\s*(?:cd|pushd|set-location|sl|push-location)(?:\s+(?:-(?:literal)?path\s+)?(.*?))?\s*$",
                re.IGNORECASE)
REMOTE_SECTION = re.compile(r'^\s*\[\s*remote\s+"([^"]+)"\s*\]')
REMOTE_URL = re.compile(r"^\s*(?:push)?url\s*=\s*(.+?)\s*$", re.IGNORECASE)


def local_path(p, base):
    """Путь из команды → путь в ОС относительно base; None, если не угадать (переменные, `-`)."""
    p = p.strip().strip("\"'").replace("\\", "/")
    if not p or p == "-" or "$" in p or "%" in p:
        return None
    p = os.path.expanduser(p)
    if os.name == "nt":  # Git Bash: /c/Users/… → C:/Users/…
        m = re.match(r"^/([a-zA-Z])(/|$)", p)
        if m:
            p = m.group(1) + ":/" + p[3:]
    if os.path.isabs(p):
        return p
    return os.path.join(base, p) if base else None


def next_dir(seg, cur):
    """Рабочая папка после сегмента: `cd X` её меняет; None — неизвестна."""
    m = CD.match(seg)
    if not m:
        return cur
    return local_path(m.group(1) or "", cur)  # `cd` без аргумента — тоже «неизвестна»


def git_config(path):
    """Файл config git-репозитория, в котором лежит path, или None. Понимает worktree (.git — файл)."""
    path = os.path.abspath(path)
    while True:
        dot = os.path.join(path, ".git")
        try:
            if os.path.isdir(dot):
                return os.path.join(dot, "config")
            if os.path.isfile(dot):
                with open(dot, encoding="utf-8") as fh:
                    gitdir = fh.read().split("gitdir:", 1)[1].strip()
                gitdir = os.path.join(path, gitdir)
                common = os.path.join(gitdir, "commondir")
                if os.path.isfile(common):
                    with open(common, encoding="utf-8") as fh:
                        gitdir = os.path.join(gitdir, fh.read().strip())
                return os.path.join(gitdir, "config")
        except (OSError, IndexError):
            return None
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent


def remote_urls(config):
    """{remote: [url, pushurl…]} из .git/config."""
    urls, current = {}, None
    try:
        with open(config, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.lstrip().startswith("["):
                    m = REMOTE_SECTION.match(line)
                    current = m.group(1) if m else None
                elif current:
                    m = REMOTE_URL.match(line)
                    if m:
                        urls.setdefault(current, []).append(m.group(1))
    except OSError:
        pass
    return urls


def repo_name(url):
    """git@github.com:org/e2e-tests.git, https://…/e2e-tests, /path/e2e-tests → e2e-tests."""
    url = url.strip().strip("\"'").replace("\\", "/").rstrip("/")
    url = re.sub(r"\.git$", "", url, flags=re.IGNORECASE)
    return re.split(r"[/:]", url)[-1].lower()


def push_to_safe_repo(seg, cwd, safe):
    """True, только если пуш точно уходит в репозиторий из списка `safe`.
    Всё, что не разобрать однозначно (другие опции git, --repo, неизвестная папка или remote), — False."""
    safe = {s.lower() for s in safe if s}
    parsed = parse_push(seg) if safe else None
    if parsed is None:
        return False
    git_opts, positional, flags = parsed
    if "--repo" in flags:
        return False
    path, i = cwd, 0
    while i < len(git_opts):
        if git_opts[i] != "-C" or i + 1 >= len(git_opts):
            return False
        path = local_path(git_opts[i + 1], path)
        i += 2
    remote = positional[0] if positional else None
    if remote and re.search(r"[/:]", remote):
        urls = [remote]  # remote задан адресом или путём
    else:
        config = git_config(path) if path else None
        found = remote_urls(config) if config else {}
        urls = found.get(remote, []) if remote else [u for us in found.values() for u in us]
    return bool(urls) and all(repo_name(u) in safe for u in urls)


# Команда, в которой оболочка может сделать что-то кроме одной команды с этими аргументами:
# несколько команд, продолжение строки, комментарий, фон, подоболочка, подстановка,
# перенаправление, экранирование, glob.
SHELL_SPECIAL = re.compile(r"[#&(){}$`<>;|\\*?\[\]~!\x00\r\n]")
# Только сам gh: подложенный `./gh` или `/tmp/gh` — не он.
GH_BINARY = re.compile(r"^(?:gh|gh\.exe|(?:/c|c:)/program files/github cli/gh\.exe)$", re.IGNORECASE | re.ASCII)
OWNER_REPO = re.compile(r"^(?:(?:https://)?github\.com/)?([a-z0-9-]+/[a-z0-9._-]+?)(?:\.git)?/?$",
                        re.IGNORECASE | re.ASCII)
# Флаги `gh workflow run` со значением; `--json` и `-h` — без значения.
WORKFLOW_RUN_VALUE_FLAGS = {"-f", "-F", "-r", "--field", "--raw-field", "--ref"}


def workflow_run_repo(seg):
    """owner/repo из `gh workflow run … -R owner/repo` или None.
    Только когда сегмент — одна такая команда и разобран целиком: gh первым словом, ровно один
    `-R`/`--repo` в форме owner/repo, все остальные флаги известны. Иначе None: репозиторий,
    который возьмёт gh (папка, gh-resolved, GH_REPO, insteadOf), хук не угадывает."""
    if SHELL_SPECIAL.search(seg):
        return None
    try:
        toks = shlex.split(seg)
    except ValueError:
        return None
    if len(toks) < 3 or not GH_BINARY.match(toks[0]) or toks[1:3] != ["workflow", "run"]:
        return None
    repos, positional, i = [], 0, 3
    while i < len(toks):
        t = toks[i]
        if t in ("-R", "--repo"):
            if i + 1 >= len(toks):
                return None
            repos.append(toks[i + 1])
            i += 2
            continue
        if t in WORKFLOW_RUN_VALUE_FLAGS:
            if i + 1 >= len(toks):
                return None
            i += 2
            continue
        if t.startswith("--repo="):
            repos.append(t[len("--repo="):])
        elif t.startswith("-R"):
            repos.append(t[2:])
        elif t in ("--json", "-h", "--help") or t.startswith(("--field=", "--raw-field=", "--ref=")):
            pass
        elif t[:2] in ("-f", "-F", "-r") and len(t) > 2:
            pass
        elif t.startswith("-"):
            return None  # неизвестный флаг: не знаем, берёт ли он значение
        else:
            positional += 1
        i += 1
    if len(repos) != 1 or positional > 1:
        return None
    m = OWNER_REPO.match(repos[0])
    return m.group(1).lower() if m else None


def dispatch_to_safe_repo(command, tool_name, safe):
    """True, только если вся команда Bash — один `gh workflow run` с явным `-R owner/repo` из `safe`.
    Вся команда, а не сегмент: соседние части могут склеить строку с gh (`\\` и перевод строки),
    подменить gh функцией или сделать её данными. PowerShell разбирает кавычки иначе, чем bash."""
    safe = {s.strip().lower() for s in safe if s and s.strip()}
    if not safe or tool_name != "Bash":
        return False
    if os.environ.get("GH_HOST", "github.com").strip().lower() not in ("", "github.com"):
        return False  # owner/repo без хоста gh отправит на другой хост
    repo = workflow_run_repo(command)
    return repo is not None and repo in safe


def gitops_push_problem(seg, protected):
    """Причина отказа для пуша в gitops-репозиторий или None: ветки можно, main/master — нет."""
    parsed = push_args(seg)
    if parsed is None:
        return None
    refspecs, flags = parsed
    names = "/".join(protected) or "main"
    if flags & {"--all", "--mirror", "--branches"}:
        return ("git push --all/--mirror в gitops-репозиторий запрещён: уйдёт и %s, а это выкатка. "
                "Пушь одну ветку: git push origin <ветка>." % names)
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


def check_segment(seg, whole, cwd, cfg, seg_cwd=None, tool_name=None):
    """seg_cwd — папка, в которой выполняется сегмент (с учётом `cd` раньше в команде)."""
    low = seg.lower()
    release = (cfg["release_substring"] or "").lower()
    prod_word = word_re(cfg["prod_words"])
    deploy_word = (release and release in low) or (prod_word and prod_word.search(low))
    where = (whole + " " + cwd).lower()
    gitops = next((g for g in cfg["gitops_markers"] if g and g.lower() in where), None)
    protected = [b for b in cfg["gitops_protected_branches"] if b]

    if PUSH.search(low):
        if PUSH_ALL_TAGS.search(low):
            return ("git push --tags/--mirror/--follow-tags запрещён: уходит сразу пачка тегов, "
                    "среди них могут быть релизные. Тег на стенд пушится по одному: "
                    "git push origin <sha>:refs/tags/<тег>.")
        if release and release in low:
            return ("в git push есть '%s': в CI тег или ветка с этой подстрокой (даже внутри слова) "
                    "катит ПРОД. Такие пуши делает человек." % release)
        m = prod_word.search(low) if prod_word else None
        if m and not push_to_safe_repo(seg, seg_cwd, cfg["ref_names_safe_repos"]):
            return ("в git push есть слово '%s': в CI оно в теге или ветке катит прод/UAT. "
                    "Такие пуши делает человек. Выкатка не нужна — переименуй ветку без этого слова."
                    % m.group(1))
        if gitops:
            reason = gitops_push_problem(seg, protected)
            if reason:
                return reason

    if gitops and GH_PR_MERGE.search(low):
        return ("мерж PR в gitops-репозиторий запрещён: после мержа main выкатывается. "
                "PR открыт — мержит человек.")

    if cfg["block_github_release"] and GH_RELEASE.search(low):
        return ("публикация или правка GitHub Release запрещена: в части CI опубликованный релиз "
                "уезжает на ПРОД.")

    safe_dispatch = bool(deploy_word) and dispatch_to_safe_repo(whole, tool_name, cfg["dispatch_safe_repos"])

    if GH_WORKFLOW_RUN.search(low) and deploy_word and not safe_dispatch:
        return "ручной запуск workflow с prod/uat/release запрещён — прод катит человек."

    if "api.github.com" in low or re.search(GH + r"api\b", low):
        if cfg["block_github_release"] and "/releases" in low and API_WRITE.search(seg):
            return "создание или правка GitHub Release через API запрещены: релиз может уехать на прод."
        if "/dispatches" in low and deploy_word:
            return "workflow_dispatch с prod/uat/release через API запрещён — прод катит человек."
        if "/git/refs" in low and API_WRITE.search(seg) and deploy_word:
            return "создание тега с release/prod/uat через API запрещено — такой тег катит прод."
        if gitops and API_WRITE.search(seg) and (
                re.search(r"/pulls/\d+/merge|/merges\b", low)
                or any(re.search(r"(heads/|[?&]branch=|\"branch\"\s*:\s*\")%s\b" % re.escape(b.lower()), low)
                       for b in protected)):
            return "запись в %s gitops-репозитория через API запрещена — мержит человек." % "/".join(protected)

    return None


def main():
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", "replace")
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        return 0  # не наш формат — не мешаем
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or not command.strip():
        return 0
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
    tool_name = payload.get("tool_name") if isinstance(payload.get("tool_name"), str) else None

    cfg = load_config()
    seg_cwd = cwd or None
    for seg in SEGMENT_SPLIT.split(command):
        reason = check_segment(seg, command, cwd, cfg, seg_cwd, tool_name)
        seg_cwd = next_dir(seg, seg_cwd)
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
