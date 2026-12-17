# METS 2.3 — Marine Engineering Training Simulator

[Документація українською](README_UA.md)

METS is a local, bilingual simulator for practising the operation of shipboard auxiliary machinery and responding to faults. It includes 10 laboratory modules, 31 fault scenarios, a theory exam and five practical exams.

## Run from source

Use Python 3.10 or later and a modern browser. The simulator runtime uses the Python standard library.

```sh
python run_simulator.py
```

On Windows, you can also open `START_SIMULATOR.bat`. METS opens the browser after both local services have started. For a terminal-only launch, pass `--no-browser` and use the displayed URL. Press Ctrl+C to stop the server.

Each tab runs a separate virtual engine room. Open a laboratory and use the **Scenarios** tab to inject a fault for guided practice or start an exam. Keep the tab open during an exam. The application keeps scores for the current connection and supports export from the browser.

## Laboratory modules

| Lab | System |
| --- | --- |
| 01 | Oily water separator |
| 02 | Auxiliary steam boiler |
| 03 | Fresh water generator |
| 04 | Refrigeration plant |
| 05 | Hydrophore system |
| 06 | Diesel generators and main switchboard |
| 07 | Fuel separator |
| 08 | Steering gear |
| 09 | Fuel conditioning |
| 10 | Central cooling system |

## Verify changes

```sh
python validate_project.py --strict
python -m pytest -q
```

The second command requires pytest. The suite uses simulated time steps to exercise all 31 fault procedures and five practical exams. [Physics and interface verification](docs/PHYSICS_VALIDATION.md)

To build the portable Windows launcher, install PyInstaller and run `./build_portable.ps1` from PowerShell. The executable and batch launcher are written to `dist/`.

## Teaching material and earlier releases

METS implements simplified machinery models. Its course topics are relevant to STCW A-III/1. Use of a simulator for mandatory training and assessment is governed by STCW Code section A-I/12. [IMO STCW Code](https://wwwcdn.imo.org/localresources/en/OurWork/HumanElement/Documents/34.pdf)

- [Architecture](docs/ARCHITECTURE.md)
- [Physics notes](docs/PHYSICS.md)
- [Laboratory handbook in Ukrainian](manuals/STUDENT_MANUAL_UA.md)
- [Quick-start guide in Ukrainian](docs/USER_GUIDE.md)
- [Student manual in English for v1.0](manuals/STUDENT_MANUAL_EN.md)
- Instructor slide decks are in the original [v2.0 source archive](METS_v2.0_SOURCE.zip).
- `PythonBridge/` contains the earlier prototype server. `run_simulator.py` starts the current runtime.
