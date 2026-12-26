# HTR — Hierarchical Tool Router

Hybrid / Hierarchical Tool Router for MCP servers and Oh-My-Pi (OMP) agent runtimes.

## Components
- **Python MCP Router** (`server.py`, `backends.py`, `muse.py`, `svg_tools.py`, `sculta.json`):
  - Enforces inspect-before-execute (`tools_list`, `tools_search`, `tools_inspect`, `tools_execute`), pinned backend catalog verification, and per-call approval.
  - Run tests: `python -m unittest discover -p "test_*.py"` (**42/42 passing**).
- **OMP Extension** (`omp/`):
  - Keeps `core` tools (file ops + `canvas_*`) always visible while deferring non-core tools behind `htr_list`, `htr_load`, `htr_classify`, and `htr_execute`.
  - **3 Modes** (default: **`strict`**):
    - `strict` — always route non-core tools (`threshold = 0`)
    - `hybrid` — adaptive threshold (`15` deferrable tools)
    - `off` — load every tool directly and hide `htr_*` helpers
  - Switch live in OMP via `/htr strict`, `/htr hybrid`, `/htr off` (persisted atomically to `mode.json`), or override via `HTR_MODE`.
  - Auto-learned classifications are saved atomically to `learned.json` via `htr_classify`.
  - Install into OMP: `.\omp\install.ps1 -ExtensionsDir "$env:USERPROFILE\.omp\agent\extensions" -Fixed`
  - Run tests: `cd omp && node --test universal.test.mjs routing.test.mjs` (**40/40 passing**).
