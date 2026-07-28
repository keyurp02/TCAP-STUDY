# Stable zero-click launcher

Use:

    launch_web_app.bat

It opens a persistent Command Prompt and runs:

    start_zero_click_stable.bat

The launcher:

- prefers `C:\Python39\python.exe`, matching a typical PSS/E 35.6 PSSPY39 setup;
- verifies Flask;
- syntax-checks the application files;
- writes startup and crash information to `web_app_startup.log`;
- keeps the terminal open when an error occurs;
- opens the local web page automatically after the server starts.

Keep the terminal window open while the study is running.

The configuration file must be named:

    incremental_low_voltage_config.json

and placed in the same folder as the launcher.
