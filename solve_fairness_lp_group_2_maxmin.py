"""Three Gurobi runs: red maximum, blue maximum, then minority priority.

Requires Python 3.8+ and a licensed gurobi_cl on PATH; gurobipy is not needed.

Stages 1 and 2 maximise the red / blue staircases each on its own. Proofs are NOT required: whatever the two
runs found (proven or only the best solution before the time limit) is the "best known" count of each colour.
The colour with the smaller best-known count is the MINORITY. Stage 3 keeps the minority at (at least) that
count - it is never given up - and then maximises the majority staircases (breaking majority staircases if that
is what the minority needs), then minimises the total edge length:
maximise W*majority - total_length with W = |E|*(|V|-1)+1, strict majority-before-length priority in ONE solve.
If the two colours do not conflict, both end up at their own maximum.
The report says which maxima are proven; the final status is "optimal" only if everything is proven.
Mixed staircases are reported.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

# Keep this solver self-contained: the generator may be renamed, and an older
# Fairness_lp_2group.py may coexist in the same project. Both scripts must use
# the same LP suffix, graph fingerprint format, and graph validation rules.
LP_SUFFIX = "_minority.lp"
INPUT_DIR = "examples"
TARGET_GRAPH = "*"
TIME_LIMITS = {1: 50000, 2: 50000, 3: 1200}  # Seconds per solve; 0 means unlimited in THIS script.
TIE_PRIORITY = "red"                 # Used only when the independent maxima are equal.


def graph_fingerprint(graph):
    data = json.dumps(graph, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def load_graph(path):
    with open(path, "r", encoding="utf-8") as stream:
        return json.load(stream)


def validate_graph(graph):
    """Apply the same input rules as the generator, without importing its file."""
    if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list) or not isinstance(graph.get("links"), list):
        raise ValueError("Expected a JSON object containing nodes and links arrays.")
    if not graph["nodes"]:
        raise ValueError("The graph must have at least one node.")
    ids = {}
    for kind, entries in (("node", graph["nodes"]), ("edge", graph["links"])):
        values = [str(item["id"]) for item in entries]
        if len(values) != len(set(values)):
            raise ValueError(f"Duplicate {kind} IDs (after conversion to strings).")
        for value in values:
            if not re.fullmatch(r"[A-Za-z0-9]+", value):
                raise ValueError(f"{kind.title()} ID {value!r} must contain only letters/digits; relabel IDs before generating the LP.")
        ids[kind] = set(values)
    for edge in graph["links"]:
        u, v = str(edge["source"]), str(edge["target"])
        if u not in ids["node"] or v not in ids["node"]:
            raise ValueError(f"Edge {edge['id']} references an unknown node.")
        if u == v:
            raise ValueError(f"Self-loop at node {u}: staircase layouts require distinct edge endpoints.")


def read_solution(sol_path):
    solution = {}
    with open(sol_path, encoding="utf-8") as stream:
        for raw in stream:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) >= 2:
                value = float(parts[1])
                if not math.isfinite(value):
                    raise ValueError(f"Non-finite solution value: {parts[0]}")
                solution[parts[0]] = value
    return solution


def integer_count(solution, name):
    value = solution[name]
    if abs(value - round(value)) > 1e-4 or value < -1e-4:
        raise ValueError(f"Invalid staircase count {name}={value}")
    return int(round(value))


def make_stage_lp(base_text, sense, objective, extra_constraints):
    """Always derive each stage from the unchanged base feasible region."""
    _, rest = base_text.split("\nSubject To", 1)
    if extra_constraints:
        extra = "\n".join(f"  {c}" for c in extra_constraints)
        rest = rest.replace("\nBounds", f"\n{extra}\n\nBounds", 1)
    return f"{sense}\n  {objective}\n\nSubject To{rest}"


def _finite_number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (ValueError, TypeError):
        return None


def run_gurobi(lp_path, sol_path, time_limit, start_sol=None,
               gurobi_command="gurobi_cl", threads=0):
    """Run once; obtain proof/status from Gurobi's JSON SolutionInfo when available."""
    lp_path, sol_path = Path(lp_path), Path(sol_path)
    info_path = sol_path.with_suffix(".gurobi.json")
    log_path = sol_path.with_suffix(".log")
    for path in (sol_path, info_path):
        if path.exists():
            path.unlink()
    command = [gurobi_command, "MIPGap=0", "MIPGapAbs=0", "MIPFocus=1", "LogFile=",
               f"ResultFile={sol_path}", f"ResultFile={info_path}"]
    if time_limit > 0:
        command.append(f"TimeLimit={time_limit:g}")
    if threads:
        command.append(f"Threads={threads}")
    if start_sol is not None:
        command.append(f"InputFile={start_sol}")
    command.append(str(lp_path))
    started = time.monotonic()
    with log_path.open("w", encoding="utf-8") as output:
        completed = subprocess.run(command, stdout=output, stderr=subprocess.STDOUT, check=False)
    elapsed = time.monotonic() - started
    log = log_path.read_text(encoding="utf-8", errors="replace")
    info = {}
    if info_path.exists():
        try:
            info = json.loads(info_path.read_text(encoding="utf-8")).get("SolutionInfo", {})
        except (ValueError, OSError):
            pass
    found = sol_path.exists() and bool(read_solution(sol_path))
    code = info.get("Status")
    proven = found and completed.returncode == 0 and (
        code == 2 or (code is None and "Optimal solution found" in log))
    if completed.returncode != 0:
        status = "solver_error"
    elif proven:
        status = "optimal"
    elif code == 9 or "Time limit reached" in log:
        status = "time_limit_with_incumbent" if found else "time_limit_without_incumbent"
    elif code in (3, 4) or "Model is infeasible" in log:
        status = "infeasible_or_unbounded" if code == 4 else "infeasible"
    else:
        status = "feasible_not_proven" if found else "no_solution"
    result = {
        "status": status, "proven_optimal": proven, "solution_found": found,
        "solver_status_code": code, "return_code": completed.returncode,
        "time_seconds": elapsed, "objective_value": _finite_number(info.get("ObjVal")),
        "best_bound": _finite_number(info.get("ObjBound")),
        "mip_gap": _finite_number(info.get("MIPGap")),
        "solution_file": str(sol_path) if found else None, "log_file": str(log_path),
    }
    if completed.returncode != 0:
        print(f"Gurobi exited with return code {completed.returncode}. Log: {log_path}", flush=True)
        print(log[-2000:], flush=True)
    return result


