from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import tempfile
import zipfile
import time
import uuid
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import Flask, Response, jsonify, render_template_string, request, send_file, abort

APP_DIR = Path(__file__).resolve().parent
STUDY_SCRIPT = APP_DIR / "psse_study.py"
RUNS_DIR = APP_DIR / "web_runs"
RUNS_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)

JOB_LOCK = threading.Lock()
JOB: dict[str, Any] = {
    "id": None,
    "status": "idle",
    "message": "Ready",
    "log": [],
    "report_path": None,
    "run_dir": None,
    "return_code": None,
}

DOWNLOADABLE_EXTENSIONS = {
    ".xlsx", ".xls", ".csv", ".txt", ".json", ".html", ".htm",
    ".sav", ".raw", ".acc", ".dfx", ".sub", ".mon", ".con",
    ".log", ".out",
}


def current_run_dir() -> Path | None:
    with JOB_LOCK:
        value = JOB.get("run_dir")
    if not value:
        return None
    path = Path(value).resolve()
    return path if path.is_dir() else None


def artifact_category(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".xlsx", ".xls", ".csv"}:
        return "Excel/CSV report"
    if suffix in {".sav", ".raw"}:
        return "PSS/E case"
    if suffix in {".acc", ".dfx", ".sub", ".mon", ".con"}:
        return "ACCC study file"
    if suffix in {".html", ".htm"}:
        return "HTML report"
    if suffix == ".json":
        return "JSON result/configuration"
    return "Study output"


