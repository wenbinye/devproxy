# 命令详解

devproxy 的全部命令。命名对齐 **docker compose**：项目级操作用 `up` / `down` / `ps` / `logs`，
机器级操作（装环境、体检、信任证书）保留自己的名字。

| 命令 | 一句话 |
|---|---|
| [`up`](#up) | 起服务：单个应用（前台）或本项目全部（后台） |
| [`expose`](#expose) | 给**已在运行**的服务开域名 |
| [`down`](#down) | 停服务：单条路由或本项目全部 |
| [`ls` / `ps`](#ls--ps) | 列出路由 |
| [`logs`](#logs) | 跟随日志 |
| [`init`](#init) | 生成 `devproxy.toml` |
| [`setup`](#setup) | 部署本地开发环境（Caddy、dnsmasq、DNS、证书、自启） |
| [`doctor`](#doctor) | 体检：缺什么给什么修复命令 |
| [`trust`](#trust) | 把 CA 根证书装进系统信任库与 NSS 库（`--orca` 同时给 Orca 桌面端启动脚本打补丁） |
| [`config`](#config) | 显示当前生效配置 |
| [`selftest`](#selftest) | 隔离实例端到端自检 |
| [`run`](#run) | 前台托管 Caddy（没有 systemd 的环境用） |
| [`uninstall`](#uninstall) | 卸载：停服务、移除单元、DNS 路由与（可选）CA |
| [`--install-completion`](#shell-补全) | 装 shell 补全（bash / zsh / fish / powershell） |

---

## up

起服务。**带路由名** = 前台起单个应用（命令跟着应用跑，Ctrl-C 一起结束）；
**不带路由名** = 在项目目录里应用 `devproxy.toml` 的全部声明（后台跑，compose 的 `up -d`）。

```bash
devproxy up web -- sh -c 'npx vite --port $PORT --host 127.0.0.1'
devproxy up                       # 项目模式：应用 devproxy.toml 的全部声明
```

| 选项 | 说明 |
|---|---|
| `<name>` | 路由名，单标签 `[a-z0-9-]`。省略 = 项目模式 |
| `--port N` | 显式指定端口（默认自动分配）；被占用时直接失败，报错里点名占用者（`port 18180 is already in use (held by pid 4242: uvicorn wcode.main:app)`） |
| `--ready-timeout S` | 就绪等待秒数（默认取 `config.toml` 的 `ready_timeout`） |
| `--health-check 路径` | HTTP 健康检查路径（如 `/health`）或 URL：应用返回 2xx 才算就绪 |
| `--file <路径>` | *[项目模式]* 显式指定 `devproxy.toml`（默认从当前目录向上查找） |
| `--prune` | *[项目模式]* 移除本文件里已删掉的路由（非交互时须加 `--yes`） |
| `--yes` | *[项目模式]* 非交互模式，不询问 |

- `--` 之后的一切**原样**交给子进程，devproxy 不解析（应用自己的 `--port` 才不会被抢走）。
- 项目模式是**幂等**的：再跑一次，已在跑的跳过，**死掉的应用会被重建**。
- 端口每次可能不同（自动分配）；域名不变。
- **名字归别的项目的路由算冲突，不算跳过。** 路由表是全机共享的，同名但由**另一个**
  `devproxy.toml` 注册的，是另一个应用恰好用了同一个名字。devproxy 绝不借用它：
  `ls` / `down` 都按 source 过滤，借来的路由将是本项目既看不到也停不掉的应用。
  冲突信息会指出占用它的项目，修复方式是 `devproxy down <name>`（全局释放这个名字）
  或在本文件里换个名字。
- 详见 [项目级配置](project-config.md)。

## expose

给**已经在跑**的服务开一个域名（数据库管理台、mock 服务、docker 里的东西……）。

```bash
devproxy expose datahub --port 9002
# ✅ https://datahub.test  (upstream 127.0.0.1:9002)
```

| 选项 | 说明 |
|---|---|
| `<name>` | 路由名（必填） |
| `--port N` | 上游已在监听的端口（必填） |

- 上游必须是 **`127.0.0.1`**：devproxy 代理到**本机**端口。容器里的 `localhost` 是容器自己。
- 上游没起也能注册：提示「上游无响应」，但路由照样写进路由表（常驻，等服务起来就通）。
- 路由是**常驻**的：Caddy 重启、机器重启都还在。要删：`devproxy down <name>`。

## down

注销路由；子进程还在则一并收掉。**带路由名** = 只停那一条；**不带** = 停掉本项目
（`devproxy.toml`）声明的所有应用。

```bash
devproxy down web            # 停一条
devproxy down                # 停本项目全部
```

- 项目外不带名字执行会退 2（不知道该停哪些），并提示用 `devproxy down <名字>`。
- 手工 `up` 出来的路由**不会**被项目模式的 `down` 碰（只有本文件声明过的才停）。
- 停了之后 `devproxy up` 一条命令再拉起来。

## prune

清除**失效的路由记录**：应用进程已死、端口也探不通的那些 —— 就是 `ls` 里显示
`⛔ unreachable` 的记录。典型来源：机器重启（路由表是持久的，pid 不是）、worker
被 `SIGKILL` 强杀、worktree 被删掉。

```bash
devproxy prune          # 列出失效记录，确认后清除
devproxy prune --yes    # 非交互模式
devproxy prune --expose # 连上游已无响应的 expose 路由一起清
```

- `ls` 里看着 unreachable 但**进程还活着**的路由会保留（正在启动或卡死的应用不是垃圾）。
- **expose** 路由默认只*报告*：它的上游是外部服务，可能只是暂时停了；加 `--expose`
  才会把上游已无响应的那些一起清掉。
- 清除走路由表事务：Caddyfile 重渲染并 reload，域名同步从网关摘掉。不杀任何进程 ——
  失效记录的进程本来就已经不在了。
- 退出码：完成（包括无可清）为 `0`；被拒绝或非交互且未加 `--yes` 为 `4`。

## ls / ps

列出所有已注册路由（含可达性）。两个名字等价，`ps` 对齐 docker compose。

```bash
devproxy ls
devproxy ps
devproxy ls --all    # 本机全部路由，不只是本项目的
```

- **按应用名升序** —— 路由表是集合，输出稳定可预期（与注册顺序无关）。
- 列依次是 `NAME`、`DOMAIN`、`PORT`、`MODE`、`PID`、`STATUS`。**PID** 是 `up` 路由由
  devproxy 启动的那个进程；pid 已经不属于这个应用时（进程退出了，或 pid 被系统复用）
  显示成 `12345 (dead)`，而不是装作它还在跑。`expose` 路由没有托管进程，该格显示 `-`。
- **在项目目录里**，只列出由本项目 `devproxy.toml` 注册的路由（与 `down` / `prune` 同一套
  `source` 规则）；本机其余路由不会悄悄消失，会在表格下方汇总成一行
  （`N other route(s) ... hidden`）。项目目录之外则列出全部路由。
- **`--all`（`-a`）解除这层过滤**：本机全部路由都列出，并多一列 `PROJECT` 标明每条路由
  由哪个 `devproxy.toml` 注册（`devproxy up` 手动起的显示 `(manual)`）。没有这一列这张
  混合表格就没法读 —— 两个项目很可能声明了同一个路由名。home 目录缩写为 `~`，
  以免这一列把表格撑得太宽。
- **本项目想要却拿不到的端口，会在表格下方点名。** 路由表记录的是 devproxy 注册了什么，
  操作系统才知道谁真的在监听。当本项目声明（或已注册）的端口被本项目应用树之外的进程
  占着时，`ls` 会列出该端口、想要它的路由、以及占用者的 pid 与命令行；若占用者是
  另一个项目的应用，还会注明是哪个项目注册的。这正是"我的端口被谁占了"的答案——
  光一句 `port N is already in use` 从来不回答它。没人占的端口不会出现。

## logs

跟随日志：服务本身（`caddy` / `dnsmasq`）或 **sync 起的应用**。

```bash
devproxy logs              # 默认跟 caddy
devproxy logs caddy
devproxy logs dnsmasq
devproxy logs my-app       # sync 起的应用
devproxy logs --list       # 列出能跟的目标，不跟随
devproxy logs my-app -e    # 用 $EDITOR 打开日志文件（= --edit）
```

| 选项 | 说明 |
|---|---|
| `--list` | 列出能跟的目标，不跟随。路由日志**逐条给出完整路径**（不用自己拼） |
| `--edit` / `-e` | 用 `$EDITOR`（没有就 `$VISUAL`，再没有就依次找 `vim` / `vi` / `nano`）打开该路由的日志文件 |

- 只读，不改任何东西；**Ctrl-C 退出**（命令自己不会结束）。
- 项目目录里裸跑 `devproxy logs` = 跟**本项目全部应用**，多个应用时每行带彩色标签
  （标签就是应用名）。
- 路由日志从**末尾**开始跟（不倒历史）；文件被轮转会自动接上。
- `--edit` 只对**路由日志**有效：服务日志（caddy / dnsmasq）是 journalctl 里的滚动日志，
  不是文件，编辑器打不开 —— 会明确报错让你改用跟随。
- `--edit` 与 `--list` 互斥；`EDITOR` / `VISUAL` 都没设且 PATH 里找不到
  `vim` / `vi` / `nano` 时报错退出 2。
- 详见 [项目级配置 · 后台进程与日志](project-config.md#后台进程与日志)。

## init

在项目里生成 `devproxy.toml`。

```bash
devproxy init
devproxy init --name web --command "npm run dev"
devproxy init --from my-running-svc   # 从已注册的同名路由导入它的启动命令
```

| 选项 | 说明 |
|---|---|
| `--name <名字>` | 路由名（默认取项目目录名） |
| `--command <命令>` | 启动命令（按 shell 的词法拆，引号和空格都认） |
| `--from <路由名>` | 从已注册的同名路由导入它的启动命令 |
| `--force` | 覆盖已存在的 `devproxy.toml` |

启动命令的来源优先级：`--command` > `--from` > 按项目类型猜（Node / PHP / Makefile）。
**没有明确证据就不猜** —— 猜错比不猜更糟。详见
[项目级配置 · 快速创建](project-config.md#快速创建devproxy-init)。

**前端 + 后端的仓库会生成两条路由，并自动接线**：前端在 `frontend/`、`web/`、`client/`、
`ui/` 里找（各自要有自己的 `package.json`），生成 `<API 名>-web` 路由。前端命令会拿到
API 的动态端口（注入到它自己的配置读取的那个变量里，从 vite 配置里找），外加路由域名
（`__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS`，否则 Vite 6 对陌生 Host 头回 403）。
什么都猜不出来时，文件里写**占位命令**（`python3 -m http.server`，监听 `$PORT`）——
生成的文件永远可加载、可启动，不会出现 `command = []`。

生成文件里的说明也会点出 devproxy **没能**接上的部分：dev 脚本跑了多条命令（那就只按
脚本启动，末尾追加 `--port`）、前端配置里还有第二个端口变量（只能自动填第一个）、
vite 配置写死了 API 地址（注入的端口到不了它）。

## setup

部署本地开发环境：Caddy + dnsmasq + DNS 路由 + 证书信任 + 开机自启。**幂等**，可重复执行。

```bash
devproxy setup
devproxy setup --yes                 # 非交互（需要提权时必须加）
```

| 选项 | 说明 |
|---|---|
| `--dns-backend auto\|resolved\|system` | 强制 DNS 后端（默认取 `config.toml`） |
| `--domain-suffix <后缀>` | 临时覆盖域名后缀（会过校验，非法值退 2） |
| `--no-trust` | 跳过证书信任 |
| `--yes` | 非交互模式，不询问（需要提权的场景必须加） |
| `--rollback <目录>` | 从指定备份目录回滚（见 [迁移与回滚](migration-and-uninstall.md)） |

它会**写系统目录、装服务单元、改 DNS 解析路径、把自签 CA 装进系统信任库** ——
动手前先读 [README 的警告](../README.md#%EF%B8%8F-这个工具会修改你的系统)。

## doctor

体检：检查所有前置条件，缺什么给什么修复命令。

```bash
devproxy doctor
devproxy doctor --dns-backend system
```

**只做静态检查**（文件在不在、服务在不在跑、证书装没装、单元指向谁）——
**不做 DNS 解析**，不发起任何 `resolvectl` / `dig` 查询。全部就绪退 0，否则退 3。

## trust

把 CA 根证书装进系统信任库与 NSS 库（macOS 是系统钥匙串）。

```bash
devproxy trust
devproxy trust --yes
```

| 选项 | 说明 |
|---|---|
| `--yes` | 非交互模式，不询问（需要提权时必须加） |
| `--allow-ephemeral-trust` | 允许在重定向（`DEVPROXY_*_DIR`）的环境里安装：这种环境的 CA 是一次性的，装进机器信任库只会留下一代垃圾根证书 |
| `--orca` | 同时给 Orca 桌面端启动脚本（`~/.local/bin/orca-ide-app`）注入 `--use-system-trust-store`，让它的内嵌 Electron 浏览器读取系统信任库；每次改动前写一份新的带时间戳备份（`<name>.bak-YYYYMMDD-HHMMSS`）并打印恢复命令，幂等 |

**什么时候需要跑**：第一次注册路由后（Caddy 这时才有 CA）。
**Firefox 不读 NSS 库也不读系统信任库**（默认）—— 需手动导入或开
`security.enterprise_roots.enabled`，详见
[DNS 与证书](dns-and-certs.md#证书精确站点块不是通配符)。
**Orca 的内嵌浏览器（Electron）同样两者都不读** —— 跑 `devproxy trust --orca` 后重启
Orca 桌面端；启动脚本不存在、或桌面版升级后脚本内容变化找不到目标行时，命令会说明
实际情况并给出手动改法。

## config

显示当前生效配置（含 storage 留档的解析结果）。

```bash
devproxy config
```

## selftest

隔离 Caddy 实例做端到端自检：注册 → 转发 → 跳转 → 注销 → 证书策略。
**不碰生产的 443/2019**，也不会把沙箱 CA 装进宿主信任库。

```bash
devproxy selftest
```

## run

**前台**托管 Caddy —— 给没有 systemd 的环境（容器、WSL、精简发行版）用。
那里装不了 user 服务，路由就没人加载。

```bash
devproxy run
devproxy run --config /path/to/Caddyfile
```

| 选项 | 说明 |
|---|---|
| `--config <路径>` | 要加载的 Caddyfile（默认主 Caddyfile） |

- **stdio 直通终端** —— Caddy 日志实时打出来；Ctrl-C 退出。
- 不装服务、不写任何状态；退出后路由不再被服务（路由表是文件，但得有个 Caddy 进程去加载）。
- 与 `setup` 互斥：服务在跑时 `run` 会退 3（端口冲突），提示先停服务。
- 详见 [平台支持与差异](platforms.md#没有-systemd-的环境用-devproxy-run-托管)。

## uninstall

卸载：停止服务、移除单元、DNS 路由与（可选）CA。

```bash
devproxy uninstall --dry-run     # 只预览，不做任何变更、不需要 sudo
devproxy uninstall               # 交互确认后执行
```

| 选项 | 说明 |
|---|---|
| `--dry-run` | 只打印将要执行的步骤，不做任何变更、不需要 sudo |
| `--yes` | 非交互模式，不询问 |
| `--purge` | 直接删除 Caddy 存储、备份目录与下载的 caddy 二进制（不给就在交互时问） |
| `--remove-ca` | 直接卸载 CA（不给就在交互时问；迁移来的 CA 默认保留） |
| `--allow-ephemeral-trust` | 允许在重定向（`DEVPROXY_*_DIR`）的环境里卸载机器级目标 |

**默认保守**：只删工具自己的东西（服务、单元、DNS 路由、状态文件），
保留你的 `sites.caddy`、`config.toml`、Caddy 存储、备份目录、linger。
详见 [迁移、回滚与卸载](migration-and-uninstall.md)。

**防误删护栏**：在重定向（`DEVPROXY_*_DIR`）环境里，如果计划会触碰**不会跟着重定向**的
机器级目标（服务单元、DNS drop-in、系统 CA），uninstall 会逐项列出并拒绝（退出码 4）；
`--dry-run` 仍可预览。加 `--purge` 时，`config.toml` 里的 `storage` / `caddy_bin` 若解析到
文件系统根、用户主目录、主目录的父目录、家目录的直接子目录、相对路径或层级过浅的路径，
会被拒绝并说明原因，
不做任何删除；删除执行时每个目标都会打印实际删除的绝对路径。

## shell 补全

```bash
devproxy --install-completion        # 装当前 shell 的补全（bash / zsh / fish / powershell）
devproxy --show-completion bash      # 只打印脚本，不落盘
```

- **命令名与选项**的补全是 Typer/Click 自带的，不用额外配置。
- bash 装到 `~/.bash_completions/devproxy.sh`，并在 `~/.bashrc` 里加一行 `source`；
  **要重开一个终端**才生效。
- **参数值**由 devproxy 自己补：`logs <名字>` 补服务名（`caddy` / `dnsmasq`）与
  **已注册的路由名**，`down <名字>` 补路由名。
- 补全是**动态**的 —— 每次按 <TAB> 都会跑一次 devproxy 去读路由表；
  路由表读不到（还没 setup、文件损坏）就当没有候选，**不会报错**。
- `up` / `expose` 的名字是**新建**的路由名，不补（补了会让人以为能复用旧名字）。
- `--` 之后的内容原样交给应用，devproxy 不知道应用有哪些参数，因此不补。

---

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | 运行失败（子进程退出、reload 失败、路由表损坏、迁移被拒绝、`up` 发现路由与声明冲突、`run` 的 Caddy 配置校验失败……） |
| 2 | 参数错误（非法路由名 / 非法端口、缺少 `--`、未知日志服务名、`logs --edit` 缺目标或找不到任何编辑器、非法 `dns_backend`、非法 `--domain-suffix`、`up` 的配置文件缺失或非法、`run --config` 指定的文件不存在） |
| 3 | 前置条件不满足（Caddy 未运行、主 Caddyfile 不存在、`doctor` 体检不通过） |
| 4 | 需要提权但当前非交互（未加 `--yes`），**或用户在确认提示上选择了「否」** |

注意两个特例：`up` 缺少 `--` 或 `--` 后没有命令，按「参数错误」退出 **2**；
`up` 的退出码在命令正常结束时**就是子进程的退出码**。

退出码 4 表示「**需要人来拍板，但这次没有人拍**」——要么环境非交互且没加 `--yes`，
要么用户在确认提示上答了「否」。这两种情况下**工具什么都没改**，终端上也会明确说明。

还有一处不对称容易踩：同一个非法值，写在 `config.toml` 里与用命令行传，退出码不同 ——
写在 `config.toml` 里属于**配置错误**（退出码 **1**），用 `--domain-suffix` /
`--dns-backend` 传属于**参数错误**（退出码 **2**）。
