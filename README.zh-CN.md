# ModelArk 模型方舟

> 中文说明（早期版本，部分细节以英文 [README.md](README.md) 为准）。English README: [README.md](README.md)

个人 AI 开源模型档案馆：**一份 `catalog.yaml` 同时充当"详细索引"和"下载规则"**。
以后新增/替换模型、调整量化档位，只改 `catalog.yaml`；`archive.py` 负责判断"哪些没下、怎么下、下完没"。

```
<项目目录>\
├─ archive.py          主脚本（status / plan / sync / verify / index / scan / cut / state / ui）
├─ ui.py               本地 Web 监控台（只读，浏览器实时看进度/速度/队列）
├─ catalog.yaml        馆藏清单 = 索引 + 驱动规则（唯一需要手工维护的文件）
├─ tape_ledger.yaml    磁带状态台账：记录了哪些来源已切到哪卷磁带（cut 自动写，state 可改）
├─ requirements.txt
├─ ark.cmd             快捷入口（等价于 .venv\Scripts\python.exe archive.py ...）
├─ INDEX.md            脚本生成：人类可读的档案馆总目录（含每个模型的说明/来源/状态）
├─ manifest.csv        脚本生成：机器可读的文件级清单
├─ reports\            scan 报告、sync 日志（sync_tier1_*.log）、ui.log
├─ cuts\               切卷暂存区：cuts\<卷名>\（models\ + index.yaml + README.md + SHA256SUMS）
└─ models\             实际权重存放处
   └─ <category>\<key>\<source_id>\
        ├─ ...模型文件...
        └─ _archive.json  归档标记：revision、文件列表、大小、sha256、时间
```

## 快速开始

```powershell
cd <项目目录>
.\ark.cmd status                       # 总览：每个条目下了没有、多大
.\ark.cmd plan --tier 1                # 演练：档位1（精简档）将下载什么、多大，不联网下载大文件
.\ark.cmd sync --tier 1                # 真正下载档位1；已完成的来源直接跳过（零网络）
.\ark.cmd index                        # 刷新 INDEX.md / manifest.csv
.\ark.cmd verify --hash                # 校验本地文件大小与 SHA256
.\ark.cmd cut --size 2.5T --name T2026-01 --dry-run   # 预览：按分类切一卷 2.5T 磁带的内容（不动文件）
.\ark.cmd cut --size 2.5T --name T2026-01             # 生成 cuts\T2026-01\ 并把这些来源标为"已上磁带"
.\ark.cmd state list                   # 查看磁带状态台账
.\ark.cmd state disk --cut T2026-01    # 整卷改回"在盘/可重新下载"（切出目录还在就自动移回）
.\ark.cmd ui                           # 启动本地监控台 http://127.0.0.1:8765/ （自动开浏览器）
```

`ui` 是只读的本地网页（Python 标准库实现，监听 127.0.0.1:8765）：每 2 秒刷新一次，显示已归档总量/来源数、档位进度、aria2 正在下载的分片与每个分片的速度/ETA、速度曲线、刚完成的来源、后续队列、日志事件，以及可搜索的完整馆藏清单（可切换档位 / 只看未完成）。`ui --port 9000` 可换端口，`ui --no-open` 只起服务不开浏览器。

`sync` 是**可中断、可重跑**的：每个来源下完才写 `_archive.json`；中断后重跑会续传缺口。
`sync` 只处理不到 1 小时前已检查过的"已完整"来源外的情况，完整来源默认不联网；`--check-update` 才会去问上游是否有新提交，`--update` 才会更新到新修订并保留历史记录。

### 子命令一览