def list_run_artifacts(run_dir: Path) -> list[dict[str, Any]]:
    artifacts = []
    for path in sorted(run_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in DOWNLOADABLE_EXTENSIONS:
            continue

        relative = path.relative_to(run_dir)
        artifacts.append({
            "name": path.name,
            "relative_path": relative.as_posix(),
            "category": artifact_category(path),
            "size_bytes": path.stat().st_size,
            "download_url": "/download/" + relative.as_posix(),
        })
    return artifacts


def safe_artifact_path(run_dir: Path, relative_path: str) -> Path:
    requested = (run_dir / relative_path).resolve()
    try:
        requested.relative_to(run_dir.resolve())
    except ValueError:
        abort(403)

    if not requested.is_file():
        abort(404)
    if requested.suffix.lower() not in DOWNLOADABLE_EXTENSIONS:
        abort(403)
    return requested


PAGE = r"""
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PSS/E POI Hosting-Capacity Study</title>
<style>
:root {
  font-family: Inter, Segoe UI, Arial, sans-serif;
  color-scheme: light;
}
body {
  margin: 0;
  background: #f4f6f8;
  color: #17202a;
}
header {
  padding: 22px 28px;
  background: #16283c;
  color: white;
}
header h1 { margin: 0 0 6px; font-size: 24px; }
header p { margin: 0; opacity: .82; }
main { padding: 22px; max-width: 1500px; margin: auto; }
.panel {
  background: white;
  border: 1px solid #dce2e8;
  border-radius: 10px;
  padding: 18px;
  margin-bottom: 18px;
  box-shadow: 0 2px 9px rgba(0,0,0,.04);
}
.grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(170px, 1fr));
  gap: 12px;
}
label { font-size: 13px; font-weight: 600; display: block; margin-bottom: 5px; }
input, button {
  box-sizing: border-box;
  width: 100%;
  padding: 10px 11px;
  border: 1px solid #bcc7d1;
  border-radius: 7px;
  font: inherit;
}
button {
  width: auto;
  border: 0;
  cursor: pointer;
  background: #1769aa;
  color: white;
  font-weight: 700;
  padding: 11px 17px;
}
button.secondary { background: #5b6874; }
button.danger { background: #a93226; }
button:disabled { opacity: .55; cursor: not-allowed; }
.poi-row {
  display: grid;
  grid-template-columns: 1fr 1fr 1fr 120px;
  gap: 10px;
  align-items: end;
  margin: 10px 0;
  padding: 10px;
  border: 1px solid #e1e6ea;
  border-radius: 8px;
}
.actions { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 14px; }
.status {
  font-weight: 700;
  padding: 10px 12px;
  border-radius: 7px;
  background: #eef3f7;
  margin-bottom: 10px;
}
pre {
  background: #101820;
  color: #d8e3ec;
  min-height: 210px;
  max-height: 430px;
  overflow: auto;
  padding: 14px;
  border-radius: 8px;
  white-space: pre-wrap;
}
iframe {
  width: 100%;
  height: 900px;
  border: 1px solid #ccd5dd;
  border-radius: 8px;
  background: white;
}
.artifact-list {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(290px, 1fr));
  gap: 10px;
  margin-top: 14px;
}
.artifact-card {
  border: 1px solid #dce2e8;
  border-radius: 8px;
  padding: 12px;
  background: #fafbfd;
}
.artifact-card strong {
  display: block;
  overflow-wrap: anywhere;
  margin-bottom: 6px;
}
.artifact-card small {
  color: #65727d;
  display: block;
  margin-bottom: 9px;
}
.artifact-card a {
  display: inline-block;
  text-decoration: none;
  background: #1769aa;
  color: white;
  padding: 8px 11px;
  border-radius: 6px;
  font-weight: 700;
}
.hidden { display: none; }
.note { color: #53606b; font-size: 13px; line-height: 1.45; }
@media (max-width: 900px) {
  .grid, .poi-row { grid-template-columns: 1fr; }
}
</style>
</head>
<body>
<header>
  <h1>PSS/E POI Hosting-Capacity Study</h1>
  <p>Enter POIs, run the local study, and review the output on this page.</p>
</header>
<main>
  <section class="panel">
    <h2>Study inputs</h2>
    <div class="grid">
      <div style="grid-column: span 2">
        <label for="configPath">Base JSON configuration path</label>
        <input id="configPath" value="{{ default_config }}" required>
      </div>
      <div>
        <label for="increment">Load increment (MW)</label>
        <input id="increment" type="number" min="0.001" step="any" value="10">
      </div>
      <div>
        <label for="defaultPf">Default power factor</label>
        <input id="defaultPf" type="number" min="0.01" max="1" step="0.001" value="0.97">
      </div>
    </div>

    <h3>POIs</h3>
    <div id="poiRows"></div>
    <div class="actions">
      <button class="secondary" type="button" onclick="addPoi()">Add POI</button>
      <button id="runButton" type="button" onclick="startRun()">Run study now</button>
    </div>
    <div id="countdown" class="status">
      The study will start automatically after inputs are loaded.
    </div>
    <p class="note">
      The application creates a separate run folder and does not overwrite the
      original JSON. Generator VAR limits remain set to “Apply automatically.”
      Only one PSS/E study is run at a time.
    </p>
  </section>

  <section class="panel">
    <h2>Run status</h2>
    <div id="status" class="status">Ready</div>
    <pre id="log">No study has been started.</pre>
  </section>

  <section id="outputPanel" class="panel hidden">
    <h2>Study output</h2>
    <div class="actions">
      <button type="button" onclick="refreshReport()">Refresh report</button>
      <button class="secondary" type="button" onclick="window.open('/report','_blank')">
        Open report in new tab
      </button>
      <button type="button" onclick="window.location.href='/download-all'">
        Download all results as ZIP
      </button>
    </div>

    <h3>Download reports and saved cases</h3>
    <div id="artifactMessage" class="note">
      Generated Excel, CSV, text, JSON, HTML, ACCC, and PSS/E case files will appear here.
    </div>
    <div id="artifactList" class="artifact-list"></div>

    <h3>HTML report</h3>
    <iframe id="reportFrame" title="PSS/E study report"></iframe>
  </section>
</main>

<script>
let pollTimer = null;
let poiCounter = 0;
let autoStartTimer = null;
let autoStartSeconds = 8;
let studyStarted = false;

function addPoi(bus = "", mw = "", pf = "") {
  poiCounter += 1;
  const row = document.createElement("div");
  row.className = "poi-row";
  row.innerHTML = `
    <div>
      <label>POI bus</label>
      <input class="poi-bus" type="number" min="1" step="1" value="${bus}" required>
    </div>
    <div>
      <label>Maximum MW</label>
      <input class="poi-mw" type="number" min="0.001" step="any" value="${mw}" required>
    </div>
    <div>
      <label>Power factor</label>
      <input class="poi-pf" type="number" min="0.01" max="1" step="0.001" value="${pf}">
    </div>
    <div>
      <button class="danger" type="button" onclick="this.closest('.poi-row').remove()">Remove</button>
    </div>`;
  document.getElementById("poiRows").appendChild(row);
}

function collectPois() {
  return [...document.querySelectorAll(".poi-row")].map(row => ({
    bus: Number(row.querySelector(".poi-bus").value),
    mw: Number(row.querySelector(".poi-mw").value),
    power_factor: row.querySelector(".poi-pf").value === ""
      ? Number(document.getElementById("defaultPf").value)
      : Number(row.querySelector(".poi-pf").value)
  }));
}

async function startRun() {
  if (studyStarted) return;
  studyStarted = true;

  if (autoStartTimer) {
    clearInterval(autoStartTimer);
    autoStartTimer = null;
  }

  const pois = collectPois();
  if (!pois.length) {
    studyStarted = false;
    alert("Add at least one POI.");
    return;
  }

  const payload = {
    config_path: document.getElementById("configPath").value.trim(),
    load_increment_mw: Number(document.getElementById("increment").value),
    default_power_factor: Number(document.getElementById("defaultPf").value),
    pois
  };

  document.getElementById("runButton").disabled = true;
  document.getElementById("outputPanel").classList.add("hidden");

  const response = await fetch("/start", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)
  });
  const data = await response.json();
  if (!response.ok) {
    studyStarted = false;
    document.getElementById("runButton").disabled = false;
    alert(data.error || "Unable to start the study.");
    scheduleAutoStart();
    return;
  }

  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(pollStatus, 1000);
  await pollStatus();
}

async function pollStatus() {
  const response = await fetch("/status");
  const data = await response.json();
  document.getElementById("status").textContent =
    `${data.status.toUpperCase()}: ${data.message}`;
  const log = document.getElementById("log");
  log.textContent = data.log || "";
  log.scrollTop = log.scrollHeight;

  if (data.status === "completed" || data.status === "failed") {
    clearInterval(pollTimer);
    pollTimer = null;
    document.getElementById("runButton").disabled = false;
  }

  if (data.report_available || data.artifacts_available) {
    document.getElementById("outputPanel").classList.remove("hidden");
    refreshReport();
  }
}

function refreshReport() {
  document.getElementById("reportFrame").src = `/report?t=${Date.now()}`;
  refreshArtifacts();
}

function formatBytes(bytes) {
  if (bytes === null || bytes === undefined) return "";
  const units = ["B", "KB", "MB", "GB"];
  let value = Number(bytes);
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(unit === 0 ? 0 : 1)} ${units[unit]}`;
}

async function refreshArtifacts() {
  const response = await fetch(`/artifacts?t=${Date.now()}`);
  if (!response.ok) return;

  const data = await response.json();
  const list = document.getElementById("artifactList");
  const message = document.getElementById("artifactMessage");
  list.innerHTML = "";

  if (!data.artifacts.length) {
    message.textContent = "No downloadable files are available yet.";
    return;
  }

  message.textContent =
    `${data.artifacts.length} downloadable file(s) available.`;

  for (const artifact of data.artifacts) {
    const card = document.createElement("div");
    card.className = "artifact-card";

    const name = document.createElement("strong");
    name.textContent = artifact.name;

    const details = document.createElement("small");
    details.textContent =
      `${artifact.category} • ${formatBytes(artifact.size_bytes)} • ${artifact.relative_path}`;

    const link = document.createElement("a");
    link.href = artifact.download_url;
    link.textContent = "Download";

    card.appendChild(name);
    card.appendChild(details);
    card.appendChild(link);
    list.appendChild(card);
  }
}

function scheduleAutoStart() {
  if (studyStarted) return;

  if (autoStartTimer) clearInterval(autoStartTimer);
  autoStartSeconds = 8;

  const countdown = document.getElementById("countdown");
  countdown.textContent =
    `Study starts automatically in ${autoStartSeconds} seconds. ` +
    `Editing any input restarts the countdown.`;

  autoStartTimer = setInterval(async () => {
    autoStartSeconds -= 1;
    countdown.textContent =
      `Study starts automatically in ${autoStartSeconds} seconds. ` +
      `Current increment: ${document.getElementById("increment").value} MW.`;

    if (autoStartSeconds <= 0) {
      clearInterval(autoStartTimer);
      autoStartTimer = null;
      countdown.textContent =
        `Starting with ${document.getElementById("increment").value} MW increments...`;
      await startRun();
    }
  }, 1000);
}

function installInputWatchers() {
  document.addEventListener("input", event => {
    if (
      event.target.matches(
        "#configPath, #increment, #defaultPf, .poi-bus, .poi-mw, .poi-pf"
      )
    ) {
      scheduleAutoStart();
    }
  });
}

async function autoStartFromConfig() {
  const response = await fetch("/defaults");
  const data = await response.json();

  document.getElementById("configPath").value = data.config_path;
  document.getElementById("increment").value = data.load_increment_mw;
  document.getElementById("defaultPf").value = data.default_power_factor;

  document.getElementById("poiRows").innerHTML = "";
  for (const poi of data.pois) {
    addPoi(poi.bus, poi.mw, poi.power_factor);
  }

  if (!data.pois.length) {
    addPoi();
  }

  scheduleAutoStart();
}

installInputWatchers();
pollStatus();
autoStartFromConfig();
</script>
</body>
</html>
"""


def append_log(line: str) -> None:
    with JOB_LOCK:
        JOB["log"].append(line.rstrip("\n"))
        if len(JOB["log"]) > 6000:
            JOB["log"] = JOB["log"][-6000:]


def normalize_pois(base_config: dict[str, Any], request_data: dict[str, Any]) -> list[dict[str, Any]]:
    existing = {
        int(item["bus"]): item
        for item in base_config.get("pois", [])
        if "bus" in item
    }
    default_pf = float(request_data.get("default_power_factor", 0.97))
    used_new_buses: set[int] = set()
    result: list[dict[str, Any]] = []

    for index, raw in enumerate(request_data["pois"], start=1):
        bus = int(raw["bus"])
        mw = float(raw["mw"])
        pf = float(raw.get("power_factor", default_pf))

        if bus <= 0:
            raise ValueError("Every POI bus must be greater than zero.")
        if mw <= 0:
            raise ValueError("Every POI maximum MW must be greater than zero.")
        if not 0 < pf <= 1:
            raise ValueError("Every power factor must be greater than zero and at most 1.0.")
        if any(item["bus"] == bus for item in result):
            raise ValueError(f"POI bus {bus} was entered more than once.")

        old = existing.get(bus, {})
        candidate = int(old.get("new_bus", bus * 100 if 100000 <= bus * 100 <= 999999 else 200000 + abs(bus)))
        while candidate in used_new_buses or candidate > 999999:
            candidate += 1
            if candidate > 999999:
                candidate = 100000
        used_new_buses.add(candidate)

        result.append({
            "bus": bus,
            "new_bus": candidate,
            "load_id": str(old.get("load_id", index)),
            "mw": mw,
            "power_factor": pf,
        })
    return result


def build_run_config(request_data: dict[str, Any]) -> tuple[Path, Path]:
    base_path = Path(request_data["config_path"]).expanduser().resolve()
    if not base_path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {base_path}")

    with base_path.open("r", encoding="utf-8") as stream:
        config = json.load(stream)

    job_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    run_dir = RUNS_DIR / job_id
    report_dir = run_dir / "Report"
    contingency_dir = run_dir / "Contingency_Results"
    run_dir.mkdir(parents=True, exist_ok=False)

    config["pois"] = normalize_pois(config, request_data)
    config["load_increment_mw"] = float(
        request_data.get("load_increment_mw", 10.0)
    )
    if config["load_increment_mw"] <= 0:
        raise ValueError("Load increment must be greater than zero.")

    config["maximum_test_mw"] = max(float(p["mw"]) for p in config["pois"])

    # OPTIONS(7)=99 means Apply automatically for FNSL/FDNS.
    fdns = list(config.get("fdns_options", [1, 0, 0, 1, 1, 0, 99, 0]))
    if len(fdns) != 8:
        raise ValueError("fdns_options must contain exactly eight integers.")
    fdns[6] = 99
    config["fdns_options"] = fdns

    config["output_sav"] = str((run_dir / "study_case.sav").resolve())
    config["report_json"] = str((run_dir / "study_case.json").resolve())
    config["hosting_capacity_summary_csv"] = str((run_dir / "hosting_capacity_summary.csv").resolve())
    config["deliverability_report_folder"] = str(report_dir.resolve())
    config["contingency_output_root"] = str(contingency_dir.resolve())

    run_config = run_dir / "web_run_config.json"
    with run_config.open("w", encoding="utf-8") as stream:
        json.dump(config, stream, indent=2)

    return run_config, report_dir / "maximum_mw_deliverability_report.html"


def run_worker(run_config: Path, report_path: Path, run_dir: Path) -> None:
    with JOB_LOCK:
        JOB.update({
            "status": "running",
            "message": "PSS/E study is running",
            "report_path": str(report_path),
            "run_dir": str(run_dir),
            "return_code": None,
        })

    command = [sys.executable, "-u", str(APP_DIR / "web_worker.py"), str(run_config)]
    append_log("Starting: " + subprocess.list2cmdline(command))

    try:
        process = subprocess.Popen(
            command,
            cwd=str(APP_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            universal_newlines=True,
        )

        assert process.stdout is not None
        for line in process.stdout:
            append_log(line)

        return_code = process.wait()
        with JOB_LOCK:
            JOB["return_code"] = return_code
            if return_code == 0:
                JOB["status"] = "completed"
                JOB["message"] = "Study completed successfully"
            else:
                JOB["status"] = "failed"
                JOB["message"] = f"Study failed with return code {return_code}"
    except Exception as exc:
        append_log(f"Web runner error: {exc}")
        with JOB_LOCK:
            JOB["status"] = "failed"
            JOB["message"] = str(exc)


@app.get("/")
def index() -> str:
    default_config = str((APP_DIR / "incremental_low_voltage_config.json").resolve())
    return render_template_string(PAGE, default_config=default_config)


@app.get("/defaults")
def defaults() -> Response:
    config_path = (APP_DIR / "incremental_low_voltage_config.json").resolve()
    payload = {
        "config_path": str(config_path),
        "load_increment_mw": 10.0,
        "default_power_factor": 0.97,
        "pois": [],
        "auto_start": False,
    }

    if config_path.is_file():
        try:
            with config_path.open("r", encoding="utf-8") as stream:
                config = json.load(stream)

            payload["load_increment_mw"] = float(
                config.get("load_increment_mw", 10.0)
            )

            pois = []
            for poi in config.get("pois", []):
                if "bus" not in poi:
                    continue
                pois.append({
                    "bus": int(poi["bus"]),
                    "mw": float(poi.get("mw", 0.0)),
                    "power_factor": float(
                        poi.get("power_factor", 0.97)
                    ),
                })

            payload["pois"] = [poi for poi in pois if poi["mw"] > 0]
            payload["auto_start"] = bool(payload["pois"])
        except Exception as exc:
            payload["error"] = str(exc)

    return jsonify(payload)


@app.post("/start")
def start() -> Response:
    data = request.get_json(force=True)

    with JOB_LOCK:
        if JOB["status"] == "running":
            return jsonify(error="A PSS/E study is already running."), 409

    try:
        run_config, report_path = build_run_config(data)
    except Exception as exc:
        return jsonify(error=str(exc)), 400

    with JOB_LOCK:
        JOB.update({
            "id": run_config.parent.name,
            "status": "starting",
            "message": "Preparing PSS/E worker",
            "log": [],
            "report_path": str(report_path),
            "run_dir": str(run_config.parent),
            "return_code": None,
        })

    thread = threading.Thread(
        target=run_worker,
        args=(run_config, report_path, run_config.parent),
        daemon=True,
    )
    thread.start()
    return jsonify(ok=True, job_id=JOB["id"])


@app.get("/status")
def status() -> Response:
    with JOB_LOCK:
        report_path = Path(JOB["report_path"]) if JOB["report_path"] else None
        run_dir = Path(JOB["run_dir"]) if JOB["run_dir"] else None
        artifacts_available = bool(
            run_dir
            and run_dir.is_dir()
            and any(
                path.is_file()
                and path.suffix.lower() in DOWNLOADABLE_EXTENSIONS
                for path in run_dir.rglob("*")
            )
        )
        return jsonify(
            id=JOB["id"],
            status=JOB["status"],
            message=JOB["message"],
            log="\n".join(JOB["log"]),
            report_available=bool(report_path and report_path.is_file()),
            artifacts_available=artifacts_available,
            return_code=JOB["return_code"],
        )


@app.get("/artifacts")
def artifacts() -> Response:
    run_dir = current_run_dir()
    if run_dir is None:
        return jsonify(artifacts=[])
    return jsonify(artifacts=list_run_artifacts(run_dir))


@app.get("/download/<path:relative_path>")
def download_artifact(relative_path: str) -> Response:
    run_dir = current_run_dir()
    if run_dir is None:
        abort(404)

    artifact = safe_artifact_path(run_dir, relative_path)
    return send_file(
        artifact,
        as_attachment=True,
        download_name=artifact.name,
    )


@app.get("/download-all")
def download_all() -> Response:
    run_dir = current_run_dir()
    if run_dir is None:
        abort(404)

    artifacts = list_run_artifacts(run_dir)
    if not artifacts:
        abort(404)

    archive_path = Path(tempfile.gettempdir()) / (
        "psse_results_{}.zip".format(run_dir.name)
    )

    with zipfile.ZipFile(
        archive_path,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
    ) as archive:
        for item in artifacts:
            source = safe_artifact_path(run_dir, item["relative_path"])
            archive.write(source, arcname=item["relative_path"])

    return send_file(
        archive_path,
        as_attachment=True,
        download_name="psse_results_{}.zip".format(run_dir.name),
    )


@app.get("/report")
def report() -> Response:
    with JOB_LOCK:
        report_path = Path(JOB["report_path"]) if JOB["report_path"] else None
    if report_path is None or not report_path.is_file():
        return Response(
            "<h2>The report is not available yet.</h2>",
            status=404,
            content_type="text/html",
        )
    return send_file(report_path, mimetype="text/html")


if __name__ == "__main__":
    url = "http://127.0.0.1:5000"
    print("Starting zero-click PSS/E web application at " + url)

    def open_browser():
        # Give the Flask development server time to bind before opening.
        time.sleep(3.0)
        try:
            webbrowser.open(url, new=1)
        except Exception as exc:
            print("Browser could not be opened automatically: {}".format(exc))
            print("Open manually: " + url)

    threading.Thread(target=open_browser, daemon=True).start()

    try:
        app.run(
            host="127.0.0.1",
            port=5000,
            debug=False,
            threaded=True,
            use_reloader=False,
        )
    except Exception:
        import traceback
        print("The local Flask server terminated unexpectedly.")
        traceback.print_exc()
        raise
