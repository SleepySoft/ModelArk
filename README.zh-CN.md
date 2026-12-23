# ModelArk 模型方舟

**清单驱动的个人 AI 开源模型档案馆。**
一份 YAML 文件 —— `catalog.yaml` —— 同时充当详细索引和下载规则；`archive.py` 负责判断哪些还没下、可靠地把它们下回来、校验，并记账。本地网页监控台实时显示进度并可直接控制下载；下好的一部分模型可以按磁带容量“切卷”，连同索引一起冷存储。

[English](README.md) | 简体中文

---

## 为什么需要 ModelArk

手工下几个模型仓库很容易；难的是一份**经过挑选、可校验、达到数 TB 规模**的馆藏：原版加合理的量化档位、按档位分好、跨磁盘和磁带、还带一份“存了什么、在哪、是否完整”的账本。

ModelArk 把清单当作唯一真相来源：

- **你**在 `catalog.yaml` 里描述**要什么**：每个模型是什么、为什么值得收藏、从哪来、要下哪些文件（原版权重、GGUF 量化）。
- **工具**负责**怎么下**：哪些已在本地、上游是否更新、如何断点续传、磁盘不够时何时拒绝、下完校验什么、该往磁带台账里记什么。

加模型、换版本、调量化档位，都只需改这一个文件。

## 特性

- **单一真相来源** —— `catalog.yaml` 里同时是给人看的索引（简介、许可、上游仓库、来源角色、标签）和给机器看的规则（预设、include 通配符、正则匹配、体积估算、档位）。
- **档位化收藏** —— 每个条目有档位（`1` 精简、`2` 推荐、`3` 全量、`4` 破甲）；`sync --tier N` 收档位 ≤ N 的来源，还可以再按分类或指定 key 过滤。档位 4 是独立的特殊用途档（破甲 / 无审查模型），只有显式 `--tier 4` 或 `--category uncensored` 才会涉及。
- **多量化档位，但有底线** —— 保留原版权重（BF16 / FP8）加上合理的 GGUF 档位（Q8_0 / Q6_K / Q4_K_M）；1–3 bit 那种极端量化在设计上排除。
- **可续传的下载** —— Hugging Face 来源走 `aria2c`（`-x 16 -s 16 -j 4`），靠 `.aria2` 控制文件断点续传。ModelScope 来源改走分块下载：每个文件切成 256 MiB 的段，用短命的 `curl` 连接（6 路并发）拉取，收到的数据直接写进目标文件的对应偏移（不再单独拼装）——魔搭 CDN 会把一条连接在传了几百 MB 之后限到几 KB/s，所以每条新连接都能保持高速；已完成段号记在 `.chunks/<tag>.state` 里，中断后重跑自动接着下。魔搭文件从国内 CDN 直连下载，从不经过 `settings.proxy`；兜底分别是 `huggingface_hub.snapshot_download`（HF）与 `modelscope download` CLI（魔搭）。
- **判定正确** —— 半成品永远不会被当成完整文件；全部文件到位后才写 `_archive.json`；单实例锁阻止两个 sync 同时跑；重启后优先续传已下了一半的分片。
- **磁盘护栏** —— 可配置的剩余空间保留量（`min_free_gb`）。来源“预估体积 + 保留量 > 剩余空间”就直接跳过（记 `no_space`），而不是把盘塞满；空间释放后看门狗会自动续下。
- **本地网页监控台** —— `archive.py ui` 提供纯标准库实现的页面（<http://127.0.0.1:8765>）：实时速度曲线、分片进度与 ETA、当前阶段、档位进度、队列、事件日志、可搜索的馆藏表；还能在浏览器里重启下载或切换档位。
- **看门狗** —— 日志长时间无更新时自动重启卡住的 sync；`no_space` 结束且空间重新充足后自动续下。
- **磁带式冷归档** —— `cut` 把选定来源按指定容量（如 1.5 TB / 2.5 TB 磁带）移进一个卷目录，生成 `index.yaml`、`README.md`、`SHA256SUMS`，并写入 `tape_ledger.yaml`；之后 `sync` 不会再重下，除非你明确解除。
- **校验与索引** —— `verify [--hash]` 按清单校验大小与 SHA-256；`index` 重新生成 `INDEX.md` 与 `manifest.csv`。
- **发现新模型** —— `scan` 定期扫 Hugging Face 上指定机构的新发布，输出候选报告，不会自动改清单。

## 仓库结构