def choose_minority(red_max, blue_max, tie_priority=TIE_PRIORITY):
    if tie_priority not in ("red", "blue"):
        raise ValueError("Tie priority must be red or blue.")
    if red_max == blue_max:
        return tie_priority
    return "red" if red_max < blue_max else "blue"


def final_stage_objective(graph, majority):
    # Actual total length lies in [0,Lmax]. An extra majority staircase improves
    # the objective by W>Lmax, so no length reduction can compensate for losing it.
    max_length = len(graph["links"]) * (len(graph["nodes"]) - 1)
    weight = max_length + 1
    return f"{weight} {majority}_units - total_length", weight


def write_json(path, data):
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def solve_staged(lp_path, graph, time_limits=None, tie_priority=TIE_PRIORITY,
                 gurobi_command="gurobi_cl", threads=0):
    """Exactly three solver calls on success. Stage 3 uses the best solutions of stages 1 and 2, proven or not."""
    limits = TIME_LIMITS if time_limits is None else time_limits
    lp_path = Path(lp_path)
    base_text = lp_path.read_text(encoding="utf-8")
    stem = lp_path.with_suffix("")
    report_path = Path(f"{stem}_stats.json")
    # Clear only this pipeline's old stage outputs, so a stopped new run cannot
    # accidentally display a previous final result as current.
    for stage in (1, 2, 3):
        for suffix in (".lp", ".sol", ".gurobi.json", ".log"):
            path = Path(f"{stem}_stage{stage}{suffix}")
            if path.exists():
                path.unlink()
    report = {
        "format": "biofabric_minority_priority_v1", "graph_sha256": graph_fingerprint(graph),
        "status": "running", "message": "Computing independent maxima.",
        "independent_maxima": None, "minority_color": None, "majority_color": None,
        "minority_target": None, "tie_priority": tie_priority, "tie_policy_applied": False,
        "stages": [], "final_solution": None,
    }

    def save():
        write_json(report_path, report)

    def execute(stage, label, objective, constraints, start_sol=None):
        stage_lp, stage_sol = Path(f"{stem}_stage{stage}.lp"), Path(f"{stem}_stage{stage}.sol")
        stage_lp.write_text(make_stage_lp(base_text, "Maximize", objective, constraints), encoding="utf-8")
        print(f"Stage {stage}/3: {label} ...", flush=True)
        result = run_gurobi(stage_lp, stage_sol, limits[stage], start_sol=start_sol,
                            gurobi_command=gurobi_command, threads=threads)
        result.update({"id": f"stage{stage}", "stage": stage, "label": label, "objective": objective})
        solution = read_solution(stage_sol) if result["solution_found"] else None
        if solution is not None:
            result["red_staircases"] = integer_count(solution, "red_units")
            result["blue_staircases"] = integer_count(solution, "blue_units")
            result["total_staircases"] = integer_count(solution, "total_triplets")
            print(f"  Red={result['red_staircases']} Blue={result['blue_staircases']} "
                  f"Total={result['total_staircases']} | {result['status']} "
                  f"({result['time_seconds']:.2f}s)", flush=True)
        else:
            print(f"  {result['status']} ({result['time_seconds']:.2f}s)", flush=True)
        report["stages"].append(result)
        save()
        return result, solution

    save()
    try:
        red_result, red_sol = execute(1, "maximize red independently", "red_units", [])
        # Stage 2 uses the ORIGINAL base model. It inherits NO red-count constraint.
        blue_result, blue_sol = execute(
            2, "maximize blue independently", "blue_units", [],
            start_sol=red_result["solution_file"],
        )
        # ---- use the best solutions found so far; a proof is NOT required --------------------------------
        known = []                                   # (red, blue, solution file) of every incumbent found
        for res, sol in ((red_result, red_sol), (blue_result, blue_sol)):
            if sol is not None:
                known.append((integer_count(sol, "red_units"), integer_count(sol, "blue_units"), res["solution_file"]))
        if not known:
            report.update(status="no_incumbent",
                          message="Stages 1 and 2 found no solution at all (time limit too short?); stage 3 cannot start.")
            save()
            return report
        red_max = max(k[0] for k in known)           # best known (exact maximum when the stage was proven)
        blue_max = max(k[1] for k in known)
        red_proven, blue_proven = red_result["proven_optimal"], blue_result["proven_optimal"]
        minority = choose_minority(red_max, blue_max, tie_priority)
        majority = "blue" if minority == "red" else "red"
        target = red_max if minority == "red" else blue_max
        # reference layout: reaches the minority target and has the most majority staircases among the known ones
        minority_index = 0 if minority == "red" else 1
        majority_index = 1 - minority_index
        reference = max((k for k in known if k[minority_index] == target), key=lambda k: k[majority_index])
        baseline_majority, reference_file = reference[majority_index], reference[2]
        maxima_proven = red_proven and blue_proven

        def upper_bound(result, best, proven):
            """Largest count the colour could still reach: the proven maximum, or Gurobi's bound of the stage."""
            if proven:
                return best
            bound = result.get("best_bound")
            return None if bound is None else max(best, int(math.floor(bound + 1e-6)))

        red_ub, blue_ub = upper_bound(red_result, red_max, red_proven), upper_bound(blue_result, blue_max, blue_proven)
        minority_ub = red_ub if minority == "red" else blue_ub
        majority_best = blue_max if majority == "blue" else red_max
        # the minority choice is certain if the minority colour can not reach more than the majority already has
        minority_choice_certain = minority_ub is not None and minority_ub <= majority_best
        objective, weight = final_stage_objective(graph, majority)
        report.update(independent_maxima={"red": red_max, "blue": blue_max},
                      independent_maxima_proven={"red": red_proven, "blue": blue_proven},
                      independent_maxima_upper_bounds={"red": red_ub, "blue": blue_ub},
                      minority_choice_certain=minority_choice_certain,
                      minority_color=minority, majority_color=majority, minority_target=target,
                      tie_policy_applied=(red_max == blue_max), length_priority_weight=weight,
                      baseline_majority=baseline_majority)
        print(f"Best known maxima: red={red_max} ({'proven' if red_proven else 'NOT proven'}), "
              f"blue={blue_max} ({'proven' if blue_proven else 'NOT proven'}). "
              f"Minority={minority}" + (" (equal counts; tie policy)." if red_max == blue_max else " (smaller count)."), flush=True)
        if not minority_choice_certain:
            print(f"Note: the minority choice rests on best-known counts; Gurobi's bounds (red <= {red_ub}, "
                  f"blue <= {blue_ub}) do not rule out that the other colour is the smaller one.", flush=True)
        # The minority is never given up: at least its best known count. The majority floor is attained by the
        # reference layout, so it excludes no optimum and protects limited-time incumbents.
        constraints = [f"keep_minority: {minority}_units >= {target}",
                       f"keep_baseline_majority: {majority}_units >= {baseline_majority}"]
        save()
        final_result, final_sol = execute(
            3, f"keep {minority}>={target}; maximize {majority}; minimize total edge length",
            objective, constraints, start_sol=reference_file)
        if final_sol is None:
            fallback_path = Path(f"{stem}_stage3.sol")
            shutil.copyfile(reference_file, fallback_path)
            final_sol = read_solution(fallback_path)
            final_result.update(
                solution_found=True, solution_file=str(fallback_path), used_reference_fallback=True,
                red_staircases=integer_count(final_sol, "red_units"),
                blue_staircases=integer_count(final_sol, "blue_units"),
                total_staircases=integer_count(final_sol, "total_triplets"),
            )
        if final_sol is not None:
            final_minority = integer_count(final_sol, f"{minority}_units")
            final_majority = integer_count(final_sol, f"{majority}_units")
            if final_minority < target:
                raise ValueError("The final solution lost minority staircases.")
            if final_majority < baseline_majority:
                raise ValueError("The final solution lost majority staircases below the feasible baseline.")
            report["final_solution"] = final_result["solution_file"]
            report["majority_loss_from_independent_maximum"] = max(0, majority_best - final_majority)
            if final_result["proven_optimal"] and maxima_proven:
                status = "optimal"
                message = "Minority maximum, maximum compatible majority count, and minimum tie-break length proven."
            elif not maxima_proven:
                status = "maxima_not_proven"
                unproven = [c for c, p in (("red", red_proven), ("blue", blue_proven)) if not p]
                message = (f"Stage 3 ran on the best solutions found (not proven optimal for: {', '.join(unproven)}). "
                           f"The {minority} staircases are kept at {final_minority} (never below the best known {target}); "
                           f"the {majority} staircases were then maximised ({final_majority})"
                           f"{'' if final_result['proven_optimal'] else ', not proven optimal either'}.")
            else:
                status = "final_incumbent_not_proven"
                message = ("Minority maximum preserved. Majority preservation and the length tie-break are not yet "
                           "proven optimal.")
            if final_result.get("used_reference_fallback"):
                status = "reference_fallback"
                message = (
                    f"Stage 3 returned no incumbent ({final_result['status']}). "
                    f"Saved the reference layout with {minority}={final_minority} and "
                    f"{majority}={final_majority}."
                )
            report.update(status=status, message=message)
        save()
        return report
    except Exception as exc:
        report.update(status="error", message=str(exc))
        save()
        raise


