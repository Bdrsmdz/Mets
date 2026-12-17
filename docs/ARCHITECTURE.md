# METS 2.1 architecture

`run_simulator.py` launches `sim_server.py`. An HTTP thread serves the browser files from `web_ui/`, and an asyncio WebSocket server handles telemetry, commands and exams. Both bind to loopback. The startup process claims the actual ports before opening the browser. It serves the connection script in memory with caching disabled.

## Training session

Each WebSocket connection gets a `TrainingSession` with its own ten machinery modules, power bus, active alarms, procedures and exam state. The server steps the machinery once per second after a lab is selected and sends telemetry for that lab. Diesel-generator bus state drives power availability in the other modules in the session.

The server loads laboratory definitions from `labs/` and exam definitions from `exams/`. Machine modules implement operator actions in `marine_simulator/modules/`. `marine_simulator/core/` contains shared alarm, fault, procedure and engine logic. During a practical exam the dispatcher restricts actions to the selected laboratory and holds its scenario fixed.

## Messages

| Direction | Messages |
| --- | --- |
| Server to browser | Lab list, exam catalog, telemetry, alarm confirmation, fault confirmation, exam start and exam result |
| Browser to server | Lab selection, operator actions, alarm acknowledgement, fault injection, reset, exam start and submission |

The browser origin is checked against the local HTTP address. The configuration script provides a per-process token, and the server requires it for incoming commands. Operator commands are checked against the allowed methods and supported arguments for the selected lab.

Exam deadlines use a server monotonic clock, with a wall-clock deadline for the browser display. Completed attempts and telemetry are held in memory. Closing or reloading the tab starts a new connection. The browser can download assessment and alarm data during the session. `session_db.py` and the earlier `PythonBridge/` server remain in the repository for reference.
