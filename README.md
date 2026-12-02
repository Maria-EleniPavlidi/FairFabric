# FairFabric — Running the Code

These instructions apply to all three versions: **primary fairness, Max-Min, and edge-colored fairness**.

## Requirements

The experiments were run on **Ubuntu**. You need Python 3 and Gurobi Optimizer with an **active, valid Gurobi license**. Make sure `gurobi_cl` is available on your `PATH`.

## Configuration

Before running, set `INPUT_DIR` in both the LP generator and solver to the folder containing your graph JSON files. You can change each stage's time limit, in seconds, through `TIME_LIMITS` in the solver script.

## Run

Open a terminal in the folder containing the selected version's scripts. First generate the `.lp` files, then solve them:

```bash
python3 "LP_GENERATOR.py"
python3 "SOLVER.py"
```

Replace `LP_GENERATOR.py` and `SOLVER.py` with the corresponding filenames for your selected version. Run the second command after the first finishes.

## View the visualizations

From the project directory containing the HTML viewer and its data, run:

```bash
python3 -m http.server 8000
```

Open [http://localhost:8000](http://localhost:8000) in your browser and select the viewer. Keep the terminal running; press **Ctrl+C** to stop the server.
