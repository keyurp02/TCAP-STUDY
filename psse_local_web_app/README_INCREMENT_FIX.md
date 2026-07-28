# Load increment fix

The previous zero-click page started immediately with the JSON/default value,
often 10 MW, before there was time to edit the field.

This version waits for eight seconds of input inactivity. Every edit restarts
the countdown. No Run button click is required.

Example:
1. Page opens with 10 MW.
2. Type 1 in Load increment.
3. Countdown restarts.
4. After eight seconds, the study starts automatically at 1 MW.
5. The live log prints:
   WEB INPUT CONFIRMED: load_increment_mw = 1 MW

Use `launch_web_app.bat`.
