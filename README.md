# ModelArk

**A manifest-driven personal archive for open-weight AI models.**
One YAML file — `catalog.yaml` — is both the detailed catalog and the download rulebook. `archive.py` works out what is missing, fetches it reliably, verifies it and records what it did. A local web dashboard shows live progress and lets you control the run; finished collections can be "cut" into tape-sized volumes with their own index for cold storage.

**English** | [简体中文](README.zh-CN.md)

---

## Why ModelArk

Downloading a handful of model repos by hand is easy. Keeping a *curated, verifiable, multi-terabyte* collection — originals plus sensible quantizations, spread over tiers, across machines and tape, with a record of what was archived, where it is and whether it is intact — is not.

ModelArk treats the catalog as the single source of truth:

- **You** describe *what* you want in `catalog.yaml`: what each model is, why it is worth keeping, where it comes from and which files (original weights, GGUF quantizations) to fetch.
- **The tool** figures out *how*: what is already present, what changed upstream, how to download it with resume, when to refuse because disk space is short, what to verify, and what to write to the tape ledger.

Adding a model, bumping a version or switching a quantization level is a one-file edit.

## Features

- **Single source of truth** — `catalog.yaml` holds both the human-readable index (description, license, upstream repo, source role, tags) and the machine rules (presets, include globs, regex matches, size estimates, tiers).
- **Tiered curation** — every entry has a tier (`1` lean, `2` recommended, `3` everything, `4` abliterated); `sync --tier N` collects tiers ≤ N. Filter further by category or explicit keys. Tier 4 is a separate special-purpose tier (abliterated / uncensored models) and is only touched by an explicit `--tier 4` or `--category uncensored`.
- **Multiple quantization levels, within limits** — keep the original weights (BF16 / FP8) plus reasonable GGUF levels (Q8_0 / Q6_K / Q4_K_M). Extreme 1–3 bit quants are excluded by design.
- **Resumable downloads** — Hugging Face sources go through `aria2c` (`-x 16 -s 16 -j 4`) with `.aria2` control files. ModelScope sources use a chunked downloader instead: each file is split into 256 MiB ranges, fetched by short-lived `curl` connections (6 in parallel) and written straight into the target file at their offset as they arrive (no separate assembly pass) — ModelScope's CDN throttles a connection to a trickle after a few hundred MB, so fresh short connections stay fast; finished ranges are recorded in `.chunks/<tag>.state`, so an interrupted download resumes where it left off. ModelScope files are fetched straight from the domestic CDN and never use the configured proxy; fallbacks are `huggingface_hub.snapshot_download` (HF) and the `modelscope download` CLI (ModelScope).
- **Correct by construction** — partial files are never mistaken for complete ones; `_archive.json` is written only after every file is in place; a single-instance lock stops two syncs at once; after a restart the partially-downloaded shards are resumed *first*.
- **Disk guardrails** — a configurable free-space reserve (`min_free_gb`). Any source whose estimated size + reserve exceeds free space is skipped (`no_space`) instead of filling the disk; the watchdog resumes automatically once space is freed.
- **Local web dashboard** — `archive.py ui` serves a stdlib-only page at <http://127.0.0.1:8765>: live speed curve, per-shard progress and ETA, current stage, tier progress, queue, event log and a searchable catalog. Restart the sync or switch tiers from the browser.
- **Watchdog** — restarts stalled sync sessions automatically (log quiet for too long) and resumes after `no_space` when enough disk space is available again.
- **Tape-style cold archiving** — `cut` moves a chosen set of sources into a volume directory of a given capacity (e.g. 1.5 TB / 2.5 TB tape) with `index.yaml`, `README.md` and `SHA256SUMS`, and records them in `tape_ledger.yaml` so they are not downloaded again unless explicitly released.
- **Verification and indexing** — `verify [--hash]` checks sizes and SHA-256 against the manifest; `index` regenerates `INDEX.md` and `manifest.csv`.
- **Discovery** — `scan` polls selected organizations on Hugging Face for new releases and writes a candidate report. It never edits the catalog.

## Repository layout

