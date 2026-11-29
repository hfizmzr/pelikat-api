# ONNX Runtime Migration (Paddle/torch → RapidOCR + ONNX Runtime)

The Pelikat API photo pipeline (YOLO bib detection + OCR) runs on **ONNX
Runtime 1.20.1 + RapidOCR 3.3.1** with committed `.onnx` models
(`models/best.onnx`, `models/rapidocr/`). The previous runtime —
ultralytics (torch) + paddlepaddle/paddleocr — is still the full-runtime
baseline elsewhere, but the deployed image ships onnxruntime + rapidocr
only, which makes it ~**1.9 GB smaller** and free of any AVX or heavy
torch dependency. This doc records why the runtime was swapped, what is
pinned where, the known trade-offs, and how to roll back.

## Why the migration

1. **Hard constraint — AVX.** `paddlepaddle==3.0.0` ships AVX-only
   kernels and Paddle discontinued noAVX builds for Python 3.x. The
   staging VPS (`csnet-hazim`, 64-core / 16 GB RAM) has a CPU with
   **zero AVX**, so the Paddle-based OCR worker **crash-looped with
   SIGILL (ExitCode 132)**. onnxruntime and rapidocr have no AVX
   requirement.
2. **Resources.** The torch + paddle runtime exceeds the staging VPS
   memory and thread budgets. The onnxruntime + rapidocr image is
   ~1.9 GB smaller and the inference sessions fit inside the 2 GB / 2
   CPU container caps (`docker-compose.staging.yml`).
3. **Operational.** All models are committed to the repo and
   SHA-256-verified against RapidOCR's manifest: **zero runtime
   downloads**, a deterministic cold start, and no reliance on
   PaddleOCR auto-downloading from the model zoo on first use.

## Training vs deployment artifacts

This is a standard train/deploy (MLOps) separation, **not a model
downgrade**:

- **`.pt` is the training artifact.** `models/best.pt` (Ultralytics
  YOLO) stays the source-of-truth weights; retraining always happens
  there. The `.onnx` is produced by exporting the same weights
  (`ultralytics` export at `imgsz 1280` → `best.onnx`, raw
  `(1, 4+nc, 33600)` output, class names carried in the export
  metadata).
- **`.onnx` is the deployment artifact.** ONNX Runtime runs the exact
  same graphs/weights without needing torch at runtime.
- **OCR is the same story.** The PP-OCRv5 *architecture* is unchanged;
  RapidOCR simply executes the converted ONNX versions of the same
  PP-OCRv5 models instead of the Paddle engine. Bundled under
  `models/rapidocr/`:
  - `ch_PP-OCRv5_mobile_det.onnx` — RapidOCR's conversion of
    PP-OCRv5_mobile_det,
  - `en_PP-OCRv5_mobile_rec.onnx` — Paddle's own
    `en_PP-OCRv5_mobile_rec` (the model the PaddleOCR path used),
    converted with `paddle2onnx==2.1.0` (RapidOCR ships no English
    PP-OCRv5 rec),
  - `latin_PP-OCRv5_rec_mobile.onnx` + the
    `ppocrv5_en_dict.txt` / `ppocrv5_latin_dict.txt` dictionaries
    (the latin rec + dict are kept as fallback overrides).

## Runtime configuration

Pins in `requirements.txt`:

- `onnxruntime==1.20.1` — 1.21.0+ has an **ARM SIGILL regression** per
  upstream reports; do not bump past 1.20.x without re-testing on ARM.
- `rapidocr==3.3.1` — PP-OCRv5 behaviour validated here (direct
  `model_path` wiring, no downloads). Newer 3.x versions change bundled
  defaults (3.10 bundles PP-OCRv6) and pre/post-processing details.

Thread caps (match the container `cpus: '2'` limit; over-threading
makes ORT spin-wait against the CFS quota — 16 threads on 2 CPUs
measured ~10x slower per photo than 2):

- `AI_PHOTOS_ORT_THREADS=2` (default) sets the ONNX Runtime
  `intra_op_num_threads` in `apps/ai_photos/onnx_yolo.py` and
  `apps/ai_photos/reader.py`.
- `OMP_NUM_THREADS=2`, `OPENBLAS_NUM_THREADS=2`, `MKL_NUM_THREADS=2`
  in `docker-compose.staging.yml` (api + photo-worker) and the
  `Dockerfile.prod` / `Dockerfile.dev` images.
- Compose resource limits: `memory: 2g` / `cpus: '2'` on both `api`
  and `photo-worker`.

