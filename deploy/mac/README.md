# Mac 本机服务定义

本仓库管理 8 个默认和 2 个可选的 launchd 模板。方案 B 启用后默认安装 6 个。
机器上 `~/Library/LaunchAgents/` 里的定义由模板渲染。

## 为什么存在

2026-09-10 盘点发现：这些服务的定义**只活在一台机器的一个目录里**，仓库里一个字
都没有（`capsule-watch` 连名字都没在代码里出现过）。脚本本身一直在 git 里，缺的
是「应该跑什么、多久跑一次、带什么参数」这一半。

后果：这台 Mac 挂了要凭记忆重建；改调度没有历史也没人 review；另一个 actor 不
知道你动过。

## 默认与可选服务

| Label | 频率 | 干什么 | 挂了会怎样 |
|---|---|---|---|
| `claude-mem-guard` | 5 分钟 | 杀 claude-mem 空转 hook（插件 CPU 死循环）+ 同步断路器开关 | 断路器失灵；空转进程烧 CPU |
| `capture-probe` | 2 分钟 | 采集链路 Mac 侧探针，拓扑图数据来源 | 拓扑图变瞎 |
| `claude-mem-upgrade-acceptance` | 2 分钟，定义/版本变化时验收 | 原生信任核验 + 隔离默认预演；失败发飞书 | 升级后验收失败可能漏报 |
| `claude-mem-dual-ingest`（在 `optional/`） | 15 分钟 | 合并新旧两代 claude-mem 库，同步到 NAS 供 refinery 消费 | NAS 侧没有新数据可吃 |
| `capsule-watch` | 每天 9:30 | 胶囊排序有变化时发飞书 | 少一封飞书 |
| `feedback-digest` | 每天 9:35 | 处理反馈待办⑥ | 少一次自动处理 |
| `triage-digest` | 每周日 9:40 | 推观测分诊周报（过滤效果、高/低价值保留率、可省 token），补推漏掉的战役打满通知 | 少一封飞书 |
| `source-drift` | 每天 9:25 | 核对 NAS 源码与 git 提交 | 源码漂移可能漏报 |
| `com.claude-mem.worker` | 常驻 | claude-mem 采集 worker 的**兜底看门人** | 见下 |

采集探针、同步和守护属于链路；胶囊与反馈作业产出报表；升级验收独立运行。

周报 `weekly-report` 已于 2026-10-14 迁到 NAS（compose 服务 `weekly_report`，T-0269）：
数据和凭据都在 NAS，Mac 端从 2026-08-23 之后再没产出过一份报告。已装在 Mac 上的旧作业
要手工卸掉：`launchctl bootout gui/$UID/com.kg-hub.weekly-report`，再删
`~/Library/LaunchAgents/com.kg-hub.weekly-report.plist`（install.sh 不会替你卸）。

旧的单源同步 `claude-mem-ingest` 已于 2026-10-08 退役：双源启用后它每轮只写一行
「已隔离」就退出，而它那行日志曾把探针「同步器跑了几次」的计数撑满。同步作业现在
只有 `claude-mem-dual-ingest`，与新 worker `capture-next` 一起按下文「临时隔离采集」
单独安装。

### 为什么 `com.claude-mem.worker` 在这里

它是 claude-mem 的服务、不是 kg-hub 的，label 也保持 claude-mem 自己的名字——
**必须保持**，这样装上去是替换插件那份，而不是与它并存（并存会有两个 job 各起
一份 worker）。放进来是因为它原本的监管是名存实亡的，而 kg-hub 的采集完全依赖
它产出的数据。

两个独立的根因（2026-09-17 查实）：

1. 旧 plist 写死版本号路径 `13.24.5/…`。插件升到 13.24.23、旧 cache 被回收后，
   program 路径彻底不存在。
2. 更隐蔽：旧 plist 指向的 `worker-wrapper.cjs` 在内层 worker 崩溃时走
   `process.exit(0)`；被 SIGKILL 时退出码是 `null` → 转成 0，正好落进
   `KeepAlive={Crashed:true, SuccessfulExit:false}` 的「不重启」那一档——
   **崩溃反而是唯一不会被拉起的情形**。9-11 15:54 那次 SIGKILL 之后 worker 死了
   10 小时，直到 9-12 01:51 下一个会话的 hook 才把它拉起来。

现在由 `tools/claude_mem_worker_launchd.sh` 现查版本后直接前台 exec
`worker-service.cjs`，`KeepAlive` 改成无条件 `true`。

