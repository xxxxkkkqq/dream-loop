# dream-loop

An unofficial, independent engineering implementation of **Dream-RSI**
([arXiv:2609.14858](https://arxiv.org/abs/2609.14858) — *Recursive Self-Improvement
through Evolving Worlds*), paired with a rootless Linux sandbox (`dlbox`),
task/proof verifiers, and a local Workbench (Python backend + browser UI +
Tauri 2 Linux desktop shell).

**Model weights are never trained or modified.** There is no SFT, DPO, or LoRA
weight fine-tuning in this repository. Only the exploration policy file
(`data/policies/policy.py`) changes across cycles.

[![arXiv](https://img.shields.io/badge/arXiv-2609.14858-b31b1b.svg)](https://arxiv.org/abs/2609.14858)
![Python](https://img.shields.io/badge/Python-3.10%2B-blue)
![Platform](https://img.shields.io/badge/Platform-Linux%20x86--64-lightgrey)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

## Architecture

```
Dream-RSI loop (model weights stay frozen; only exploration policy code evolves)

  explore ───────► trees.jsonl ─────► dream: replay ───► policy rewriter ─► argmax redeploy
  Stage 1: policy  one tree = one     Stage 2: reveal    Stage 3: fixed     winning revision
  expands a fixed  replay world;      stored nodes       LLM rewrites       replaces incumbent
  B x (R+1) grid   Equation 1 scores  deterministically, policy.py          policy (CAS)
  in waves         each revision      zero model calls
```

### What is implemented

- **Dream-RSI CLI** (`python3 -m dreamloop`): `explore`, `dream`,
  `toolchain-status`, and `toolchain-install`.
- **Isolated policy execution** (`dreamloop/policy_runtime.py`,
  `dreamloop/policy_runtime_worker.py`): policy code runs inside `dlbox` and
  receives only the serialized revealed prefix and legal actions. The parent
  process owns the discovery tree, validates actions, and computes Equation 1.
  Crashed, timed-out, illegal, or zero-reveal revisions are disqualified (`V=None`).
- **Rootless Linux sandbox** (`sandbox/dlbox/`, Rust): user, mount, network,
  PID, IPC, and UTS namespaces; fresh allowlisted root with recursive read-only
  `mount_setattr`; private `/tmp` and `/dev/shm`; dropped capabilities, locked
  securebits, `PR_SET_NO_NEW_PRIVS`, and a seccomp filter blocking mounts and
  nested namespaces. GPU devices are absent unless `--allow-gpu` is explicitly
  passed (and rejected when `DREAMLOOP_CPU_ONLY=1`).
- **Task domains and verifiers**:
  - `humaneval`: Python code synthesis (binary + per-assert graded RPC verifier
    with hidden tests kept outside the candidate sandbox).
  - `lean` / Rocq (`lean_check.py`, `rocq_check.py`): fail-closed single-theorem
    verifiers with canonical statement locking, forbidden-syntax checks, and
    kernel axiom/assumptions auditing inside `dlbox`.
  - Paper domains: `lasso`, `packing`, `sumdiff`, `autocorr`, and `kernels`
    (KernelBench).
- **Local Workbench** (`dreamloop/workbench/`, `web/`, `src-tauri/`):
  - Authenticated local HTTP + SSE API (`WORKBENCH_ADMIN_TOKEN`), SQLite WAL
    state store, content-addressed blob store, process supervisor, Git worktree
    isolation, adversarial `SanityGate`, reusable `LibraryService` (sandbox
    clean-room + repeat verification for Python/Lean/Rocq, FTS5 search, lazy
    body fetch, GC), and human-apply patch export.
  - Zero-build ESM browser UI (`web/`) with Web Worker metrics/diff offloading,
    virtualized node viewport, and ZH/EN interface.
  - Tauri 2 desktop shell (`src-tauri/`) exposing only 3 fixed backend IPC
    commands (`start_backend`, `stop_backend`, `backend_status`).

## What is NOT done / NOT tested

The following items are explicitly **not implemented** or **not verified** in
the current state of this repository:

1. **No model weight training or fine-tuning**: Legacy weight-upgrade tracks
   (LoRA / SFT / DPO) are intentionally absent. Nothing in this repository
   updates model parameters.
2. **No real GPU / CUDA verification (`kernels` domain)**:
   `dreamloop/verifiers/paper/kernels_verify.py` and `dlbox --allow-gpu` have
   **not** been executed against a real GPU/CUDA device in our verification
   runs; only the `DREAMLOOP_CPU_ONLY=1` fail-closed guard path was tested.
   Runtime correctness and timing of the 4 KernelBench tasks on real CUDA
   hardware remain unverified.
3. **No live external LLM or CLI agent end-to-end runs**:
   Online `explore` / `dream` loops against real hosted API keys and external
   CLI harnesses (`claude`, `gemini`, `codex`) have **not** been executed
   end-to-end. All automated tests run offline with deterministic stubs
   (`DREAMLOOP_MOCK=1`, the Workbench `mock` harness, or local stub commands).
   This repository makes **no** empirical benchmark claim of real LLM score
   improvements.
4. **No held-out paper datasets**:
   The six downstream Lasso datasets from the paper (Gisette, RCV1, DNA,
   Leukemia, Colon, Duke Breast) are not bundled and have not been evaluated.
5. **Self-devised parameters where the paper omits exact values**:
   The synthetic Lasso instance recipes, the autocorrelation midpoint grid size
   (`N=1024`), and the sum-difference size/span guardrails are engineering
   choices chosen here rather than official paper constants.
6. **Single-theorem proof scope only**:
   Both `lean_check.py` and `rocq_check.py` support **one theorem per task**
   only. Multi-theorem files, modules/sections, and Rocq project mappings
   (`project_dir` / `_CoqProject`) are rejected. Lean `mathlib` is not
   preinstalled or bundled.
7. **Linux-only sandbox & incomplete release desktop packaging**:
   - `dlbox` requires Linux 5.12+ (`mount_setattr`, unprivileged user
     namespaces, seccomp, x86_64/aarch64). macOS and Windows are not supported.
   - `src-tauri/tauri.conf.json` currently has `"icon": []` (no release icon
     set). Only Linux debug builds and debug `.deb` bundling were tested — no
     signed release artifacts, AppImage/RPM/macOS/Windows builds, or
     auto-updater.
8. **Process-level sandbox boundary, not a microVM**:
   `dlbox` isolates processes via Linux namespaces, read-only mounts, and
   seccomp; it is **not** a microVM and does not defend against Linux kernel
   vulnerabilities. Multi-tenant or hostile code execution requires an external
   VM/microVM.
9. **No automatic writes to user Git repositories**:
   The Workbench exports patches for manual review and application; it does not
   auto-merge or push into a target repository.
10. **Lasso timing cache sensitivity**:
    Reference runtimes (`t_ref`) are cached once on first build in
    `data/cache/paper/lasso/*.npz`; varying host CPU load can shift speedup
    ratios near `R = 1.0`.

## Quick start

```bash
pip install -r requirements.txt

# Build the rootless sandbox binary (required for default strong isolation)
cd sandbox/dlbox && cargo build --release
cp target/release/dlbox ../../sandbox/dlbox-bin
cd ../..

# Run CPU-only self-tests (forbids GPU execution)
python3 tests/run_all.py --cpu-only

# Offline mock Dream-RSI cycle (zero LLM calls)
DREAMLOOP_CPU_ONLY=1 DREAMLOOP_MOCK=1 python3 -m dreamloop explore --source packing --rounds 3 --workers 2
DREAMLOOP_CPU_ONLY=1 DREAMLOOP_MOCK=1 python3 -m dreamloop dream --revisions 2

# Start the local Workbench API server (requires a Bearer token)
WORKBENCH_ADMIN_TOKEN=dev-local-token python3 -m dreamloop.workbench.server --port 8787
# Serve web/ on http://127.0.0.1:4173 (CORS-allowlisted loopback origin)
python3 -m http.server 4173 --bind 127.0.0.1 --directory web
```

For real API-backed CLI runs (not verified in automated CI), set
`DREAMLOOP_API_KEY` and configure `api:` in `config.yaml`:

```bash
python3 -m dreamloop explore --source lasso --rounds 8 --workers 4
python3 -m dreamloop dream --revisions 3
```

## Task domains

| `--source` | Task | Score `s_v` (higher is better) | Correctness gate |
|---|---|---|---|
| `humaneval` | HumanEval Python synthesis | per-assert pass ratio | all asserts pass (hidden outside sandbox) |
| `lean` | Lean 4 theorem proving (8 built-in core-library tasks) | binary | `lean` kernel accepts, no `sorry`, axiom audit |
| `lasso` | Lasso regularization-path solver (17 timing + 17 gate instances) | geometric-mean speedup vs scikit-learn | per-λ objective gate on fresh instances; any fail → 0 |
| `packing` | n-circle packing in the unit square (`n ∈ {26, 32}`) | `Σ r_i` when feasible | containment + non-overlap (`tol = 1e-7`) |
| `sumdiff` | Sum–Difference set `A ⊂ ℤ` | `Γ(A) = log(|A+A|/|A|) / log(|A−A|/|A|)` | distinct ints, size/span guardrails, recomputed `Γ` |
| `autocorr` | Autocorrelation inequality (first variant) | `-Φ₁ = -max(f * f)` | non-negativity + normalization (`tol = 1e-6`) |
| `kernels` | KernelBench (VGG16, LayerNorm, ConvDiv, ConvMax) | `1 / t_cand_ms` | `allclose(atol=rtol=1e-2)`; **requires CUDA torch, untested on real GPU** |

## Configuration & environment variables

All algorithm parameters (`workers`, `rounds`, `replay_rounds`, `revisions`,
`beta1`, `beta2`, `paper:` recipes/timeouts) live in `config.yaml`.

| Variable | Meaning |
|---|---|
| `DREAMLOOP_API_KEY` | API key for the OpenAI-compatible endpoint (read from env only; never passed to candidate sandboxes) |
| `DREAMLOOP_MOCK` | `1` = deterministic offline stubs instead of LLM calls |
| `DREAMLOOP_CPU_ONLY` | `1` = forbid GPU/CUDA execution (`dlbox --allow-gpu` and `kernels_verify` fail closed) |
| `DREAMLOOP_DLBOX` | explicit path to the `dlbox` binary |
| `DREAMLOOP_SANDBOX` | `process` = disable `dlbox` (development fallback; rejected unless explicitly allowed) |
| `WORKBENCH_ADMIN_TOKEN` | Bearer token for the local Workbench HTTP/SSE server |

## Repository layout

```
dream-loop/
├── dreamloop/               # Core Dream-RSI package & Workbench backend
│   ├── cli.py               # Entry point: python3 -m dreamloop <command>
│   ├── llm.py               # OpenAI-compatible client & code-fence parser
│   ├── discovery.py         # Discovery trees (replay worlds)
│   ├── question.py          # Policy-facing world facade & Equation 1
│   ├── explore.py           # Stage 1: online exploration
│   ├── dream.py             # Stage 2+3: replay scoring, rewrite, argmax
│   ├── policy/              # Initial hand-written exploration policy
│   ├── policy_runtime.py    # Sandboxed prefix-only policy runner
│   ├── isolation.py         # Shared dlbox / rlimit process isolation layer
│   ├── contracts.py         # Typed contracts & isolation manifest validation
│   ├── toolchain.py         # Lean 4 / Rocq-Coq toolchain discovery
│   ├── evaluators/          # Evaluator broker
│   ├── tasks/               # humaneval, lean, and paper domains
│   ├── verifiers/           # Python RPC, Lean 4, Rocq/Coq, and paper verifiers
│   ├── workbench/           # Workbench server, API, SQLite store, library, reviews, worktrees
│   └── prompts.py           # Exploration and policy-evolution prompts
├── web/                     # Zero-build Workbench browser UI (ESM + Web Worker)
├── src-tauri/               # Tauri 2 desktop shell & backend guardian
├── sandbox/dlbox/           # Rust rootless Linux sandbox
├── setup/                   # Opt-in Lean toolchain setup script
├── tests/                   # Script-style self-tests (no pytest required)
├── config.yaml              # Configuration knobs
└── requirements.txt         # Core Python dependencies
```

## Testing

```bash
# Python self-tests (CPU-only; skips CUDA kernels via DREAMLOOP_CPU_ONLY)
python3 tests/run_all.py --cpu-only

# Browser UI syntax & Node tests
cd web && npm run check && npm test

# Tauri desktop Rust unit tests
cd src-tauri && cargo test

# Local environment preflight
WORKBENCH_ADMIN_TOKEN=preflight-test python3 -m dreamloop.workbench.preflight
```

Notes on optional tool dependencies in the test suite:
- `test_lean_security.py` runs real Lean 4 kernel tests when `lean` is installed (offline checks always run).
- `test_rocq_security.py` runs real Coq/Rocq kernel tests when `coqc` or `rocq` is installed (offline checks always run).
- `test_browser_e2e.py` runs a real headless Chromium E2E test when Python `playwright` + Chromium are installed.

## Provenance & license

- Released under the [Apache License 2.0](LICENSE).
- Embedded KernelBench reference tasks in `dreamloop/tasks/paper/kernels.py`
  retain their upstream MIT License (© Scaling Intelligence Lab, Stanford
  University, [KernelBench](https://github.com/ScalingIntelligence/KernelBench)).
- HumanEval tasks are downloaded at runtime from
  [openai/human-eval](https://github.com/openai/human-eval) (MIT) and are not
  bundled.

If you reference the underlying algorithm, cite the Dream-RSI paper:

```bibtex
@misc{dreamrsi2026,
  title         = {Dream-RSI: Recursive Self-Improvement through Evolving Worlds},
  year          = {2026},
  howpublished  = {\url{https://arxiv.org/abs/2609.14858}},
  note          = {arXiv:2609.14858}
}
```
