<p align="center">
  <img src="docs/gaitor-logo.png" alt="gAItor logo" width="200" />
</p>

# gAItor

AI local model asset manager and sync tool. A self-hosted, Docker-based web UI for managing AI model files across a **library** (NAS/source of truth) and one or more **hosts** (inferencing machines).

Think of it as a smart FTP specifically designed for AI models - browse, sync, retrieve from Hugging Face / CivitAI and other URL's, and deploy models across your local AI infrastructure.

<p align="center">
  <img src="docs/screenshot_1.png" alt="Library view" width="49%" />
  <img src="docs/screenshot_3.png" alt="Model detail and sync" width="49%" />
</p>
<p align="center">
  <img src="docs/screenshot_2.png" alt="Scan and catalog" width="49%" />
  <img src="docs/screenshot_4.png" alt="Settings" width="49%" />
</p>

## This fork

This fork adapts gAItor into a flexible local model library: preserve models and
useful source material, organize them freely, and sync selected files to inference
machines. Models remain editable, movable, replaceable, and removable.

### Added capabilities

- **Path-aware scans:** recognize nested category folders and aliases such as
  `library/lora/...`, `models/vae/...`, and `ComfyUI/models/text_encoders/...`.
  Existing archive metadata supplies names and types when present. Shared suffixes
  such as `.safetensors` do not imply a checkpoint; ambiguous files are marked
  **Needs review**. Scan results show detected types, with optional per-file edits,
  type filters, and one action to add selected files in place. Large selections
  are batched automatically; partial failures remain available for retry.

- **Pinned Hugging Face acquisition:** resolve a requested branch/tag to its full
  commit before listing and downloading files. Record the repository, commit,
  original filename, download URL, and SHA-256. Reject an upstream LFS hash
  mismatch before adding the file to the library. Files without a published LFS
  SHA-256 still receive a locally computed hash.
- **Existing AI Archive import:** in **Settings → Import existing AI Archive
  models**, preview then import v2 `archive.json` manifests beneath `/library`.
  Files stay in place. The catalog retains the original metadata snapshot,
  provenance, activation/usage guidance, and links to preserved supporting files.
  Weights from one manifest are grouped. Reimport skips previously imported files,
  including renamed/moved catalog entries, so personal edits are retained.
- **Host destinations:** open a host and expand **Sync destinations**. Map each
  category to a folder relative to that host’s mount, such as `models/loras` or
  `ComfyUI/models/text_encoders`. Mapped categories use the model filename directly;
  unmapped categories preserve the library path. Saving a mapping does not move
  anything; the next sync applies it. A mapped destination already managed for a
  different model is rejected.

Import checks payload existence and size; it does not rehash the existing library.
Recorded hashes retain their original provenance. Supporting files remain in the
existing archive directories and can be downloaded from model details. Sync still
copies selected model files individually; automatic dependency installation,
complete shard/config/tokenizer bundles, and fresh-download preservation of all
upstream supporting files remain follow-up work. No immutability policy is imposed
by this fork. Previously read-only files retain their existing filesystem permissions.

### Published test containers

Pushes to `dev` and `feature/**` run backend tests, build an AMD64 container,
and check its startup, frontend, API, and configured non-root UID/GID before
publishing AMD64 and ARM64 images to `ghcr.io/lludlow/gaitor`.

- `test`: current `feature/local-model-library` build for manual testing.
- `feature-local-model-library`: branch-specific image.
- `dev`: latest successful integration build.
- `sha-<full-commit>`: image for a specific commit.

The workflow run summary records the published digest. ARM64 is built but its
runtime is not exercised by the AMD64 smoke test. Registry access must be granted
or the package made public before pulling from another machine.

For a registry image, set `image: ghcr.io/lludlow/gaitor:test` in your Compose
service, remove `build:`, set your volume mounts, then run:

```sh
docker compose pull
docker compose up -d
```

### Run this fork

Build from this checkout so the container includes the fork changes:

```sh
docker compose up -d --build
```

Edit `docker-compose.yml` first to mount your library and inference host directories.
For an existing archive, mount the directory containing `library/` at `/library`,
or mount the inner `library/` directly; the importer searches recursively. Metadata
is written under `/library/.gaitor/`; the source manifest and payloads are not changed
by import. Keep the mount writable for normal model management.

For local development, run `make setup-backend`, `make setup-frontend`, and
`make build`. Set `LIBRARY_PATH` and `HOSTS_ROOT` to local or mounted directories,
then run `.venv/bin/uvicorn backend.app:app --host 127.0.0.1 --port 8487`.

API equivalents: `POST /api/library/import-archive` with `{"dry_run": true}`
(the default) or `false`, and `GET`/`PUT /api/hosts/{host_id}/layout` with
`{"mappings": {"loras": "models/loras"}}`. An empty mapping restores the default
library-relative layout. All UI actions are available through the API.

The original project documentation follows.

## Features

- **Library Management** - Centralized model library with metadata, common categories, search, and tagging
- **Host Sync** - Copy models to inferencing machines with real-time progress tracking
- **Bookmarks** - Save references to models of interest without downloading them, with tags, categories, and notes. Download to library when ready.
- **External Retrieval** - Download models from Hugging Face, CivitAI and external locations directly into your library
- **Model Organization** - Rename models in the library, add descriptions and thumbnails, organize in folders and create groups of partner models
- **Web Upload & Scan** - Upload models through the browser or scan for files added directly to storage
- **File Integrity** - SHA-256 hashing for verifying large model file transfers
- **Docker Native** - Single container, volume mounts for library and hosts, PUID/PGID support for NAS

## Quick Start

