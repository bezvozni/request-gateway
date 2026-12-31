# request-gateway: context for any agent

<!-- carousel-core-rules v2026-12-09i источник: bezvozni/agentic-carousel protocols/CORE_RULES.md -->
## Правила карусели для всех агентов (v2026-12-09i)

Для всех агентов (Codex, Claude Code и других) во всех репозиториях.

**Начало работы.**
- Прочитать этот блок до любой правки. Если в репозитории его нет, прочитать `protocols/CORE_RULES.md` в `bezvozni/agentic-carousel`.
- Координатор, запуская другую сессию или поток, пишет первой строкой брифа: «Сначала прочитай AGENTS.md репозитория и следуй блоку carousel-core-rules».
- Правила обновляются в `main`, а сессия читает копию из своей ветки. Поэтому в начале задачи, после сжатия контекста и перед открытием PR сверить версию: `git fetch origin main`, затем `git show origin/main:AGENTS.md | grep -m1 carousel-core-rules`. Если в `main` версия новее — смержить `origin/main` в свою ветку, перечитать блок и работать по нему. CI отклоняет PR, чья строка версии старше блока в `main`.

**Минимум вопросов.**
- Всё обратимое агент решает сам, без вопросов и карточек: слияние своего PR при зелёном CI, правки кода и документов, выбор между вариантами, порядок работ, issue и ветки. После этого пишет Ars одной строкой, что сделал и как откатить (например, «слил PR #12; откат — revert PR»).
- Ars спрашивают только о необратимом или опасном: остановка или переключение прода, удаление данных и копий, переписывание истории (force-push, reset опубликованной ветки), расходы (кроме явно разрешённых), публикация наружу, шаги, где защита ПК требует текста Ars.
- Такой вопрос — одна фраза с готовым ответом для копирования («да, переключай»). Несколько вопросов собираются в одно сообщение; на что Ars уже ответил, повторно не переспрашивать.
- Остальные правила этого блока, где сказано «спросить Ars» или «с согласия Ars», читаются через этот раздел: спрашивать нужно, только если шаг попадает во второй пункт.

**Откат своих ошибок.**
- Понял задачу не так или ошибся — агент сам возвращает всё в прежний вид, не дожидаясь просьбы: откатывает свои правки (revert коммита или PR, а не переписывание истории), убирает созданные им ветки, worktree, временные файлы, процессы, задачи планировщика, файлы и настройки вне репозитория; лишние issue и PR закрывает со ссылкой на причину.
- Чтобы откат был возможен, перед изменением вне репозитория (настройка, файл на ПК, внешний сервис) агент сохраняет прежнее состояние: копию файла, старое значение, команду возврата.
- Убирает только то, что сделала эта сессия. Чужое и данные, которые могли измениться после него, не трогает.
- Ошибку не прятать: в issue или PR одной-двумя строками — что пошло не так, что откачено, что осталось. Ars — одной строкой, как в «Минимуме вопросов».
- Откат обратимого — без вопросов. Если сам откат необратим или опасен (удаление данных, force-push опубликованной ветки, прод), это вопрос Ars.

**Сначала готовый инструмент.**
- Прежде чем писать свою страницу, просмотрщик, сервис или прослойку, проверить, нет ли готового инструмента, который это уже делает: например, Grafana для графиков и логов, Datasette для SQLite или штатный интерфейс самой системы. Начинать с уже установленного.
- Если готовый инструмент подходит, прямо сказать об этом до начала работы и рекомендовать его, даже когда Ars попросил сделать своё. Свой код писать, только когда готового нет или он явно не подходит, и назвать причину.
- Прежде чем обещать возможность инструмента, проверить, что она есть в установленной версии и конфигурации: пробным запуском, документацией этой версии или проверкой. По памяти не обещать.
- Правило не расширяет разрешения: скачивание и установка нового инструмента по-прежнему требуют согласия Ars.

**Чужая работа — через Ars.**
- Пока харнессы не дают одному чату позвать другой, агент не берётся сам за работу в зоне другого чата или проекта: правку, проверку, разбор чужого кода. Признак: вопрос касается кода, данных или решений, у которых есть свой владелец (другой проект, репозиторий или модуль со своим чатом).
- Вместо этого агент в том же ответе даёт Ars готовый промпт для ответственного чата, одним блоком для копирования: кому (чат или проект), контекст в две-три строки со ссылками (issue, файлы, коммит), что сделать или проверить и что вернуть. Сам делает только свою часть, например описывает контракт своего модуля для этой проверки.
- Если ответственного нет или агент его не знает, спрашивает Ars, брать ли работу самому.
- Записать задачу в issue по-прежнему нужно сразу; правило меняет только то, кто её делает.

**GitHub Flow: кто и чем пишет на GitHub.**
- Все агенты работают по GitHub Flow: короткая ветка от `main` → PR → ревью → слияние в `main`.
- Чем пушить, открывать PR и писать комментарии, зависит только от того, где работает агент:

| Где работает агент | Чем пишет на GitHub |
|---|---|
| Облако: Claude на claude.ai/code и в тредах проектов | GitHub App Claude. Токен Ars в облако не передаётся. |
| ПК: любой агент, в том числе Claude Code локально, Codex, Antigravity, Grok, Gemini CLI, DeepSeek, Cursor | Наш бот `D:/coding-agents/tools/github-bot/github_bot.py`: автор — ветки, PR, комментарии; проверяющий — одобрение и слияние. Родные интеграции харнессов на ПК для записи не используются. |
| ПК, шаг, которого бот не умеет (создать issue, изменить настройку репозитория) | Вход Ars через `gh`, только с его явного разрешения на этот шаг; агент пишет об этом в PR. |

- Так на GitHub видно, что сделал агент, а что Ars. Правило одно для всех репозиториев; личная просьба Ars в конкретном чате важнее, если он назвал другой способ.
- Если нужный способ не работает (приложение или бот не установлены на репозиторий, 404), сообщить Ars и остановиться, а не переходить молча на другой способ.

**Одна правка — одно issue, одна ветка и один PR.**
- Не коммитить прямо в `main`/`master`. Каждую самостоятельную правку начинать новой веткой от свежего `origin/main`.
- Исправления по ревью — в той же ветке. Несвязанная правка — новая ветка и новый PR.
- На каждую правку своё issue в её репозитории: найти подходящее или создать до начала работы. PR закрывает его (`Closes #<issue>`). Обратимую правку при зелёном CI автор сливает сам (раздел «Минимум вопросов»); «да» Ars нужно, только если слияние необратимо или опасно, например само переключает прод. Автослияние GitHub (auto-merge) не включать.
- Исследование и ревью без правки файлов ветки не требуют.
- PR открывается как draft. В описании PR строка `Правила: carousel-core-rules v2026-12-09i` — по какой версии работал агент.
- Ревью делает отдельная свежая сессия, не автор. Ревьюер проверяет и то, что PR содержит одну правку. Обратимая правка ревью не ждёт: если ревьюер нашёл ошибку после слияния, её исправляют новым PR или revert.
- Если правило соблюсти нельзя (например, имя ветки задаёт платформа), написать в описании PR раздел `## Отклонения`: какое правило и почему. Молча не отступать. Проверка `Agent rules` в CI смотрит имя ветки, draft, `Closes #` и что строка версии не старше блока в `main`.

**Решения и тесты.**
- Значимое решение (дорого менять; следующий агент может нарушить, не зная причины) записывается ADR: `docs/adr/NNNN-<суть>.md` по шаблону `docs/adr/0000-template.md` и строка в `docs/adr/README.md`. Принятый ADR не переписывают: новое решение — новый ADR, старый получает `Superseded by`.
- В ADR раздел `## Verification`: пути в backticks к тестам или проверкам, которые падают при нарушении решения. Без проверки ADR остаётся `Proposed`.
- Изменение поведения идёт с тестом в том же PR. Тесты работают без сети и секретов, CI гоняет их на каждом PR. Проверка `ADR` в CI смотрит реестр и что файлы из `Verification` существуют.
- Если в репозитории уже есть свой журнал решений, вести его и не заводить второй; шаблон ADR — только там, где журнала нет.

**Стиль кода.**
- Форматтер и линтер выбирает репозиторий и закрепляет их версии и настройки в своих файлах (`pyproject.toml` и `requirements-dev.txt`, `package.json`, `.editorconfig`). Агент запускает их, а не форматирует вручную и не спорит со стилем. Свои скрипты форматирования не писать: Python — Black (строка 100) и Ruff, JS/TS — Prettier и ESLint, Go и Rust — `gofmt` и `rustfmt`. Шаблоны — `github-workflow/templates/style` карусели.
- CI проверяет стиль на каждом PR (`--check`, без правки файлов). Хуки pre-commit — по желанию, проверкой они не считаются.
- Форматирование отдельно от поведения: проход форматтера по старому коду — свой коммит или PR без других правок. Фикстуры, state и сгенерированные файлы не переформатировать.
- Если у репозитория уже есть свой стиль и своя проверка, действуют они.

**Утечки чувствительных данных.**
- В репозиторий, issue, PR, логи CI и телеметрию не попадают: секреты (токены, ключи, пароли, cookie, сохранённые входы, `.env`), личные данные людей (почта, телефоны, имена и профили из собранных данных) и чужие данные (сырые ответы сайтов и выгрузки). Люди в образцах и фикстурах псевдонимизируются. Личное Ars — по пункту о личных инструкциях ниже.
- Секреты живут только в переменных окружения, секретах GitHub Actions или файлах вне репозитория; `.env`, `data/`, state и результаты — в `.gitignore`. Код и CI секреты не печатают.
- Перед коммитом агент смотрит `git diff --staged` глазами. CI гоняет gitleaks на каждом PR и в `main`: `.github/workflows/secrets.yml` из `github-workflow/templates/secrets` карусели. Ложное срабатывание — отпечаток в `.gitleaksignore` и строка в PR, почему это не секрет.
- У публичного репозитория включены GitHub secret scanning и push protection. Включает Ars или агент с его разрешения; проверка — `gh api repos/<владелец>/<репо> --jq .security_and_analysis`.
- Нашёл утечку — сразу сказать Ars: что, где, с какого коммита. Секрет считается раскрытым и заменяется у владельца (отзыв токена, смена пароля): удаление из истории его не спасает. Переписать историю — только с «да» Ars, это необратимо.

**Ветки, worktree и папки.**
- Имя ветки: `<агент>/<issue>-<правка>`, например `claude/45-branch-layout`. Агент — `claude`, `codex`, у других агентов — их имя; `<issue>` — номер issue правки; `<правка>` — суть короткими английскими словами (a-z, цифры, дефис), например `fix-upwork-timeout`, а не общее `fix`. Номера чата больше нет: связь с чатом даёт метка `Session:`. Вторая ветка на то же issue получает суффикс `-2`. Если имя задаёт платформа, оставить его и написать в `## Отклонения`.
- Раскладка на ПК (`D:/coding-agents`). Основная копия `<проект>/<репо>` всегда на `main`: в ней не работают, только обновляют. Worktree агента лежит рядом, с коротким именем папки (длинные пути на Windows ломают тесты): `git worktree add ../<репо>.wt/<агент>-<issue> -b <агент>/<issue>-<правка> origin/main`. Worktree, которые Claude Code desktop создаёт сам для сессии в `<репо>/.claude/worktrees/<имя>`, тоже допустимы: их не переносят, пока сессия жива. Копии для запуска (сборщики, прод) — `<репо>.run/<имя>`: агенты в них не правят и не переключают ветку. Облачная сессия работает в своём клоне, раскладка её не касается.
- Личные инструкции (пути этого ПК, личные данные, привычки Ars) в репозиторий не кладутся, и `AGENTS.md` репозитория на них не ссылается: в нём только общие правила проекта. Личное лежит в глобальных файлах агентов в домашней папке: `~/.claude/CLAUDE.md` для Claude Code, `~/.codex/AGENTS.md` для Codex; то, что нужно одному проекту, — отдельным разделом с его названием. `AGENTS.override.md` не использовать: он заменяет `AGENTS.md` репозитория, а не дополняет. Облако глобальных файлов не видит: то, что нужно облаку, кладётся в инструкции проекта Claude или в приватную карусель.
- Начиная работу: `git fetch origin`, затем `git merge-base HEAD origin/main`. Пусто — историю на GitHub переписали: не pull и не merge. Свою незапушенную работу сохранить (`git bundle create <файл> <ветка>`), создать worktree заново от `origin/main` и перенести правки cherry-pick. Основную копию — `git reset --hard origin/main`, только если она чистая и из неё ничего не запущено (Планировщик задач Windows, автозапуск): копию, из которой работает прод, обновляет только её владелец.
- Жизненный цикл. Ветку и worktree создаёт агент, начиная правку. После слияния PR ветку на GitHub удаляет сам GitHub (в репозитории включено автоудаление). Локальные слитые worktree и ветки убирает одна команда `python D:/coding-agents/agentic-carousel/github-workflow/worktrees.py clean-merged --apply` (без `--apply` только показывает план); обзор всего — `worktrees.py status --fetch`. Запускает её Ars или агент по его просьбе. Ветка без PR дольше 14 дней — агент решает сам: продолжить или закрыть, сохранив работу (`git bundle`), и пишет об этом одной строкой.
- Когда Ars просит внести что-то для всех агентов, агент делает правку своей веткой и сам сливает её в `main`, как любую обратимую правку.
- Когда Ars просит «подтяни общие обновления», агент мержит `origin/main` в свою текущую ветку и перечитывает этот блок. Сам по себе агент новых правил не узнаёт.
- Каждый коммит агента заканчивается метками `Harness: <программа и версия>`, `Model: <модель>`, `Effort: <уровень усилия>` и `Session: <полный UUID сессии>`. Значения берутся из настроек сессии в момент коммита; чего агент не знает, пишет `unknown`, не угадывает. Сменились модель или усилие — новый коммит.
- В описании PR таблица «Who did what» из шаблона: кто писал, проверял, ревьюил PR и сливал, с программой, моделью, усилием и сессией. Каждый участник заполняет свою строку. Метки — заявления: CI их не проверяет, ревьюер смотрит, что они есть.
- Чужие ветки и worktree не трогать: не пушить в них, не править там файлы, не переключать там ветку. Подтянуть чужую работу можно `git fetch` и merge/rebase в свою ветку.

**Деплой и прод.**
- Прод разворачивается только из `main`. Слияние в `main` ничего не деплоит: деплой — отдельный осознанный шаг с записью в журнал.
- Прод и сборщики работают из копии запуска `<репо>.run/prod`: detached на коммите из `origin/main`. Ветки `prod` нет, автодеплоя нет. Агенты в этой копии не правят, не коммитят и не переключают ветку.
- Данные, state, очереди и логи лежат вне папки кода, чтобы смена коммита их не трогала.
- Деплой — команда проекта по шаблону `github-workflow/templates/deploy` карусели: отказ при грязной копии и при коммите не из `origin/main` (`git merge-base --is-ancestor`), затем зависимости, перезапуск, проверка живости, SHA и время в журнал; в телеметрии `service.version` = SHA. Запускает Ars или агент по его просьбе.
- Секреты и настройки прода лежат вне репозитория и копии запуска (переменные окружения, файл вне папки кода) и не попадают в журнал деплоя.
- Откат: деплой прежнего SHA из `main`, затем revert плохого коммита в `main` через PR.
- `worktrees.py status` помечает копию запуска не на коммите из `origin/main` как `DRIFT`.
- Переключение, откат и остановка прода — вопрос Ars (раздел «Минимум вопросов»).
- Систему не менять ради приложения: реестр, длинные пути Windows (`LongPathsEnabled`), системные переменные окружения, файлы в системных папках, службы и драйверы. Сначала решать на стороне приложения: короткие пути, временные файлы в системном temp, настройки в файлах проекта. Менять систему — только если в приложении это очень дорого; тогда это необратимый шаг и вопрос Ars с причиной, почему в приложении дорого. Пример: тесты шлюза перевели на системный temp вместо включения длинных путей.
<!-- /carousel-core-rules -->

This file is for any agent and any harness (Claude, Codex, Antigravity, Qwen and others)
that changes the code of the request gateway or anything under it. Where this file and
the code disagree, trust the code and say so in your report.

## Where the truth is

1. The code and tests in this repository.
2. This file, [CONTRIBUTING.md](CONTRIBUTING.md) and the repository's issues.
3. Decisions, in [docs/adr/](docs/adr/README.md). The code cites a decision as `D-NNN`;
   its record is `docs/adr/0NNN-*.md`, with the same number. The record also
   names the tests that guard it.
4. READMEs in subfolders: journals with dated sections. When two sections disagree, the
   later one wins, but the code beats any README.

## Git and CI workflow

- **A branch for every patch → a pull request → green CI → merge into `main`.** Do not
  push work straight to `main`, unless the owner says so explicitly.
- Branch from a fresh `main`, named as the carousel rules above say. Make atomic commits,
  open a pull request that links its issue (`Closes #N` or `Refs #N`), and wait for the
  GitHub Actions checks to pass before merging: `windows` and `docker` run the tests and
  build the images, `Gitleaks` scans for secrets, `ADR verification links` checks
  `docs/adr`, and `Carousel core rules` checks the agents' rules on this repository's own
  branches (not on pull requests from forks).
- Implement only the work the owner or the task brief assigned.
- After each change, run the focused tests and `check.py --quick`. Before merging, run
  the full check and wait for green CI.
- Before calling work done, record the result and its evidence on the issue or the pull
  request, and link the test, commit or pull request and the applicable `D-NNN`. Say
  which it is: local verification, a deployment, or behaviour observed in production.
- After a merge into `main`, GitHub Actions builds and publishes one image per service to
  the repository's own packages, `ghcr.io/<owner>/<repository>/<service>`: `gateway`,
  `routes`, `tor`, `pinggy` and one per VPN provider, `{opera,psiphon,hide-me,proton,warp}`
  (tags `latest` and `sha-<commit>`; a `gw-*` or `v*` tag also publishes that tag).
- Private local files (`.env`, `config/*.json`, `config/wireproxy/*`, `config/warp/*`,
  `.deploy-state.json`, `**/state/`, `*.dpapi`, binaries) never go into Git or into a
  Docker image.

## Architecture

```
collector → request gateway → session manager → route provider + human_emulator (solver)
```

**The gateway knows nothing specific about a resource**. It solves one problem: a
collector's access to a network resource. Of a site it knows only the throughput (pauses,
the number of sessions on a route) and the protection the solver gets through (CAPTCHA,
a Cloudflare block, PerimeterX and the like). What a site holds, what its answers mean
and how to parse it is the collector's business. Every new gateway feature (headers,
status codes, pauses) must make sense for any resource; a rule "only for site X" does
not go here. For example, a 403 without a protection's signs is the site's answer and
goes to the client as a page. The gateway accepts the check page when it opens a session
if no protection answered and the answer is 2xx; it does not read what the page says.