Env override safety (`pelikat/settings.py`): a stale stack env that
still carries the legacy heavy-runtime value `.../best.pt` is
auto-corrected to `models/best.onnx` (with a warning) when the ONNX
model exists — a deliberately custom `.pt` path is left untouched
because ONNX Runtime cannot parse torch pickles (InvalidProtobuf
crash-loop).

## Known trade-offs & benchmark template

Honest note: the bundled OCR models are PP-OCRv5 *mobile* det + rec, so
a small accuracy drop versus the server-variant Paddle path is possible.
Det-side tuning in `apps/ai_photos/reader.py` mirrors the PaddleOCR 3.x
detector params (RapidOCR's own defaults fragment bib numbers — e.g.
"90048" → "004"): measured on 229 hand-labelled bib crops, RapidOCR
defaults read 67 correctly, the tuned settings 203, and the Paddle path
198. Record any remaining gap as a limitation / future work (swap in a
server-variant rec ONNX).

To fill the table below, run both stacks on the same labelled sample
set and record one row per metric.

| Metric | Paddle/torch path (full runtime) | RapidOCR/ONNX path (deployed) |
|---|---|---|
| OCR accuracy (CER / exact-match) | TODO | TODO |
| Per-image latency | TODO | TODO |
| Peak RAM | TODO | TODO |
| Container image size | TODO | ~1.9 GB smaller |

### Validation on staging

- 445 pytest passed, coverage **93.13%** (previous baseline: 432
  passed / 92.77%).
- Readable-bib parity on the same 6 deterministic bib samples: bib4 →
  `5073`, bib5 → `499` (confidence parity within ±0.05); bib2 boxes
  **exact parity**.
- Behaviour changes flagged for review: bib.jpg / bib3 now **decode**
  via the OpenCV 5 wheel's AVIF support; bib6 is detected but still
  discarded by the review-confidence flow (ruff-level risks noted for
  future work).

## Rollback / compatibility

Restoring requirements and env values alone does NOT bring back the
Paddle/torch runtime: the application code itself changed. On this
branch `apps/ai_photos/reader.py` imports the ONNX YOLO decoder and
`onnxruntime` at module level, and `RapidOcrEngine` imports `rapidocr`
when constructed — with those requirements removed the modules fail
on import, and no `.py` file in the checkout imports `paddleocr`,
`paddle`, or `ultralytics` any more. A real rollback therefore must
restore the previous application code, not just the environment.

The simplest accurate procedure (redeploy from a pre-migration
revision):

1. **Code** — check out the last commit before the runtime swap
   (`360259d feat(api): replace paddleocr runtime with rapidocr ONNX
   pipeline` is the first migration commit; use its parent) and
   build/deploy that image. This restores the Paddle/torch code paths.
   **AVX-capable host required.** The restored Paddle/torch image can
   only run on a host with AVX: on the staging VPS (`csnet-hazim`),
   which has no AVX, the Paddle runtime exits with SIGILL (ExitCode
   132) at startup — redeploying it there just re-creates the crash
   loop this migration fixed. A rollback on that host must target an
   AVX-capable machine, or the ONNX path remains the only option
   there.
2. **Requirements** — that checkout's `requirements.txt` brings back
   `paddlepaddle`, `paddleocr`, `ultralytics` (+ torch chain); the
   `onnxruntime` / `rapidocr` pins never existed there.
3. **Env values** — set `AI_PHOTOS_YOLO_MODEL_PATH` back to the `.pt`
   path and clear the RapidOCR model overrides
   (`AI_PHOTOS_OCR_DET_MODEL`, `AI_PHOTOS_OCR_REC_MODEL`,
   `AI_PHOTOS_OCR_REC_KEYS`); drop `AI_PHOTOS_ORT_THREADS` if
   desired.
4. **Model files** — `.pt` weights are still committed; PaddleOCR
   will re-download its PP-OCRv5 models on first use unless you
   supply them explicitly.

The code guards this: `settings.py` only rewrites the legacy
`best.pt` value when `models/best.onnx` exists, so a full-runtime
checkout with just `best.pt` keeps working.

## Deployment note

The deployed stack (Portainer) builds/pulls
`docker.io/hfizmzr/pelikat-api:staging` from pushes to the `staging`
branch; CI fires `PORTAINER_WEBHOOK_URL_API` on `master` and `staging`
pushes. Portainer stack env is the single source of truth for
configuration — see `docker-compose.staging.yml`.
