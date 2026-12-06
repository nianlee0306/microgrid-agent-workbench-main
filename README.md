# Microgrid Supervisory Agent Workbench

Review real microgrid recordings, compare supervisory agents, and replay MATLAB PI gains. Security Review checks whether the selected archive window is usable.

## Install

From the repository root, run the following commands with Python 3.12.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

On macOS and Linux, use `./.venv/bin/python` in place of the Windows executable.

## Import the Google Drive recordings

Get the recordings and original `manifest.json` from the data owner. Preserve the bundle’s filenames and relative paths.

For a voltage recording supplied as a MAT file, run `addpath('matlab'); export_controller_log(inputMat, outputCsv)` in MATLAB, using the CSV path listed in the manifest.

```powershell
$recordings = 'C:\path\to\the\recording-bundle'
.\.venv\Scripts\python.exe -m app.cli import --source-dir "$recordings" --manifest (Join-Path $recordings 'manifest.json')
```

Check that all requested runs imported with zero errors. The default catalog is `data/imported/catalog.json`. Override it with `WORKBENCH_CATALOG_PATH` in `.env`.

## Start

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Select a recording and an Agent role. **Local rules** runs without an LLM or API key. Restart after importing. [Open the Workbench](http://127.0.0.1:8000)

In **Controller Tuning**, select a voltage or frequency agent and a recording, then **Search for better gains**. The workbench tests a grid across the allowed gain range and samples more closely around the previous best and the agent's proposal. It selects the fastest modelled ±2% settling time that improves on the previous best, preserves or reduces overshoot and passes the recorded command replay. Search again before applying, or use **Apply** to activate the proposal in the offline replay.

**Recorded response** measures peak excursions and settling in a ±2% or ±5% target band. **Modelled step response** compares baseline and candidate overshoot, 10–90% rise time and ±2% settling time on the same illustrative first-order plant.

## Optional backends

Install and start Ollama to enable local model inference. Pull a model and create `.env` if needed.

```powershell
ollama pull qwen3:4b
if (-not (Test-Path -LiteralPath '.env')) { Copy-Item -LiteralPath '.env.example' -Destination '.env' }
```

Set `WORKBENCH_OLLAMA_MODEL=qwen3:4b` in `.env`, restart, and select **Local · Ollama**. PI replay uses MATLAB Engine when installed, with a Python implementation of the same equations available. The page shows the backend used.

## Evaluation and tests

For recorded evaluation, provide a labeled `evaluation_cases.json` beside the catalog with each case's `case_id`, `condition`, `agent_id`, `task`, `run_id`, `start`, `end`, `signal_ids`, and `ground_truth`.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
```

The automated tests use isolated fixtures.