# =============================================================================
# Layout evaluation (everything below works ONLY on node rows / edge columns)
# =============================================================================
def get_general_stats(graph):
    color_map = {str(n['id']): n.get('color', 'unknown').lower() for n in graph['nodes']}
    red = sum(1 for c in color_map.values() if c == 'red')
    blue = sum(1 for c in color_map.values() if c == 'blue')
    return {"general_red_nodes": red, "general_blue_nodes": blue, "total_nodes": len(graph['nodes'])}


def triplets_from_layout(edge_pos, node_pos, edge_map):
    """3 consecutive columns, common centre, distinct other endpoints, monotone in the node order."""
    order = sorted(edge_pos, key=lambda e: edge_pos[e])
    triplets = []
    for i in range(len(order) - 2):
        e1, e2, e3 = order[i:i + 3]
        common = set(edge_map[e1]) & set(edge_map[e2]) & set(edge_map[e3])
        for ctr in common:
            others = [[x for x in edge_map[e] if x != ctr][0] for e in (e1, e2, e3)]
            if len(set(others)) < 3:
                continue
            p = [node_pos[x] for x in others]
            if p[0] < p[1] < p[2] or p[0] > p[1] > p[2]:
                triplets.append({"center": str(ctr), "edges": [e1, e2, e3], "start": i})
    return triplets