**它是待机而不是抢占。** worker 靠一个固定端口做单例（`~/.claude-mem/settings.json`
的 `CLAUDE_MEM_WORKER_PORT`）。端口被占就每 5s 重查、原地等，不抢也不空转重启。
有会话在跑时 hook 6 秒就能拉起 worker，比 launchd 的 `ThrottleInterval` 快，常常
抢先——这没关系，有人拉起就行。**launchd 的价值在 hook 够不着的地方：没有任何
会话在跑的时候。** 那正是上面那 10 小时的缺口。

## 方案 B 的安装保护与只读预演

Mac 单独读取本机环境或约定工作树的 `.env` 文件中的 `KG_HUB_PLAN_B`。
可用 `KG_HUB_ENV_FILE` 指定本机配置。文件内只接受单行 `KG_HUB_PLAN_B=active`、
`KG_HUB_PLAN_B=off` 或 `KG_HUB_PLAN_B=shadow`。重复、非法或两处冲突会在重载前中止。
NAS 上的设置不会自动同步到 Mac。

- 未配置、`off` 或 `shadow` 维持原安装范围。已停用任务不应通过改回默认配置重新安装。
- `active` 全量安装不渲染或重载 `capsule-watch` 和 `triage-digest`。点名安装任一停用任务
  或恢复旧战役的作业会拒绝整次请求。原有定义仍在时会报差异，安装器不会删除或卸载。
- 继续保留 `feedback-digest`、采集和探针。可选的 `capture-next` 与
  `claude-mem-dual-ingest` 仍需显式选择。暂停中的战役保持冻结。

以下命令只读预演 `active` 目标。使用同一设备和用户域已有的加载清单，首行是
`PID Status Label`，后续每行包含这三列。可用 `--installed-dir` 指向受控快照，
默认比对当前用户的 LaunchAgents。工具不调用系统作业管理器，不打印参数、凭据或无关任务。

```sh
python3 -B deploy/mac/plan_b.py audit --loaded-list "$PRIVATE_LOADED_LIST"
```

退出码 0 表示清单与模板的保留、停用和可选范围一致。1 表示有差异、仍见战役恢复作业
或缺少加载清单，2 表示输入无效或读取失败。按标签核对只能证明快照里的登记状态，
还需核实采样时间、设备、实际命令和采集健康。外部自动化与战役租约单独核查。

## 发布和安装范围

`kg-hub-mac` 的正式批次负责客户端、锁定的评测组合、项目技能和共享快照。
切换客户端指针不会替换已安装的 plist 或卸载已加载的作业。调整 LaunchAgents
需要独立的受控变更和设备回执。变更前保留私有备份，变更后重新比对模板、安装文件和
加载清单，核对采集与反馈仍正常。回退客户端时保持已停任务冻结。

`deploy/mac/install.sh --check` 仅核对文件。经授权安装时，`deploy/mac/install.sh`
会渲染并重载默认范围，带标签参数时仅处理指定模板。不要用全量安装来停作业。

### 让本机的 kg_hub MCP 用上新代码

本机会话里的 `kg_hub` 工具不跑仓库代码：共享 muxcp（launchd `com.local.muxcp-shared`，
监听 `127.0.0.1:8899`，配置 `~/.config/muxcp/shared.yaml`）通过 `~/.config/muxcp/bin/run-kg-hub.sh`
拉起 `~/.local/share/kg-hub/venv/bin/python ~/.local/share/kg-hub/current/mcp_server.py`。
Qoder IDE 另有自己拉起的一份 muxcp，归 Qoder 管，不在这里。

改了 `mcp_server.py`（或它导入的模块）要三步才生效：

1. **发布**。经 `kg-hub-mac` 独立批次发布并核验 `current/` 指向的客户端。
2. **整体重启共享 muxcp**：`launchctl kickstart -k gui/$(id -u)/com.local.muxcp-shared`。
   muxcp 的子进程死了不会被单独拉起（只会报 transport closed），只能整体重启。
   **这会让本机所有会话的 muxcp 工具短暂断开**，playwright 的浏览器状态也会丢 —— 先问用户。
3. **直接对 8899 验证**：发 `initialize` 再发 `tools/list`，看新工具或新参数在不在。
   不要拿会话里看到的工具清单当证据：那是连接时缓存的，重启后不会刷新。

2026-09-20 之前，这 8 个作业的 plist 直接指向开发工作树 —— 于是"改完即生效"，
而那不是优点，是**没有发布这一步**的另一种说法：在分支里改不生效、所有会话被迫
在同一棵树上直接改生产、脚本还可能正被执行时被原地改写（sh 边读边执行、字节偏移
错位崩溃，见本仓库 `a5325e0`）。

## 占位符

模板里不存绝对路径也不存机密：

