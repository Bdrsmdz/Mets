# METS User Guide

## Start
1. Run `START_SIMULATOR.bat` for the source version or the portable launcher for the packaged version.
2. Wait for the browser to open automatically.
3. If it does not open, browse to the local HTTP address shown in the console.

## Use The Simulator
1. Select a lab from the main screen.
2. Review gauges, controls, procedure, alarms, score, and instructor panel.
3. Inject a scenario from the instructor panel.
4. Acknowledge alarms, recover the system, verify stability, and complete the log/notification steps.

## Guided And Exam Mode
- Guided mode shows procedural wait hints and supports training-focused practice.
- Exam mode suppresses hints and is used for formal practical assessment.
- Theory and practical exams are launched from the instructor panel.

## Reports
- The score panel shows live progress and final score.
- Export the JSON report after scenario completion.
- Use the replay timeline for debrief and instructor review.

## Troubleshooting
- If controls stop responding, restart the simulator so `ws_port.js` and the local token are refreshed.
- If launch fails because a previous copy is still running, use the provided launcher so it clears stale processes first.
