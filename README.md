# kg-hub — 个人 AI 中央知识图谱

> **维护者**：jingmiao@liblib.ai（Lovart）
> **起始**：2026-05-14
> **运行方式**　NAS 服务与 Mac 客户端分开发布。[原文优先的切换与回退手册](docs/plan-b.md) 说明可选模式、来源边界与验收。实际采集状态以最新回执为准。
> **父项目**：claude-mem（`/Users/mac/work-ai/claude-mem`）

> ℹ️ **历史说明**：早期为绕过 FalkorDB 混合检索吞吐问题用过 `add_episode(skip_extraction=True)`
> 的本地 patch，**现已移除**——根因已由「边去重改纯向量（cosine-only）」根治，canonical
> 文档走完整抽取。详见 [`docs/incident-retrospective.md`](docs/incident-retrospective.md)。

## 一句话

把分散在多设备 / 多 IDE / 多 project 上的 claude-mem 本地 observations，**汇聚成一个中央知识图谱**，让所有 AI 工具通过 MCP 做跨设备跨项目的 RAG。

## 📍 资源总索引（single source of navigation）

> **本 README 是 kg-hub 所有资料的统一入口。** 约定:**代码 / 配置 / 可 diff 的文档以本仓库为准;叙事性长文复盘同步存档到飞书文档**。两处在此互相指向。

| 资源 | 位置 |
|---|---|
| **代码仓库** | `commiao/kg-hub`（本仓库，remote `origin` = `git@github-commiao:commiao/kg-hub.git`）|
| **claude-mem 集成手册（独立 repo）** | https://github.com/commiao/claude-mem-integration-cookbook — 跨平台 / 跨 IDE 部署 claude-mem 的 cookbook（kg-hub 上游数据源） |
| **飞书归档文档** | https://my.feishu.cn/docx/El2odQ8nBoZ9EuxnH3ec95annPd |

**仓库内关键文档**

| 主题 | 文件 |
|---|---|
| ⚡ **5 分钟速读版**（先看这个建立整体认知） | [`OVERVIEW.md`](OVERVIEW.md) |
| 🌐 全栈架构总览（kg-hub + claude-mem + cookbook + cc-switch + muxcp 详细版） | [`ARCHITECTURE.md`](ARCHITECTURE.md) |
| 架构与已锁决策（kg-hub 内部） | [`DESIGN.md`](DESIGN.md) |
| 路线图 | [`ROADMAP.md`](ROADMAP.md) |
| 跨平台 / 跨工具对接手册（kg-hub 客户端） | [`docs/INTEGRATION-GUIDE.md`](docs/INTEGRATION-GUIDE.md) |
| 事件复盘 + 最终架构 + 链路 / 能耗修复 | [`docs/incident-retrospective.md`](docs/incident-retrospective.md) |
| 通知与监控体系 | [`docs/notification-system.md`](docs/notification-system.md) |
| NAS 部署 / 迁移 | [`deploy/nas/MIGRATION.md`](deploy/nas/MIGRATION.md) |

**Agent meta 规则**（`scope: global` canonical，经 PUSH hook 注入所有工具的新会话；内容与 kg-hub 内部架构无关，是通用 agent 行为准则）

| 规则 | 文件 | 一句话 |
|---|---|---|
| 能力发现 | [`docs/AGENT-TOOL-DISCOVERY.md`](docs/AGENT-TOOL-DISCOVERY.md) | 声明"没有 X 能力"前，MCP 空间和 Skill 空间**都要扫** |
| 证据自检 | [`docs/INVESTIGATION-RULES.md`](docs/INVESTIGATION-RULES.md) | 用分布下结论前，先验采集通道是否健康；看 MAX 不看 COUNT |

**飞书文档收录**（长文存档，与上方 repo 文档一一对应）:通知与监控体系 · 事件复盘 + 最终架构 · 切流量后链路体检与修复 · 能耗复发 + 记忆断流排查 · 跨平台 / 跨工具对接手册。

## 为什么独立成项目

claude-mem 已经把单机/单工具的"工具调用 → 结构化观察"做好了，但它**本质是单机方案**：每台设备一份 SQLite，互不相通。要解决"我的工程记忆跨设备聚合 + 实体关系导航"这个问题，需要在 claude-mem **之上加一层**，且这一层**完全可以独立演进**——它跟 claude-mem 的耦合点只有两个：
- **input**：读 claude-mem 的 SQLite `observations` 表
- **output**：暴露 MCP 接口给所有 IDE（含本机和远程）

所以解耦合做成独立项目。

## 与 claude-mem 的关系

