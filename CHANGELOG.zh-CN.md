# 更新日志

本文件记录 devproxy 的**用户可见**变化。格式参考
[Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。

> 0.1.0 之前没有正式发布，本文件从 0.1.0 起记。

## [未发布]

### 新增

- **`devproxy up <name> --daemon -- CMD...`** 在独立的监督进程下启动应用，
  路由登记且端口就绪后立即返回。监督进程是 devproxy 自己代码在全新解释器里
  的重新 exec，前台的整套体验随它一起搬家：负责轮转应用输出的日志管道泵
  （`devproxy logs <name>` 照常可用，现在指向 daemon 的路由日志）、丢失路由
  的心跳补登记、以及拆掉子进程组的信号转发。监督进程自己的输出在
  `<state_dir>/supervisors/<name>.log`；`down`、`prune` 与同名 `up` 会先停
  监督进程，再由它带走应用。路由表新增 `sup_pid`/`sup_proc_start`（旧文件
  读入不受影响）。project mode（无 name 的 `devproxy up`）拒绝 `--daemon`；
  前台 `up` 行为零变化。
- **`devproxy trust --orca`**：给 Orca 桌面端启动脚本注入 `--use-system-trust-store`，
  让它的内嵌 Electron 浏览器信任 devproxy 的 CA。Electron 只信 Chromium 内置的公开根
  证书，既不读系统信任库也不读 NSS 库，所以即便跑过 `devproxy trust`，Orca 内嵌浏览器
  访问本地 `*.test` 站点仍然报证书错误。新选项就是把「手动在
  `~/.local/bin/orca-ide-app` 的 exec 行加 `--use-system-trust-store`」这个改法自动化：
  每次改动前都写一份新的带时间戳备份（`<name>.bak-YYYYMMDD-HHMMSS`）并打印恢复命令，
  重复执行不会重复插入；重启 Orca 桌面端生效。
  `devproxy setup` 检测到 Orca 桌面端时也会打印同样的提示；启动脚本不存在、或桌面版
  升级后脚本内容变化找不到目标行时，两种「什么都没做」各自给出可读说明与手动处理办法，
  不会静默当成成功。

- **可选的 HTTP 健康检查**：路由可以在 `devproxy.toml` 里声明
  `health_check = "/health"`（路径或完整 http(s) URL），前台模式则新增了对应的
  `--health-check` 选项。此前「就绪」的含义是「端口能连上」—— 应用起来了但依赖断了、
  或者端口被别的进程抢走，同样能通过这一关。声明健康检查之后，应用必须真的返回
  **2xx** 才算就绪；检查会一直重试到 `ready_timeout` 用完，不通过则 `up` 直接失败
  （杀掉子进程、不注册路由）并打印原因：

  ```
  devproxy: health check did not pass within the ready timeout: http://127.0.0.1:41001/api/v1/health (HTTP 503)
  ```

  不声明 `health_check` 的路由行为完全不变。

- **`devproxy prune`**：清除失效的路由记录 —— 应用进程已死、端口也探不通的那些
  （`devproxy ls` 里的 `⛔ unreachable` 行）。机器重启、worker 被强杀、worktree 被删
  之后它们会越积越多，此前没有办法处理。进程还活着的路由一律保留（正在启动或卡死的
  应用不是垃圾），expose 路由默认只在输出里计数（其上游是外部服务，可能只是暂停），
  加 `--expose` 才会把上游已无响应的那些一起清掉。清除走路由表事务，域名在同一步里从
  网关摘掉；不杀任何进程。
  交互式执行会先确认；脚本用 `--yes`，非交互且未加它时以退出码 4 拒绝执行。

- **`devproxy ls` 显示 PID**：每条 `up` 路由显示 devproxy 为它启动的那个进程的 pid。
  pid 已经不属于这个应用时（进程退出了，或 pid 被系统复用）显示成 `12345 (dead)`，
  而不是装作它还在跑 —— 与工具其它地方用的是同一套身份校验（`proc_start`）。
  `expose` 路由没有托管进程，该格显示 `-`。

- **`devproxy ls` 点名占着端口的进程**：路由表记录的是 devproxy 注册了什么，操作系统
  才知道谁真的在监听。当本项目声明（或已注册）的端口被本项目应用树之外的进程占着时，
  `ls` 会列出该端口、想要它的路由，以及占用者的 pid 与命令行；若占用者是另一个项目的
  应用，还会注明是哪个项目注册的：

  ```
  (no routes)

  Ports wanted by this project but held by another process (starting the route will fail):
  ┌───────┬───────────┬─────────┬────────────────────────┬───────────────────────┐
  │ PORT  │ WANTED BY │ PID     │ HOLDER                 │ OWNER                 │
  │ 18180 │ my-probe  │ 2725303 │ uvicorn wcode.main:app │ project: /other/devproxy.toml │
  └───────┴───────────┴─────────┴────────────────────────┴───────────────────────┘
  ```

  这正是"我的端口被谁占了"的答案 —— 光一句 `port N is already in use` 从来不回答它，
  而单看路由表也答不了：被手工启动的进程占着的端口，根本就不在路由表里。探测是只读
  且尽力而为的（Linux 读 `/proc`，macOS 用 `lsof`）；查不到占用者时宁可不报，也不给
  错误的答案。

- **"端口被占用"的报错会点名占用者**：`devproxy up --port 18180` 现在失败时报
  `port 18180 is already in use (held by pid 4242: uvicorn wcode.main:app)`，
  而不是一个光秃秃的端口号，省得读者自己再去跑 `ss` 查。

- **`devproxy ls --all`（`-a`）列出本机全部路由。** 在项目目录里 `ls` 只显示由该
  `devproxy.toml` 注册的路由（与 `down` / `prune` 同一 `source` 规则），其余汇总成
  `N other route(s) ... hidden`；`--all` 解除这层过滤，全部列出。此时表格混着多个
  项目，因此多一列 `PROJECT` 标明每条路由由哪个 `devproxy.toml` 注册（`devproxy up`
  手动起的显示 `(manual)`）—— 没有这一列这张表没法读，两个项目很可能声明了同一个
  路由名。home 目录缩写为 `~`，以免这一列把表格撑得太宽。`ps` 同样支持。

### 变更

- **`devproxy ls` 不再打印 `UPSTREAM` 列**：它恒为 `127.0.0.1:<端口>`，也就是紧挨着
  那一列 `PORT` 里的同一个数字。去掉它正好给 PID 列腾出空间，表格不必再被截断。

- **项目模式 `devproxy ls` 按注册来源过滤**（与 `down` / `prune` 同一规则）：只列出
  由本项目 `devproxy.toml` 注册的路由，别的项目的同名路由不再冒充本项目，本目录手动
  `up` 的路由也不会被错误归属；不属于本项目的路由在表格下方汇总一行
  （`N other route(s) ... hidden`），不再悄悄消失。项目目录之外仍列出全部路由。

- **项目模式 `devproxy up` 不再借用别的项目注册的同名路由。** 过去 `up` 只按名字匹配
  已注册路由，于是由**另一个** `devproxy.toml` 注册的同名路由会被报成
  `skipped -- already up to date (port N)` —— 而按 source 过滤的 `ls` / `down` 既看不到
  也停不掉它。现在改为报冲突，并指出是哪个项目占着这个名字，修复方式写在提示里
  （`devproxy down <name>` 全局释放这个名字，或在本文件里换名字）。本项目自己注册的
  路由、以及手动 `up` 的路由（无 source）行为不变。

- **`trust` 的隔离守卫覆盖 `--orca` 与真实 NSS 写入，且「沙箱」判定增加 config 维度。**
  `trust --orca` 过去在守卫之前就改写真实 `~/.local/bin/orca-ide-app`；现在补丁挪到
  守卫之后，重定向环境下会被拒绝（退出码 4），除非显式 `--allow-ephemeral-trust`。
  非特权的 NSS 修复动作同样被覆盖：NSS DB 在重定向树之外时，即使没有任何需要 sudo
  的步骤，`trust` 也会拒绝。`ephemeral_environment()` 额外把「与机器默认值不同 **且**
  解析后落在系统临时目录下」的 `config.storage_path` 视为沙箱；临时目录之外的持久
  自定义 storage 不受影响。

- **`routes.json` 与应用日志收紧为 0600**：路由表记录每个应用的完整 argv，日志回显
  argv 与环境变量 —— 两者都可能带 token。新文件创建即 0600；已存在的更宽松文件在
  下一次写入时收紧（收紧是安全的）。

- **Caddy Admin API 探活绕过 `http_proxy`**：它永远访问本地地址，而代理不可达时会把
  每一次 `up` / `sync` / `expose` 变成「Caddy is not running」（退出码 3），真因不可见。
  selftest 的 admin 等待使用同一条直连通道。

### 修复

- **`devproxy prune`（以及 `up --prune` / `sync --prune`）不再删除确认窗口里复活的
  记录。** 失效分类发生在提问之前，删除按名字匹配——确认期间被重新 `up` 的路由照样
  被删。现在删除在存储事务内逐条重验（`devproxy prune` 重跑失效判定；`prune_routes`
  与确认时的记录快照比对），跳过的记录如实输出原因。

- **畸形的 `health_check` URL 在声明处即被拒绝。** `http://127.0.0.1:abc/x` 与
  `http://[::1` 能通过前缀校验，然后在 `probe()` 里炸出裸 ValueError——前台 `up`
  直接 traceback，项目模式 worker 静默退出。现在 `devproxy.toml` 解析与 CLI 选项都按
  既有的 usage/config 错误拒绝；就绪等待改用单调时钟（墙钟跳变不再影响超时窗口），
  探测最多读取 4 KiB 响应体，不再无上限下载。

- **空的 `DEVPROXY_*_DIR` 值在所有地方都视为未设置。** `default_paths()` 读
  `config_dir` / `data_dir` 用的是 `os.environ.get(var, default)`，空串会变成
  `Path("")`——当前工作目录；`state_dir` 与隔离判定早已把 `""` 当未设置。现在全部一致。

- **重定向环境下的 `setup` 不再先跑完 legacy 迁移再拒绝。** 迁移读的是**真实**的
  `~/.config/systemd/user/caddy.service`（`DEVPROXY_*_DIR` 不会重定向它），所以在
  沙箱目录 + 机器上有手写 legacy unit 时，`setup --yes` 过去会先备份、改写并重启真实
  unit，然后才以退出码 4 结束。现在检查提前到迁移之前，提示里给出真实 unit 路径；
  `--allow-ephemeral-trust` 仍可显式放行，没有 legacy unit 的隔离运行不受影响。
  **`uninstall` 补上了同款守卫**：计划会触碰重定向覆盖不到的机器级目标（服务单元、
  DNS drop-in、系统 CA）时，先逐项列出再拒绝（退出码 4）；`--dry-run` 仍可预览。

- **项目模式 `devproxy down` 只停本 `devproxy.toml` 注册的路由。** 此前只按名字匹配，
  在项目 B 里停 `web` 会连带删掉项目 A 正在跑的 `web` 记录、**并向它的进程组发
  SIGTERM** —— 与文档里「别的项目的路由不会被碰」相反。现在要求路由的 `source`
  指向本项目的配置文件（与 `sync` 的 prune 同一规则）；手动路由（`source` 为空）保持不动。

- **`uninstall --purge` 拒绝危险的 `storage` / `caddy_bin` 路径。** 这两项来自
  `config.toml`，此前只校验「是字符串」：写错成 `/`、`~`、`/home`、相对路径或挂载点，
  递归删除会误伤无关目录。现在文件系统根、用户主目录、主目录的父目录、**家目录的
  全部直接子目录**（`~/Documents`、`~/Downloads`）、相对路径与层级过浅的路径都会以
  可读错误拒绝，不做任何删除；删除执行时每个目标都会打印 **resolve 后**的实际绝对
  路径，`rmtree` 中途失败会如实报告 `partially deleted <路径>: <原因>`，而不是一条
  干巴巴的失败消息。

- **`setup` / `trust` 在重定向环境下拒绝执行机器级步骤。** `DEVPROXY_CONFIG_DIR` /
  `DEVPROXY_STATE_DIR` / `DEVPROXY_DATA_DIR` 这几个环境变量会把存储重定向到临时目录
  （测试、agent 的一次性运行），而新初始化的 Caddy storage 会签发一棵**全新的根 CA**
  （序列号随机）—— 机器级信任库却**不会**跟着重定向，于是在那里装 CA 会在
  `/usr/local/share/ca-certificates` 里留下一份垃圾根证书（真实发生过：某天早晨两个
  agent 会话给系统信任库留了两份死证书）。现在 `setup` 和 `trust` 会给出可读原因并
  以退出码 4 拒绝；`--allow-ephemeral-trust` 是显式逃生门。环境变量只是指向默认位置
  的话不触发该检查。

## [0.1.1]（2026-10-30）

### 新增

- **兄弟路由的端口**：同一份 `devproxy.toml` 里的每个应用，都会拿到其它路由的端口
  环境变量 `DEVPROXY_<名字>_PORT`（`api` → `DEVPROXY_API_PORT`）。一个项目的端口现在
  在**任何应用启动之前**就全部分配好，前端因此不必写死后端端口：

  ```toml
  [[routes]]
  name = "api"
  command = ["sh", "-c", "uv run uvicorn app:app --port $PORT"]

  [[routes]]
  name = "web"
  command = ["sh", "-c", "cd frontend && BACKEND_PORT=$DEVPROXY_API_PORT npm run dev"]
  ```

- 命令里引用了本文件没有声明的路由，会在**读文件时**直接报错
  （`route 'web' uses $DEVPROXY_API_PORT, but no route 'api' is declared in this file
  (devproxy only exports the ports of this project's routes)`）。
- 被引用的兄弟路由换了端口时，握着过期指针的应用会被**用新端口重启**
  （`↻ restarted web -- sibling port changed (DEVPROXY_API_PORT: 49435 -> 51717)`），
  而不是悄悄代理到一个死端口。这类应用是「坏的」，不是「和声明不一样」，所以 `up`
  直接收敛它，不用再手工 `down` + `up`。而**声明变了**（命令不同、端口钉死）仍然
  只报告：要不要用新定义换掉正在跑的应用，是你的决定。
- `devproxy init` 在「前端 + 后端」的仓库里会生成**两条路由**并自动接线：前端在
  `frontend/` / `web/` / `client/` / `ui/` 里找，生成 `<API 名>-web` 路由；前端命令
  拿到 API 的动态端口（注入到它自己的配置读取的那个变量里），外加自己的域名
  （`__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS`，否则 Vite 6 对陌生 Host 头回 403）。

### 修复

- `devproxy init` 不再把跑**多条命令**的 dev 脚本
  （`concurrently 'vite …' 'node server.js'`）替换成单独调 vite —— 第二个进程被无声
  丢掉了。现在这类脚本按原样启动，并提示追加的 `--port` 可能盖不住写死的端口。
- 前台 `devproxy up` 在命令用到了没有路由提供的 `DEVPROXY_<名字>_PORT` 时会警告：
  那个变量会展开成空串，应用会指向无处。

- `devproxy init` 不再生成 devproxy 自己拒绝加载的文件：没有可猜命令的项目会得到
  `command = []`，`devproxy up` 直接报错「command must be a non-empty array」。
  现在写入的是一个占位命令（`python3 -m http.server`，监听 `$PORT`），文件永远可加载、可启动。
- 项目的 dev 脚本跑的是 vite 时（`"dev": "vite --port 5174"`），`devproxy init`
  改为直接调用 vite：给脚本追加 `--port $PORT` 并不能可靠覆盖写死的端口，
  而命令行参数一定可以。

- `devproxy up` 不会把同一个端口分给同一批次的两个路由 —— 操作系统可能刚释放
  一个端口就再次发出来，第二个应用会 bind 失败。
- `devproxy init --name <名字>` 不再写出指向旧（按目录名派生的）路由名的文件：
  devproxy 会把它当成引用了不存在的路由而拒载。
- `devproxy trust` 现在会清理前身 `devp` 脚本留在信任库暂存目录里的 root-only
  CA 副本。那份副本是用 `cp` 装的，源文件的 0600 权限跟了过去，所有遍历信任库
  目录的工具（mise 会读每个 `*.pem`）都会报 "permission denied"，而指纹比对
  却一直说「已信任」。
- PyPI 页面恢复正常显示：README 的图片与文档链接改成绝对地址（相对路径在
  PyPI 上没有解析基准）。

## [0.1.0]（2026-10-27）

### 新增

- `devproxy logs <名字> --edit`（短选项 `-e`）：用 `$EDITOR` 打开日志文件。
  没设 `EDITOR` / `VISUAL` 时依次探测 `vim` / `vi` / `nano`。
- `devproxy logs --list` 逐条给出日志文件的**完整路径**（不用自己拼）。
- `devproxy ls` / `ps` 按**应用名升序**输出 —— 路由表是集合，输出稳定可预期。
- shell 补全：`devproxy --install-completion`（bash / zsh / fish / powershell），
  并补上参数值域（`logs` / `down` 补路由名与服务名）。
- `devproxy uninstall`：停服务、移除单元、删 DNS 路由，可选连 CA 一起卸
  （`--remove-ca` / `--purge`），默认保守保留你的配置与站点。
- `devproxy init`：在项目里生成 `devproxy.toml`（PHP / Node / Makefile 项目都能用）。

### 变更

- **默认语言改为英文**：CLI 输出、错误消息、代码注释与文档统一用英文；
  中文文档仍以**完整镜像**的形式维护在 `docs/zh-CN/` 下（以及 `README.zh-CN.md`）。
- 命令面对齐 **docker compose**：项目级操作统一为 `up` / `down` / `ps` / `logs`，
  原来的 `sync` / `stop` 并入 `up` / `down`。
- `devproxy logs` 在项目目录里裸跑 = 跟**本项目全部应用**（多个应用时每行带彩色标签）。

### 修复

- **macOS**：`sync` 不再把**还在跑**的应用拆了重建 —— 存活判定读的是 `/proc`，
  而 macOS 没有它，于是每个活着的应用都像死了。
- **macOS**：后台应用的孙子进程又能被清理了。那边整个进程组清理被跳过
  （没有 `WNOWAIT`，leader 在清组之前就被回收），结果留下一堆野进程。
- **已在真 Mac 上验证**（2026-10-26 / 10-27）：macOS 的整份真机验证清单在一台
  macOS 26.1 上跑完，每一条都有了结论。顺带记下两个行为差异：`security add-trusted-cert`
  在**没有图形会话**时设不上信任标志 —— 所以 `devproxy trust` 得在那台 Mac 自己的
  终端里跑；跑过之后，钥匙串就是**唯一**的信任库 —— 自带 `curl` 也认它
  （不需要往 `/etc/ssl/cert.pem` 里塞 CA）。
- 站点块补 `X-Forwarded-Port` —— 应用的绝对 URL 不再带动态端口。
- 子进程调用加超时：`certutil` 之类卡在密码提示上的进程不再无限写盘
  （曾把 `/home` 撑到 100%）。
- 域名后缀白名单：阻止把整机解析劫持到非预期后缀（如 `.com`）。
  `doctor` / `config` / `selftest`。