def unit_class(center_color, nb_colors):
    """Same rule as the viewer: blue centre -> blue if at least one neighbour is blue, else mixed;
    red centre -> red if at least one neighbour is red, else mixed."""
    if center_color == "blue":
        return "blue" if "blue" in nb_colors else "mixed"
    if center_color == "red":
        return "red" if "red" in nb_colors else "mixed"
    return "other"


def analyse_layout(edge_pos, node_pos, edge_map, color_map):
    """Counting rule (everything is read from the layout):
      * staircase (unit) = THREE consecutive columns with a common centre and strictly
                           increasing or decreasing opposite endpoint rows. Row gaps and
                           the centre's position do not matter. Overlapping windows count.
      * run = maximal chain of such windows whose starts differ by one column at the
              same centre. A monotone k-edge run contributes k-2 staircases.
      * class = blue / red / mixed by unit_class(), using all three other endpoints.
      * nodes = centre once per run + the other endpoint of every edge of the run.
                A turning edge is included only if it belongs to another valid window.
      The legacy unit_* keys now count triplets, not adjacent pairs."""
    order = sorted(edge_pos, key=lambda e: edge_pos[e])
    triplets = triplets_from_layout(edge_pos, node_pos, edge_map)

    def other(e, c):
        u, v = edge_map[e]
        return v if u == c else u

    unit_counts = {"blue": 0, "red": 0, "mixed": 0, "other": 0}
    by_center = {}
    for t in triplets:
        c = t["center"]
        t["other_endpoints"] = [other(e, c) for e in t["edges"]]
        t["other_endpoint_rows"] = [node_pos[n] for n in t["other_endpoints"]]
        t["class"] = unit_class(color_map.get(c), [color_map.get(n) for n in t["other_endpoints"]])
        unit_counts[t["class"]] += 1
        by_center.setdefault(c, []).append(t)

    runs = []
    for c, windows in by_center.items():
        k = 0
        while k < len(windows):
            j = k
            while j + 1 < len(windows) and windows[j + 1]["start"] == windows[j]["start"] + 1:
                j += 1
            first, last = windows[k]["start"], windows[j]["start"] + 2
            cols = list(range(first, last + 1))
            edges = order[first:last + 1]
            others = [other(e, c) for e in edges]
            nodes = [c] + others
            run_counts = {"blue": 0, "red": 0, "mixed": 0, "other": 0}
            for t in windows[k:j + 1]:
                run_counts[t["class"]] += 1
            runs.append({
                "center": c,
                "center_color": color_map.get(c, "unknown"),
                "edges": edges,
                "columns": cols,
                "other_endpoints": others,
                "other_endpoint_rows": [node_pos[x] for x in others],
                "center_row": node_pos[c],
                "length": len(edges),
                "units": j - k + 1,                         # exactly len(edges) - 2
                "triplets": windows[k:j + 1],
                "run_counts": run_counts,
                "core_edges": len(edges),
                "nodes": nodes,
                "red_nodes": sum(1 for n in nodes if color_map.get(n) == "red"),
                "blue_nodes": sum(1 for n in nodes if color_map.get(n) == "blue"),
            })
            k = j + 1
    runs.sort(key=lambda r: r["columns"][0])
    return {
        "triplets": triplets,
        "runs": runs,
        "unit_count": sum(unit_counts.values()),
        "unit_counts": unit_counts,
        "red_nodes": sum(r["red_nodes"] for r in runs),
        "blue_nodes": sum(r["blue_nodes"] for r in runs),
        "active": {e for r in runs for e in r["edges"]},
    }