```
┌──────────────────────────────────────────────────────────┐
│ claude-mem (各设备本地)                                   │
│   每台 Mac/NAS 各自一份                                   │
│   写：hook 自动捕获工具调用 → qwen 生成 obs → SQLite       │
│   读：MCP 工具集（search / timeline / get_observations）  │
└──────────────────────┬───────────────────────────────────┘
                       │ (kg-hub 读)
                       ▼
┌──────────────────────────────────────────────────────────┐
│ kg-hub (本项目)                                           │
│   中央 KG (Memgraph)，always-on                           │
│   接收各设备 push                                          │
│   暴露 MCP RAG 接口                                        │
└──────────────────────────────────────────────────────────┘
                       ▲
                       │ (任意 IDE 通过 MCP)
       ┌───────────────┼────────────────┐
       ▼               ▼                ▼
   Claude Code      Cursor          Codex 桌面版
```

## 目录结构

```
kg-hub/
├── README.md          ← 本文件（项目入口、当前状态）
├── DESIGN.md          ← 架构与已做决策（不要重新讨论已决定的事）
├── ROADMAP.md         ← 4 个 Phase 的具体任务清单
└── SESSION-PROMPT.md  ← 新会话开干时直接复制丢给 AI 的 prompt
```

## 当前阶段

✅ **Phase 2 完成（2026-05-17）**：自动化 launchd + 双数据源 + 跨进程 writer 锁。当前 KG 已含 **468 entities / 656 edges / 114 episodes**（仍在 backfill 中，全量完会到 ~3000 entities）。

最近里程碑（时间倒序）：
1. **2026-05-17** Phase 2 收口：
   - 两个 plist 上线（claude-mem 每 15 min + openclaw 每 30 min）
   - `writer_lock` 串行化所有本机 writer（防 entity-dedup race）
   - claude-mem 660 obs 历史 backfill 启动（~5h 后完成）
   - 全量数据 audit：UPPER/lower 边重复 12 对 / File 类型滥用 35.7% / 58.4% 边名 LLM 自创——留待 cleanup
2. **2026-05-17** Kuzu → FalkorDB 迁移：
   - 原因：Kuzu embedded 单写者锁与 Phase 2 自动化定时同步互斥
   - 路径：本机 Docker 开发 → 验证通过 → ACR → NAS（部署 pending）
   - graphiti_client/mcp_server/ingester 全部切换；237 → 235 数据保留率 99%（LLM 重抽差异）
3. **2026-05-15** Phase 1 收口：237/245/31 在 Kuzu，5 个 MCP 工具新会话验证通过
4. **2026-05-14** SPIKE 验证 Graphiti → 决策 9 / 10 / schema v0.2

下一步候选：
- **Phase 3 设计**：OpenClaw 主动 push (`/api/ingest` + idempotency key) / NAS 部署
- **Cleanup**：UPPER/lower 边合并 + File 类型重分类 + 25→56 unclassified 收口
- 详见 [ROADMAP.md](ROADMAP.md)

## 关键决策已锁定（详见 DESIGN.md，新会话不要重开讨论）

| 决策 | 选择 |
|---|---|
| 架构模式 | Local-First + Central Sync（设备本地写 + 异步推中央） |
| 中央存储 | Memgraph（社区版 Docker） |
| 部署位置 | NAS 或 always-on 小机器，走 Tailscale 内网 |
| 实体抽取 LLM | `kg_hub.entity_extract` 业务 key（NAS model-gateway 解析真实模型/凭证） |
| 客户端接入 | MCP（与 claude-mem 同协议） |
| 设备端持久化 | 复用 claude-mem 的 SQLite，本项目只加读取 + push 逻辑 |
| 优先级 | 先做中央，本地 KG 副本（Phase 3）按需后做 |
| **Phase 0 数据源** 🆕 | **OpenClaw 胶囊 + 知识库导出**（不用 claude-mem obs） |

### NAS model-gateway 私网连接（操作者显式执行）

kg-hub 只知道 `kg_hub.entity_extract` 业务 key，不保存供应商模型或 API key。先由操作者创建
共享私网，再同时带 override 启动两个 Compose 项目：

```bash
docker network create model-gateway-private
export MODEL_GATEWAY_PRIVATE_NETWORK=model-gateway-private
docker compose -f /path/to/credvault/deploy/docker-compose.example.yml \
  -f /path/to/credvault/deploy/docker-compose.private-network.yml up -d
docker compose --env-file .env -f docker-compose.yml \
  -f deploy/model-gateway-network.override.yml up -d
```

NAS 项目自己的 `.env`（绝不加载 `~/.claude-mem/.env`）使用
`ANTHROPIC_BASE_URL=http://model-gateway:39000`、`KG_HUB_MODEL_GATEWAY_TOKEN` 独立 caller token
和 `ANTHROPIC_MODEL=kg_hub.entity_extract`。override 引用既有 external network，不创建公网/LAN
端口，也不自动执行。SDK 传输重试和 Graphiti 0.29.0 的语义解析重试都已关闭；一次
`generate_response` 最多一次模型请求，解析/校验失败直接返回业务层。健康检查只读本地
ready 状态，绝不请求模型。

