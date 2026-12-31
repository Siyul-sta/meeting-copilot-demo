# Meeting Copilot — local demo

An anonymized adaptation of a meeting dashboard: incremental transcript ingestion, state updates, local-token protection, and simulated advice. Original meeting text, internal brief, identities, and credentials are omitted. Live Tactiq/LLM connections are intentionally disabled; simulated advice is scripted, not live AI.

## Run

Python 3.11+ (standard library sufficient for simulation).

```sh
python app.py
```
Open http://127.0.0.1:8765; choose demo mode, select the fictional meeting and start with the consent checkbox.

## Test

```sh
python -m unittest -v test_smoke
```