```text
ModelArk/
├─ archive.py          # 主命令行：status / plan / sync / verify / index / scan / cut / stash / state / ui
├─ ui.py               # 本地网页监控台（仅用标准库，127.0.0.1:8765）
├─ catalog.yaml        # 馆藏清单：索引 + 下载规则（唯一需要手工维护的文件）
├─ requirements.txt
├─ ark.cmd             # Windows 快捷入口：.venv\Scripts\python.exe archive.py %*
├─ LICENSE
│
├─ models/             # 实际权重（已被 git 忽略）
│  └─ <分类>/<key>/<来源id>/
│     ├─ ...模型文件...
│     └─ _archive.json # 完成标记：revision、文件列表、大小、sha256、时间
├─ cuts/               # 磁带切卷暂存区（已被 git 忽略）
├─ reports/            # sync / scan / UI 日志（已被 git 忽略）
├─ tape_ledger.yaml    # 哪些来源上了哪卷磁带（本地状态，已被 git 忽略）
├─ INDEX.md            # 生成物：带状态的总目录（已被 git 忽略）
└─ manifest.csv        # 生成物：机器可读清单（已被 git 忽略）
```

## 环境要求

- Python 3.10+（在 3.13 上开发）
- `pip install -r requirements.txt` —— `huggingface_hub`、`PyYAML`、`modelscope`
- 可选但推荐：`PATH` 里有 [aria2c](https://aria2.github.io/)（或在 `settings.aria2_path` / 环境变量 `ARIA2C` 指定）。没有它则回退到 `huggingface_hub`（较慢）。
- 支持 Windows、Linux、macOS；监控台只用 Python 标准库。

## 快速开始

```bash
git clone https://github.com/SleepySoft/ModelArk.git
cd ModelArk
python -m venv .venv
# Windows: .venv\Scripts\activate      Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

python archive.py status               # 总览：哪些下了、哪些没下
python archive.py plan --tier 1        # 演练：档位 1 会下什么、多大
python archive.py sync --tier 1        # 下载档位 1（可中断，再跑一次即续传）
python archive.py index                # 刷新 INDEX.md / manifest.csv
python archive.py verify --hash        # 校验文件大小与 SHA-256
python archive.py ui                   # 监控台 http://127.0.0.1:8765
```

Windows 下可用 `ark.cmd` 包装：`ark.cmd sync --tier 1`。

## 命令行参考

| 命令 | 说明 |
|---|---|
| `status` | 列出每个条目/来源的归档状态（未下 / 未标记 / 不完整 / 完整 / 已上磁带）与体积。 |
| `plan [--tier N] [--category C] [--only k1,k2] [--include-optional]` | 只算不下：解析过滤规则，列出将下载的文件与精确体积，报告被磁盘空间拦截的来源。 |
| `sync [--tier N] [--category C] [--only k1,k2] [--dry-run] [--include-optional] [--update] [--check-update]` | 按清单下载。已完整的来源跳过，不访问网络。 |
| `verify [--hash]` | 校验已归档来源；`--hash` 对记录了 sha256 的文件重算校验。 |
| `index` | 重新生成 `INDEX.md`（详细索引）与 `manifest.csv`。 |
| `scan` | 扫 `scan.orgs` 里的机构有什么新模型；输出 `reports/candidates_<日期>.md`。 |
| `cut --size 2.5T --name T2026-01 [--dry-run] [--policy category\|greedy] [--margin 0.97] [--dest D] [--only ...] [--tier N] [--category C]` | 切一卷磁带：把选中的来源移进 `cuts/<name>/models/`，写 `index.yaml` / `README.md` / `SHA256SUMS`，并把这些来源标为“已上磁带”。 |
| `stash --to <目录> [--pick key[,key/source]] [--dry-run]` | 把已归档来源移出下载盘到 `<目录>/models/...`，记成 *stash*（未归卷）。`sync` 会跳过，但 `cut` 仍可把它们选进卷：文件留在原处不动，`index.yaml` 里多一个 `stash_at` 路径。 |
| `stash --undo <key\|key/source>...` | 解除 stash 标记（只改状态，不移动文件）。 |
| `state list` | 列出每卷磁带含哪些来源、时间、体积。 |
| `state disk --cut <卷名>` 或 `state disk <key\|key/source>...` | 解除磁带标记（恢复为在盘 / 可重下）。整卷解除时若切出目录还在本地，会自动把 `models/` 移回。 |
| `state tape <key\|key/source>... [--cut 卷名]` | 手工把来源标为已上磁带（只改状态，不移动文件）。 |
| `ui [--port N] [--no-open]` | 启动本地监控台（只读视图 + 重启/切档控制）。 |

全局选项：`--root DIR` 覆盖清单里的 `archive_root`；`--catalog FILE` 指定别的清单文件。

## `catalog.yaml` 怎么用

顶层字段：

| 字段 | 说明 |
|---|---|
| `schema` | 清单格式版本（当前 `1`）。 |
| `project` | 项目名，显示在监控台上。 |
| `archive_root` | 模型文件存放位置；`null` → `<项目目录>/models`。 |
| `reports_dir` | 日志与报告存放位置；`null` → `<项目目录>/reports`。 |
| `settings` | 下载器配置（见下表）。 |
| `scan` | `scan` 用的机构列表、阈值与正则排除规则。 |
| `presets` | 命名通配符组（如 `original`），供来源引用。 |
| `models` | 条目列表。 |

### 条目字段

| 字段 | 说明 |
|---|---|
| `key` | 唯一短名，同时是本地目录名（小写、连字符）。 |
| `name` | 展示名称。 |
| `category` | 一级目录：`llm-current`、`llm-classic`、`image`、`video`、`audio`、`embedding`、`vision`、`uncensored`（破甲 / 无审查，特殊用途）。 |
| `tier` | `1` 精简 / `2` 推荐 / `3` 全量 / `4` 破甲（特殊用途，独立一档）。 |
| `license` | 许可备注（粗略记录，以上游仓库为准）。 |
| `tags` | 标签，便于检索。 |
| `about` | 这是什么、为什么收进档案馆。 |
| `sources[]` | 该模型的下载来源，可以多个（见下表）。 |

### 来源字段

| 字段 | 说明 |
|---|---|
| `id` | 来源短名，同时是本地子目录名（`original`、`gguf` …）。 |
| `site` | `hf` = Hugging Face，`modelscope` = 魔搭（国内 CDN 直连、不走代理；支持 `presets`/`include`/`match`，不写过滤规则则整仓下载）。 |
| `repo` | 仓库 ID，如 `Qwen/Qwen3.8-27B`。 |
| `role` | 这个来源装的是什么的文字说明。 |
| `presets` | 引用顶部的通配符组（如 `[original]`）。 |
| `include` | 额外的通配符（fnmatch，匹配仓库内相对路径）。 |
| `match` | 匹配仓库内相对路径的正则，优先于通配符；用来精确挑 GGUF 分位文件。 |
| `approx_gb` | 预估体积，用于磁盘护栏（HF 来源运行时再按 API 结果核对）。 |
| `optional` | `true` = 选配来源，默认不下，需 `sync --include-optional`。 |
| `revision` | 可选，锁定分支/提交；不写则首次下载时锁定当时的 commit。 |

### 示例

```yaml
  - key: qwen3.8-27b
    name: Qwen3.8-27B
    category: llm-current
    tier: 1
    license: Apache-2.0
    tags: [文本, 稠密, 多模态, 27B]
    about: >
      27B 稠密多模态主力模型……
    sources:
      - id: original
        site: hf
        repo: Qwen/Qwen3.8-27B
        role: 原版 BF16 母本（safetensors）
        presets: [original]
        approx_gb: 51.8
      - id: gguf
        site: hf
        repo: unsloth/Qwen3.8-27B-GGUF
        role: GGUF 量化 Q8_0 / UD-Q6_K / UD-Q4_K_M，含 mmproj
        match: '^Qwen3\.8-27B-(Q8_0|UD-Q6_K|UD-Q4_K_M)\.gguf$|^mmproj-BF16\.gguf$'
        approx_gb: 63.8
```

### 设置（`settings:` 块）

| 字段 | 默认值 | 含义 |
|---|---|---|
| `min_free_gb` | `300` | 剩余空间保留量。`体积 + 保留量 > 剩余空间` 时跳过该来源。 |
| `max_workers` | `8` | `huggingface_hub` 回退路径的并发数。 |
| `retries` | `3` | 每个来源的重试次数。 |
| `proxy` | `null` | 可选 HTTP(S) 代理，如 `http://127.0.0.1:7890`。 |
| `hf_endpoint` | `null` | 备用 Hugging Face 端点（镜像站），如 `https://hf-mirror.com`。 |
| `downloader` | `auto` | `auto`（有 aria2c 就用，否则 hub）、`aria2` 或 `hub`。 |
| `aria2_path` | `null` | `aria2c` 路径；`null` → 环境变量 `ARIA2C` 或 `PATH`。 |
| `aria2_connections` | `16` | `-x` 每服务器连接数。 |
| `aria2_split` | `16` | `-s` 每文件分片数。 |
| `aria2_jobs` | `4` | `-j` 同时下载的文件数。 |

## 选档原则：量化梯度

重要的模型尽量保留多档，**不上 IQ1/IQ2/Q1/Q2/Q3 这类极端低比特量化**：

- **原版** —— BF16 / 原生 FP8 权重（`original` 来源）
- **高档 GGUF** —— Q8_0 / UD-Q8_K_XL
- **中档 GGUF** —— Q6_K / UD-Q6_K(_XL)
- **底线 GGUF** —— Q4_K_M / UD-Q4_K_M / UD-Q4_K_XL

MoE 模型在 Q4 底线之上多给 Q6/Q8 档；最大的那一批模型归入档位 3。

## 破甲 / 无审查档（`category: uncensored`，`tier: 4`）

档案馆单独留了一档收录**破甲模型**（abliterated / uncensored）。所谓破甲，是用“拒绝方向”正交消融（或去审查微调）直接改权重、把模型的安全对齐拿掉——不是越狱提示词。它适合安全研究、红蓝对抗、攻防演练等特殊用途，也可能产出违规或有害内容，**请只在合法合规、自担后果的场景下使用**。

- **选源** —— 第一优先 `huihui-ai` 的 Hugging Face 官方仓库（这一领域最主流、最活跃的发布者），外加 `OBLITERATUS`（另一条深度破甲路线）与 `cognitivecomputations/Dolphin 3.0`（去审查微调的经典代表）；2026-12 增补了大模型破甲线：`OpenUncensored` 的 DeepSeek-V4.1-Flash-1214-Uncensored（FP8 母本）、huihui-ai 的 DeepSeek-V4-Flash-0731 / GLM-5.3-Flash / Qwen3.8-Flash-Next、`spiritfather` 的 MiniMax-M3、`Youssofal` 的 MiniMax-M2.7、`operationrange` 的 MiniMax-M3.1-Flash、`mradermacher` 的 gpt-oss-120b、`LiconStudio` 的 Gemma-4-31B。`gated=auto` 的仓库（如 `orcarouter`）未登录时返回 401，已避开。
- **国内源** —— 魔搭上 `huihui-ai` 官方号只有 28 个仓库、没有 abliterated 这条线；社区镜像也只有零星几个。核实可用的已优先采用并在 `catalog.yaml` 行尾注明：`alex191/Huihui-Qwen3.8-27B-Q4_K.gguf`（元数据与 SHA-256 和 HF 官方 Q4_K 一致）、`bartowski/cognitivecomputations_Dolphin3.0-Mistral-24B-GGUF`（整仓镜像）、以及魔搭官方号里唯一与破甲相关的 `huihui-ai/MicroThinker-3B-Preview-v2`。其余只能走 Hugging Face。
- **量化** —— 同样只取 Q8/Q6/Q4 常规档（`Q8_0`/`UD-Q8_K_XL` + `Q6_K`/`Q4_K_M`/`UD-Q4_K_XL`），不收 IQ1/IQ2/Q2/Q3 极端量化；多模态模型的 GGUF 一并带上 `mmproj`。大模型每条只留「高 + 底线」两档（例如 DeepSeek-V4.1-Flash-1214 只收 FP8 母本——它的 UD-Q4_K_XL GGUF 与母本同为 ~475 GiB，不重复收）。
- **怎么下** —— 它独立于前三个档位：`sync --tier 4 --category uncensored` 只收破甲档（或 `--only <key>` 挑单个）；直接 `sync --tier 4` 按 `tier ≤ N` 规则会连 1–3 档一起收。

## 受限（gated）仓库

HF 上标了 gated（需登录/同意协议）的仓库不去硬闯，默认清单里改用：

- **魔搭 ModelScope 镜像**（`site: modelscope`）—— FLUX.1/2、SD3/SD3.5、SDXL、LTX-2.5、SAM3、Stable Audio Open、pyannote、EmbeddingGemma-300m，以及 Llama 3.1-8B / 3.3-70B / 4-Scout 的原版；
- **开放的社区 GGUF 仓库**（`site: hf`）—— 如 TheBloke / unsloth 的量化版本。

## 魔搭作为国内下载源

魔搭上几乎每个仓库都有同名或官方镜像。所有尚未下载的来源都逐一与 Hugging Face 核对过（路径、大小、SHA-256），一致的都改成了 `site: modelscope`，直接从国内 CDN 下载（不耗代理流量；新连接能跑到 ~30–40 MB/s，而一条长连接传了几百 MB 后会被限到几 KB/s——所以魔搭走“分块 + 短连接”下载）。已知的小差异直接注在 `catalog.yaml` 对应条目行尾：魔搭会多带自己的 `configuration.json`；DeepSeek-R1/V3 与 Wan2.2 有少量配置/代码文件版本略异；MiniCPM-V 缺 `.eval_results/` 下两个 yaml 评测表。魔搭 API 对每个文件都返回 SHA-256，所以 `_archive.json` 与 `verify --hash` 对魔搭来源同样有效。

## 可靠性：续传、锁与看门狗

- **完成标记最后写。** 只有来源的全部文件都到位才写 `_archive.json`；半成品显示为 `UNMARKED` / `INCOMPLETE`，绝不计为完成。
- **有 `.aria2` 控制文件 = 没下完** —— 哪怕文件大小已经等于最终大小（aria2 会预分配），也一律继续续传，不单凭大小判定。
- **重跑同一条命令即续传。** `sync` 会重新解析清单（已有标记时锁定记录的 revision），只下缺失或大小不符的文件；aria2 从 `.aria2` 续，hub 回退从 `.cache` 续。
- **半成品优先。** 来源重启时，已有进度的文件（有 `.aria2` 控制文件）排在前面，先把快下完的分片续完，而不是被 `-j` 并发位卡在新分片后面。
- **不留孤儿 aria2。** Windows 下 aria2c 带 `--stop-with-process=<python pid>` 启动，父进程死掉它也随之退出。
- **单实例锁**（`.sync.lock`，内容为 PID）。第二个 `sync` 以退出码 2 退出；进程已死的陈旧锁自动清理。
- **优雅中断。** Ctrl+C 保留已完成的分片、刷新 `manifest.csv`、以 130 退出；aria2 每 10 秒保存一次控制文件（`--auto-save-interval=10`），被强杀最多只回退几秒。
- **更新。** `sync --update --only <key>` 把来源更新到新 revision，旧 revision 记进 `_archive.json` 的 `history`。
- **看门狗（监控台进程内）。** 日志长时间无更新时自动重启 sync；`no_space` 结束后空间重新足够时自动续下。

## 网页监控台

`python archive.py ui` → <http://127.0.0.1:8765>（`--port` 换端口，`--no-open` 不自动开浏览器）。页面每 2 秒刷新一次，显示：

- 总计：已归档体积 / 来源数、当前档位进度、实时速度、磁盘剩余
- **当前下载** —— aria2 各分片的进度、连接数、ETA
- **速度曲线**、**档位进度**、**最近完成**、**队列**（按清单顺序，只列档位 ≤ 当前运行的档位）、**日志事件**
- 可搜索的**馆藏表**，支持档位筛选与“只看未完成”

页面上的按钮可**重启下载**（`POST /api/restart`，可带 `{"tier": N}`）：旧的 sync 被要求优雅退出、aria2 冲刷控制文件，然后新的 sync 从断点接着跑。

## 磁带切卷与恢复（cut / state）

当磁盘放不下全部时，把已归档的一段“切”成磁带容量的目录，拷到磁带（如 LTFS 挂载后直接复制）再删本地：

```bash
python archive.py cut --size 1.5T --name T2026-01 --dry-run   # 预览：选中哪些、填充率多少
python archive.py cut --size 1.5T --name T2026-01             # 真正切：移进 cuts/T2026-01/ 并标为已上磁带
python archive.py state list                                  # 查看磁带卷
python archive.py state disk --cut T2026-01                   # 解除整卷（目录还在就自动移回）
```

- **容量** —— `--size` 按十进制字节计（`2.5T` = 2.5×10¹² 字节），默认 `--margin 0.97` 留 3% 余量；也可以写 `--size 2200Gi`。
- **策略** —— 默认 `--policy category`：按清单分类顺序装，同一分类遇到第一个装不下的来源就停止该分类（不跳着挑小件）；`--policy greedy` 才是跳过装不下的继续用小件填满。
- **只切“干净”的来源** —— 必须是 `COMPLETE`、目录下没有 `.aria2` 残留、且未上过磁带；`--only` / `--category` / `--tier` 可缩小范围，选配来源需 `--include-optional`。
- **卷内结构** —— `cuts/<卷名>/`：`models/...`（与 `models/` 同构，恢复时直接拷回）、`index.yaml`（机读索引，含每个文件的路径/大小/sha256）、`README.md`（怎么拷、怎么校验、怎么恢复）、`SHA256SUMS`（`sha256sum -c` 格式）。
- **台账** —— `cut` 在移动文件**之前**先把来源写入 `tape_ledger.yaml`，所以之后 `sync` 会跳过它们；`status` 显示 `TAPE`，`ui` 显示“已上磁带”并计入档位进度。
- **并发** —— `cut` 会占用同一把 `.sync.lock`，sync 在跑时会拒绝执行。
- **恢复 / 改状态** —— `state disk --cut <卷名>` 解除整卷（切出目录还在就把 `models/` 移回）；`state disk <key/source>` 只解除单个来源；`state tape <key|key/source> --cut <卷名>` 手工标回磁带。
- **暂存（Stash，先搬后切）** —— `stash --to E:\stash` 把已完整归档的来源移出 `models/`，并在 `tape_ledger.yaml` 的 `stash` 下记一笔（连同从 `_archive.json` 抄来的文件清单）。`sync` 会跳过它们，`status` 显示 `ST`。之后 `cut --pick ...` 仍把它们计入卷预算并写进 `index.yaml` / `SHA256SUMS`（条目的 `stash_at` 标明文件实际位置），文件不再搬动——所以拼出来的卷可以超过本机磁盘容量。

## 默认清单里有什么

仓库自带的 `catalog.yaml` 是作者个人的精选馆藏：**99 个条目、115 个来源**，分八类：

| 分类 | 内容 | 条目数 |
|---|---|---:|
| `llm-current` | 2025–2026 当前主力 LLM（Qwen3.8/4、Gemma-4、gpt-oss、DeepSeek V4、GLM-5.x、Kimi K3、MiniMax、MiMo、Mistral-Large-4 等） | 21 |
| `llm-classic` | 历史经典（GPT-2、BERT、T5、ChatGLM-6B、Qwen2.5/3、Mistral-7B、Llama-2/3.1/3.3/4、Mixtral、DeepSeek-V3/R1、BLOOM） | 19 |
| `image` | SD1.5、SDXL、SD3、FLUX.1/2、Qwen-Image、Z-Image-Turbo | 11 |
| `video` | Wan2.2、HunyuanVideo、LTX-2.5、MiniMax-H3 | 6 |
| `audio` | Whisper v3/turbo、Kokoro、VoxCPM2、Qwen3-TTS、Parakeet、MiniMax-Music3、Stable Audio Open、pyannote | 9 |
| `embedding` | all-MiniLM-L6-v2、BGE-M3、BGE-reranker-v2-m3、EmbeddingGemma | 5 |
| `vision` | CLIP、Florence-2、DeepSeek-OCR、GLM-OCR、Unlimited-OCR、Qwen3-VL、SAM3、MiniCPM | 9 |
| `uncensored` | 破甲 / 无审查（档位 4）：huihui-ai 的 Qwen3.8/3.5-27B、Qwen4-35B-A3B、GLM-5.3-Flash、Qwen3.8-Flash-Next、DeepSeek-V4-Flash-0731、Gemma-4-26B-A4B / 31B、gpt-oss-20b / 120b、Qwen3-VL-8B、Qwen3-8B v2；OpenUncensored 的 DeepSeek-V4.1-Flash-1214-Uncensored；MiniMax-M3 / M3.1-Flash / M2.7；OBLITERATUS 的 Qwen3.8-27B-OBLITERATED、Dolphin 3.0 Mistral 24B、MicroThinker-3B | 19 |

三档预算（估算，不含选配来源）：**档位 1 ≈ 1.3 TB · 档位 2 ≈ 5.7 TB · 档位 3 ≈ 13.7 TB**；另有独立的**破甲档（档位 4）≈ 3.6 TB**（19 条目 / 21 来源）。

> 清单只是 YAML —— 换成你自己的列表即可。字段说明也写在 `catalog.yaml` 文件头的注释里。

## 说明与免责声明

- ModelArk **不托管、不分发**模型权重，只从各自上游仓库下载；每个模型仍受其自身许可约束（见 `license` 字段，以上游仓库为准）。
- 清单里的 `license` 只是粗略备注，不构成法律意见。
- 下载速度受上游和你的网络限制；`settings.proxy`、`settings.hf_endpoint` 以及 aria2 参数用于适配不同环境。

## 许可

[MIT](LICENSE) © SleepySoft