| 命令 | 作用 |
|---|---|
| `status` | 列出每个条目各来源的归档状态（未下 / 未标记 / 不完整 / 完整）与体积 |
| `plan [--tier N] [--category C] [--only k1,k2] [--include-optional]` | 只算不下载：解析过滤规则，列出将下载的文件数与精确体积、磁盘余量拦截 |
| `sync ...` | 按清单下载；支持 `--dry-run`、`--include-optional`（含选配原版仓）、`--update`、`--check-update` |
| `verify [--hash]` | 校验已归档来源；`--hash` 对 `_archive.json` 里记录了 sha256 的文件重算校验 |
| `index` | 重新生成 `INDEX.md`（详细索引）与 `manifest.csv` |
| `scan` | 扫 `catalog.yaml` 里 `scan.orgs` 机构的新发布模型，输出 `reports\candidates_日期.md`，不会自动改动清单 |
| `cut --size 2.5T --name T2026-01 [--dry-run] [--policy category\|greedy] [--margin 0.97] [--dest D] [--only ...]` | 按容量切一卷上磁带：把选中的来源移到 `cuts\<卷名>\models\`，写 `index.yaml`/`README.md`/`SHA256SUMS`，并把来源标记为"已上磁带"（`sync` 之后不再下载） |
| `state list` | 列出每卷磁带包含的来源、时间、体积 |
| `state disk --cut <卷名>` 或 `state disk <key\|key/source>...` | 解除磁带标记（恢复为在盘/可重新下载）；整卷解除时若 `cuts\<卷名>\models` 还在本地会自动移回 `models\` |
| `state tape <key\|key/source>... [--cut 卷名]` | 手工把来源标为已上磁带（只改状态、不移动文件） |
| `ui [--port N] [--no-open]` | 启动本地 Web 监控台（只读），浏览器实时查看下载进度、速度、队列与馆藏清单 |

## 目录与预算

当前清单：**80 个条目、94 个下载来源**，七大类：

| 分类目录 | 内容 | 条目数 |
|---|---|---|
| `llm-current` | 2025–2026 当前主力大语言模型（Qwen3.8/4、Gemma-4、gpt-oss、DeepSeek V4、GLM-5.x、Kimi K3、MiniMax、MiMo、Mistral-Large-4 等） | 21 |
| `llm-classic` | 历史经典（GPT-2、BERT、T5、ChatGLM-6B、Qwen2.5/Qwen3、Mistral-7B、Llama-2/3.1/3.3/4、Mixtral、DeepSeek-V3/R1、BLOOM） | 19 |
| `image` | SD1.5、SDXL、SD3、FLUX.1/2 系、Qwen-Image 系、Z-Image-Turbo | 11 |
| `video` | Wan2.2 系、HunyuanVideo、LTX-2.5、MiniMax-H3 | 6 |
| `audio` | Whisper v3/turbo、Kokoro、VoxCPM2、Qwen3-TTS、Parakeet、MiniMax-Music3、Stable Audio Open、pyannote | 9 |
| `embedding` | all-MiniLM-L6-v2、BGE-M3、BGE-reranker-v2-m3、EmbeddingGemma | 5 |
| `vision` | CLIP、Florence-2、DeepSeek-OCR、GLM-OCR、Unlimited-OCR、Qwen3-VL、SAM3、MiniCPM | 9 |

三档预算（按 `approx_gb` 估算，含选配以外的全部来源）：

- **档位 1 精简**：44 条，约 **1.32 TB**（D 盘 1716.7GB 空闲，下载后仍留约 360G，刚好可容纳）
- **档位 2 推荐**：66 条，约 **5.75 TB**
- **档位 3 全量**：80 条，约 **13.74 TB**

D 盘放不下档位 2/3：可以把 `catalog.yaml` 的 `archive_root` 指到空间更大的盘，或手工分批 `sync --category ...` / `--only ...` 到不同盘再整理。`settings.min_free_gb`（默认 300）是硬护栏：任何来源下载前若"预估体积 + 余量 > 剩余空间"会直接跳过并在汇总里报 `no_space`。

## 量化梯度规则（写入清单的选档原则）

每个重要模型尽量保留多档，**不上 IQ1/IQ2/Q1/Q2/Q3 这类极端量化**：

- 原版母本：BF16 / 原生 FP8（`original` 来源）
- 高档 GGUF：Q8_0 / UD-Q8_K_XL
- 中档 GGUF：Q6_K / UD-Q6_K(_XL)
- 底线 GGUF：Q4_K_M / UD-Q4_K_M / UD-Q4_K_XL

MoE 模型（如 MiniMax-M3、GLM-5.3-Flash、Qwen3.8-Flash-Next）以 Q4 为底线、多给 Q6/Q8 档；超大模型（GLM-5.2/5.3、DeepSeek-V4-Pro、Kimi-K3、LTX-2.5、FLUX.2-dev、MiniMax-H3 等）归入档位 3。

## 受限模型的处理

HF 上标了 gated（需登录/申请）的仓库不硬闯，清单里已经改用：

- **魔搭 ModelScope 镜像整仓**（`site: modelscope`）：FLUX.1/2 系、SD3/SD3.5、SDXL、LTX-2.5、SAM3、Stable Audio Open、pyannote、EmbeddingGemma-300m，以及 Llama-3.1-8B / Llama-3.3-70B / Llama-4-Scout 的魔搭原版；
- **非受限社区 GGUF**（`site: hf`）：Llama-2-7B-Chat 用 TheBloke GGUF，Llama-3.1-8B / Llama-3.3-70B 用 unsloth GGUF。

## 维护清单的约定

每个 `models` 条目字段：

- `key` 唯一短名，也是本地目录名；`name` 展示名；`category` 分类目录；`tier` 档位 1/2/3
- `tags` 标签；`license` 许可（粗记，以上游为准）；`about` 这是什么、为什么收藏
- `sources[]`：`id`（来源子目录名）、`site`（`hf` | `modelscope`）、`repo`、`role`、`presets`（引用顶部 `presets.original` 通配符组）、`include`（额外通配符，fnmatch 匹配仓库内相对路径）、`match`（正则匹配相对路径，用于精确挑文件，优先于通配符）、`approx_gb`（估算体积）、`optional: true`（选配，默认不下，需 `--include-optional`）、`revision`（可选，锁定提交/分支）

改完清单后的标准动作：

1. `.\ark.cmd plan --tier N` —— 确认每个来源都有命中文件、体积合理（若某来源显示 0 文件，说明过滤规则没匹配上，需要补 `include`/`match`）
2. `.\ark.cmd sync --tier N` —— 下载；失败可重跑续传
3. `.\ark.cmd index` —— 刷新 INDEX.md / manifest.csv

其他：`settings.proxy` 可填如 `http://127.0.0.1:7890`；`settings.hf_endpoint` 可填镜像站（如 `https://hf-mirror.com`）；二者为 `null` 时直连并沿用系统环境变量。