A client that wants pages or sessions uses the gateway's local HTTP API on
`127.0.0.1:18890`. A client that only needs a route uses the route provider's HTTP API on
`127.0.0.1:18889`, without the gateway and the session manager. The contracts and checks
are in [README.md](README.md) and [DEPLOY.md](DEPLOY.md).

```
.                               repository root (Docker, CI, configuration, documentation)
├── compose.yaml, Dockerfile, Dockerfile.gateway, .dockerignore, .env.example
├── README.md, DEPLOY.md, AGENTS.md, CONTRIBUTING.md, LICENSE
├── .github/                    CI workflows and the carousel rules check
├── docs/adr/                   decision records (ADR): D-NNN in the code is 0NNN-*.md here
├── ci/                         requirements, bench_routes.py (Hub cycle benchmark)
├── docker/                     routes*.json (the Hub's settings in Docker), edge/Caddyfile, python-base.index.json
├── config/                     private local configs (gitignored; Git holds README.md and *.example files)
├── deploy.py, deployment/      deploy: deploy.py is the command line (DEPLOY.md), deployment/ has images, system, manager
├── tests/                      the tests: unit/, integration/, container/ (smoke scripts for the images), support/, fixtures/
└── request_gateway/            the gateway's Python package
    ├── server.py, gateway.py, pool.py, pacing.py, errors.py, telemetry.py, client.py, check.py, conventions.py (conventions check)
    ├── session_manager/        session manager: service.py (route_choice.py, solver_rotation.py, route_watch.py, errors.py, telemetry.py), policy.py, sites.py, handle.py, resource_*.py, resources/
    ├── route_provider/         route provider: __main__.py (entry), sources.py (choice of source), network.py, providers/, vpn_hub/, tor/
    ├── human_emulator/         the solver
    ├── checkers/               checks: throughput; classifiers of a site's answer: challenges
    └── shared/                 helpers shared by every layer: proxy request, JSON over HTTP, env, JSON log lines, files, domains
```