```yaml
# docker-compose.yml
services:
  gaitor:
    build: .
    image: gaitor:local
    container_name: gaitor
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=America/Chicago
      # - HUGGINGFACE_TOKEN=hf_xxxxx
      # - CIVITAI_API_KEY=xxxxx
    ports:
      - "8487:8487"
    volumes:
      - /path/to/library/models:/library
      - /path/to/host/models:/hosts/local-gpu
      # Add more hosts as volume mounts under /hosts/:
      # - /mnt/laptop/models:/hosts/laptop
      # - /mnt/server2/models:/hosts/server2
    restart: unless-stopped
```

```bash
docker compose up -d
# Open http://localhost:8487
```

### Hosts

Hosts are auto-discovered from subdirectories under `/hosts/` inside the container. Each Docker volume mount creates a host that appears in the UI.

To add a host, mount the remote machine's model directory (via NFS, SMB, or local path) under `/hosts/<name>`:

```yaml
volumes:
  - /path/to/library/models:/library                  # Source of truth
  - /mnt/gpu-pc/models:/hosts/gpu-pc              # Host 1
  - /mnt/laptop/ai-models:/hosts/laptop           # Host 2
  - /mnt/render-node/models:/hosts/render-node    # Host 3
```

The folder name after `/hosts/` becomes the host name in the UI. Names are formatted for display: underscores become spaces and each word is capitalized (e.g. `gpu_workstation` → "Gpu Workstation", `render-node` → "Render-Node"). No configuration files are needed — just add or remove volume mounts and restart the container.

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `PUID` | `1000` | User ID for file operations |
| `PGID` | `1000` | Group ID for file operations |
| `TZ` | `Etc/UTC` | Timezone |
| `PORT` | `8487` | Web UI port |
| `LOG_LEVEL` | `INFO` | Logging level (DEBUG, INFO, WARNING, ERROR) |
| `HUGGINGFACE_TOKEN` | - | Hugging Face API token (for gated models) |
| `CIVITAI_API_KEY` | - | CivitAI API key |

## Development

### Prerequisites
- Python 3.13+
- Node.js 22+
- Docker (for container builds)

### Setup
```bash
# Backend
make setup-backend

# Frontend
make setup-frontend
```

### Run locally
```bash
# Backend (with hot reload)
make dev-backend

# Frontend (with hot reload, separate terminal)
make dev-frontend
```

### Docker development
```bash
make docker-dev
```

### Run tests
```bash
make test
```

## Architecture

- **Backend**: Python 3.13 + FastAPI
- **Frontend**: Svelte 5 + Vite + Tailwind CSS
- **Metadata**: JSON files (no database - network share friendly)
- **Transfers**: Server-side file copy between Docker volume mounts (browser only receives progress updates)

## Storage & Sidecar Files

gAItor stores all metadata as lightweight JSON files alongside your models — no database required. Here is what gets created and where, so you know exactly what to expect (and clean up) at the filesystem level.

### Library (`/library`)

All library metadata lives in a hidden `.gaitor/` directory at the library root. Your actual model files are never modified.

```
/library/
├── .gaitor/                        # All gAItor metadata lives here
│   ├── config.json                 # Library configuration and settings
│   ├── categories.json             # Category definitions (checkpoints, loras, etc.)
│   ├── models/                     # One JSON file per cataloged model
│   │   ├── <model-uuid>.json       # Name, description, source URL, tags, hash, path
│   │   └── ...
│   ├── bookmarks/                  # One JSON file per bookmark (metadata only, no model files)
│   │   ├── <bookmark-uuid>.json    # Name, source URL, tags, notes, target category
│   │   └── ...
│   ├── index.json                  # Compiled model index for fast reads
│   ├── index_bookmarks.json        # Compiled bookmark index for fast reads
│   └── thumbnails/                 # Thumbnail images for models and bookmarks
│       ├── <model-uuid>.webp
│       └── bm-<bookmark-uuid>.webp
├── checkpoints/
│   └── my-model.safetensors        # Actual model file (untouched)
└── loras/
    └── detail-enhancer.safetensors
```

To fully remove gAItor from your library, delete the `.gaitor/` directory. Your model files remain intact.

### Hosts (`/hosts/<host_id>`)

Each synced model on a host gets a hidden sidecar file placed next to it. This is how gAItor tracks which library model a file belongs to and detects renames, moves, or content changes.

```
/hosts/my-server/
├── checkpoints/
│   ├── my-model.safetensors              # Copied model file
│   └── .my-model.safetensors.gaitor.json # Sidecar metadata
└── .gaitor-ignore                        # Optional: patterns to exclude from scans
```

**Sidecar file** (`.{filename}.gaitor.json`) — created when a model is synced or linked:

```json
{
  "library_model_id": "abc-123-uuid",
  "library_name": "My Model",
  "library_relative_path": "checkpoints/my-model.safetensors",
  "current_filename": "my-model.safetensors",
  "synced_at": "2026-04-15T12:00:00Z",
  "hash": "sha256:abcdef..."
}
```

**`.gaitor-ignore`** — optional file at the host root, one pattern per line (fnmatch syntax). Files matching these patterns are excluded from host scans:

```
# Ignore application-generated files
*.bin
temp-models/*
```

To fully remove gAItor tracking from a host, delete all `.gaitor.json` sidecar files and the `.gaitor-ignore` file. Your model files remain intact.

## License

MIT - see [LICENSE](LICENSE)

## Disclosure

It may surprise you I built a local AI model management tool with AI but I did. I had this idea as I was messing with local AI models and passing them across a few machines and wanted a better way to manage it. I did not write the code, ai did, I gave it the idea. I plan to update and keep it functioning as long as I use it and tweak features here and there but its pretty defined scope tool that already went a little overboard. You can do whatever you want with this tool, I dont care. Maybe someone will make something better after seeing this...or already has.