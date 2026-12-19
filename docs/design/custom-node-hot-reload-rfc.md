# 自定义工作流节点与热加载机制 RFC

2026-12-19 · RFC 提案 · 关联路线图 [#251](https://github.com/liuzhao1225/YouDub-Desktop/issues/251) · 代码基线 `origin/main` (`29e75de6`)

> 说明：本仓库早期的 [Cordis 插件架构](cordis-plugin-architecture.md) 与 [节点工作流实现设计](workflow-node-implementation.md) 基于已退役的 Node/Cordis 宿主编写。本文面向 `v0.1.0+` 纯 Python FastAPI 后端（`backend/app/server/`）与 React/Vite 前端（`apps/web/`）架构，给出自定义工作流节点与免重启热加载的最小解耦边界与实施规范。

## 1. 背景与范围

社区与内测用户存在两类高频扩展需求：

1. **跨机 / 自建推理服务接入**：例如在 macOS 桌面端编排工作流，将配音或识别步骤委托给局域网 Windows GPU 主机部署的 `vllm-omni[indextts2]`、`index-tts-api`、`mlx-audio.server` 或本地 FunASR HTTP 服务。
2. **自定义前后处理节点**：例如自定义术语替换、字幕样式/双语排版、特定平台的音视频封装等。

在主仓库为每个私有推理协议内置硬编码节点会持续抬高维护成本。通过标准化的端口 `schemaId` 与声明式节点清单，社区只需编写最小适配器即可复用现有 DAG 调度、人工审校（`autoContinue: false`）、产物登记与前端画布。

### 明确范围与非目标

- **本 RFC 覆盖**：本机 `<data_dir>/custom_nodes/` 扫描发现、声明式清单校验、子进程隔离执行、免重启热加载（`POST /api/node-types/reload` + SSE 刷新）、任务快照隔离与资源预检边界。
- **首阶段非目标**：在线插件商店/自动远程拉取、OS 级权限沙箱、自定义前端 React 代码热替换（UI 继续复用现有数据驱动画布与 `ConfigEditor`）、循环图或嵌套子工作流。

## 2. 现有代码耦合点与解耦边界

经核对 `origin/main` 源码，前端画布与参数表单已具备高度数据驱动能力，核心耦合集中在后端 4 个模块：

| 模块 | 当前耦合点 | 目标解耦边界 |
| --- | --- | --- |
| `backend/app/server/workflows.py` | `build_node_types(settings, resources)` 静态组装内置节点（仅 `youdub.translate` / `youdub.translateCover` 动态遍历 `settings.config`）；`validate_workflow_document()` 按 `(type, version, providerId)` 查表 | 抽离 `NodeRegistry` 合并内置节点与 `CustomNodeRegistry.node_types()`；`validate_workflow_document()` 保持按 `NodeTypeDefinition` 通用校验（内置特判继续仅限 `youdub.*` 节点） |
| `backend/app/server/dag.py` | `TaskRunner._execute_node()` 以 `if ntype == ...` 硬编码分发，其余落入 `_run_stage_subprocess()`；`has_dubbing`、`synth_node`、`speechAudio` 片段产物登记均硬编码检查 `n["type"] == "youdub.synthesize"` | 将自定义节点分发委托给统一执行器；**将 `speechAudio` 片段产物登记与 `has_dubbing` 判定改为按输出端口 `schemaId == "youdub.speechAudio/v1"` 与边连接推导**，使自定义 TTS 节点可直接替换内置 `youdub.synthesize` 并无缝衔接 `youdub.mix` / `youdub.align` |
| `backend/app/server/stage_worker.py` | `execute_spec(spec)` 通过 `if op == ...` 硬编码分发内置阶段 | 保持 `stage_worker.py` 专注内置媒体/ML 阶段；自定义 Python 节点复用相同的 `<spec.json> <result.json>` 文件契约与 stdout NDJSON 进度协议，经独立薄入口 `custom_node_worker.py` 拉起 |
| `backend/app/server/resources.py` | `_requirement_for_selection()` 对未知 `providerId` 默认返回 `ready: True`；`check()` 在 `selected_models` 为空时回退展示全部内置模型（第 1531 行） | `selections_for_document()` 与 `_requirement_for_selection()` 查询 `CustomNodeRegistry` 获取自定义节点真实就绪态与缺失依赖说明；当工作流仅含自定义节点时，`check()` 不误报内置模型列表 |
| `backend/app/server/api.py` & `events.py` | `GET /api/node-types` 直接调用 `build_node_types()`；`EventHub` 目前发送 `task.updated` / `resources.updated` / `providers.updated` / `settings.updated` | 新增 `GET /api/custom-nodes` 与 `POST /api/node-types/reload`；重载成功后经 `EventHub.publish("node_types.updated", ...)` 通知前端 |
| `apps/web/src/plugin/contracts.ts` & `apps/web/src/runtime/features.tsx` | `NodeTypeDefinition` 已完整驱动 `workflow-canvas.tsx`、`workflow-utils.ts`（`canConnect` / `recommendNodes`）、`schema-form.tsx`；`features.tsx` 仅监听 `resources.updated` 与 `providers.updated` 刷新 `/api/node-types` | `NodeTypeDefinition` 增加可选 `origin?: 'builtin' | 'custom'` 与 `pluginId?: string`（完全向后兼容）；`features.tsx` 订阅 `node_types.updated` 并在 `POST /api/node-types/reload` 后自动失效 `/api/node-types` 与 `/api/custom-nodes` |

```mermaid
flowchart LR
  Dir["<data_dir>/custom_nodes/*/node.json"] --> Reg["CustomNodeRegistry (扫描/校验/热重载)"]
  Builtin["workflows.py 内置节点"] --> Merge["GET /api/node-types"]
  Reg --> Merge
  Reg --> Hub["EventHub: node_types.updated"]
  Hub --> Web["apps/web: features.tsx 刷新缓存"]
  Merge --> Web
  Reg --> Res["resources.py: check_document()"]
  Reg --> Runner["dag.py: TaskRunner"]
  Runner --> BuiltinSub["stage_worker.py (内置阶段)"]
  Runner --> CustomSub["custom_node_worker.py (自定义子进程)"]
```

## 3. 目录结构与声明式清单（`node.json`）

### 3.1 目录布局

自定义节点统一置于用户工作区数据目录 `<data_dir>/custom_nodes/` 下，每个一级子目录对应一个独立插件包：

```text
<data_dir>/custom_nodes/
  indextts-http/
    node.json          # 必需：声明式元数据、端口契约、configSchema 与运行时配置
    handler.py         # python_subprocess 模式必需：执行入口
    requirements.txt   # 可选：插件私有 Python 依赖
    .venv/             # 可选：插件独立虚拟环境（存在时优先于受管 compute_python）
```

### 3.2 命名空间与冲突规则

- **强制前缀**：自定义节点的 `type` 与 `providerId` 必须以 `custom.<plugin_id>.` 开头（或单一节点包直接使用 `custom.<plugin_id>`），`<plugin_id>` 仅允许 `[a-z0-9][a-z0-9_-]{1,48}`。
- **禁止覆盖内置节点**：凡声明 `youdub.*` 或与内置 `providerId`（`whisper`、`qwen_asr`、`voxcpm`、`voxcpm_mlx`、`demucs`、`qwen`、`qwen_forced_aligner`、`youdub.media`、`youdub.download`）冲突的清单一律标记为校验失败，绝不静默覆盖内置实现。
- **同包多节点支持**：`node.json` 可通过 `nodes[]` 导出多个节点（例如同一推理服务同时提供 ASR 与 TTS 节点），包内每个 `(type, version, providerId)` 必须唯一。

### 3.3 `node.json` 契约示例

`node.json` 直接对齐 `apps/web/src/plugin/contracts.ts` 的 `NodeTypeDefinition` 字段，确保 `/api/node-types` 合并后无需前端特判即可渲染：

```json
{
  "manifestVersion": 1,
  "id": "indextts-http",
  "version": "1.0.0",
  "name": {
    "default": "IndexTTS2 HTTP",
    "translations": { "zh": "IndexTTS2 远程配音" }
  },
  "runtime": {
    "kind": "python_subprocess",
    "entry": "handler.py",
    "python": "auto",
    "gpuExclusive": false,
    "timeoutSec": 1800
  },
  "nodes": [
    {
      "type": "custom.indextts-http.synthesize",
      "version": "1.0.0",
      "label": {
        "default": "IndexTTS2 Dubbing",
        "translations": { "zh": "IndexTTS2 配音" }
      },
      "category": "tts",
      "providerId": "custom.indextts-http",
      "operation": "custom.indextts-http.synthesize/v1",
      "execution": "remote",
      "inputs": [
        {
          "id": "transcript",
          "label": { "default": "Transcript", "translations": { "zh": "识别文稿" } },
          "kind": "json",
          "acceptedSchemaIds": ["youdub.transcript/v1"],
          "required": true
        },
        {
          "id": "translation",
          "label": { "default": "Translation", "translations": { "zh": "译文文稿" } },
          "kind": "json",
          "acceptedSchemaIds": ["youdub.translation/v1"],
          "required": true
        },
        {
          "id": "references",
          "label": { "default": "References", "translations": { "zh": "参考音频" } },
          "kind": "json",
          "acceptedSchemaIds": ["youdub.speakerReferences/v1"],
          "required": false
        }
      ],
      "outputs": [
        {
          "name": "speechAudio",
          "label": { "default": "Speech Audio", "translations": { "zh": "配音音频" } },
          "kind": "json",
          "schemaId": "youdub.speechAudio/v1",
          "required": true
        }
      ],
      "configSchema": {
        "type": "object",
        "required": ["endpointUrl"],
        "properties": {
          "endpointUrl": {
            "type": "string",
            "default": "http://127.0.0.1:8080/v1/audio/speech",
            "x-title": { "default": "Service URL", "translations": { "zh": "服务地址" } }
          },
          "secretKeyName": {
            "type": "string",
            "default": "",
            "x-title": { "default": "Credential Key (Optional)", "translations": { "zh": "凭据键名（可选）" } }
          }
        }
      },
      "defaults": {
        "endpointUrl": "http://127.0.0.1:8080/v1/audio/speech",
        "secretKeyName": ""
      },
      "ui": {
        "quickFields": ["endpointUrl"]
      }
    }
  ]
}
```

### 3.4 可互操作的标准端口 `schemaId`

自定义节点只要使用现有 `backend/app/server/workflows.py` 的标准 `schemaId`，即可通过 `workflow-utils.ts:canConnect()` 与 `validate_workflow_document()` 自动接入任意内置流程：

| 类别 | `kind` | 标准 `schemaId` | 典型上下游节点 |
| --- | --- | --- | --- |
| 媒体文件 | `artifact` | `video/mp4/v1`、`audio/file/v1`、`audio/wav/v1`、`application/x-subrip/v1`、`image/jpeg/v1`、`image/png/v1`、`image/file/v1`、`file/v1` | 下载、准备媒体、人声分离、字幕导入、封面翻译、导出 |
| 结构化数据 | `json` | `youdub.mediaInfo/v1`、`youdub.transcript/v1`、`youdub.translation/v1`、`youdub.speakerReferences/v1`、`youdub.speechAudio/v1`、`youdub.dubbedTimeline/v1`、`youdub.alignedSubtitles/v1`、`youdub.coverMeta/v1` | 识别（ASR）、翻译（LLM）、参考音频提取、语音合成（TTS）、混音、对齐、导出 |

**关于 `youdub.speechAudio/v1` 的通用产物规范**：

当前 `dag.py` 在 `youdub.synthesize` 完成后会扫描 `outputs["speechAudio"]["segments"][*]["artifactPath"]`，逐段登记为任务产物并写入 `seg["audio"] = {"id": art["id"], "schemaId": "audio/wav/v1"}`，同时下游 `youdub.mix` 与 `youdub.align` 依赖 `speechClipPaths` 读取切片文件。解耦后，只要任一节点声明输出 `schemaId == "youdub.speechAudio/v1"`，`TaskRunner` 均统一执行该切片产物登记与路径解析，不再判断 `node["type"] == "youdub.synthesize"`。

## 4. 执行模式与子进程协议

### 4.1 `python_subprocess`（Phase 1 核心）

自定义节点一律运行在独立子进程中，不以 `importlib` 直接加载进主 FastAPI 进程，避免依赖冲突、内存泄漏或原生扩展崩溃拖垮桌面后端：

1. **解释器选择（`runtime.python`）**：
   - `"auto"`（默认）：若插件目录存在 `.venv/bin/python`（Windows 为 `.venv/Scripts/python.exe`）则优先使用，否则回退 `resources.compute_python()`。
   - `"isolated"`：强制要求插件私有 `.venv`，缺失时在 `resources.check_document()` 报告未就绪。
   - `"managed"`：固定复用 `resources.compute_python()`。
2. **输入/输出与进度线协议（与 `stage_worker.py` 同构）**：
   - 启动方式：`<python> -m backend.app.server.custom_node_worker <spec.json> <result.json>`（由宿主传入插件 `handler.py` 绝对路径，插件仅需导出 `def run(spec: dict, progress: Callable[[float | None, str], None]) -> dict`）。
   - `spec.json` 字段：`nodeType`、`operation`、`workDir`、`config`、`runtimeInputs`、`provider`、`inputFiles`（由 `TaskRunner._collect_node_inputs_for_exec()` 物化为绝对文件路径，涵盖 artifact 与 JSON 端口）。
   - 实时进度：子进程向 `stdout` 逐行输出 `{"event": "progress", "progress": 0.45, "message": "..."}`，由 `TaskRunner._run_stage_subprocess()` 既有解析循环透传为 `task.updated` 与 `task.log`。
   - 返回结果（`result.json`）：
     ```json
     {
       "ok": true,
       "artifacts": { "audio": "output.wav" },
       "outputs": { "transcript": { "language": "zh", "segments": [] } }
     }
     ```
   - 取消与资源锁：完全复用 `TaskRunner._active_procs` 与 `_terminate_process_tree()` 的进程组终止机制；当 `runtime.gpuExclusive` 为 `true` 时，执行前获取 `TaskRunner._gpu_lock`，为 `false`（如调用远端 HTTP 服务）则不占用本机 GPU 互斥锁。

### 4.2 外部 HTTP / OpenAI 兼容推理服务接入（`http_adapter` 与模板策略）

面向自建 `vllm-omni[indextts2]`、`index-tts-api`、`mlx-audio.server` 或局域网 FunASR HTTP 服务的用户，遵循奥卡姆剃刀原则分两步推进：

- **Phase 1**：统一通过 `python_subprocess` 运行几十行标准 `handler.py`（仅依赖受管环境已有的 `httpx` / `soundfile`），随仓库提供 2 个开箱即用的官方参考模板，避免在需求未收敛前设计脆弱的声明式 HTTP 模板 DSL。
- **Phase 2（按真实社区模板归纳）**：待 2～3 类外部 HTTP TTS / ASR 协议形态稳定后，再评估抽离轻量的内置 `http_adapter` 运行时（统一处理重试、超时、代理 `settings.config.proxy_url` 与 multipart 上传）。

## 5. 热加载与任务快照隔离

### 5.1 `CustomNodeRegistry` 与故障隔离

新增 `backend/app/server/custom_nodes.py`，负责维护 `<data_dir>/custom_nodes/` 的内存快照：

- **原子替换**：`reload()` 在后台线程完整扫描并校验所有子目录，生成不可变快照对象 `CustomNodeCatalog(entries, node_types, errors, loaded_at)`，再通过锁原子替换当前引用。
- **单插件故障隔离**：任一插件出现 `node.json` JSON 语法错误、缺少必填字段、非法 `schemaId`、命名空间越界或 `handler.py` 缺失时，仅记录到该插件的 `status = "error"` 与 `diagnostics` 列表中，继续加载其余健康插件，绝不阻断内置工作流。
- **数据目录切换联动**：`PATCH /api/settings` 变更 `data_dir` 时自动触发一次 `CustomNodeRegistry.reload()` 并发布 `node_types.updated`。

### 5.2 HTTP API 与前端缓存刷新

| 接口 | 方法 | 职责 |
| --- | --- | --- |
| `/api/node-types` | `GET` | 返回内置节点 + 健康自定义节点的合并列表（保持 `{ "items": NodeTypeDefinition[] }` 契约不变） |
| `/api/custom-nodes` | `GET` | 返回所有扫描到的自定义插件元数据、目录路径、状态（`ready` / `error` / `disabled`）与诊断信息 |
| `/api/node-types/reload` | `POST` | 重新扫描 `<data_dir>/custom_nodes/`，原子更新注册表，经 `EventHub.publish("node_types.updated", {"count": ...})` 广播并返回最新摘要 |
| `/api/custom-nodes/{plugin_id}/enabled` | `PATCH` | 启用或禁用指定插件（持久化至 `settings.config` 的 `disabled_custom_nodes: list[str]`），随后广播 `node_types.updated` |

前端 `apps/web/src/runtime/features.tsx` 需补两处最小改动：
1. 在 `events.on('node_types.updated', ...)` 中刷新 `/api/node-types`、`/api/custom-nodes` 并使 `resourceChecks` 失效。
2. 在 `request()` 拦截器中，对 `/api/node-types/reload` 与 `/api/custom-nodes` 的非 `GET` 请求同步触发上述查询刷新。

### 5.3 运行中任务快照隔离

`TaskRunner.start_task()` 创建任务时已经持久化 `graphSnapshot`。为确保热加载、编辑或禁用插件不中断运行中的任务：

1. 在任务创建时，为图中出现的每个自定义节点写入不可变的执行快照（`customNodeSnapshots`：包含 `pluginId`、`version`、`entryPath`、`pythonPath`、`runtime` 与 `manifestSha256`）。
2. `TaskRunner._execute_node()` 执行既有任务时优先读取该任务冻结的 `customNodeSnapshots`，并校验目标入口文件仍位于 `<data_dir>/custom_nodes/<plugin_id>/` 下。
3. 新建任务、工作流编辑与 `rerun`（以最新图重新运行）使用当前最新 `CustomNodeRegistry`。若工作流引用了已删除或被禁用的自定义节点，画布与 `validate_workflow_document()` 明确返回 `UNKNOWN_NODE_TYPE` 诊断，允许用户查看、替换节点或导出文档。

## 6. 安全与信任边界

1. **显式信任提示**：自定义节点拥有本机用户进程权限。UI 的导入与管理入口必须展示明确警示（仅导入可信来源代码），提供单插件禁用开关，且工作流 JSON 导入永远只加载图结构，不会自动安装或执行任何插件代码。
2. **路径穿越防护**：
   - 清单中的 `runtime.entry` 经 `Path.resolve()` 后必须严格位于 `<data_dir>/custom_nodes/<plugin_id>/` 内部（禁止 `..` 逃逸或指向外部的符号链接）。
   - 子进程返回 `result.json` 中的所有 `artifacts` 路径与 `speechAudio.segments[*].artifactPath`，经 `Path.resolve()` 后必须严格位于该节点专属 `workDir` 内部，防止恶意节点把任意本机文件登记为任务产物并暴露给下载接口。
3. **凭据隔离**：
   - `node.json` 与 `.workflow.json` 禁止存放明文 API Key。
   - 节点如需远端凭据，通过 `config` 中的 `secretKeyName` 引用受管 `SettingsStore.secrets` 条目；宿主仅在子进程启动时通过受控环境变量（如 `YOUDUB_CUSTOM_SECRET`）注入对应值，绝不写入 `stage_spec.json` 或 `task.log`。
4. **可观测与超时保护**：子进程 `stderr` 实时汇入 `task.log`；支持清单声明 `timeoutSec`（附宿主上限保护），超时后按取消路径终止整个进程组并返回 `STAGE_TIMEOUT`。

## 7. 分阶段实施路线与验收标准

### Phase 1：最小可运行注册表与热加载闭环

1. **后端解耦与注册表**：
   - 新增 `backend/app/server/custom_nodes.py`（`CustomNodeRegistry`、清单校验、路径安全校验）与 `backend/app/server/custom_node_worker.py`。
   - 改造 `workflows.py`、`dag.py`、`resources.py`、`api.py`，打通 `GET /api/node-types`、`GET /api/custom-nodes`、`POST /api/node-types/reload` 与 `node_types.updated` SSE。
   - 消除 `dag.py` 中 `youdub.synthesize` 节点类型硬编码，改为按 `youdub.speechAudio/v1` 端口契约登记配音片段。
2. **前端缓存接入**：
   - `apps/web/src/plugin/contracts.ts` 补可选 `origin` / `pluginId` 字段；`apps/web/src/runtime/features.tsx` 接入 `node_types.updated` 事件刷新。
3. **验收标准**：
   - 单元测试覆盖：合法插件加载、坏清单隔离、命名空间冲突拒绝、路径穿越拒绝、`speechAudio` 自定义 TTS 节点串联 `youdub.mix`、热重载期间运行中任务不受影响、取消终止子进程树。
   - 真实入口端到端验证：向 `<data_dir>/custom_nodes/` 放入示例节点 → 调用 `POST /api/node-types/reload` → 前端无需重启即可在画布添加连线并跑通完整任务。

### Phase 2：官方参考模板与管理界面

1. **官方参考模板**（置于仓库 `examples/custom_nodes/` 或独立模板目录，不进入默认安装依赖）：
   - 模板 1：外部 HTTP 语音克隆节点（适配 `vllm-omni[indextts2]` / `index-tts-api` / `mlx-audio.server`，消费 `youdub.transcript/v1` + `youdub.translation/v1` + `youdub.speakerReferences/v1`，输出 `youdub.speechAudio/v1`）。
   - 模板 2：外部 HTTP ASR 节点（适配本地 FunASR / OpenAI 兼容 `/v1/audio/transcriptions`，消费 `audio/wav/v1`，输出 `youdub.transcript/v1`）。
2. **工作流库管理入口**：在工作流页面提供「自定义节点管理」抽屉（查看已扫描插件、诊断错误、一键重载、打开 `custom_nodes` 目录、启停开关与安全提示）。