所有生产 ingest、predigest、backfill 与 canonical-doc 路径都会先绑定稳定 operation ID。
中央 messages wrapper 由 namespace、operation ID 和确定性请求摘要派生
`Idempotency-Key`；同一计划任务在 unknown 后重跑会复用同一 key，不会把“结果未知”变成
第二次供应商调用。不同文档/业务操作得到不同 key。

## 不在本项目范围内（明确划线）

- ❌ 不修改 claude-mem 本身（worker / hook / .env / plist 都不动）
- ❌ 不替代 claude-mem 的"自动工具调用捕获"（那是 claude-mem 的事）
- ❌ 不解决 Cursor / Codex 的写记忆缺失（那是上游问题）
- ❌ 不做对话内存（用户输入历史）

## 风险提示

- **数据敏感性**：观察里含路径 / 内部架构 / token 痕迹 → 中央必须严格内网或加密
- **冷启动**：父项目 claude-mem 现在只有 150 obs，建图谱 PoC 够，规模化要等数据涨
- **Schema 演进**：KG schema 设错半年要推倒重来，前期要慢
- **不要陷入完美主义**：实体消解、schema 设计都不可能一次性完美，Phase 路线就是"先跑起来再迭代"

## 故障排查 / 运维提示

按"症状 → 原因 → 处置"组织，半夜被叫醒时照着做。

### 检索全部失败，错误含 `ONNXRuntimeError NO_SUCHFILE ... model_optimized.onnx`

> 2026-10 起服务跑在 NAS 的 Docker 里（`kg-hub-server` 等容器）。早期 Mac 本地服务（launchd
> `com.kg-hub.server`、本机 8080 端口、fastembed 缓存在会被系统清理的 `/var/folders`）已退役，
> 当年的「Mac 上用 `spike-graphiti/.venv` 重下模型、`kill -9` 让 launchd 拉起」不再适用。

- **原因**：嵌入模型（fastembed `BAAI/bge-small-en-v1.5`，即 HF 仓库 `qdrant/bge-small-en-v1.5-onnx-q`）
  放在挂载目录 `/volume2/4T/kg-hub-data/models`（容器内 `/models`）。容器强制离线
  （`FASTEMBED_LOCAL_FILES_ONLY=true`，NAS 连不上 HuggingFace），所以这个目录缺文件或被删，就会报这个错。
- **处置**：在 Mac 上用 fastembed 自己下载一份（目录结构和 fastembed 写出的完全一致，含
  `files_metadata.json`），核对模型哈希后同步到 NAS，再重启容器：
  ```bash
  ~/.local/share/kg-hub/venv/bin/python -c "
  from fastembed import TextEmbedding
  TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir='/tmp/fastembed-seed')"
  # 必须与图里已有向量用的是同一个模型，否则新旧向量对不上、语义检索悄悄变差。
  # 2026-10-15 线上模型的 model_optimized.onnx 指向 blob 51f1bd0addd6e859e42c2c8021a5e5461385bb676a649f4b269aa445449f2431：
  readlink /tmp/fastembed-seed/models--qdrant--bge-small-en-v1.5-onnx-q/snapshots/*/model_optimized.onnx
  rsync -a /tmp/fastembed-seed/ commiao@100.123.208.32:/volume2/4T/kg-hub-data/models/
  ssh commiao@100.123.208.32 'sudo -n /var/packages/ContainerManager/target/usr/bin/docker restart kg-hub-server'
  ```
  哈希不一致说明上游换了模型，**不要同步**，先停下来评估（换模型需要重算全部向量）。
  ⚠️ 不要用 `curl` 直接下载：HuggingFace 已迁到 Xet CAS，macOS 自带 curl 握不上手，要走 Python 库。
- **确认恢复**：在 NAS 上 `curl -s http://127.0.0.1:17171/health` 返回 200，再用 MCP `kg_search` 查一条。

### `/api/ingest` 返回 `writer.lock timeout after 180s`

- **原因**：后台 ingester（`com.kg-hub.claude-mem-ingest.plist`，每 15 分钟跑一次）持锁时间长（10 episodes × ~200s = 33 分钟），server 自身的写入排队超过 180s 上限就失败。该状态会以 `errored` 记入 IngestedKey，**同一 `source_obs_id` 重投会被幂等键拒绝**。
- **处置**：
  - 临时绕过：换一个 `source_obs_id` 重投
  - 检查是不是有 ingester 卡得过久：`lsof ~/.kg-hub/locks/writer.lock`
  - 设计上的根因见 `DESIGN.md` §6 "已接受的限制"

### 查 KG 拿不到结果

- **优先用 `kg_search`（边事实语义搜索）**，不要用 `kg_episode_search`（原始 markdown 全文）。后者对中英混合关键词召回差。
- `kg_search` 走 embedding，能跨语言匹配；`kg_episode_search` 走全文倒排，对分词敏感。