**下载引擎**：`settings.downloader: auto` 时，HF 来源优先用本机 `aria2c` 多连接下载（`aria2_path`、`-x 16 -s 16 -j 4`，实测持续约 10–15MB/s，远快于 huggingface_hub 单连接约 3–4MB/s），aria2 不可用或没补齐时自动回退 `huggingface_hub.snapshot_download`；魔搭来源走 `modelscope` CLI。下载中的临时文件由 aria2 自己的 `.aria2` 控制文件管理，中断后重跑同一条 `sync` 命令即可续传。

## 中断与续传设计

- **只在全部文件到位后写 `_archive.json`**：没写完的来源在 `status` 里显示为"未标记/未下载"，不会被误判完成。
- **重跑同一条命令即续传**：`sync` 重新解析清单（有标记时锁定原 revision），只对大小不符/缺失的文件启动下载；aria2 依靠同名 `.aria2` 控制文件从断点续传，`--continue=true` 支持部分文件续写；`huggingface_hub` 回退路径同样支持 `.cache` 续传。
- **父进程死掉不留下孤儿 aria2**：Windows 下给 aria2 传了 `--stop-with-process=<python pid>`，python 被强杀时 aria2 会自行退出，避免旧任务与新任务同时写同一文件。
- **单实例锁 `.sync.lock`**：`sync` 启动时写入并持有（内容为 PID）；再次运行 `sync` 若检测到持有进程仍存活会直接退出（退出码 2），陈旧锁（进程已死）自动清理。
- **Ctrl+C**：打印中断提示、保留已有分片、刷新 `manifest.csv` 后以 130 退出。
- **已有来源更新**：`sync --update --only <key>` 更新到新修订，旧 revision 记入 `_archive.json` 的 `history`。