Dependencies: gateway → session manager → {`route_provider`, `human_emulator`,
`checkers`}. Every layer may import `shared`; `shared` imports no layer.
`route_provider`, `checkers` and `human_emulator` do not import the session manager: the
sites reach the solver through `session_manager/solving.py`, and the `pinggy` grants
client is the gateway's. `check.py` enforces the rule (`ALLOWED` in
`conventions.py`); no known break is left (`KNOWN_LAYER_IMPORTS` is empty).

| Layer | Where | What it does |
|---|---|---|
| Request gateway | `request_gateway/`: `server.py`, `gateway.py`, `pool.py`, `pacing.py`, `errors.py`, `telemetry.py`, `client.py` | The HTTP API. `GET /v1/fetch?url=`: give a URL, get the page (`gateway.py`). The pool decides which session serves a request (`pool.py`); pacing decides when a request may go, with pauses per site and IP (`pacing.py`). A one-file SDK. The contract is in `README.md` |
| Session manager | `request_gateway/session_manager/` | **A session** is a route plus cookies and a User-Agent: open a site on a route, recognise and solve a CAPTCHA, replace a session (`service.py`; route choice `route_choice.py`, solver choice `solver_rotation.py`, watching routes and the first checks of new ones `route_watch.py`; rules `policy.py`, sites `sites.py`, the solver on the sites `solving.py`). The loop "check the page → solve → check again" (`resource_session.py`, `resource_http.py`); per-site rules in `resources/<upwork\|fiverr>/`. Journal: `session_manager/README.md` |
| Checkers | `request_gateway/checkers/` | What a route can do for a site: `throughput` (what real requests did). The classifiers the session manager reads a site's answer with, after the site's rules from `session_manager/resources`: a protection's challenge or block, not the page's content. `challenges`: `classify_page` (CAPTCHA and browser-challenge marks on a page), `page_challenge` (Freelancehunt's page), `ChallengeHTML` and `google_gate` (Google's gates). They hold no routes or sessions. The Hub measures a route's IP, latency and speed itself (`vpn_hub/speed.py`) |
| Route provider | `request_gateway/route_provider/` | **Routes**: checked exit IPs, handed out in turn. Each round starts with the routes of the services whose routes live shortest, each group from the lowest latency; nobody leases a route. The modules `vpn_hub/` and `tor/` talk only through the interface; do not build Tor into the Hub (D-124). Knows nothing about sites or CAPTCHAs |
| Solver's entry | `request_gateway/pinggy/` | The Pinggy Pro tunnel and the entry for the CAPTCHA solver's browser: lets in only by a grant for one route and one solve. Its own container. Takes the routes from the route provider and, by its stream, ends the grants of routes that went away or changed IP |
| human_emulator (solver) | `request_gateway/human_emulator/` | Paid CAPTCHA services: CaptchaAI, CapSolver, Capzy, The Impulse. How to add a service: `request_gateway/human_emulator/AGENTS.md` |
| Shared helpers | `request_gateway/shared/` | One copy of what used to repeat across the layers: parsing a request to an HTTP proxy and refusing it with the realm (`http_proxy`), JSON over HTTP to our own APIs (`http_json`), `Retry-After` (`http_retry`), reading env and ports (`env`), JSON log lines (`jsonlog`), atomic write and file lock (`files`), domains (`domains`), a wait that cancellation does not raise into, and SIGTERM (`aio`). Knows no sites, routes or solvers. Every image copies the whole folder |

