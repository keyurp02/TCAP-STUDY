# Local PSS/E POI Web Application

## Files

- `web_app.py` — local Flask server and single-page browser interface.
- `web_worker.py` — launches the PSS/E study without console prompts.
- `psse_study.py` — the working PSS/E study script.
- `start_web_app.bat` — Windows launcher.
- `requirements.txt` — Flask dependency.

## Setup

1. Put your existing `incremental_low_voltage_config.json` in this folder, or
   type its full path into the web page.
2. Confirm that the Python command in `start_web_app.bat` is the same Python
   installation that can import PSS/E 35.6. The launcher currently uses
   `py -3.9` when available.
3. Double-click `start_web_app.bat`.
4. Open `http://127.0.0.1:5000`.

## Operation

1. Enter the base JSON configuration path.
2. Add the POI buses, maximum MW values, and power factors.
3. Click **Run study**.
4. The page displays the live PSS/E console output.
5. The generated self-contained HTML report appears in the output section of
   the same page after it becomes available.

Each run is written under `web_runs/<timestamp>_<id>` so previous studies are
not overwritten.

The local server binds only to `127.0.0.1`, so it is accessible only from the
same computer unless the code is intentionally changed.