## 磁带切卷与离线归档（cut / state）

D 盘不够放更多档位时，把已归档的一部分模型"切"成一卷等大的目录，拷到磁带（1.5T / 2.5T）后删掉即可：

```powershell
.\ark.cmd cut --size 1.5T --name T2026-01 --dry-run   # 先看选中哪些、填充率多少
.\ark.cmd cut --size 1.5T --name T2026-01             # 真正切：移动到 cuts\T2026-01\ 并标记
```

- **容量预算**：`--size` 按标称十进制容量（`2.5T` = 2.5×10¹² 字节），默认再用 `--margin 0.97` 留 3% 余量；`--size 2200Gi` 也可以直接写 GiB。
- **选材策略**：默认 `--policy category`——按清单分类顺序装，**同一分类里遇到第一个装不下的来源就停止该分类**（不跳着挑后面的小件），换下一个分类继续；这样每卷里每个分类都是从头连续的一段，不会散。`--policy greedy` 才是"跳过装不下的、继续用小件填满"。
- **只切"干净"的来源**：必须 `COMPLETE` 且目录下没有 `.aria2` 残留（下载中的不切）、未被标为磁带；`--only` / `--category` / `--tier` 可限定范围，选配来源需要 `--include-optional`。
- **切出目录结构** `<项目目录>\cuts\<卷名>\`：
  - `models\...` —— 与 `models\` 同构，恢复时直接拷回合并
  - `index.yaml` —— 机读详细索引：每个来源的名称/简介/许可/主页/仓库/修订/下载时间/字节数，以及每个文件的 `path`、`size`、`sha256`
  - `README.md` —— 人读版：本卷装了什么、怎么拷到磁带、怎么校验、怎么恢复
  - `SHA256SUMS` —— `sha256sum -c` 格式（`site: modelscope` 上游未提供哈希的文件不在其中，仅校验大小）
- **状态语义**：`cut` 会把来源写进 `tape_ledger.yaml` 的 `sources`（含 `cut`、`offloaded_at`、`bytes`）并先在移动前落盘，所以 `sync` 看到标记就直接跳过、不会重下；`status` 显示 `TP`，`verify` 显示 `[磁带]`，`ui` 馆藏表显示"已上磁带"并计入档位进度。
- **防并发**：`cut` 会占用 `.sync.lock`，`sync` 运行时 `cut` 会拒绝执行（先停下载再切）。
- **恢复 / 改状态**：`ark state disk --cut T2026-01` 整卷解除（若切出目录还在本地会自动把 `models` 移回）；也可以 `ark state disk qwen3.8-27b/original` 只解除单个来源。解除后文件在盘就直接复用，不在盘下次 `sync` 会补下。手工标回磁带用 `ark state tape <key|key/source> --cut 卷名`。

## 已实测

- 已真实落盘并校验通过：`gpt2`、`bert-base-uncased`、`t5-base`、`kokoro-82m`（含 56 文件与 `_archive.json`、manifest 自动刷新）
- `plan --tier 3 --include-optional` 全量演练：80 条目 94 来源全部命中文件，无 0 命中来源
- `verify --hash` 对含 LFS sha256 的权重校验通过
- `aria2c` 多连接路径以 `bge-m3` 实测通过（16 文件 2.16G，verify --hash 通过）
- 2026-12-17 23:01 起，档位 1 全量同步已在后台运行（日志 `reports\sync_tier1_20261217.log`），目标全部在 `<项目目录>\models`
- 断点续传实测：23:03 强杀下载进程（当时 qwen3.8-27b/original 已写 11.9G、无 `_archive.json`），重跑 `sync --tier 1` 后原地续传增长、未重下已完成文件；期间第二次 `sync` 被 `.sync.lock` 拦截（退出码 2）