```text
ModelArk/
├─ archive.py          # main CLI: status / plan / sync / verify / index / scan / cut / stash / state / ui
├─ ui.py               # local web dashboard (standard library only, 127.0.0.1:8765)
├─ catalog.yaml        # the manifest: index + download rules (the only file you hand-edit)
├─ requirements.txt
├─ ark.cmd             # Windows shortcut: .venv\Scripts\python.exe archive.py %*
├─ LICENSE
│
├─ models/             # downloaded weights (git-ignored)
│  └─ <category>/<key>/<source_id>/
│     ├─ ...model files...
│     └─ _archive.json # completion marker: revision, file list, sizes, sha256, timestamp
├─ cuts/               # staging area for tape volumes (git-ignored)
├─ reports/            # sync / scan / UI logs (git-ignored)
├─ tape_ledger.yaml    # which sources went to which tape volume (local state, git-ignored)
├─ INDEX.md            # generated: human-readable catalog with status (git-ignored)
└─ manifest.csv        # generated: machine-readable manifest (git-ignored)
```

## Requirements

- Python 3.10+ (developed on 3.13)
- `pip install -r requirements.txt` — `huggingface_hub`, `PyYAML`, `modelscope`
- Optional but recommended: [aria2c](https://aria2.github.io/) on `PATH` (or set `settings.aria2_path` / the `ARIA2C` environment variable). Without it ModelArk falls back to `huggingface_hub` (slower).
- Windows, Linux or macOS. The dashboard uses only the Python standard library.

## Quick start

```bash
git clone https://github.com/SleepySoft/ModelArk.git
cd ModelArk
python -m venv .venv
# Windows: .venv\Scripts\activate      Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

python archive.py status               # overview: what is present, what is missing
python archive.py plan --tier 1        # dry run: what tier 1 would fetch and how large it is
python archive.py sync --tier 1        # download tier 1 (resumable — just run it again to continue)
python archive.py index                # refresh INDEX.md / manifest.csv
python archive.py verify --hash        # verify file sizes and SHA-256
python archive.py ui                   # dashboard at http://127.0.0.1:8765
```

On Windows, `ark.cmd` is a convenience wrapper: `ark.cmd sync --tier 1`.

## CLI reference

| Command | Description |
|---|---|
| `status` | List every entry/source with its archive state (absent / unmarked / incomplete / complete / on tape) and size. |
| `plan [--tier N] [--category C] [--only k1,k2] [--include-optional]` | Dry run: resolve the filters, list the files and exact size that would be downloaded, report disk-space blocks. |
| `sync [--tier N] [--category C] [--only k1,k2] [--dry-run] [--include-optional] [--update] [--check-update]` | Download according to the catalog. Complete sources are skipped without network. |
| `verify [--hash]` | Verify archived sources. `--hash` recomputes SHA-256 for files whose hash was recorded. |
| `index` | Regenerate `INDEX.md` (detailed index) and `manifest.csv`. |
| `scan` | Scan organizations listed in `scan.orgs` for new models; writes `reports/candidates_<date>.md`. |
| `cut --size 2.5T --name T2026-01 [--dry-run] [--policy category\|greedy] [--margin 0.97] [--dest D] [--only ...] [--tier N] [--category C]` | Cut a tape-sized volume: move the selected sources into `cuts/<name>/models/`, write `index.yaml` / `README.md` / `SHA256SUMS`, mark the sources as "on tape". |
| `state list` | List every tape volume, its sources, timestamp and size. |
| `stash --to <dir> [--pick key[,key/source]] [--dry-run]` | Move archived sources off the download disk into `<dir>/models/...` and record them as *stash* (not yet on any volume). `sync` skips them, but `cut` can still pick them into a volume: files stay where they are, `index.yaml` gets a `stash_at` path. |
| `stash --undo <key\|key/source>...` | Remove the stash mark (state only, files are not moved back). |
| `state disk --cut <name>` or `state disk <key\|key/source>...` | Release tape marks (back to on-disk / re-downloadable). If the cut directory is still present, `models/` is moved back automatically. |
| `state tape <key\|key/source>... [--cut name]` | Manually mark sources as on tape (state only, no files moved). |
| `ui [--port N] [--no-open]` | Start the local web dashboard (read-only view plus restart/tier controls). |

Global options: `--root DIR` overrides `archive_root` from the catalog; `--catalog FILE` selects another catalog file.

## How `catalog.yaml` works

Top-level keys:

| Key | Meaning |
|---|---|
| `schema` | Catalog schema version (currently `1`). |
| `project` | Project name shown in the UI. |
| `archive_root` | Where model files are stored. `null` → `<project>/models`. |
| `reports_dir` | Where logs and reports go. `null` → `<project>/reports`. |
| `settings` | Downloader configuration (see below). |
| `scan` | Organizations, thresholds and regex exclusions used by `scan`. |
| `presets` | Named glob groups (e.g. `original`) reused by sources. |
| `models` | The list of entries. |

### Entry fields

| Field | Description |
|---|---|
| `key` | Unique short name; also the local directory name (lowercase, hyphenated). |
| `name` | Display name. |
| `category` | Top-level folder: `llm-current`, `llm-classic`, `image`, `video`, `audio`, `embedding`, `vision`, `uncensored` (abliterated / uncensored, special purpose). |
| `tier` | `1` lean / `2` recommended / `3` everything / `4` abliterated (special purpose, its own tier). |
| `license` | License note (approximate; the upstream repository is authoritative). |
| `tags` | Free-form tags for searching. |
| `about` | What this is and why it is in the archive. |
| `sources[]` | One or more download sources for the model (see below). |

### Source fields

| Field | Description |
|---|---|
| `id` | Source short name, also the local sub-directory name (`original`, `gguf`, …). |
| `site` | `hf` = Hugging Face, `modelscope` = ModelScope (domestic CDN, no proxy; supports `presets`/`include`/`match`, or whole-repo when no filter is given). |
| `repo` | Repository id, e.g. `Qwen/Qwen3.8-27B`. |
| `role` | Human note about what this source contains. |
| `presets` | Glob groups from the top-level `presets` (e.g. `[original]`). |
| `include` | Extra globs (fnmatch against the path inside the repo). |
| `match` | Regex against the path inside the repo; takes precedence over globs; used to pick exact GGUF quantization files. |
| `approx_gb` | Estimated download size, used for the disk-space guardrail (HF sources are re-checked against the API at run time). |
| `optional` | `true` = optional source, skipped unless `sync --include-optional`. |
| `revision` | Optional branch/commit pin; otherwise the current commit is locked on first download. |

### Example

```yaml
  - key: qwen3.8-27b
    name: Qwen3.8-27B
    category: llm-current
    tier: 1
    license: Apache-2.0
    tags: [text, dense, multimodal, 27B]
    about: >
      A 27B dense multimodal flagship release ...
    sources:
      - id: original
        site: hf
        repo: Qwen/Qwen3.8-27B
        role: original BF16 weights (safetensors)
        presets: [original]
        approx_gb: 51.8
      - id: gguf
        site: hf
        repo: unsloth/Qwen3.8-27B-GGUF
        role: GGUF quantizations Q8_0 / UD-Q6_K / UD-Q4_K_M, incl. mmproj
        match: '^Qwen3\.8-27B-(Q8_0|UD-Q6_K|UD-Q4_K_M)\.gguf$|^mmproj-BF16\.gguf$'
        approx_gb: 63.8
```

### Settings (`settings:` block)

| Key | Default | Meaning |
|---|---|---|
| `min_free_gb` | `300` | Free-space reserve. A source is skipped when `size + reserve > free`. |
| `max_workers` | `8` | Concurrency for the `huggingface_hub` fallback. |
| `retries` | `3` | Retries per source. |
| `proxy` | `null` | Optional HTTP(S) proxy, e.g. `http://127.0.0.1:7890`. |
| `hf_endpoint` | `null` | Alternative Hugging Face endpoint (mirror), e.g. `https://hf-mirror.com`. |
| `downloader` | `auto` | `auto` (aria2c if available, else hub), `aria2`, or `hub`. |
| `aria2_path` | `null` | Path to `aria2c`; `null` → `ARIA2C` env var or `PATH`. |
| `aria2_connections` | `16` | `-x` connections per server. |
| `aria2_split` | `16` | `-s` split count per file. |
| `aria2_jobs` | `4` | `-j` files downloaded in parallel. |

## Curation policy: quantization tiers

For each important model, keep several levels — and stay away from extreme low-bit quants (IQ1/IQ2/Q1/Q2/Q3):

- **Original** — BF16 / native FP8 weights (`original` source)
- **High GGUF** — Q8_0 / UD-Q8_K_XL
- **Medium GGUF** — Q6_K / UD-Q6_K(_XL)
- **Floor GGUF** — Q4_K_M / UD-Q4_K_M / UD-Q4_K_XL

MoE models get Q6/Q8 variants on top of a Q4 floor; the very largest models live in tier 3.

## Abliterated / uncensored tier (`category: uncensored`, `tier: 4`)

The archive keeps a separate tier for **abliterated / uncensored models**. "Abliteration" removes a model's safety alignment by orthogonalizing away its refusal direction in the weights (or by uncensored fine-tuning) — it is a modification of the weights, not a jailbreak prompt. It is useful for security research, red-team/blue-team work and adversarial exercises, and it can also produce harmful or disallowed content — **use it only in lawful, self-responsible settings**.

- **Sources** — `huihui-ai`'s official Hugging Face repositories first (the most active publisher in this space), plus `OBLITERATUS` (a second, deeper abliteration route) and `cognitivecomputations/Dolphin 3.0` (the classic uncensored-fine-tune representative). A 2026-12 extension adds the large-model abliterated line: `OpenUncensored`'s DeepSeek-V4.1-Flash-1214-Uncensored (FP8 master), huihui-ai's DeepSeek-V4-Flash-0731 / GLM-5.3-Flash / Qwen3.8-Flash-Next, `spiritfather`'s MiniMax-M3, `Youssofal`'s MiniMax-M2.7, `operationrange`'s MiniMax-M3.1-Flash, `mradermacher`'s gpt-oss-120b and `LiconStudio`'s Gemma-4-31B. Repositories marked `gated=auto` (e.g. `orcarouter`) are avoided because they return 401 without a logged-in Hugging Face account.
- **Domestic mirrors** — on ModelScope, the official `huihui-ai` account has only 28 repositories and none of the abliterated line; community mirrors are few. The verified ones are used where they exist and noted inline in `catalog.yaml`: `alex191/Huihui-Qwen3.8-27B-Q4_K.gguf` (metadata and SHA-256 match the official HF Q4_K), `bartowski/cognitivecomputations_Dolphin3.0-Mistral-24B-GGUF` (full mirror) and `huihui-ai/MicroThinker-3B-Preview-v2` (the only abliterated-related repo under the official account). Everything else stays on Hugging Face.
- **Quantization** — again only the regular Q8/Q6/Q4 levels (`Q8_0`/`UD-Q8_K_XL` + `Q6_K`/`Q4_K_M`/`UD-Q4_K_XL`); extreme IQ1/IQ2/Q2/Q3 quants are excluded. Multimodal GGUF sources ship with their `mmproj` file. For the big models each entry keeps only its high + floor pair (e.g. DeepSeek-V4.1-Flash-1214 ships as its FP8 master, which is the same size as its UD-Q4_K_XL GGUF, so the GGUF is not duplicated).
- **How to fetch** — it is independent of tiers 1–3: `sync --tier 4 --category uncensored` fetches just this tier (or `--only <key>` for a single entry); a bare `sync --tier 4` follows the `tier ≤ N` rule and pulls tiers 1–3 as well.

## Gated repositories

Repositories marked *gated* on Hugging Face (login / agreement required) are not bypassed. The default catalog instead uses:

- **ModelScope mirrors** (`site: modelscope`) — FLUX.1/2, SD3/SD3.5, SDXL, LTX-2.5, SAM3, Stable Audio Open, pyannote, EmbeddingGemma-300m, and the Llama 3.1-8B / 3.3-70B / 4-Scout originals;
- **open community GGUF repos** (`site: hf`) — e.g. TheBloke / unsloth quantizations.

## ModelScope as a domestic source

ModelScope carries same-named or official mirrors of nearly every repository in this catalog. Each still-pending source was compared file-by-file against Hugging Face (paths, sizes, SHA-256) and switched to `site: modelscope` where it matched, so downloads come straight from the domestic CDN (no proxy traffic; a fresh connection gets ~30–40 MB/s, while a long-lived one is throttled to a few KB/s after a few hundred MB — hence the chunked short-connection downloader). Small known deltas are noted inline in `catalog.yaml`: ModelScope adds its own `configuration.json`, DeepSeek-R1/V3 and Wan2.2 carry slightly different config/code files, and MiniCPM-V lacks two `.eval_results/*.yaml` files. The ModelScope API exposes a SHA-256 for every file, so `_archive.json` and `verify --hash` cover ModelScope sources too.

## Reliability: resume, locks and the watchdog

- **Completion marker last.** `_archive.json` is written only once every file of a source is present; partial sources show as `UNMARKED` / `INCOMPLETE` and are never counted as done.
- **A `.aria2` control file means "not finished"** — even if the file already has its final size (aria2 pre-allocates). Such files are always resumed, never trusted by size alone.
- **Re-running the same command resumes.** `sync` re-resolves the catalog (pinned to the recorded revision when a marker exists) and only downloads files that are missing or wrong-sized. aria2 resumes from `.aria2`; the hub fallback resumes from `.cache`.
- **Partial shards first.** When a source restarts, files that already have progress (an `.aria2` control file) are queued before fresh files, so nearly-finished shards complete first instead of being starved by the `-j` limit.
- **No orphan aria2.** On Windows, aria2c is started with `--stop-with-process=<python pid>` so it exits if its parent dies.
- **Single-instance lock** (`.sync.lock`, contains the PID). A second `sync` exits with code 2; stale locks from dead processes are cleaned up automatically.
- **Graceful stop.** Ctrl+C keeps finished pieces, refreshes `manifest.csv` and exits with code 130. aria2 saves its control file every 10 s (`--auto-save-interval=10`), so a kill loses only seconds of progress.
- **Updates.** `sync --update --only <key>` moves a source to a newer revision; the old revision is kept in `_archive.json` → `history`.
- **Watchdog (UI process).** Restarts a sync whose log has been quiet for too long, and auto-resumes after a `no_space` finish once enough space has been freed.

## Web dashboard

`python archive.py ui` → <http://127.0.0.1:8765> (use `--port` to change, `--no-open` to skip launching a browser). The page refreshes every 2 seconds and shows:

- totals: archived size / sources, current-tier progress, live speed, disk free space
- **current download** — aria2 shards with per-file progress, connections and ETA
- **speed curve**, **tier progress**, **recently completed**, **queue** (by catalog order for tiers ≤ current run tier), **log events**
- a searchable **catalog table** with tier filter and "incomplete only" toggle

Buttons let you **restart the download** (`POST /api/restart`, optional `{"tier": N}`) — the old sync is asked to stop, aria2 flushes its control files, and a fresh sync starts from where it left off.

## Tape cut & restore (`cut` / `state`)

When the disk cannot hold everything, "cut" an already-archived slice into a tape-sized directory, copy it to tape (e.g. LTFS) and delete it locally:

```bash
python archive.py cut --size 1.5T --name T2026-01 --dry-run   # preview: what is picked, fill ratio
python archive.py cut --size 1.5T --name T2026-01             # move into cuts/T2026-01/ and mark as on tape
python archive.py state list                                  # list tape volumes
python archive.py state disk --cut T2026-01                   # release the volume (moves files back if still present)
```

- **Capacity** — `--size` is decimal bytes (`2.5T` = 2.5×10¹² B) with a `--margin 0.97` headroom by default; `--size 2200Gi` also works.
- **Policies** — default `--policy category` fills category by category in catalog order and stops a category at the first source that does not fit (no cherry-picking smaller items); `--policy greedy` skips non-fitting items and keeps filling.
- **Only clean sources** — must be `COMPLETE`, free of `.aria2` files, and not already on tape. `--only` / `--category` / `--tier` narrow the selection; optional sources need `--include-optional`.
- **Volume layout** — `cuts/<name>/`: `models/...` (same layout as `models/`, ready to copy back), `index.yaml` (machine-readable index with per-file path/size/sha256), `README.md` (how to copy, verify and restore), `SHA256SUMS` (`sha256sum -c` format).
- **Ledger** — `cut` records the sources in `tape_ledger.yaml` *before* moving files, so `sync` skips them afterwards. `status` shows `TAPE`; `ui` shows "on tape" and counts them toward tier progress.
- **Concurrency** — `cut` takes the same `.sync.lock`, so it refuses to run while a sync is active.
- **Restore / change state** — `state disk --cut <name>` releases a whole volume (move `models/` back if the cut directory still exists); `state disk <key/source>` releases a single source; `state tape <key|key/source> --cut <name>` marks sources manually.
- **Stash (off-load before cutting)** — `stash --to E:\stash` moves already-complete sources out of `models/` and records them under `stash` in `tape_ledger.yaml` (with their file manifest copied from `_archive.json`). `sync` skips them, `status` shows `ST`. A later `cut --pick ...` still counts them toward the volume budget and writes them into `index.yaml` / `SHA256SUMS` (each item gets a `stash_at` path); the files are not moved again, so the assembled volume can be larger than the local disk could hold.

## What is in the default catalog

The bundled `catalog.yaml` is one person's curated collection — **99 entries, 115 sources**, in eight categories:

| Category | Content | Entries |
|---|---|---:|
| `llm-current` | 2025–2026 flagship LLMs (Qwen3.8/4, Gemma-4, gpt-oss, DeepSeek V4, GLM-5.x, Kimi K3, MiniMax, MiMo, Mistral-Large-4, …) | 21 |
| `llm-classic` | classics (GPT-2, BERT, T5, ChatGLM-6B, Qwen2.5/3, Mistral-7B, Llama-2/3.1/3.3/4, Mixtral, DeepSeek-V3/R1, BLOOM) | 19 |
| `image` | SD1.5, SDXL, SD3, FLUX.1/2, Qwen-Image, Z-Image-Turbo | 11 |
| `video` | Wan2.2, HunyuanVideo, LTX-2.5, MiniMax-H3 | 6 |
| `audio` | Whisper v3/turbo, Kokoro, VoxCPM2, Qwen3-TTS, Parakeet, MiniMax-Music3, Stable Audio Open, pyannote | 9 |
| `embedding` | all-MiniLM-L6-v2, BGE-M3, BGE-reranker-v2-m3, EmbeddingGemma | 5 |
| `vision` | CLIP, Florence-2, DeepSeek-OCR, GLM-OCR, Unlimited-OCR, Qwen3-VL, SAM3, MiniCPM | 9 |
| `uncensored` | abliterated / uncensored (tier 4): huihui-ai's Qwen3.8/3.5-27B, Qwen4-35B-A3B, GLM-5.3-Flash, Qwen3.8-Flash-Next, DeepSeek-V4-Flash-0731, Gemma-4-26B-A4B / 31B, gpt-oss-20b / 120b, Qwen3-VL-8B, Qwen3-8B v2; OpenUncensored's DeepSeek-V4.1-Flash-1214-Uncensored; MiniMax-M3 / M3.1-Flash / M2.7; OBLITERATUS's Qwen3.8-27B-OBLITERATED; Dolphin 3.0 Mistral 24B; MicroThinker-3B | 19 |

Tiers (estimated, excluding optional sources): **tier 1 ≈ 1.3 TB · tier 2 ≈ 5.7 TB · tier 3 ≈ 13.7 TB**; plus the separate **abliterated tier (tier 4) ≈ 3.6 TB** (19 entries / 21 sources).

> The catalog is just YAML — replace it with your own list. Field documentation is in the header comments of `catalog.yaml`.

## Notes & disclaimer

- ModelArk does **not** host or redistribute model weights. It only downloads them from their upstream repositories; each model remains under its own license (see the `license` field and, authoritatively, the upstream repo).
- `license` values in the catalog are rough notes, not legal advice.
- Downloading is rate-limited by the upstream and by your network; `settings.proxy`, `settings.hf_endpoint` and the aria2 options are there to adapt to your environment.

## License

[MIT](LICENSE) © SleepySoft