- `__CODE__` → 发布产物目录 `~/.local/share/kg-hub/current`，**生产的代码来源**
- `__VENV__` → 解释器环境 `~/.local/share/kg-hub/venv`。它是**环境**不是代码，
  不进 git archive，所以住在产物之外（内容由 `deploy/nas/requirements.txt` 决定）
- `__GITREPO__` → 开发工作树。**只有 `source-drift` 用得上**，而且是作为输入数据：
  它的职责就是比对 git 仓库，而发布产物里没有 `.git`
- `__HOME__` → `$HOME`
- `@KG_HUB_FEISHU_WEBHOOK@` → 从 `<repo>/.env`（0600、已 gitignore）或同名环境变量取

机密同样不进产物：`claude_mem_guard.sh` 默认读 `$SCRIPT_DIR/../.env`，那是工作树
布局的假设，在产物里不存在，会**静默**拿不到 webhook。所以它的 plist 显式给
`KG_HUB_ENV_FILE` 指到 `~/.config/kg-hub/.env`。

取不到机密就**拒绝安装那一个**，不会装一个带着 `@VAR@` 字面量的坏 plist 上去。

## 依赖

**只有一份清单：`deploy/nas/requirements.txt`**（73 个，全部钉版本）。Mac 的 venv
用的就是它，`tests/test_mac_agents.py` 每次跑都会比对一遍，漂了就报。

> 目录名叫 `nas/` 但两边共用，是历史遗留。**没有第二份 mac/requirements.txt**：
> 2026-09-10 我一度加过一份 freeze，随后核实两边逐包逐版本完全一致——两份内容
> 相同的清单不会带来任何好处，只会给真正的漂移留一个藏身处。删掉了。
>
> （同一次我还误报过「两边有 5 个包对不上」。那是比对脚本的 bug：venv 那侧把
> 下划线规范成了连字符，清单那侧没有，于是 `docstring_parser` 和
> `docstring-parser` 被当成两个包。实际差异为零。）

## 没有备份目录

源在 git 里，任何一版都能 `git archive` 秒级还原且逐字节一致，所以不留 N 份历史
副本。这一点和 Docker 不同：镜像重建要几分钟且未必产出同样的字节（依赖解析、基础
镜像都会漂），那边才需要留旧镜像。

## 临时隔离采集（仅显式启用）

`optional/` 中的 `com.claude-mem.capture-next` 和
`com.kg-hub.claude-mem-dual-ingest` 不随默认安装启用。必须完成
claude-mem 的隔离交接准备后，按完整 Label 单独安装。

新 worker 使用 `~/.claude-mem-next` 和主干发布产物
`~/.local/share/claude-mem/current`；没有准备好的数据库世代时拒绝启动。
双源同步使用 `~/.kg-hub/state/claude-mem-sources.json` 和持久汇总库
`claude-mem-aggregate.db`。先初始化汇总库，再原子写入
`claude-mem-dual-active.json`，最后安装双源同步作业。启用标记存在时，
旧单来源同步脚本在同一互斥锁内退出，防止旧计划任务覆盖新数据。
该汇总库是编号映射的持久状态，不能删除后自动重建。

旧 worker 不重启；`claude-mem-legacy-preserved.json` 保留期间，补丁守护
仅维护客户端文件，禁止自动重启。隔离交接流程详见 claude-mem 的
`deploy/ISOLATED-CAPTURE.md`；任何不确定交付均保留，不自动重试。

## Codex / claude-mem 升级后的告警验证

自动验收由 `com.kg-hub.claude-mem-upgrade-acceptance` 每 2 分钟检查生效版本/定义变化，
只运行默认预演并在失败时告警；手动立即验收用
`python3 ~/.local/share/kg-hub/current/tools/claude_mem_upgrade_acceptance.py --force`。

显式运行 `python3 ~/.local/share/kg-hub/current/tools/drill_codex_hooks.py --live`，
可在独立临时状态中验证未批准/hash 失效的异常和恢复通知，不影响真实采集和生产
告警队列。不加 `--live` 仅预演，不发飞书。依赖、回执和失败处理见
[Hook 运维文档](../../docs/HOOK-INVENTORY.md#升级后的一键隔离告警演练)。


失败告警通道也可独立演练：
`python3 ~/.local/share/kg-hub/current/tools/drill_upgrade_acceptance_failure.py` 默认
只做本地模拟；`--send-feishu` 才发一条标注演练的失败告警，并只读核验 NAS。
重试、去重、恢复静默和回执范围见
[升级验收失败演练](../../docs/HOOK-INVENTORY.md#升级验收失败的可重复隔离演练)。