The gateway and the session manager are one process. The session manager takes routes
through `VPNHubClient.next`; the route provider gives Tor for Google Trends (D-124) itself,
as another source. The session manager keeps the sessions of one site on different
IPs (D-154) and matches them against the route list: it follows the list's stream
and, while the stream is down, reads the list every 5 s. Before handing out a new
route, the gateway checks it on every site the route serves by opening a pool session on
it, if clients ask for that site now (D-142). The route provider does not check sites' pages.

## Map

- `request_gateway/` — the gateway's Python package. Run it locally:
  `python -X utf8 -B -m request_gateway.server`.
- `request_gateway/route_provider/vpn_hub/` — VPN Hub. HTTP proxy `127.0.0.1:18888` and API
  `127.0.0.1:18889`.
  - `server.py` — the core: `VPNHub` is assembled from the parts below, holds their
    shared state and runs them (`run`); the entry point is `main`. The Hub never starts or
    restarts provider processes. It and its parts are the most dangerous files.
  - `routes.py` — accepting the providers' routes, the list `routes()` and handing out
    with `next_route()` in turn (short-lived services first, then from the lowest
    latency); `health.py` — route checks; `check_store.py` — `state/checks.json`;
    `proxy.py` — the proxy; `api.py` — the API.
  - `service_policy.py` — the `pin_discovery_exit` setting of services, from `services` in
    `docker/routes-stack.json`.
  - `client.py` — the Hub API client (`VPNHubClient.next/routes/route/watch`) and CLI.
  - `route_stream.py` — the route list as a stream (`GET /v1/routes/watch`, Server-Sent
    Events): a snapshot, then changes.
  - `follow.py` — a client-side copy of the list kept by the stream (`RouteFollower`): the
    session manager and the solver's entry use it.
  - `lifetimes.py` (how long each service's routes live), `speed.py` (a route's speed
    measurement), `storage_io.py` (writing checks off the event loop), `runtime.py` (one
    Hub per state folder).
  - The Hub's configuration is `docker/routes-stack.json` (`stack-config.json` in the
    image). Any error in it drops every route.
