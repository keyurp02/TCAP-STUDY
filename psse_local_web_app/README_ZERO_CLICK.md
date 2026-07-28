# Zero-click PSS/E web application

1. Put `incremental_low_voltage_config.json` in this folder.
2. Ensure the JSON already contains the POI list, MW values, power factors,
   and `load_increment_mw`.
3. Run `start_zero_click.bat`.

The launcher:
- checks/installs Flask,
- starts the local server,
- opens the browser automatically,
- loads the JSON automatically,
- starts the PSS/E study automatically,
- displays the report automatically when it becomes available.

No browser buttons need to be clicked.

Each run is written to `web_runs/<timestamp>_<id>`.
