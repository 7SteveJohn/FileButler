<p align="right"><b>English</b> · <a href="README.zh-CN.md">简体中文</a></p>

<div align="center">
  <img src="icon/picture.png" width="130" alt="FileButler">
  <h1>FileButler</h1>
  <p><b>Turn a messy drive into a private library you can search — and ask questions to.</b></p>
  <p>
    <a href="https://github.com/7SteveJohn/FileButler/releases/latest"><img src="https://img.shields.io/github/v/release/7SteveJohn/FileButler?color=4f8cff&label=release" alt="release"></a>
    <a href="https://github.com/7SteveJohn/FileButler/actions/workflows/ci.yml"><img src="https://github.com/7SteveJohn/FileButler/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-2ea44f" alt="license"></a>
    <img src="https://img.shields.io/badge/Windows-10%20%2F%2011-0078D6?logo=windows&logoColor=white" alt="platform">
    <img src="https://img.shields.io/badge/data-local%20first-2ea44f" alt="local first">
    <img src="https://img.shields.io/badge/LLM-Ollama%20%2F%20OpenAI%20compatible-4f8cff" alt="llm backends">
  </p>
  <p>
    <a href="https://github.com/7SteveJohn/FileButler/releases/latest"><b>↓ Download</b></a>
    &nbsp;·&nbsp; <a href="#what-it-does">Features</a>
    &nbsp;·&nbsp; <a href="#faq">FAQ</a>
    &nbsp;·&nbsp; <a href="#architecture">Architecture</a>
    &nbsp;·&nbsp; <a href="#acknowledgements">Acknowledgements</a>
  </p>
</div>

---

FileButler is a file manager that runs **entirely on your own machine**. It remembers what is on your drive, finds files from a vague description, turns your documents into a knowledge base you can question, and **shows you the plan before it touches a single file**.