- `request_gateway/route_provider/network.py` — connections to upstreams,
  `public_destination` (public addresses and a grant's domains). Shared by the Hub, the
  providers, Tor and the solver's entry, so it sits above `vpn_hub/`.
- `request_gateway/route_provider/providers/<name>/` — VPN providers (`opera`, `psiphon`,
  `proton`, `warp`, `hide_me`, `windscribe`). Each one in use has its own container:
  its folder holds a `Dockerfile` and `container.py` (what to run, which routes to give
  the Hub); the shared `providers/supervisor.py` keeps the clients and sends their routes
  to `routes` (`PUT /v1/providers/<name>/routes`). The provider's adapter finds new
  exits (`providers/finding.py`; `opera/exits.py`, `psiphon/regions.py`,
  `hide_me/locations.py`). There are no chains of one provider through another. Tor is a
  provider like the others, with its `Dockerfile` next to its code in `tor/`; its
  `supervisor.py` is shared with the VPNs, which is why `providers/` sits above `vpn_hub/`.
- `request_gateway/pinggy/` — the solver's entry: `entry.py` (the service: the route
  provider's routes, the tunnel, API `18886`), `grants.py` (grants: issuing them and when
  they end), `proxy.py` (the entry: the solver browser's connection by a grant),
  `errors.py` (`EntryError`), `tunnel.py` (the Pinggy Pro tunnel and its readiness),
  `client.py` (`PinggyClient.grant/revoke/status`), `Dockerfile`. What a grant is: its
  README.
- `request_gateway/route_provider/tor/` — Tor as an ordinary provider: a container
  with the adapter `TorCircuits` (a stock of circuits, a route per exit), and a README
  with the findings per site.
- `request_gateway/human_emulator/` — the solver (`cloudflare/`, `perimeterx/`, `solvers/`,
  `tasks/`, `catalog.py`, `workflow.py`, `session.py`, `credentials.py`). It knows no
  sites: `session_manager/solving.py` passes them in. Never read or print keys.
- `request_gateway/checkers/` — route throughput per site and the classifiers of a site's
  answer (see the layer table).
- `request_gateway/shared/` — helpers shared by every layer (see the layer table). It
  imports nothing from the package; every image copies `shared/*.py`
  (`tests/integration/test_images.py` checks this).
- `request_gateway/check.py` — the one check for any agent (see below).
- `request_gateway/__init__.py` — internal lazy exports for code and tests; not an API for
  clients.
- `tests/` — the tests, apart from the code, so no image carries them. `unit/`: in
  one process on fakes (`check.py --fast`); `integration/`: loopback servers, processes,
  threads or real time; `container/`: the smoke scripts CI runs against the built images.
  Inside `unit/` and `integration/` the folders mirror `request_gateway/` (and
  `deployment/`), so a test's place says what it tests. Helpers shared by several test
  files are in `support/`, saved pages in `fixtures/`.

## Invariants that must not break

1. The route provider hands out, and lets through its proxy, only a route from the list:
   checked, healthy, on the same exit IP. When the IP changes or the process dies, the
   route's open connections close, the `pinggy` service ends its grants, and the
   session on it closes. A session never moves to another route or IP. There is no
   direct way to the internet around the VPN.
2. A paid CAPTCHA task is never sent again blindly. An unknown outcome is kept as
   unknown, and an old solution is never carried over to a new session.
3. The solver's entry from the internet (the `pinggy` service) lets in only by a
   grant: a password, the session's domains, one route, a short term. It reaches the route
   through the route provider's proxy, like any client. The local proxy without a password
   listens only on `127.0.0.1` and is never exposed.
4. Secrets (keys, grant passwords, proxy URLs with a password) never go into logs,
   reports, telemetry, tests or commits.
5. Every service's `request_gateway/route_provider/providers/<name>/provider.json` sets
   `exit_ip_behavior`: `rotates_on_reconnect` (now only `psiphon`), `fixed_per_route`
   (`opera`, `proton`, `hide_me`) or `unverified` (`warp`, `windscribe`). A service with
   `rotates_on_reconnect` needs `pin_discovery_exit: false` in `services` of
   `docker/routes-stack.json`, or the Hub rejects its working routes (D-122). `check.py`
   checks this.
6. The realm `VPN Hub` in a 407 answer is part of the protocol: the `pinggy` tunnel checks
   its entry by it. Do not rename it. One string serves both proxies:
   `shared/http_proxy.py`.
7. The Hub knows no particular sites; sites are described in `resources/`.

## Checks (run from the repository root)

The main check, the same for any agent and harness:

```bash
python -X utf8 -B request_gateway/check.py --quick
python -X utf8 -B request_gateway/check.py --fast
python -X utf8 -B request_gateway/check.py
```

Use Python 3.11; on Windows, run the same commands with the `python.exe` of a 3.11
install.

`--quick` checks in seconds what has already broken a live Hub: the configuration
`docker/routes-stack.json`, the proxy realm, the solver grant's domains, keys and
passwords in every file of the repository. It also checks the conventions of
[CONTRIBUTING.md](CONTRIBUTING.md) that a machine can check (`conventions.py`).
`--fast` adds the unit tests (`tests/unit`, seconds); with neither option it runs the
whole suite in `tests/`. A change is accepted only with exit code 0.

The tests alone, or one module's:

```bash
python -X utf8 -B -m unittest discover -s tests -t . -p "test_*.py"
python -X utf8 -B -m unittest tests.integration.route_provider.vpn_hub.test_hub
```

The full suite takes about a minute on a desktop. While you work, run your module's
tests; before a report and before merging a pull request, run the full suite (and get
green CI). Under load, a few timing tests (`test_external_recovery`, `test_resilience`)
sometimes fail: rerun the failed test on its own and report both results. New code
without a new test is not accepted.

## Do not touch

- Tor for Freelancehunt and Upwork: tried and rejected (D-121, confirmed by probe 3). For
  Google Trends the route provider gives Tor (D-124); details in
  `request_gateway/route_provider/tor/README.md`.
- `**/state/`, `*.dpapi`, binaries `*.exe`, `.env`, `config/*.json`, `config/wireproxy/*`,
  `config/warp/*`.
- `docker/routes-stack.json` and the providers' `provider.json`: change them only when the
  task requires it directly.
- `request_gateway/autostart.ps1`, `request_gateway/launch.py` (the autostart runs it) and
  the Windows scheduled task they register: a running installation depends on them.
- Consumers and collectors outside this repository: they change only in their own
  repositories.
