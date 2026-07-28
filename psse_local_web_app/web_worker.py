from __future__ import annotations

import importlib.util
import sys
import traceback
from pathlib import Path


def load_study_module(script_path: Path):
    spec = importlib.util.spec_from_file_location("psse_study_module", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load study script: {script_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: web_worker.py <run_config.json>")

    app_dir = Path(__file__).resolve().parent
    config_path = Path(sys.argv[1]).expanduser().resolve()
    module = load_study_module(app_dir / "psse_study.py")

    import json
    with config_path.open("r", encoding="utf-8") as stream:
        run_config = json.load(stream)

    print(
        "WEB INPUT CONFIRMED: load_increment_mw = {} MW"
        .format(run_config.get("load_increment_mw")),
        flush=True,
    )

    # Call the workflow directly so the console input prompts are bypassed.
    module.run_combined(config_path)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("\nWorkflow terminated with an error:", flush=True)
        traceback.print_exc()
        raise