AI runs on local open models through [Ollama](https://ollama.com) by default — no data leaves the machine, no API bill. Prefer something else? LM Studio and any OpenAI-compatible cloud endpoint work too; the model and the backend are your choice.

Search, preview, organizing and deduplication **do not depend on AI** — they keep working whether or not a model is running.

**File indexing, full-text and semantic search, and OCR all run locally — no cloud API by default.** Without a cloud API configured, the only network calls are user-triggered: "Check for updates" sends GET requests to `api.github.com` (no background polling), and the installer and the optional local reranking model are downloaded only when you click to. File contents are never uploaded. Once you opt into a cloud API there are three upload points, all explicit: your **question**, together with the retrieved document excerpts and the last few turns of the conversation, goes to the provider you chose; and if "embedding source" is also set to the cloud (it follows local by default), **knowledge-base indexing** sends document chunks to it for embedding — keep embeddings local if you mind, and everything else in the retrieval pipeline stays on this machine.

| The problem | What FileButler does |
|---|---|
| You need a PDF from three months ago and only remember roughly what it said | Search filename, body text and text inside images at once — or just ask "what was in that quote?" |
| You want an LLM to read your documents, without uploading them to someone's server | Documents are parsed, chunked and embedded locally; a local model answers by default, data stays on disk |
| Your folders are a mess but you are afraid to touch them | Plan first → review and tick each move → execute → undo the whole batch if you don't like it |
| You deleted duplicate files and regretted it | Duplicates are **never deleted** — they are moved to a quarantine folder and can be restored |
| Another AI app means another account and another subscription | Local open models by default, zero cost; switch to LM Studio or a cloud API whenever you want |

## What's New in v2.0.0

- **Native Tauri v2 + Rust engine**: the desktop shell, cataloging, in-memory index, natural-language query parser, vector search, file operations and task scheduler now run natively in Rust. AI and document parsing run in a slim, lazy-started worker process that automatically recycles when idle.
- **Four-database isolated storage & lossless auto-upgrade**: the single v1.x database is split into `user.db`, `catalog.db`, `content.db` and `knowledge.db` to eliminate write-lock contention and shrink disk usage. On first launch, v1.x databases are detected and migrated automatically in the background without modifying the original file.
- **Optional NTFS fast-index service**: both the installer wizard and first-run onboarding let you choose between **Detailed Index** and **NTFS Fast Index**, with one-click UAC start/stop control for the read-only `FileButlerUsnSvc` service in Settings.
- **Natural-language file search (zero-model)**: parses dates, sizes, file types and conversational phrasing locally in milliseconds and pushes filters across filename, body text, knowledge base and image results. Live filter chips appear under the search bar, with optional AI-assisted parsing for complex queries.
- **Local multimodal & knowledge-base upgrades**: automatic Ollama detection and startup, hybrid LM Studio / OpenAI-compatible cloud setup, built-in lightweight image search (Chinese-CLIP ONNX), unified ONNX model directory management with lossless migration, and automatic filtering of system/hidden noise entries.
- **Refreshed desktop UI**: Bento-style Dashboard with a segmented storage bar, three refined themes (Warm Paper / Nordic Slate / Obsidian Dark), a plain-language 5-section Settings page with a Task Center drawer, 4-scenario organizing, tightened copy, and cleaner Windows native font pairing.

## Quick start

1. Grab `FileButler-Setup-2.0.0.exe` from [Releases](https://github.com/7SteveJohn/FileButler/releases/latest) (~62.8 MB) and run it — **no administrator rights needed**, it installs into your user profile (the wizard lets you pick a data drive, choose Detailed vs. NTFS Fast indexing, and optionally install the `FileButlerUsnSvc` service)
2. On first launch it scans your user folders — Desktop / Documents / Downloads / Pictures / Videos / Music — and you can search within seconds
3. Want Q&A and semantic search? Install [Ollama](https://ollama.com); the settings page recommends models for your GPU and downloads them in one click (`qwen3` family plus the `bge-m3` embedding model)
4. Already running LM Studio or a cloud API? Switch the backend in Settings — Ollama is optional

> **Requirements**: Windows 10 / 11, 64-bit. Search, preview, organizing and deduplication are fully local and need no external service.
>
> **About the installer**: it is **not code-signed**, so Windows SmartScreen may warn about an "unknown publisher" — click **More info → Run anyway**.

## What needs configuring

| Capability | Requirement |
|---|---|
| Search, natural-language filters, preview, batch operations, duplicate detection, organizing with undo, cleanup, disk usage, weekly report, backups, config import/export | Works right after install — no model needed |
| Q&A, vector semantic search, AI-assisted query breakdown, AI classification, AI rename, file summaries | Needs a chat model: local Ollama / LM Studio / any OpenAI-compatible API |
| Semantic image search, searching text inside images | Enable in Settings; supports built-in lightweight image search (Chinese-CLIP ONNX), a vision model, or Windows built-in OCR |
| Automatic knowledge-base indexing, global hotkey, launch at login, reranking | Off by default — enable in Settings |
| iPhone HEIC photos | Works right after install: thumbnails, full-size preview, capture date, similar-image detection |
| Legacy `.doc` | Not parsed or previewed — save it as `.docx` in Word |

## What it does

### 🔍 Finding files — more than filename matching

- **Automatic cataloging (read-only)**: scans your user folders — Desktop / Documents / Downloads / Pictures / Videos / Music — on startup, watches for changes in the background, new files become searchable within seconds
- **Search syntax**: `ext:pdf`, `size:>100mb`, `dm:week`, `path:Desktop`, `path:"D:\Project Files"`, `cat:图片`, freely combined with keywords — `path:` matches the real on-disk path (wrap paths containing spaces in quotes; Windows user folders are literally named `Desktop`, and unlike `dm:`/`cat:` it takes no translated values). Long tokens go through an FTS5 full-text index, with pinyin and pinyin-initials matching for Chinese filenames (`baogao`, `bg` → 报告), sortable by relevance. Date keywords accept English (`today` / `week` / `month` / `year`) or Chinese (`本周` / `本月`); `cat:` values are the backend's fixed Chinese labels (`图片`, `文档`, …) in either UI language — the category tags shown in the list are display-only translations
- **Real capture dates for photos**: date filters prefer EXIF capture time, so copying or reorganizing files never scrambles a photo timeline; files without EXIF fall back to modified time. iPhone HEIC works too — thumbnails, full-size preview, capture date and similar-image detection
- **Natural-language search (zero-model + optional vector/AI)**: queries like "last week's PDF budget proposal", "invoice from yesterday", or "videos over 100MB" are parsed locally in milliseconds and pushed across filename, body text, knowledge base and image results, with editable condition chips and optional AI-assisted query breakdown
- **Semantic image search + OCR**: supports built-in lightweight image search (Chinese-CLIP ONNX with hubness debiasing and small-icon noise filtering) or a vision model (qwen2.5vl) for captions and text transcription; without a vision model it degrades to built-in Windows OCR (off by default; enable it in Settings). Built-in ONNX models follow the Ollama model directory by default and support custom locations with lossless migration
- **Built-in preview**: plain text and source code inline, rendered Markdown, Office documents (`docx`/`xlsx`/`pptx`), read-only archive contents (`zip`/`tar.*`), in-window PDFs, full-size images (including HEIC/TIFF), and audio/video playback with HTTP Range seeking; `Ctrl+F` focuses search, double-click opens the file; opening a content-search or Q&A citation jumps straight to the matching PDF page and highlights the term in text files
- **Filters you don't have to rebuild**: save the current filter set and reopen it later; star, tag and annotate files you return to
- **Batch operations**: multi-select to move / copy / rename (numbering, `{date}_{parent}_{seq:03}` templates, find & replace, or AI suggestions) / delete (to Recycle Bin) / copy path
- **Two small utilities**: OCR text extraction from images, and SHA-256 checksums for any file
- **English / 简体中文 UI**: switch under Settings → Appearance; the choice is stored in the app's own settings, not the browser locale

### 💬 Asking your documents — a knowledge base that answers

- **Automatic knowledge base**: off by default — flip the switch and new documents in watched folders are parsed, chunked and embedded on arrival, so content search and Q&A work without building an index by hand (while off you can still index a folder manually). Supported formats include PDF, Office documents (except legacy `.doc` — save it as `.docx` first), `.eml` mail, HTML, plain text and source code
- **Q&A plus retrieval**: search raw passages only, or have a local model answer grounded in them. Retrieval fuses vectors with keyword search (reciprocal rank fusion), so keyword hits still work — with citations — even with no model installed. Follow-up questions rewrite the retrieval query automatically; answers cite their sources (file · section · page/sheet), highlight passages actually cited in the answer, and open an in-window preview straight to the matching PDF page when clicked. You can scope a question to one library folder or a single file
- **Optional reranking**: a local reranker (bge-reranker-v2-m3, CPU inference) can re-read and reorder the top results for tighter precision. Off by default, and any failure falls back to plain fusion ranking
- **Index any folder**: add directories to the knowledge base manually
- **Conversation history**: sessions are saved; revisit, continue or delete them from the sidebar

### 🗂️ Organizing and cleaning — you see the plan first

- **Smart organizing (4 clear scenarios)**: rules plus a local LLM classify files in bulk (with per-file category overrides right in the scan table) → a plan is generated → you review and tick each item → moves are executed → **the whole batch can be undone** (and redone). Plans can be saved as templates
- **Duplicate & similar-photo cleanup + Quarantine manager**: three-level hashing finds exact duplicates and 64-bit perceptual hashing (`dHash`) catches resized / re-compressed / burst photos → keep-rules or **side-by-side compare** pick the survivor → the rest move to a quarantine folder (not deleted, undoable). The **Quarantine** tab shows space used per batch and sends verified batches to the Windows Recycle Bin in one click
- **Extra health checks**: find large files, detect sync/numbered conflict copies, and clean empty folders
- **Never a silent move**: every operation is logged (time / source path / destination path) and undoable per batch

### 🖥️ Daily ergonomics

- **Dashboard**: library size, this week's activity, disk usage by category and top directories on one screen
- **Weekly report**: new files, total size, category breakdown and largest files, exportable
- **Model management**: detects RAM and VRAM, recommends a suitable model, shows installed models with disk usage, one-click download and delete (with confirmation)
- **Tray resident + global hotkey**: closing the window minimizes to tray; the global hotkey is opt-in (default combo `Alt+Space`, changeable in Settings); optional launch at login
- **Dark mode**: follow the system or set it manually
- **Low-impact background indexing**: Low / Balanced / Fast performance profiles (staggered batching, ≤1024px pre-scaling for vision models, short keep-alive & auto-unload after batch, optional idle-only scheduling, and one-click stop for image backfill)
- **Smart storage protection & slimming**: recommends a non-system drive on first launch; 10 GB warning / 3 GB auto-pause watermark protection; `float16` on-disk vector storage (with `float32` in-memory BLAS search), `.db.gz` compressed backups, and configurable LRU thumbnail cache
- **5-section Settings & Task Center drawer**: plain-language General / AI Models / Smart Search / Storage & Backup / Advanced sections with background jobs gathered in a Task Center drawer; silent in-app upgrades auto-relaunch the new version, with automatic mirror fallback and strict SHA-256 verification
- **Relocatable data directory**: move the database and caches anywhere through a pointer file with integrity checks
- **Database backups**: automatic daily backup on exit, five kept; manual backup / restore / vacuum from Settings
- **Config import and export**: move your settings to another machine without reconfiguring
- **Update check**: pulls new version notices from GitHub Releases
- **Watched folders and exclusions**: add folders, exclude paths and define custom rules — all in Settings

### 🔒 Privacy

- All data lives in four isolated local SQLite databases (`user.db` / `catalog.db` / `content.db` / `knowledge.db`); nothing is sent anywhere by default
- The optional `FileButlerUsnSvc` helper is strictly read-only over NTFS MFT/USN metadata and never modifies your files
- Cloud APIs are **opt-in**: only if you enter an endpoint is your question text sent to the provider you chose. Keys are encrypted locally with Windows DPAPI, masked in the UI, and validated with "Test connection" before saving
- You can split the two: chat through a cloud model while embeddings stay local with `bge-m3` — configured independently

## The app at a glance

| Page | What it's for |
|---|---|
| **Overview** | Bento-style dashboard, segmented color storage bar, weekly activity, model & storage status |
| **Files** | Natural-language search with filter chips, List / Grid / Timeline views, preview, stars, tags & batch ops |
| **Organizer** | Four clear scenarios: Folder Sorting, Space Saver (duplicates & similar photos), Clutter Cleanup, Undo & Restore |
| **Knowledge** | Grounded Q&A, sources, search-only mode, conversation history, citation preview & memory view |
| **Settings** | Five plain-language sections (General, AI Models, Smart Search, Storage & Backup, Scanning & Rules) + Task Center |

<table>
  <tr>
    <td><img src="docs/screenshots/01-dashboard-en.png" width="420" alt="Overview (Bento layout & storage bar)"></td>
    <td><img src="docs/screenshots/02-files-en.png" width="420" alt="Files list & toolbar"></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/03-organizer-en.png" width="420" alt="Organizer (4 scenarios)"></td>
    <td><img src="docs/screenshots/05-knowledge-en.png" width="420" alt="Knowledge & Q&A"></td>
  </tr>
</table>

<p align="center"><img src="docs/screenshots/04-settings-en.png" width="760" alt="Settings (5 sections & themes)"></p>

## FAQ

**Do I have to install Ollama?**
No. Search syntax, local natural-language filtering, preview, duplicate detection, rule-based organizing, built-in Windows OCR and optional lightweight image search all work without a chat model. Only Q&A, vector semantic search, AI classification and optional AI query breakdown need one.

**Will my files be uploaded?**
Not by default — with a local model, data never leaves the machine. Only if you configure a cloud API endpoint is **the text of your question** sent to the provider you specified. The files themselves are never uploaded.

**Can organizing lose my files?**
It never moves anything silently. Every move is planned and confirmed item by item, logged after execution, and undoable per batch. Name collisions get a `(1)` / `(2)` suffix instead of overwriting. Duplicates are quarantined, not deleted.

**Will it run on an 8 GB GPU?**
Yes. Settings recommends by VRAM; the 8 GB tier maps to `qwen3:8b` (~6 GB).

**Mac or Linux?**
Windows 10 / 11 64-bit only, for now.

**How do I report a bug or request a feature?**
Open an [issue](https://github.com/7SteveJohn/FileButler/issues).

## Recommended models

Settings probes system RAM and GPU VRAM, then recommends the best-fit Qwen3 model with a download entry:

| Hardware | Model | Size |
|---|---|---|
| 24 GB+ VRAM (RTX 3090/4090 and up) | qwen3:32b | ~22 GB |
| 12–16 GB VRAM (RTX 4070/4060 Ti and similar) | qwen3:14b | ~10 GB |
| 8 GB VRAM / 16 GB+ RAM (no discrete GPU) | qwen3:8b | ~6 GB |
| 8–16 GB RAM (low-end or CPU only) | qwen3:4b | ~3 GB |

Embeddings use `bge-m3` (required, ~1.2 GB). Semantic image search additionally needs the vision model `qwen2.5vl:7b` (~6 GB, optional).

Pull them manually if you prefer: `ollama pull qwen3:8b` / `ollama pull bge-m3`

## Model backends

**Local Ollama (default, free)**: detected automatically. Chat and embedding models stay resident for 30 minutes by default, so they are not unloaded after five idle minutes and reloaded on every question (loading a large model takes tens of seconds). With enough memory, enable preload-on-start and keep-resident for zero-wait first answers.

**LM Studio (local, free)**: start LM Studio's local server, switch **Settings → Model backend** to "Cloud API (OpenAI-compatible)", click "Detect local service" to fill in the defaults (`http://127.0.0.1:1234/v1`, no key required), then "Fetch models" and pick one. Embeddings run through LM Studio's embedding model, so Ollama is not needed at all.

**Cloud API (OpenAI-compatible, optional)**:

- Quick-fill presets for DeepSeek, Zhipu GLM, Kimi, Qwen (DashScope), SiliconFlow, OpenRouter, OpenAI and Xiaomi MiMo; any OpenAI-compatible endpoint (vLLM, LM Studio, …) also works
- Cost-saving split: chat through a cloud model for quality, embeddings stay local with `bge-m3` for free — configured independently
- Keys are encrypted locally with Windows DPAPI inside `user.db`, never passed to a third party besides the provider you configured, and never echoed back in the UI
- "Test connection" validates the key and model name before saving

## Architecture

<details>
<summary>Stack, structure and design notes</summary>

Desktop shell and core engines are built with **Tauri v2 + Rust**; the UI is Vue 3 + Naive UI (Vite single-file bundle). AI inference and document parsing run in a slim, lazy-started Python sidecar (`fb-ai-worker`) communicating over a Windows Named Pipe (JSON-RPC 2.0) and recycling automatically when idle.
Storage is split into four isolated single-writer SQLite databases: `user.db` (settings & state), `catalog.db` (file catalog + in-memory index snapshot), `content.db` (body-text FTS5) and `knowledge.db` (knowledge base & vectors). Vector search uses USearch, fused with FTS via reciprocal rank fusion (RRF).
An optional read-only `FileButlerUsnSvc` service provides NTFS MFT / USN Journal fast indexing. Packaging uses `scripts/build_v2_portable.py` plus Inno Setup.

```
src-tauri/
  app/                Tauri v2 desktop shell, tray, hotkey, DWM and command router
  crates/
    fb-storage/       four-DB isolated storage & single-writer repositories
    fb-catalog/       file cataloging, live watcher & in-memory snapshot index
    fb-nlquery/       zero-model natural-language query parser
    fb-vector/        USearch vector index & hubness debiasing
    fb-fsops/         native file ops, organize execute/undo & dedupe
    fb-scheduler/     low-impact background task scheduler
    fb-sidecar/       Named Pipe sidecar lifecycle manager
    fb-usn-svc/       optional read-only NTFS MFT/USN fast-index service
worker/               lazy-started slim AI & document parsing worker
backend/              shared parsing, knowledge base, model adapters & RAG
frontend/             Vue 3 + Naive UI (Vite single-file bundle)
contracts/            four-DB schema & RPC contract definitions
tests/                Python & contract automated test suites
```

**Design constraints worth knowing:**

- **No silent writes.** Filesystem mutations are modelled as plans that must be reviewed, are logged, and are reversible per batch. Duplicates move to quarantine rather than being deleted, and name collisions never overwrite.
- **AI is an enhancement layer.** Every core capability has a non-AI path: FTS5 keyword retrieval instead of vectors, rule-based instead of model-based classification, Windows OCR instead of a vision model.
- **Backend neutrality.** Chat and embeddings are configured independently, so local-only, cloud-only and hybrid setups all use the same retrieval pipeline.

</details>

## Development and packaging

`docs/internal/` holds the maintainer handover notes (HANDOFF / ROADMAP / UPGRADE_PLAN) for whoever continues development or wants to dig into the implementation; they are kept out of the published repo and don't affect how the app is used.

<details>
<summary>Build from source</summary>

### Development

```bash
# Backend (Python 3.10+)
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt

# Frontend (Node 18+)
cd frontend && npm install

# Terminal 1: Vite dev server
cd frontend && npm run dev

# Terminal 2: desktop window attached to the dev server (hot reload)
.venv\Scripts\python main.py --dev
```

### Packaging

```bash
.venv\Scripts\python scripts\build_v2_portable.py
"%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" FileButler.iss
```

### Tests

```bash
.venv\Scripts\python tests\run_all.py           # run all offline test suites in isolated sandboxes
cd src-tauri && cargo clippy --workspace --all-targets -- -D warnings
cd src-tauri && cargo test --workspace          # Rust workspace tests & contract regression
.venv\Scripts\python tests\test_ai_classify.py  # AI classification, end to end (needs Ollama)
.venv\Scripts\python tests\test_rag.py          # knowledge base, end to end (needs Ollama + bge-m3)
```

</details>

## Acknowledgements

FileButler stands on the shoulders of open source — special thanks to Xiaomi's **[Xiaomi-OCR-0](https://github.com/xiaomi-research/Xiaomi-OCR-0)**, an open 0.8B document-parsing model that powers the scanned-document OCR.

Also thanks to [Tauri](https://tauri.app/), [USearch](https://github.com/unum-cloud/usearch), [Qwen3](https://github.com/QwenLM/Qwen3) (chat), [bge-m3](https://huggingface.co/BAAI/bge-m3) (embeddings), [Chinese-CLIP](https://github.com/OFA-Sys/Chinese-CLIP) (lightweight local image search), [PyMuPDF](https://pymupdf.readthedocs.io/), [pypinyin](https://github.com/mozillazg/python-pinyin) and [Naive UI](https://www.naiveui.com/).

## License

MIT — see [LICENSE](LICENSE).