def signature(an):
    return (len(an["triplets"]), an["unit_count"], an["unit_counts"]["blue"], an["unit_counts"]["red"],
            an["unit_counts"]["mixed"], an["unit_counts"]["other"],
            len(an["runs"]), an["red_nodes"], an["blue_nodes"])


def edge_class(e, edge_map, color_map):
    u, v = edge_map[e]
    cu, cv = color_map.get(u), color_map.get(v)
    if cu == "blue" and cv == "blue":
        return "blue"
    if cu == "red" and cv == "red":
        return "red"
    return "mixed"


def _blocks_order(edge_pos, an, edge_map, color_map):
    """Order: blue blocks | mixed blocks | red blocks | inactive edges (blocks = chains of runs sharing an edge)."""
    runs = an["runs"]
    active = an["active"]
    parent = list(range(len(runs)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    owner = {}
    for i, r in enumerate(runs):
        for e in r["edges"]:
            if e in owner:
                parent[find(i)] = find(owner[e])
            else:
                owner[e] = i
    blocks = {}
    for i in range(len(runs)):
        blocks.setdefault(find(i), []).append(i)

    block_info = []
    for idx_list in blocks.values():
        seq = sorted({e for i in idx_list for e in runs[i]["edges"]}, key=lambda e: edge_pos[e])
        centers = {runs[i]["center_color"] for i in idx_list}
        classes = [edge_class(e, edge_map, color_map) for e in seq]
        fb = next((k for k, c in enumerate(classes) if c == "blue"), None)
        fr = next((k for k, c in enumerate(classes) if c == "red"), None)
        if fb is not None and fr is not None and fr < fb:
            seq = seq[::-1]
        grp = 0 if centers == {"blue"} else 2 if centers == {"red"} else 1
        block_info.append((grp, min(edge_pos[seq[0]], edge_pos[seq[-1]]), seq))
    block_info.sort(key=lambda b: (b[0], b[1]))
    new_order = [e for _, _, seq in block_info for e in seq]
    inactive = [e for e in sorted(edge_pos, key=lambda e: edge_pos[e]) if e not in active]
    rank = {"blue": 0, "red": 1, "mixed": 2}
    inactive.sort(key=lambda e: (rank[edge_class(e, edge_map, color_map)], edge_pos[e]))
    return new_order + inactive


def reorder_edges(edge_pos, node_pos, edge_map, color_map):
    """Final column order  blue | red | inactive.  Every candidate order is re-evaluated and only
    accepted when ALL counts (triplets, staircase units, blue/red units, red/blue nodes) are identical to
    the solver's layout - so the reordering can never change what the ILP optimised."""
    base = analyse_layout(edge_pos, node_pos, edge_map, color_map)
    sig = signature(base)
    active = base["active"]

    candidates = []
    candidates.append(_blocks_order(edge_pos, base, edge_map, color_map))
    original = sorted(edge_pos, key=lambda e: edge_pos[e])
    candidates.append([e for e in original if e in active] + [e for e in original if e not in active])
    for order in candidates:
        pos = {e: i for i, e in enumerate(order)}
        if signature(analyse_layout(pos, node_pos, edge_map, color_map)) == sig:
            return pos
    return {e: i for i, e in enumerate(original)}


def parse_solution(sol_path, color_map, edge_map):
    stats = {
        "solution_found": False,
        "model_triplets": 0, "model_imbalance": None, "model_length": None,
        "triplet_count": 0, "staircase_count": 0, "staircases": [], "staircase_triplets": [],
        "red_nodes": 0, "blue_nodes": 0, "total_nodes_in_staircases": 0,
        "run_count": 0, "blue_units": 0, "red_units": 0, "mixed_units": 0,
        "model_units": None,
        "active_edges": 0, "inactive_edges": 0, "edge_order": [], "node_order": [],
        "edge_columns": {}, "node_rows": {},
        "total_edge_length": 0, "longest_red": 0, "longest_blue": 0, "longest_mixed": 0, "max_length": 0,
        "inactive_last_ok": True, "blue_before_red_ok": True, "reordered": False,
    }
    if not os.path.exists(sol_path):
        return stats
    solution = read_solution(sol_path)

    node_pos, edge_pos = {}, {}
    for var, val in solution.items():
        if var.startswith("pos_n"):
            node_pos[var[len("pos_n"):]] = round(val)
        elif var.startswith("pos_e"):
            edge_pos[var[len("pos_e"):]] = round(val)
    if not node_pos:
        return stats
    if set(node_pos) != set(color_map) or set(edge_pos) != set(edge_map):
        raise ValueError("Solution node/edge positions do not match the graph.")
    if set(node_pos.values()) != set(range(len(node_pos))) or set(edge_pos.values()) != set(range(len(edge_pos))):
        raise ValueError("Solution positions must be permutations of consecutive row/column indices.")
    stats["solution_found"] = True
    stats["model_triplets"] = int(round(solution.get("total_triplets", 0)))
    stats["model_imbalance"] = solution.get("imbalance")
    stats["model_length"] = solution.get("total_length")
    stats["model_units"] = solution.get("total_units")

    # Keep the actual solver order. Rewriting only pos_e* would invalidate the
    # associated precedence, adjacency and triplet variables in the .sol file.

    an = analyse_layout(edge_pos, node_pos, edge_map, color_map)
    triplets, stairs, active = an["triplets"], an["runs"], an["active"]

    order = sorted(edge_pos, key=lambda e: edge_pos[e])
    classes = [("inactive" if e not in active else edge_class(e, edge_map, color_map)) for e in order]
    # checks: (1) no active edge after an inactive one,
    #         (2) no pure-blue active edge after a pure-red active edge
    seen_inactive, seen_red, inactive_ok, blue_red_ok = False, False, True, True
    for c in classes:
        if c == "inactive":
            seen_inactive = True
        else:
            if seen_inactive:
                inactive_ok = False
            if c == "red":
                seen_red = True
            if c == "blue" and seen_red:
                blue_red_ok = False
    stats["inactive_last_ok"] = inactive_ok
    stats["blue_before_red_ok"] = blue_red_ok

    stats["triplet_count"] = len(triplets)
    stats["staircase_count"] = len(triplets)            # one staircase per monotone window of 3 edges
    stats["staircase_triplets"] = triplets
    stats["run_count"] = len(stairs)                    # big staircases (runs)
    stats["staircases"] = stairs
    stats["blue_units"] = an["unit_counts"]["blue"]
    stats["red_units"] = an["unit_counts"]["red"]
    stats["mixed_units"] = an["unit_counts"]["mixed"]
    stats["red_nodes"] = an["red_nodes"]
    stats["blue_nodes"] = an["blue_nodes"]
    stats["total_nodes_in_staircases"] = sum(len(st["nodes"]) for st in stairs)
    stats["active_edges"] = len(active)
    stats["inactive_edges"] = len(order) - len(active)
    stats["edge_order"] = order
    stats["edge_classes"] = dict(zip(order, classes))
    stats["node_order"] = sorted(node_pos, key=lambda n: node_pos[n])
    stats["edge_columns"] = {e: edge_pos[e] for e in order}
    stats["node_rows"] = dict(node_pos)

    total_len = 0
    for e_id, (u, v) in edge_map.items():
        length = abs(node_pos[u] - node_pos[v])
        total_len += length
        stats["max_length"] = max(stats["max_length"], length)
        cu, cv = color_map.get(u), color_map.get(v)
        if cu == "blue" and cv == "blue":
            stats["longest_blue"] = max(stats["longest_blue"], length)
        elif cu == "red" and cv == "red":
            stats["longest_red"] = max(stats["longest_red"], length)
        else:
            stats["longest_mixed"] = max(stats["longest_mixed"], length)
    stats["total_edge_length"] = total_len
    return stats



def verify_layout_counts(stats, solution):
    expected = {
        "total_triplets": stats["staircase_count"], "total_units": stats["staircase_count"],
        "red_units": stats["red_units"], "blue_units": stats["blue_units"],
    }
    for name, value in expected.items():
        if abs(solution[name] - value) > 1e-4:
            raise ValueError(f"Model/layout mismatch: {name}: model={solution[name]}, layout={value}")


def annotate_solution(path, stage):
    """Add comments only: all original Gurobi variable assignments remain valid."""
    path = Path(path)
    content = path.read_text(encoding="utf-8")
    header = (f"# BioFabric stage = {stage['id']}\n"
              f"# BioFabric status = {stage['status']}\n"
              f"# BioFabric proven optimal = {int(stage['proven_optimal'])}\n"
              f"# Staircases are monotone windows of THREE consecutive edges (k-2 per run).\n")
    path.write_text(header + content, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", default=INPUT_DIR)
    parser.add_argument("--target", default=TARGET_GRAPH, help="Graph filename stem or glob, without .json")
    parser.add_argument("--time-limit", type=float, default=None, help="Seconds per stage; 0 means unlimited. Default: TIME_LIMITS.")
    parser.add_argument("--tie-priority", choices=("red", "blue"), default=TIE_PRIORITY)
    parser.add_argument("--gurobi-command", default="gurobi_cl", help="Executable name or path")
    parser.add_argument("--threads", type=int, default=0, help="0 lets Gurobi select the thread count")
    args = parser.parse_args()
    if args.time_limit is not None and (not math.isfinite(args.time_limit) or args.time_limit < 0):
        parser.error("--time-limit must be finite and nonnegative")
    if args.threads < 0:
        parser.error("--threads must be nonnegative")
    if shutil.which(args.gurobi_command) is None:
        parser.error("gurobi_cl was not found. Activate your Gurobi environment or supply --gurobi-command PATH.")
    limits = TIME_LIMITS.copy() if args.time_limit is None else dict.fromkeys((1, 2, 3), args.time_limit)
    lp_files = sorted(Path(args.input_dir).glob(f"{args.target}{LP_SUFFIX}"))
    if not lp_files:
        print("No minority LPs found. Run the model generator from this package first.")
        return 1
    summaries = {}
    all_optimal = True
    for lp_path in lp_files:
        graph_name = lp_path.name[:-len(LP_SUFFIX)]
        graph_path = lp_path.with_name(graph_name + ".json")
        report_path = lp_path.with_name(lp_path.stem + "_stats.json")
        print(f"\nProcessing {graph_name}", flush=True)
        try:
            graph = load_graph(graph_path)
            validate_graph(graph)
            signature_match = re.search(r"^\\ graph_sha256 ([0-9a-f]{64})$", lp_path.read_text(encoding="utf-8"), re.M)
            if not signature_match or signature_match[1] != graph_fingerprint(graph):
                raise ValueError("The graph and base LP do not match. Regenerate with the model generator from this package.")
            report = solve_staged(lp_path, graph, limits, args.tie_priority, args.gurobi_command, args.threads)
            report["graph_nodes"] = get_general_stats(graph)
            report["graph_name"] = graph_name
            report["number_of_edges"] = len(graph["links"])
            colors = {str(n["id"]): n.get("color", "unknown").lower() for n in graph["nodes"]}
            edges = {str(e["id"]): (str(e["source"]), str(e["target"])) for e in graph["links"]}
            for stage in report["stages"]:
                if not stage["solution_found"]:
                    continue
                solution = read_solution(stage["solution_file"])
                stats = parse_solution(stage["solution_file"], colors, edges)
                if not stats["solution_found"]:
                    raise ValueError(f"Missing layout positions in {stage['solution_file']}")
                verify_layout_counts(stats, solution)
                stage["layout"] = stats
                annotate_solution(stage["solution_file"], stage)
            if report["final_solution"]:
                stats = report["stages"][-1]["layout"]
                print(f"Final: red={stats['red_units']}, blue={stats['blue_units']}, "
                      f"mixed={stats['mixed_units']}, total={stats['staircase_count']}")
                print(f"Total edge length={stats['total_edge_length']}; longest edge={stats['max_length']}")
                print(f"Node order: {stats['node_order']}\nEdge order: {stats['edge_order']}")
            print(report["message"])
            all_optimal = all_optimal and report["status"] == "optimal"
            summaries[graph_name] = report
            write_json(report_path, report)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            all_optimal = False
            failure = {"status": "error", "message": str(exc)}
            if report_path.exists():
                try:
                    failure = json.loads(report_path.read_text(encoding="utf-8"))
                    failure.update(status="error", message=str(exc), final_solution=None)
                except ValueError:
                    pass
            summaries[graph_name] = failure
            write_json(report_path, failure)
            print(f"ERROR: {graph_name}: {exc}")
    summary_path = Path(args.input_dir) / "biofabric_minority_summary.json"
    write_json(summary_path, {"per_graph": summaries})
    print(f"Saved summary: {summary_path}")
    return 0 if all_optimal else 1


if __name__ == "__main__":
    raise SystemExit(main())