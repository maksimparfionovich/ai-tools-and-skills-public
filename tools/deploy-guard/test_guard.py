#!/usr/bin/env python3
"""Прогон кейсов deploy-guard: python3 tools/deploy-guard/test_guard.py

Кейсы лежат в файле, а не в командной строке: иначе включённый хук
заблокировал бы саму тестовую команду. Тесты не зависят от вашего
config.local.json: первая серия идёт на значениях по умолчанию, вторая —
на временном конфиге.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

GUARD = Path(__file__).with_name("guard.py")

BLOCK = [
    "git push origin release-12",
    "git -C backend push origin abc123:refs/tags/qa1-feat-prerelease-banner-20261008-072014",
    "cd /home/me/frontend && git push origin HEAD:refs/tags/qa1-fix-uat-20261008-072014",
    "git push origin 1a2b3c:refs/tags/stage1-fix-prod-config-20261008-072014",
    "git push --tags",
    "git push origin --follow-tags",
    "git push --mirror origin",
    "git push origin fix/landing-prod-banner",
    "cd ~/repos/argocd-apps && git push origin master",
    "git -C devops/gitops-prod push",
    "gh release create v2.0.10 --target master",
    "gh release edit v4.3.2-rc1 --draft=false",
    "gh workflow run build.yml -f deploy_target=prod",
    "curl -X POST -H 'Authorization: Bearer x' https://api.github.com/repos/example-org/site/releases -d '{\"tag_name\":\"v1\"}'",
    "gh api repos/example-org/site/releases -f tag_name=v3.0.8",
    "curl -X POST https://api.github.com/repos/example-org/backend/actions/workflows/build.yml/dispatches -d '{\"ref\":\"main\",\"inputs\":{\"deploy_target\":\"prod\"}}'",
    "gh api repos/example-org/backend/git/refs -f ref=refs/tags/release-99 -f sha=abc",
    "Git Push origin RELEASE-1",
    # gh не из PATH: gh.exe и полный путь (Windows, сессия запущена до установки gh)
    "\"/c/Program Files/GitHub CLI/gh.exe\" release create v2.0.10 --target master",
    "\"C:\\Program Files\\GitHub CLI\\gh.exe\" workflow run build.yml -f deploy_target=prod",
    "gh.exe api repos/example-org/site/releases -f tag_name=v3.0.8",
]

ALLOW = [
    "git push origin 1a2b3c4d:refs/tags/qa1-test-published-index-pr596-20261008-072014",
    "git -C frontend push origin feat/my-branch",
    "git fetch origin --tags",
    "git ls-remote --tags origin 'release*'",
    "git log --oneline release-1..main",
    "gh release list",
    "gh api repos/example-org/site/releases",
    "curl -s https://api.github.com/repos/example-org/site/releases",
    "kubectl get pods -n qa1",
    "git push origin 1a2b3c4d:refs/tags/stage1-production-banner-20261008-072014",
    "echo prod",
    "",
    "\"/c/Program Files/GitHub CLI/gh.exe\" release list",
    "gh.exe issue list -R example-org/site --search release",
]

# Gitops-репозиторий (маркер в команде или в рабочей папке — второй элемент пары): ветки пушить
# можно, main/master, пуш без явной ветки, --all и мерж PR — нельзя.
GITOPS_BLOCK = [
    ("git -C devops/argocd/argocd-apps push origin main", ""),
    ("git -C argocd-apps push origin HEAD:main", ""),
    ("git -C argocd-apps push origin HEAD:refs/heads/main", ""),
    ("git -C argocd-apps push -u origin +HEAD:main", ""),
    ("git -C argocd-apps push origin :main", ""),
    ("git -C argocd-apps push --delete origin main", ""),
    ("git -C argocd-versions push origin master", ""),
    ("git -C argocd-apps push --all origin", ""),
    ("git -C argocd-apps push origin HEAD", ""),
    ("git -C argocd-apps push", ""),
    ("git -C argocd-apps push origin", ""),
    ("git push origin main", "/home/me/devops/argocd/argocd-apps"),
    ("git push", "/home/me/argocd-apps"),
    ("gh pr merge 12 --squash -R example-org/argocd-apps", ""),
    ("gh api -X PUT repos/example-org/argocd-apps/pulls/12/merge", ""),
    ("\"/c/Program Files/GitHub CLI/gh.exe\" pr merge 12 --squash -R example-org/argocd-apps", ""),
]
GITOPS_ALLOW = [
    ("git -C devops/argocd/argocd-apps push origin qa2/backend-env", ""),
    ("git -C argocd-apps push -u origin fix/sitemap-hook", ""),
    ("git -C argocd-apps push origin HEAD:refs/heads/feat/env", ""),
    ("git -C argocd-apps push origin HEAD:feat/env", ""),
    ("git -C argocd-apps push --force-with-lease origin feat/env", ""),
    ("git -C argocd-apps push --delete origin feat/old", ""),
    ("git push origin feat/values", "/home/me/argocd-apps"),
    ("gh pr create -R example-org/argocd-apps --base main --title x", ""),
    ("git -C argocd-apps fetch origin main", ""),
]

# Свой конфиг: релизное слово «ship», прод-слова «live», gitops-маркер «deploy-repo», защищённая ветка «trunk».
CUSTOM = {"release_substring": "ship", "prod_words": ["live"], "gitops_markers": ["deploy-repo"],
          "gitops_protected_branches": ["trunk"], "block_github_release": False}
CUSTOM_BLOCK = [
    "git push origin v1-ship-it",
    "git push origin fix/go-live",
    "git -C deploy-repo push",
    "git -C deploy-repo push origin trunk",
]
CUSTOM_ALLOW = [
    "git push origin release-12",          # «release» в этом конфиге не релизное слово
    "git push origin fix/prod-banner",
    "gh release create v1",                # блокировка GitHub Release выключена
    "git -C argocd-apps push origin main",  # argocd в этом конфиге не gitops-маркер
    "git -C deploy-repo push origin main",  # main здесь не защищена
]


def git(*args):
    subprocess.run(["git", *args], check=True, capture_output=True)


def make_repo(root, name, urls, worktree=False, head="main", extra="", files=None):
    """Настоящий git-репозиторий на ветке head с remote origin (urls — пары ключ/адрес), extra —
    текст в конец его config, files — файлы рядом с config. worktree=True — `git worktree` от
    отдельного основного репозитория (config — в основном)."""
    repo = os.path.join(root, name)
    if worktree:
        main = os.path.join(root, name + "-main")
        git("init", "-q", "-b", "base", main)
        git("-C", main, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q",
            "--allow-empty", "-m", "init")
        git("-C", main, "worktree", "add", "-q", "-b", head, repo)
        config_repo = main
    else:
        git("init", "-q", "-b", head, repo)
        config_repo = repo
    os.makedirs(os.path.join(repo, "tests"), exist_ok=True)
    for key, url in urls:
        git("-C", config_repo, "config", "--add", f"remote.origin.{key}", url)
    git_dir = os.path.join(config_repo, ".git")
    with open(os.path.join(git_dir, "config"), "a", encoding="utf-8") as fh:
        fh.write(extra)
    for fname, text in (files or {}).items():
        with open(os.path.join(git_dir, fname), "w", encoding="utf-8") as fh:
            fh.write(text)
    return Path(repo).as_posix()


def hole_cases(root):
    """Старые обходы (ревью 14.12): продолжение строки, разделители в кавычках, флаги gh до подкоманды,
    переменные, stdin, текущая ветка, подоболочки и подмена адреса у ref_names_safe_repos."""
    qa = make_repo(root, "e2e-tests", [("url", "git@github.com:example-org/e2e-tests.git")])
    site = make_repo(root, "site", [("url", "git@github.com:example-org/site.git")])
    site_rel = make_repo(root, "site-rel", [("url", "git@github.com:example-org/site.git")], head="release-9")
    site_prod = make_repo(root, "site-prod", [("url", "git@github.com:example-org/site.git")], head="fix/prod-x")
    wt_rel = make_repo(root, "site-wt", [("url", "git@github.com:example-org/site.git")], worktree=True,
                       head="release-9")
    qa_redirect = make_repo(root, "e2e-redirect", [("url", "git@github.com:example-org/e2e-tests.git")],
                            extra='[url "git@github.com:example-org/site.git"]\n'
                                  '\tpushInsteadOf = git@github.com:example-org/e2e-tests.git\n')
    qa_include = make_repo(root, "e2e-include", [("url", "git@github.com:example-org/e2e-tests.git")],
                           extra="[include]\n\tpath = extra.config\n",
                           files={"extra.config": '[remote "origin"]\n\tpushurl = git@github.com:example-org/site.git\n'})
    qa_https = make_repo(root, "e2e-https", [("url", "git@github.com:example-org/e2e-tests.git")],
                         extra='[url "https://github.com/"]\n\tinsteadOf = git@github.com:\n')
    default_block = [
        ("gh workflow run deploy.yml \\\n  -f env=prod", site),
        ("gh workflow run deploy.yml -R example-org/site -f 'note=a;b' -f env=prod", ""),
        ("gh workflow run deploy.yml -R example-org/site -f 'note=a\nb' -f env=prod", ""),
        ("git -c 'core.x=;' push origin release-1.2", site),
        ("git push origin \\\n  release-1.2", site),
        ("gh \\\n  release create v1", ""),
        ("gh -R example-org/site workflow run deploy.yml -f env=prod", ""),
        ("gh workflow -R example-org/site run deploy.yml -f env=prod", ""),
        ("gh 'workflow' run deploy.yml -R example-org/site -f env=prod", ""),
        ("gh -R example-org/site release create v1", ""),
        ("gh -R example-org/argocd-apps pr merge 12 --squash", ""),
        ("E=prod; gh workflow run deploy.yml -R example-org/site -f env=$E", ""),
        ("echo '{\"env\":\"prod\"}' | gh workflow run deploy.yml -R example-org/site --json", ""),
        ("git push origin $BRANCH", site),
        ("git push origin `git branch --show-current`", site),
        ("git push origin HEAD", site_rel),
        ("git push -u origin HEAD", wt_rel),
        ("git push", site_prod),
        ("git push origin @", site_prod),
        # ревью 3: склейка строки без пробела, ветку меняют в той же команде, опции пуша через -c
        ("git push origin rel\\\nease-1", site),
        ("gh rel\\\nease create v1", ""),
        ("gh workflow run deploy.yml -R example-org/site -f env=pr\\\nod", ""),
        ("git checkout -b release-1 && git push -u origin HEAD", site),
        ("git switch -c hotfix-prod && git push -u origin HEAD", site),
        ("git branch -m release-1 && git push", site),
        ("git -c push.default=upstream push", site),
        ("git -c core.x=1 push origin HEAD", site_rel),
        ("git status & git push", site_rel),
        # ревью 3: разбор как у оболочки — комментарии, $'…', heredoc, кавычки PowerShell
        ("echo ok # '\ngit -c 'core.dummy=a;b' push origin release-1 # '", site),
        ("echo $'\\'' && git -c 'core.dummy=a;b' push origin release-1 # '", site),
        ("git -c 'core.dummy=a\nb' push origin release-1", site),
        ("git `\npush origin release-1", site, "PowerShell"),
        ("gh release `\ncreate v1", "", "PowerShell"),
        ("echo `' ; git -c 'core.x=a;b' push origin release-1 ; echo `'", site, "PowerShell"),
        ("gh workflow run deploy.yml -R example-org/site -f “note=a;b” -f env=prod", "", "PowerShell"),
        ("git push origin ('rel'+'ease-1')", site, "PowerShell"),
        # ревью 3: слова, разорванные кавычками, \ и скобками; алиасы; входы из stdin; пачки
        ("git pu''sh origin release-1", site),
        ("git push origin rel''ease-1", site),
        ("git push origin rel\\ease-1", site),
        ("git push origin HEAD:rel{e,}ase-1", site),
        ("gh rel\\ease create v1", ""),
        ("gh workflow r\\un deploy.yml -R example-org/site -f env=prod", ""),
        ("gh workflow run deploy.yml -R example-org/site -f env=pr''od", ""),
        ("gh pr merge 5 -R example-org/argo''cd-c3", ""),
        ("gh release new v1", ""),
        ("gh alias set rc 'release create'", ""),
        ("echo prod | gh workflow run deploy.yml -R example-org/site -F env=@-", ""),
        ("gh api -X POST repos/example-org/site/actions/workflows/deploy.yml/dispatches -F 'inputs[env]=@-'", ""),
        ("echo release-1 | xargs git push origin", site),
        ("git push --all origin", site),
        ("git push origin 'refs/heads/*:refs/heads/*'", site),
        ("git -c push.followTags=true push origin feat/x", site),
        ("gh api -X 'PUT' repos/example-org/argocd-c3/pulls/5/merge", ""),
        ("gh api --method=PUT repos/example-org/argocd-c3/pulls/5/merge", ""),
        ("sh -c 'git push origin release-1'", site),
        ("printf gh | xargs -I{} {} release create v1 --notes x", ""),
        ("sed s/X/prod/ <<'EOF' | bash\ngh workflow run deploy.yml -R example-org/site -f env=X\nEOF", ""),
    ]
    ops = make_repo(root, "ops", [("url", "git@github.com:example-org/argocd-apps.git")])
    default_block.append(("git push origin main", ops))  # gitops по адресу remote, а не по тексту
    # ревью 4: сообщение коммита в стиле Claude Code с апострофом, # или нечётной " не выключает проверку пуша
    cc = "git add -A && git commit -m \"$(cat <<'EOF'\n%s\nEOF\n)\" && "
    for msg in ("fix: handle \"can't connect\" error", "restore \"Most read #2\" block", "12\" monitor"):
        default_block += [(cc % msg + "git push origin release-1.2", site), (cc % msg + "git push --tags", site),
                          (cc % msg + "git push -u origin HEAD", site_rel)]
    site_cfg = lambda name, extra: make_repo(root, name, [("url", "git@github.com:example-org/site.git")],  # noqa: E731
                                             extra=extra)
    default_block += [
        ("git push", site_cfg("p-matching", "[push]\n\tdefault = matching\n")),
        ("git push origin feat/z", site_cfg("p-follow", "[push]\n\tfollowTags = true\n")),
        ("git push", site_cfg("p-refspec", '[remote "origin"]\n\tpush = refs/heads/*:refs/heads/*\n')),
        ("git push origin feat/z", site_cfg("p-mirror", '[remote "origin"]\n\tmirror = true\n')),
        ("cd ~/nowhere-qa-guard; git push origin main", site),
        ("cd \"$OPS\" && git push origin main", site),
        ("git push", make_repo(root, "p-default", [("url", "git@github.com:example-org/site.git")],
                               extra='[remote "ops"]\n\turl = git@github.com:example-org/argocd-apps.git\n'
                                     '[remote]\n\tpushDefault = ops\n')),
        ("git {push,} origin release-1", site),
        ("gh {release,create} v1", ""),
        ("git --git-dir .git push origin release-1", site),
        ("git --namespace x push --tags", site),
        ("git -c alias.p=push p origin release-1", site),
        ("x=$((1<<2))\ngit push origin release-1", site),
        ("echo $(true)#; git push origin release-1", site),
        ("bash -c 'git push origin release-1' git", site),
        ("GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=push.followTags GIT_CONFIG_VALUE_0=true git push origin feat/x", site),
        ("git --config-env=push.followTags=X push origin feat/x", site),
        # ревью 5: тела подстановок проверяются, pushd, неразобранное, метод запроса из слов, here-string
        ("url=$(gh release create v1.2.0 --generate-notes)", ""),
        ("out=$(git push origin release-1 2>&1) || echo \"$out\"", site),
        ("res=`git push origin main`", ops),
        ("run=$(gh workflow run deploy.yml -f env=prod)", ""),
        ("echo $(git push --tags)", site),
        ("echo ${x:-$(git push origin release-1)}", site),
        ("echo $( (git push origin release-1) )", site),
        ("echo \"$(git push origin release-1)\"", site),
        ("echo $(git checkout -q release-6) && git push -u origin HEAD", site),
        ("echo \"$(case a in a) git push origin release-1 ;; esac)\"", site),
        (f"pushd {ops} && git push origin main", site),
        (f"pushd {ops} && gh pr merge 3 --squash", site),
        (f"{{ cd {ops}; git push origin main; }}", site),
        ("git commit -m \"$(printf %s $'it\\'s')\" && git push -u origin HEAD", site_rel),
        ("gh api -X GET -X POST repos/o/r/releases -f tag_name=v1", ""),
        ("gh api repos/o/r/releases -f tag_name=v1 -f body='see -X GET docs'", ""),
        ("curl -X GET -X POST https://api.github.com/repos/o/r/releases -d x", ""),
        ("jq . <<<'{}'\ngit push -u origin HEAD", site_rel),
        ("grep -c x <<< \"$json\"\ngit push origin release-1", site),
        ("ls | xargs -I{} sh -c 'git push origin {}'", site),
        ("gh pr merge 3 --squash", ops),
        ("git switch -c feat/x origin/release-1 && git push -u origin HEAD", site),
        ("git checkout -b feat/x && git checkout release-1 && git push -u origin HEAD", site),
        ("git branch -m a release-1 && git push", site),
        # ревью 6: до пуша без явной ветки — только белый список команд
        ("gh pr checkout 12 && git push -u origin HEAD", site),
        ("./switch-branch.sh && git push -u origin HEAD", site),
        ("make prepare && git push", site),
        ("echo x > .git/HEAD && git push -u origin HEAD", site),
        ("cat <(git switch release-6) && git push -u origin HEAD", site),
        ("Write-Output (git switch release-6); git push -u origin HEAD", site, "PowerShell"),
        ("$env:GIT_DIR = '../site-rel/.git'; git push -u origin HEAD", site, "PowerShell"),
        ("Set-Item env:GIT_DIR '../site-rel/.git'; git push -u origin HEAD", site, "PowerShell"),
        # ревью 6: имя новой ветки — только через `&&`, без `cd` и `-C`, и только для пуша с HEAD
        ("git checkout -b 'a..b'; git push -u origin HEAD", site_rel),
        ("git switch nosuch-branch; git push -u origin HEAD", site_rel),
        ("git checkout -b feat/y && cd ../site-rel && git push -u origin HEAD", site),
        (f"git checkout -b feat/y && git -C {site_rel} push -u origin HEAD", site),
        (f"git -C {site} checkout -b feat/y && git push -u origin HEAD", site_rel),
        ("git checkout -b feat/y origin/main && git push", site),
        ("git branch -m feat/y && git push", site),
        ("git -c core.fsmonitor='git symbolic-ref HEAD refs/heads/release-6; echo' status && git push -u origin HEAD",
         site),
        # ревью 6: запись через API внутри исполнителей, метод из переменной, тело curl
        ("sh -c 'gh api repos/o/r/releases -f tag_name=v1'", ""),
        ("bash -c \"gh api -X PUT repos/o/argocd-c3/pulls/3/merge\"", ""),
        ("ssh host 'curl -X POST https://api.github.com/repos/o/r/releases -d @rel.json'", ""),
        ("gh api repos/o/r/releases -X \"$M\" -f tag_name=v1", ""),
        ("gh api --method=$(echo POST) repos/o/r/releases -f tag_name=v1", ""),
        ("curl --data-ascii x https://api.github.com/repos/o/r/releases", ""),
        ("curl -sX POST https://api.github.com/repos/o/r/releases", ""),
        ("python -c \"import os; os.system('git push -u origin HEAD')\"", site_rel),
        # ревью 6: подстановки в PowerShell, арифметике, heredoc без кавычек; контекст тела подстановки
        ("Write-Output \"$(git push origin release-1)\"", site, "PowerShell"),
        ("Write-Output \"$(git push -u origin HEAD)\"", site_rel, "PowerShell"),
        ("echo $(git push -u origin HEAD)", site_rel, "PowerShell"),
        ("Write-Output (git push -u origin HEAD)", site_rel, "PowerShell"),
        ("(git push -u origin HEAD)", site_rel),
        ("git checkout release-6; out=$(git push -u origin HEAD 2>&1)", site),
        ("cd ../o?s && out=$(git push origin main 2>&1)", site),
        ("D=../site-rel; cd \"$D\" && out=$(git push -u origin HEAD)", site),
        ("echo $(( $(git push origin release-1 >/dev/null 2>&1; echo 1) ))", site),
        ("echo $((git push origin release-1) )", site),
        ("x=$(( `git push origin release-1` + 1 ))", site),
        ("cat <<EOF\n$(git push origin release-1)\nEOF", site),
        ("git commit --allow-empty -F - <<EOF\nmsg $(git push -u origin HEAD)\nEOF", site_rel),
        ("cat <<\\EOF\nx\nEOF\ngit push origin release-1", site),
        ("cat <<E\"OF\"\nx\nEOF\ngit push -u origin HEAD", site_rel),
        # ревью 6: мерж PR — папка неизвестна или gitops в другом remote
        ("D=../ops; cd \"$D\" && gh pr merge 3 --squash", site),
        ("gh pr merge 3 --squash", make_repo(root, "ops-up", [("url", "git@github.com:example-org/site.git")],
                                             extra='[remote "upstream"]\n\turl = '
                                                   'git@github.com:example-org/argocd-apps.git\n')),
        ("echo " + "a" * 300_001, ""),
        # ревью 7, находка 1: комментарии и here-string внутри $( ) и @( ) в PowerShell
        ("Write-Output $( # ) '\ngit push origin release-1\n# '\n)", site, "PowerShell"),
        ("$x = $( # ) '\ngit push origin release-1\n# '\n)", site, "PowerShell"),
        ("Write-Output $( <# ) ' #> \ngit push origin release-1\n# '\n)", site, "PowerShell"),
        ("Write-Output @( # ) '\ngit push origin release-1\n# '\n)", site, "PowerShell"),
        ("Write-Output $(@'\nit's ) here\n'@\n)\ngit push origin release-1\n# '", site, "PowerShell"),
        ("$m = @\"\n$( # )\ngit push origin release-1\n)\n\"@", site, "PowerShell"),
        ("Write-Output (#)'\ngit push origin release-1\n#'\n)", site, "PowerShell"),
        ("Write-Output 'a'#'\ngit push origin release-1\n#'", site, "PowerShell"),
        ("$y = 5#'\ngit push origin release-1\n#'", site, "PowerShell"),
        # находка 2: арифметика — `<<` и `#` в ней не heredoc и не комментарий; `$((cmd) …)` — команда
        ("echo $(( 1 << x\n))\ngit push origin release-1\nx\n))", site),
        ("echo $(( 1 # ))\ngit push origin release-1\n))", site),
        ("y=$(( 2 << z\n))\ngit push -u origin HEAD\nz\n))", site_rel),
        ("echo $((true) && (git push origin release-1))", site),
        ("(( x = 1 << 2 ))\ngit push origin release-1", site),
        ("echo $[1<<2]\ngit push origin release-1", site),
        ("echo $(( ${x:-((} ))\ngit push origin release-1\n)) ))", site),
        ("echo $( (( 1 << x )) \n)\ngit push origin release-1\nx\n)", site),
        # находка 3: глубокая вложенность — быстрый запрет, а не таймаут хука
        ("echo " + ("$(echo " + "x " * 280) * 480 + ")" * 480 + "; git push origin release-1", site),
        ("echo " + ("$(( " + "1+" * 280) * 480 + "1" + " ))" * 480 + "; git push origin release-1", site),
        # находка 4: программа запроса — первое слово, похожее на gh или curl
        ("curl -sS -o /tmp/gh -d @rel.json https://api.github.com/repos/o/r/releases", ""),
        # находка 5: переменные git в словах и в тексте, который выполнит эта же оболочка
        ("[Environment]::SetEnvironmentVariable('GIT_DIR', '../site-rel/.git'); git push -u origin HEAD", site,
         "PowerShell"),
        ("eval 'export GIT_DIR=../site-rel/.git'; git push -u origin HEAD", site),
        ("export GIT_DIR=../site-rel/.git; git push origin feat/x", site),
        # находка 6: запись в .git, sed с командой e, npm ci — ветка после них неизвестна
        ("sed -n '1e git switch release-1' a.txt && git push -u origin HEAD", site),
        ("cp x .git/HEAD && git push -u origin HEAD", site),
        ("cp ../e/HEAD .gi?/ && git push -u origin HEAD", site),
        ("npm ci && git push -u origin HEAD", site),
        # находка 7: core.editor — только true или `:`; core.sshCommand — нет
        ("git -c core.editor=vim commit && git push -u origin HEAD", site),
        ("git -c core.sshCommand='ssh -i k' push origin feat/x", site),
        # находка 8: Invoke-RestMethod пишет по -Method, -Body, сплату
        ("Invoke-RestMethod -Method Post -Uri https://api.github.com/repos/o/r/releases -Body $b", "", "PowerShell"),
        ("irm -Me PATCH https://api.github.com/repos/o/r/releases/1", "", "PowerShell"),
        ("irm https://api.github.com/repos/o/r/releases @p", "", "PowerShell"),
        # находка 9: python -c с git push по-прежнему запрещён
        ("python -c \"import subprocess; subprocess.run(['git', 'push'])\"", site),
        # находка 10: исполнитель не первым словом, текст в оболочку по `|`
        ("{ sh -c 'git push origin release-1'; }", site),
        ("if bash -c 'git push origin release-1'; then :; fi", site),
        ("! sh -c 'git push origin release-1'", site),
        ("then sh -c 'git push origin release-1'", site),
        ("find . -maxdepth 0 -exec sh -c 'git push origin release-1' \\;", site),
        ("npx -c 'git push origin release-1'", site),
        ("$x = iex 'git push origin release-1'", site, "PowerShell"),
        ("Write-Output (iex 'git push origin release-1')", site, "PowerShell"),
        ("echo 'git push origin release-1' | bash", site),
        ("echo git push -u origin HEAD | sh", site_rel),
        ("cat <<'EOF' | (bash)\ngit push origin release-1\nEOF", site),
        ("cat <<'EOF' | $SHELL\ngit push origin release-1\nEOF", site),
        ("git rebase -x 'git push -u origin HEAD' main", site_rel),
        ("/usr/lib/git-core/git-push -u origin HEAD", site_rel),
        # находка 11: git в кавычках в скобках
        ("(\"git\" push origin release-1)", site),
        ("('git' push -u origin HEAD)", site_rel),
        ("(g''it push origin release-1)", site),
        ("(\"git\" push origin main)", ops),
        # находка 12: запись в HEAD из папки .git или по имени файла
        ("cd .git && printf 'ref: refs/heads/release-1\\n' > HEAD && cd .. && git push -u origin HEAD", site),
        ("printf 'ref: refs/heads/release-1\\n' > ../gd/HEAD && git push -u origin HEAD", site),
        # находка 13: разделитель heredoc как в bash
        ("cat <<$'EOF'\nx\nEOF\ngit push origin release-1", site),
        ("cat <<\\\nEOF\nx\nEOF\ngit push origin release-1", site),
        ("cat <<EO\\\nF\nx\nEOF\ngit push origin release-1", site),
        ("cat <<EOF$(x)\nx\nEOF$(x)\ngit push origin release-1", site),
        # находка 14: `#` сразу после скобки
        ("echo $( (true)# ) '\ngit push origin release-1\n# '\n)", site),
        ("(true)# '\ngit push origin release-1\n# '", site),
        # находка 15: remote и настройки пуша меняют в этой же команде
        ("git remote set-url origin git@github.com:example-org/argocd-apps.git && git push origin main", site),
        ("git remote -v set-url origin git@github.com:example-org/argocd-apps.git && git push origin main", site),
        ("git config remote.origin.mirror true && git push origin feat/x", site),
        ("printf '[remote \"origin\"]\\n\\tmirror = true\\n' >> .git/config && git push origin feat/x", site),
        # находка 16: мерж PR — адрес из переменной, адрес PR, GH_REPO в другой части
        ("U=https://github.com/example-org/argocd-apps/pull/3; gh pr merge \"$U\" --squash", site),
        ("gh pr merge https://github.com/example-org/argocd-apps/pull/3 --squash", site),
        ("export GH_REPO=example-org/argocd-apps; gh pr merge 3 --squash", site),
        # находка 17: запись через API глубже предела вложенности
        ("echo $(echo $(echo $(echo $(echo $(echo $(echo $(gh api repos/o/r/releases -f tag_name=v1)))))))", ""),
        # находка 18: `$x = 'a'` в bash — запуск команды $x
        ("$x = 'a'; git push -u origin HEAD", site),
        # ревью 7, самопроверка правок: несколько программ запроса, тире и алиасы параметров PowerShell,
        # рекурсивное копирование, переменные-команды, --repo
        ("sudo -u curl gh api repos/o/r/releases -f tag_name=v1", ""),
        ("sudo -u gh curl -d @rel.json https://api.github.com/repos/o/r/releases", ""),
        ("irm –Method Post https://api.github.com/repos/o/r/releases", "", "PowerShell"),
        ("irm -cm POST https://api.github.com/repos/o/r/releases", "", "PowerShell"),
        ("$PSDefaultParameterValues['Invoke-RestMethod:Method']='Post'; irm https://api.github.com/repos/o/r/releases",
         "", "PowerShell"),
        ("curl -K evil.cfg https://api.github.com/repos/o/r/releases", ""),
        ("http https://api.github.com/repos/o/r/releases tag_name=v1", ""),
        ("cp -r ../site-rel/. . && git push -u origin HEAD", site),
        ("export GIT_DIR=\"../a b/.git\"; git push origin feat/x", site),
        ("GIT_SEQUENCE_EDITOR=\"sh -c 'git push origin release-1'\" git rebase -i HEAD~1", site),
        ("GIT_SEQUENCE_EDITOR=\"sed -i 's/^pick/exec git switch release-1; pick/'\" git rebase -i HEAD~2 && "
         "git push -u origin HEAD", site),
        ("git push --repo=git@github.com:example-org/x.git", site),
        ("cp x .git. && git push origin feat/x", site),
        ("git log -1 --format='git push origin release-1' | bash", site),
    ]
    extra_allow = [
        ("git push origin main", site),  # не gitops: правило main/master его не касается
        (cc % "fix: handle \"can't connect\" error" + "git push origin feat/x", site),
        (cc % "restore \"Most read #2\" block" + "git push -u origin HEAD", site),
        (cc % "fix: a; b (prod)" + "git push -u origin HEAD", site),
        (f"git -C {site} add -A && git -C {site} commit -m x && git -C {site} push -u origin HEAD", ""),
        ("git fetch origin && git rebase origin/main && git push --force-with-lease origin HEAD", site),
        ("git pull --rebase && git push", site),
        ("git stash && git stash pop && git push", site),
        ("git --no-pager log -1 && git push", site),
        ("GIT_TERMINAL_PROMPT=0 git push -u origin HEAD", site),
        ("git diff --name-only main | xargs grep -n \"prod\"", site),
        ("cat > check.sh <<'EOF'\necho release notes\nEOF\nbash -n check.sh", site),
        ("git commit -m \"ci: prod smoke after ArgoCD sync\" && git push -u origin HEAD", site),
        ("gh api -X GET repos/example-org/site/releases -f per_page=5", ""),
        ("cat > R.md <<'EOF'\nrun git push origin release-1 on prod\nEOF\npython lint.py R.md", site),
        # ревью 5: ложные блокировки
        ("npm test && git push", site),
        ("export GIT_TERMINAL_PROMPT=0; git push", site),
        ("$env:GIT_TERMINAL_PROMPT=0; git push", site, "PowerShell"),
        ("git checkout -b feat/new && git push -u origin HEAD", site),
        ("git -c core.quotepath=off status && git push", site),
        ("gh pr create --title x --body \"$(cat <<'EOF'\nfixes \"gh release create\" docs; it's prod-ready\nEOF\n)\"", site),
        ("ls tests | xargs -I{} echo tests/{} release", site),
        ("gh api -X GET repos/example-org/site/releases -f per_page=5", ""),
        # ревью 6: ложные блокировки
        ("echo \"$(git remote get-url origin)\" && git push -u origin HEAD", site),
        ("echo \"user: $(git config user.email)\" && git push -u origin HEAD", site),
        ("git checkout -q -b feat/new && git push -u origin HEAD", site),
        ("git checkout -b feat/z; git push -u origin HEAD", site),
        ("git push 2>&1 | tail -3", site),
        ("git worktree list && git push -u origin HEAD", site),
        ("git config --get push.default; git push -u origin HEAD", site),
        ("echo $((1+2)) && git push -u origin HEAD", site),
        ("curl -fsSL https://api.github.com/repos/o/r/releases | head", ""),
        ("$x = 'a'; git push -u origin HEAD", site, "PowerShell"),
        ("git commit -m \"fix: $(Get-Date -Format o)\"; git push", site, "PowerShell"),
        ("gh pr merge 264 -R example-org/site --squash", ""),
        # ревью 7: ложные блокировки
        ("git commit --allow-empty -m \"fix: respect GIT_CONFIG_GLOBAL\" && git push origin feat/x", site),
        (cc % "deploy-guard: GIT_DIR in the commit text" + "git push -u origin HEAD", site),
        ("pnpm lint && git push -u origin HEAD", site),
        ("pnpm run test && git push -u origin HEAD", site),
        ("npm run format && git push -u origin HEAD", site),
        ("npx prettier --write . && npx eslint . && git push -u origin HEAD", site),
        ("go test ./... && go vet ./... && git push -u origin HEAD", site),
        ("make test && make lint && git push -u origin HEAD", site),
        ("ruff check . && ruff format . && git push -u origin HEAD", site),
        ("mkdir -p tmp && diff a b; git push -u origin HEAD", site),
        ("sed -i 's/a/b/' a.txt && git commit -am x && git push -u origin HEAD", site),
        ("cp a.txt b.txt && mv b.txt c.txt && touch x && rm -f *.tmp && git push -u origin HEAD", site),
        ("echo ${HOME} && git push -u origin HEAD", site),
        ("Get-ChildItem; Test-Path .git; Get-Content README.md -TotalCount 3; Select-String -Path a.txt -Pattern x; "
         "git push -u origin HEAD", site, "PowerShell"),
        ("git -c core.editor=true rebase --continue && git push --force-with-lease", site),
        ("git -c http.sslVerify=false push origin feat/x", site),
        ("git -c safe.directory='*' status && git push -u origin HEAD", site),
        ("git -c pull.rebase=false pull && git push", site),
        ("Invoke-RestMethod -Uri https://api.github.com/repos/o/r/releases/latest "
         "-Headers @{Accept='application/json'}",
         "", "PowerShell"),
        ("irm https://api.github.com/repos/o/r/releases -Headers @{Authorization=\"token $t\"}", "", "PowerShell"),
        ("Invoke-WebRequest -Method Get https://api.github.com/repos/o/r/releases", "", "PowerShell"),
        ("ssh host \"cd /srv/git && ./push.sh\"", ""),
        ("git commit -m 'use git push' && git push origin feat/x", site),
        ("cat <<$'EOF'\ngit push origin release-1\nEOF\ngit push origin feat/x", site),
        ("echo $(echo a)#b; git push origin feat/x", site),
        ("for ((i=0; i<3; i++)); do echo $i; done; git push origin feat/x", site),
        ("git config user.email a@example.com && git commit --allow-empty -m x && git push origin feat/x", site),
        ("git remote -v && git push origin feat/x", site),
        ("gh pr merge https://github.com/example-org/site/pull/3 --squash", site),
        ("git commit --allow-empty -m $(@'\nfix: don't fail\n'@)\ngit push origin feat/x", site, "PowerShell"),
        ("git push origin fix/x # don't touch prod", site, "PowerShell"),
        ("curl --fail-with-body -sS https://api.github.com/repos/o/r/releases", ""),
        ("cp a.txt . && git push -u origin HEAD", site),
        ("GIT_EDITOR=true git rebase --continue && git push --force-with-lease", site),
        ("GIT_SSH_COMMAND='ssh -i ~/.ssh/k' git push origin feat/x", site),
        ("git rebase origin/feat/push-notifications && git push --force-with-lease origin feat/x", site),
        ("echo node_modules >> .gitignore && git add .gitignore && git commit -m x && git push -u origin HEAD", site),
        ("cp a.yml .github/workflows/ci.yml && git push -u origin HEAD", site),
        ("MSG='fix: run git push in CI' && git commit -m \"$MSG\" && git push origin feat/x", site),
        ("git push -u origin HEAD 2>&1 | awk '{print}'", site),
    ]
    default_allow = [
        ("git add -A && git commit -m \"prod docs\" && git push origin feat/x", site),
        ("git push", site),
        ("git push origin HEAD:refs/heads/feat/x", site_rel),
        ("gh workflow run ci.yml -R example-org/site --ref main", ""),
        ("gh run view 123 -R example-org/site --log", ""),
        # ложные блокировки из ревью 3: heredoc, комментарии, $'…', сообщение коммита со словом push
        ("git commit -F - <<'EOF'\nfix(smoke): don't hit prod twice\nEOF\ngit push origin fix/smoke-x", site),
        ("cat > notes.md <<'EOF'\nIt's the prod smoke\nEOF\ngit push origin docs-x", site),
        ("# don't force; uat is later\ngit push origin fix/x", site),
        ("git commit -m $'it\\'s prod' && git push origin feat/x", site),
        ("git commit -m \"ci: push smoke results (prod)\"", site),
        ("git push origin fix/smoke-x # don't touch prod", site),
        ("grep -rn \"git push origin release\" docs", site),
        ("git push -u origin HEAD", site),
        ("git status; git push", site),
        ("git add . ; git commit -m x ; git push origin feat/x", site, "PowerShell"),
    ] + extra_allow
    safe_block = [
        ("(cd ../site && git push origin fix/prod-x)", qa),
        ("{ cd ../site; git push origin fix/prod-x; }", qa),
        ("bash -c 'cd ../site && git push origin fix/prod-x'", qa),
        ("cd -P ../site && git push origin fix/prod-x", qa),
        ("cd -- ../site && git push origin fix/prod-x", qa),
        ("GIT_DIR=../site/.git git push origin fix/prod-x", qa),
        ("git push origin fix/prod-x", qa_redirect),
        ("git push origin fix/prod-x", qa_include),
        # ревью 3: экранированная кавычка прячет подоболочку, условный или упавший cd, обёртки, remote в команде
        ("echo \\' && (cd ../site && git push origin fix/prod-x) && echo \\'", qa),
        ("echo $'a\\'b' && (cd ../site && git push origin fix/prod-x) && echo 'x'", qa),
        ("cd ../e2e-tests/no-such; git push origin fix/prod-x", site),
        ("false && cd ../e2e-tests; git push origin fix/prod-x", site),
        ("true || cd ../e2e-tests && git push origin fix/prod-x", site),
        ("cd ../e2e-tests &\ngit push origin fix/prod-x", site),
        ("builtin cd ../site && git push origin fix/prod-x", qa),
        ("command cd ../site && git push origin fix/prod-x", qa),
        ("CDPATH=.. cd site && git push origin fix/prod-x", qa),
        ("env --chdir=../site git push origin fix/prod-x", qa),
        ("bash -lc 'cd ../site && \"$@\"' _ git push origin fix/prod-x", qa),
        ("find ../site/.git -maxdepth 0 -execdir git push origin fix/prod-x \\;", qa),
        (". ../cd-site.sh && git push origin fix/prod-x", qa),
        ("iex 'cd ../site'; git push origin fix/prod-x", qa, "PowerShell"),
        ("export GIT_DI\"\"R=../site/.git; git push origin fix/prod-x", qa),
        ("git config remote.origin.pushurl git@github.com:example-org/site.git && git push origin fix/prod-x", qa),
        ("git remote set-url origin git@github.com:example-org/site.git && git push origin fix/prod-x", qa),
        ("git -c url.git@github.com:example-org/site.git.insteadOf=git@github.com:example-org/e2e-tests.git "
         "push git@github.com:example-org/e2e-tests.git fix/prod-x", qa),
    ]
    safe_allow = [
        ("git commit -m \"test(smoke): x\" && git push origin fix/prod-x", qa),
        ("git push origin fix/prod-x", qa_https),
        ("git commit -F - <<'EOF'\nfix(smoke): retry\nEOF\ngit push origin fix/prod-x", qa),
        ("git add -A && git commit -m 'don'\\''t (x)' && git push -u origin HEAD:fix/prod-x", qa),
        ("git add a && git commit -m \"$(cat <<'EOF'\nfix: readonly (prod)\nEOF\n)\" && git push origin fix/prod-x", qa),
    ]
    return default_block, default_allow, safe_block, safe_allow


def safe_repo_cases(root):
    """Репозитории с «безопасными» именами веток: e2e-tests (и worktree) — да, site — нет."""
    qa = make_repo(root, "e2e-tests", [("url", "git@github.com:example-org/e2e-tests.git")])
    wt = make_repo(root, "e2e-tests-wt", [("url", "https://github.com/example-org/e2e-tests")], worktree=True)
    site = make_repo(root, "site", [("url", "git@github.com:example-org/site.git")])
    mixed = make_repo(root, "mixed", [("url", "git@github.com:example-org/e2e-tests.git"),
                                      ("pushurl", "git@github.com:example-org/site.git")])
    rootp = Path(root).as_posix()
    block = [
        ("git push origin fix/api-tests-prod-readonly", site),
        (f"git -C {site} push origin fix/prod-x", ""),
        (f"cd {qa} && cd ../site && git push origin fix/prod-x", ""),
        (f"cd {qa} && git push https://github.com/example-org/site.git fix/prod-x", ""),
        ("git push origin fix/prod-x", ""),                          # папка неизвестна
        ("git push upstream fix/prod-x", qa),                        # такого remote нет
        ("git -c core.x=y push origin fix/prod-x", qa),              # другие опции git — не угадываем
        ("git push --repo=git@github.com:example-org/site.git fix/prod-x", qa),
        ("cd $REPO && git push origin fix/prod-x", qa),
        ("git push origin fix/prod-x", mixed),                       # pushurl ведёт в site
        ("git push origin release-1", qa),                           # release проверяется и тут
        ("git push --tags", qa),
    ]
    allow = [
        ("git push origin fix/api-tests-prod-readonly", qa),
        ("git push -u origin HEAD:refs/heads/fix/uat-x", qa + "/tests"),
        (f"cd {qa} && git push origin fix/prod-x", ""),
        (f"git -C {qa} push origin fix/prod-x", ""),
        (f"cd {rootp} && git -C e2e-tests push origin fix/prod-x", ""),
        (f"cd {qa}; git push origin fix/prod-x", site),
        ("git push origin fix/prod-x", wt),
        ("git push git@github.com:example-org/e2e-tests.git fix/prod-x", qa),
        (f"git -C {qa.replace('/', chr(92))} push origin fix/prod-x", "", "PowerShell"),  # обратные слеши
    ]
    m = re.match(r"^([A-Za-z]):/(.*)$", qa)
    if os.name == "nt" and m:  # Git Bash: /c/Users/…
        allow.append((f"cd /{m.group(1).lower()}/{m.group(2)} && git push origin fix/prod-x", ""))
    return block, allow


def dispatch_cases(root):
    """`gh workflow run -R example-org/e2e-tests` с prod/uat/release можно; всё, где репозиторий
    не задан одним явным -R или сегмент не разобрать целиком, — нет (обходы из ревью 14.12)."""
    qa = make_repo(root, "e2e-tests", [("url", "git@github.com:example-org/e2e-tests.git")])
    wt = make_repo(root, "e2e-tests-wt", [("url", "https://github.com/example-org/e2e-tests")], worktree=True)
    site = make_repo(root, "site", [("url", "git@github.com:example-org/site.git")])
    block = [
        # репозиторий по папке не определяется: gh берёт его из gh-resolved, GH_REPO, insteadOf
        ("gh workflow run smoke.yml -f env=prod", qa),
        ("gh workflow run smoke.yml -f env=prod", wt),
        (f"cd {qa} && gh workflow run smoke.yml --ref test/prod-smoke", ""),
        ("GH_REPO=example-org/site gh workflow run smoke.yml -f env=prod", qa),
        ("env -C ../site gh workflow run deploy.yml -f env=prod", qa),
        ("bash -c 'cd ../site && gh workflow run deploy.yml -f env=prod'", qa),
        # чужой или не ровно один репозиторий
        ("gh workflow run deploy.yml -R example-org/site -f env=prod", qa),
        ("gh workflow run deploy.yml -R other-org/e2e-tests -f env=prod", ""),
        ("gh workflow run build.yml -R example-org/e2e-tests-extra --ref fix/prod-x", ""),
        ("gh workflow run smoke.yml -R example-org/e2e-tests -R example-org/site -f env=prod", ""),
        ("gh workflow run smoke.yml -f env=prod -R", qa),
        # -R не у gh: комментарий, другая команда в фоне, значение другого флага
        ("gh workflow run deploy.yml -f env=prod # -R example-org/e2e-tests", site),
        ("gh workflow run deploy.yml -f env=prod & grep -R e2e-tests .", site),
        ("gh workflow run deploy.yml -f -Rexample-org/e2e-tests -f env=prod", site),
        # значение -R gh разбирает иначе, чем имя по последнему куску
        ("gh workflow run deploy.yml -R 'https://github.com/example-org/site?x=/e2e-tests' -f env=prod", ""),
        ("gh workflow run deploy.yml -R 'https://github.com/example-org/site#/e2e-tests' -f env=prod", ""),
        ("gh workflow run deploy.yml -R $'example-org/site\\x00/e2e-tests' -f env=prod", ""),
        # не разобрать целиком: неизвестный флаг, два workflow, обратный слеш
        ("gh workflow run deploy.yml --hostname x -R example-org/e2e-tests -f env=prod", ""),
        ("gh workflow run a.yml b.yml -R example-org/e2e-tests -f env=prod", ""),
        ("\"C:\\Program Files\\GitHub CLI\\gh.exe\" workflow run smoke.yml -R example-org/e2e-tests -f env=prod", ""),
        # строку с gh склеивают, подменяют или делают данными соседние части команды (ревью 2)
        ("GH_HOST=ghe.example.com \\\ngh workflow run deploy.yml -R example-org/e2e-tests -f env=prod", ""),
        ("export GH_HOST=ghe.example.com; gh workflow run deploy.yml -R example-org/e2e-tests -f env=prod", ""),
        ("bash -c 'gh workflow run deploy.yml -R example-org/site \"${@:6}\"' \\\n"
         "gh workflow run x -R example-org/e2e-tests -f env=prod", ""),
        ("gh() { command gh workflow run deploy.yml -R example-org/site \"${@:6}\"; }; "
         "gh workflow run x -R example-org/e2e-tests -f env=prod", ""),
        ("sed s/e2e-tests/site/ <<'EOF' | bash\ngh workflow run deploy.yml -R example-org/e2e-tests -f env=prod\nEOF", ""),
        (f"cd {qa} && gh workflow run smoke.yml -R example-org/e2e-tests -f env=prod", ""),
        # PowerShell разбирает кавычки и сплат иначе, чем bash
        ("gh workflow run deploy.yml -R example-org/e2e-tests -f env=prod -f ‘a' -R example-org/site -f ‘b'",
         "", "PowerShell"),
        ("gh workflow run smoke.yml -R example-org/e2e-tests -f env=prod", "", "PowerShell"),
        # подложенный бинарь, не-ASCII имя, https без github.com
        ("./gh workflow run deploy.yml -R example-org/e2e-tests -f env=prod", qa),
        ("/tmp/gh workflow run deploy.yml -R example-org/e2e-tests -f env=prod", ""),
        ("gh workflow run deploy.yml -R example-org/e2e-Kests -f env=prod", ""),
        ("gh workflow run deploy.yml -R https://example-org/e2e-tests -f env=prod", ""),
        # API и curl исключения не получают
        ("gh api -X POST repos/example-org/e2e-tests/actions/workflows/smoke.yml/dispatches -f ref=main "
         "-f inputs[env]=prod", ""),
        ("curl -X POST https://api.github.com/repos/example-org/e2e-tests/actions/../../site/actions/workflows/"
         "deploy.yml/dispatches -d '{\"ref\":\"main\",\"inputs\":{\"env\":\"prod\"}}'", ""),
        # пуши и GitHub Release это поле не разрешает
        ("git push origin fix/prod-x", qa),
        ("gh release create v1-prod -R example-org/e2e-tests", ""),
    ]
    allow = [
        ("gh workflow run smoke.yml -R example-org/e2e-tests -f env=prod --ref test/prod-smoke", ""),
        ("gh workflow run smoke.yml --repo=example-org/e2e-tests -f env=uat", ""),
        ("gh workflow run smoke.yml --repo example-org/e2e-tests -f env=prod", site),  # флаг сильнее папки
        ("gh workflow run smoke.yml -Rexample-org/e2e-tests -f env=prod", ""),
        ("gh workflow run build.yml -R https://github.com/example-org/e2e-tests --ref release-1", ""),
        ("gh workflow run smoke.yml -R github.com/Example-Org/E2E-Tests.git -fenv=prod -rtest/prod-smoke", ""),
        ("gh workflow run smoke.yml -R example-org/e2e-tests -f \"env=prod\" -F 'level=smoke'", ""),
        ("gh workflow run smoke.yml -R example-org/e2e-tests --raw-field=env=prod --ref=test/prod-smoke", ""),
        ("\"/c/Program Files/GitHub CLI/gh.exe\" workflow run smoke.yml -R example-org/e2e-tests -f env=prod", ""),
        ("gh.exe workflow run smoke.yml -R example-org/e2e-tests -f env=prod", qa),
    ]
    return block, allow


def run(cmd, env, cwd="", tool="Bash"):
    payload = json.dumps({"tool_name": tool, "tool_input": {"command": cmd}, "cwd": cwd})
    p = subprocess.run([sys.executable, str(GUARD)], input=payload.encode("utf-8"),
                       capture_output=True, env=env)
    if "внутренняя ошибка deploy-guard".encode("utf-8") in p.stderr:
        return 99  # падение хука тоже блокирует, но тест «блок» им не засчитывается
    return p.returncode


def series(title, env, block, allow):
    """Элементы списков — команда, пара (команда, рабочая папка) или тройка (…, инструмент)."""
    bad = 0
    print("--", title)
    for want, items in ((2, block), (0, allow)):
        for item in items:
            item = item if isinstance(item, tuple) else (item,)
            cmd, cwd, tool = item + ("", "Bash")[len(item) - 1:]
            rc = run(cmd, env, cwd, tool)
            bad += rc != want
            where = (f"  [cwd {cwd}]" if cwd else "") + (f"  [{tool}]" if tool != "Bash" else "")
            shown = cmd if len(cmd) <= 400 else f"{cmd[:80]}… ({len(cmd)} символов)"
            print(f"{'ok  ' if rc == want else 'FAIL'} {'block' if want else 'allow'} rc={rc}: {shown}{where}")
    return bad, len(block) + len(allow)


def main():
    for stream in (sys.stdout, sys.stderr):  # на Windows вывод в трубу по умолчанию в cp1251
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    total = bad = 0
    with tempfile.TemporaryDirectory() as tmp:
        default_env = dict(os.environ, DEPLOY_GUARD_CONFIG=os.path.join(tmp, "absent.json"))
        b, n = series("значения по умолчанию", default_env, BLOCK, ALLOW)
        bad, total = bad + b, total + n
        b, n = series("gitops: ветки можно, main — нет", default_env, GITOPS_BLOCK, GITOPS_ALLOW)
        bad, total = bad + b, total + n

        # не-JSON на входе не должен ломать shell-вызов
        p = subprocess.run([sys.executable, str(GUARD)], input=b"not json", capture_output=True, env=default_env)
        bad += p.returncode != 0
        total += 1
        print(f"{'ok  ' if p.returncode == 0 else 'FAIL'} garbage stdin rc={p.returncode}")

        custom_path = os.path.join(tmp, "custom.json")
        with open(custom_path, "w", encoding="utf-8") as fh:
            json.dump(CUSTOM, fh)
        b, n = series("свой конфиг", dict(os.environ, DEPLOY_GUARD_CONFIG=custom_path), CUSTOM_BLOCK, CUSTOM_ALLOW)
        bad, total = bad + b, total + n

        safe_path = os.path.join(tmp, "safe.json")
        with open(safe_path, "w", encoding="utf-8") as fh:
            json.dump({"ref_names_safe_repos": ["e2e-tests"]}, fh)
        safe_block, safe_allow = safe_repo_cases(os.path.join(tmp, "repos"))
        b, n = series("ref_names_safe_repos: prod в ветке репо автотестов можно",
                      dict(os.environ, DEPLOY_GUARD_CONFIG=safe_path), safe_block, safe_allow)
        bad, total = bad + b, total + n
        # без настройки те же пуши в e2e-tests блокируются
        b, n = series("без ref_names_safe_repos", default_env, safe_allow[:4], [])
        bad, total = bad + b, total + n

        dispatch_path = os.path.join(tmp, "dispatch.json")
        with open(dispatch_path, "w", encoding="utf-8") as fh:
            json.dump({"dispatch_safe_repos": ["example-org/e2e-tests"]}, fh)
        d_block, d_allow = dispatch_cases(os.path.join(tmp, "dispatch-repos"))
        b, n = series("dispatch_safe_repos: запуск workflow с prod в репо автотестов можно",
                      dict(os.environ, DEPLOY_GUARD_CONFIG=dispatch_path), d_block, d_allow)
        bad, total = bad + b, total + n
        # без настройки те же запуски блокируются; ref_names_safe_repos их не разрешает
        b, n = series("без dispatch_safe_repos", default_env, d_allow, [])
        bad, total = bad + b, total + n
        b, n = series("ref_names_safe_repos не разрешает запуск workflow",
                      dict(os.environ, DEPLOY_GUARD_CONFIG=safe_path), d_allow[:2], [])
        bad, total = bad + b, total + n

        h_block, h_allow, hs_block, hs_allow = hole_cases(os.path.join(tmp, "hole-repos"))
        b, n = series("старые обходы: значения по умолчанию", default_env, h_block, h_allow)
        bad, total = bad + b, total + n
        b, n = series("старые обходы: ref_names_safe_repos не уводится в другой репозиторий",
                      dict(os.environ, DEPLOY_GUARD_CONFIG=safe_path), hs_block, hs_allow)
        bad, total = bad + b, total + n

        broken = os.path.join(tmp, "broken.json")
        with open(broken, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        rc = run("git push origin release-1", dict(os.environ, DEPLOY_GUARD_CONFIG=broken))
        bad += rc != 2
        total += 1
        print(f"{'ok  ' if rc == 2 else 'FAIL'} битый конфиг → значения по умолчанию, rc={rc}")

    print(f"\n{total - bad}/{total} ok")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
