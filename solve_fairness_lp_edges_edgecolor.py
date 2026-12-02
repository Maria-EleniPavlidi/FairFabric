"""Compare edge-coloured baseline and penalty-fairness layouts honestly.

The baseline maximises total_stairs; fairness maximises the original weighted
penalty objective. A time-limited baseline is best known, not proven optimal.
Both models share their feasible layouts. A better fair layout is also a new
baseline incumbent and seeds a bounded baseline recheck. Viewer filenames stay
unchanged; exported solutions have all layout variables reconstructed consistently.
"""
import argparse
import hashlib
import math
import os
import re
import glob
import shutil
import subprocess
import json
import time
import tempfile
from pathlib import Path
from itertools import combinations

# ----------------------------------------------------------------------------
# SETTINGS  (edit here, then run:  python solve_fairness_lp_edges_martin.py)
# ----------------------------------------------------------------------------
INPUT_DIR = "bicolored-networks_small"   # folder with <graph>.json and the .lp files of Fairness_lp_edges_martin.py
TARGET_GRAPH = "*"                       # "*" = every graph that has LP files, or a single name, e.g. "florentine"
LP_NO_FAIRNESS = "_fairness_l2_0.lp"     # baseline model (optimal only with proof)
LP_STAIRS_FAIRNESS = "_fairness_stairs.lp"   # fair model
LP_PATTERNS = [f"{TARGET_GRAPH}{LP_NO_FAIRNESS}", f"{TARGET_GRAPH}{LP_STAIRS_FAIRNESS}"]
MAX_EDGES = 100  # Set to 0 to include larger instances.
TIME_LIMITS = {1: 24000, 2: 24000, 3: 600}   # seconds per Gurobi run of stage 1 / 2 / 3
RECHECK_TIME_LIMIT = 600  # Extra baseline search only when fairness improves its count; 0 disables this extra run.
GUROBI_COMMAND = "gurobi_cl"

# set automatically from the header of every LP file (written by Fairness_lp_edges_martin.py)
EDGE_CLASS_RULE = "majority"


# =============================================================================
# graph + counting rule
# =============================================================================
def load_graph(path):
    with open(path, "r") as f:
        data = json.load(f)
    nodes = [str(n["id"]) for n in data["nodes"]]
    labels = {str(n["id"]): n.get("label", str(n["id"])) for n in data["nodes"]}
    raw = data.get("edges", data.get("links"))
    edges, seen = [], set()
    for i, e in enumerate(raw):
        eid = str(e.get("id", i))
        if eid in seen:
            raise ValueError(f"{path}: duplicate edge id {eid}")
        seen.add(eid)
        edges.append({"id": eid, "u": str(e["source"]), "v": str(e["target"]),
                      "color": str(e.get("color", "gray")).lower()})
    return {"name": data.get("id", os.path.basename(path)), "nodes": nodes, "labels": labels, "edges": edges,
            "edge_types": data.get("edge_types", {})}


def staircase_class(colors, rule=None):
    rule = rule or EDGE_CLASS_RULE
    nb, nr = colors.count("blue"), colors.count("red")
    if rule == "pure":
        return "blue" if nb == 3 else "red" if nr == 3 else "mixed"
    return "blue" if nb >= 2 else "red" if nr >= 2 else "mixed"


def analyse_layout(edge_pos, node_pos, edges, ecolor, rule=None):
    """edges: id -> (u, v);  ecolor: id -> color.
      * monotone triplet     : 3 consecutive columns, common hub, strictly monotone other endpoints  -> counted
      * class                : from the colors of the 3 edges (staircase_class)
      * run                  : chain of counted triplets of one hub in consecutive columns (big staircase)"""
    order = sorted(edge_pos, key=lambda e: edge_pos[e])

    def other(e, c):
        u, v = edges[e]
        return v if u == c else u

    wins = {}
    for i in range(len(order) - 2):
        trio = order[i:i + 3]
        common = set(edges[trio[0]]) & set(edges[trio[1]]) & set(edges[trio[2]])
        for c in common:
            others = [other(e, c) for e in trio]
            if len(set(others)) < 3:
                continue
            p = [node_pos[x] for x in others]
            wins[(c, i)] = (p[0] < p[1] < p[2]) or (p[0] > p[1] > p[2])

    stairs, n_mono = [], 0
    counts = {"blue": 0, "red": 0, "mixed": 0}
    for (c, i), mono in sorted(wins.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        if not mono:
            continue
        trio = order[i:i + 3]
        klass = staircase_class([ecolor[e] for e in trio], rule)
        counts[klass] += 1
        n_mono += 1 if mono else 0
        stairs.append({"hub": c, "start": i, "edges": trio, "monotone": mono, "class": klass})

    by_hub = {}
    for st in stairs:
        by_hub.setdefault(st["hub"], []).append(st)
    runs = []
    for c, lst in by_hub.items():
        lst.sort(key=lambda x: x["start"])
        k = 0
        while k < len(lst):
            j = k
            while j + 1 < len(lst) and lst[j + 1]["start"] == lst[j]["start"] + 1:
                j += 1
            chain = lst[k:j + 1]
            cols = list(range(chain[0]["start"], chain[-1]["start"] + 3))
            run_edges = [order[x] for x in cols]
            runs.append({
                "hub": c, "edges": run_edges, "columns": cols,
                "other_endpoints": [other(e, c) for e in run_edges],
                "staircases": len(chain),
                "monotone": sum(1 for x in chain if x["monotone"]),
                "non_monotone": sum(1 for x in chain if not x["monotone"]),
                "classes": {q: sum(1 for x in chain if x["class"] == q) for q in ("blue", "red", "mixed")},
            })
            k = j + 1
    runs.sort(key=lambda r: r["columns"][0])
    return {"stairs": stairs, "runs": runs, "S": len(stairs), "T": n_mono, "classes": counts,
            "active": {e for r in runs for e in r["edges"]}}


def signature(an):
    return (an["T"], an["S"], an["classes"]["blue"], an["classes"]["red"], an["classes"]["mixed"])


def _color_rank(c):
    return {"blue": 0, "red": 1}.get(c, 2)


def _blocks_order(edge_pos, an, ecolor):
    """blue blocks | mixed blocks | red blocks | inactive edges (a block = chain of runs that share an edge)."""
    runs, active = an["runs"], an["active"]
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

    info = []
    for idx in blocks.values():
        seq = sorted({e for i in idx for e in runs[i]["edges"]}, key=lambda e: edge_pos[e])
        cls = {q for i in idx for q in ("blue", "red", "mixed") if runs[i]["classes"][q] > 0}
        cols = [ecolor[e] for e in seq]
        fb = next((k for k, c in enumerate(cols) if c == "blue"), None)
        fr = next((k for k, c in enumerate(cols) if c == "red"), None)
        if fb is not None and fr is not None and fr < fb:
            seq = seq[::-1]
        grp = 0 if cls == {"blue"} else 2 if cls == {"red"} else 1
        info.append((grp, min(edge_pos[seq[0]], edge_pos[seq[-1]]), seq))
    info.sort(key=lambda b: (b[0], b[1]))
    new = [e for _, _, seq in info for e in seq]
    inactive = [e for e in sorted(edge_pos, key=lambda e: edge_pos[e]) if e not in active]
    inactive.sort(key=lambda e: (_color_rank(ecolor[e]), edge_pos[e]))
    return new + inactive


def reorder_edges(edge_pos, node_pos, edges, ecolor, rule=None):
    """Final column order  blue | red | inactive.  A candidate order is accepted only if every count
    (monotone, counted, blue, red, mixed staircases) is identical - so it can never change what was optimised."""
    base = analyse_layout(edge_pos, node_pos, edges, ecolor, rule)
    sig, active = signature(base), base["active"]
    original = sorted(edge_pos, key=lambda e: edge_pos[e])
    for order in (_blocks_order(edge_pos, base, ecolor),
                  [e for e in original if e in active] + [e for e in original if e not in active]):
        pos = {e: i for i, e in enumerate(order)}
        if signature(analyse_layout(pos, node_pos, edges, ecolor, rule)) == sig:
            return pos
    return {e: i for i, e in enumerate(original)}



# =============================================================================
# Gurobi staging
# =============================================================================
def run_gurobi(lp_path, sol_path, time_limit, log_path, start_sol=None):
    info_path = str(Path(log_path).with_suffix(".gurobi.json"))
    for path in (sol_path, info_path):
        if os.path.exists(path):
            os.remove(path)
    command = [GUROBI_COMMAND, "MIPGap=0", "MIPGapAbs=0", "LogFile=",
               f"ResultFile={sol_path}", f"ResultFile={info_path}"]
    if time_limit > 0:
        command.append(f"TimeLimit={time_limit:g}")
    if start_sol:
        starts = [start_sol] if isinstance(start_sol, (str, Path)) else start_sol
        command.extend(f"InputFile={path}" for path in starts)
    started = time.monotonic()
    with open(log_path, "w") as output:
        result = subprocess.run(command + [lp_path], stdout=output, stderr=subprocess.STDOUT)
    with open(log_path, errors="replace") as output:
        log = output.read()
    solution = read_solution(sol_path) if os.path.isfile(sol_path) else {}
    info = {}
    if os.path.exists(info_path):
        try:
            info = json.loads(Path(info_path).read_text()).get("SolutionInfo", {})
        except (ValueError, OSError):
            pass
    code = info.get("Status")
    if result.returncode != 0:
        status = "solver_error"
    elif solution and (code == 2 or (code is None and "Optimal solution found" in log)):
        status = "optimal"
    elif code == 9 or "Time limit reached" in log:
        status = "time_limit_with_incumbent" if solution else "time_limit_without_incumbent"
    elif code in (3, 4) or "Model is infeasible" in log:
        status = "infeasible"
    else:
        status = "unproven_incumbent" if solution else "no_incumbent"
    def finite(value):
        try:
            value = float(value)
            return value if math.isfinite(value) else None
        except (ValueError, TypeError):
            return None
    return solution, {"status": status, "proven_optimal": status == "optimal",
                      "time": time.monotonic() - started, "return_code": result.returncode,
                      "log_file": log_path, "solver_status_code": code,
                      "objective_value": finite(info.get("ObjVal")),
                      "best_bound": finite(info.get("ObjBound")), "mip_gap": finite(info.get("MIPGap")),
                      "info_file": info_path}


def make_stage_lp(base_text, sense, objective, extra_constraints):
    head, rest = base_text.split("\nSubject To", 1)
    if extra_constraints:
        rest = rest.replace("\nBounds", "\n" + "\n".join(f"  {c}" for c in extra_constraints) + "\n\nBounds", 1)
    return f"{sense}\n  {objective}\n\nSubject To{rest}"


def read_solution(sol_path):
    solution = {}
    with open(sol_path, "r") as f:
        for line in f:
            if line.startswith("#") or not line.strip():
                continue
            parts = line.split()
            if len(parts) >= 2:
                value = float(parts[1])
                if not math.isfinite(value):
                    raise ValueError(f"Non-finite solution value: {parts[0]}")
                solution[parts[0]] = value
    return solution


def graph_fingerprint(graph):
    payload = {"nodes": graph["nodes"], "edges": graph["edges"]}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode("utf-8")).hexdigest()


def linear_terms(expression):
    """Parse the deliberately simple, space-separated expressions of our LPs."""
    tokens, terms, sign, i = expression.split(), {}, 1.0, 0
    while i < len(tokens):
        token = tokens[i]
        if token in ("+", "-"):
            sign = 1.0 if token == "+" else -1.0
            i += 1
            continue
        try:
            coefficient = float(token)
        except ValueError:
            name, coefficient = token, 1.0
            i += 1
        else:
            i += 1
            if i >= len(tokens) or tokens[i] in ("+", "-"):
                if coefficient:
                    raise ValueError("Unexpected constant in an LP expression.")
                continue
            name = tokens[i]
            i += 1
        terms[name] = terms.get(name, 0.0) + sign * coefficient
        sign = 1.0
    return terms


class LayoutModel:
    """A checked contract for the supplied generator, not an arbitrary LP parser."""
    def __init__(self, path, graph):
        self.path = str(path)
        self.text = Path(path).read_text(encoding="utf-8")
        self.graph = graph
        self.constraints, self.bounds, self.integer, self.variables = [], {}, set(), set()
        headers = dict(re.findall(r"(?m)^\\\s*(\w+)\s*=\s*([^\n]+)", self.text))
        if headers.get("COUNT_NON_MONOTONE", "").strip() != "0" or headers.get("QUALITY_OBJECTIVE", "").strip() != "total_stairs":
            raise ValueError("LP does not declare the shared strictly monotone counting rule. Regenerate it.")
        self.rule = headers.get("EDGE_CLASS_RULE", "majority").strip()
        if self.rule not in ("majority", "pure"):
            raise ValueError("Unknown EDGE_CLASS_RULE.")
        fingerprint = headers.get("graph_sha256", "").strip()
        if fingerprint and fingerprint != graph_fingerprint(graph):
            raise ValueError("LP belongs to a different graph. Regenerate both LPs.")
        self.verified_graph_identity = bool(fingerprint)
        section = None
        weight_rows = []
        for raw in self.text.splitlines():
            line = raw.strip()
            if not line or line.startswith("\\"):
                continue
            if line in ("Maximize", "Minimize", "Subject To", "Bounds", "Binary", "General", "End"):
                section = line
                continue
            if section == "Subject To":
                line = line.split(":", 1)[-1].strip()
                match = re.fullmatch(r"(.+?)\s*(<=|>=|=)\s*([-+\d.eE]+)", line)
                if match is None:
                    raise ValueError(f"Unsupported LP row: {line}")
                terms = linear_terms(match[1])
                row = (terms, match[2], float(match[3]))
                self.constraints.append(row)
                self.variables.update(terms)
                if "weighted_obj" in terms:
                    weight_rows.append(row)
            elif section == "Bounds":
                parts = line.split()
                if len(parts) == 2 and parts[1] == "free":
                    name, lower, upper = parts[0], -math.inf, math.inf
                elif len(parts) == 5 and parts[1] == parts[3] == "<=":
                    lower, name, upper = float(parts[0]), parts[2], float(parts[4])
                elif len(parts) == 3 and parts[1] in (">=", "<="):
                    name = parts[0]
                    lower, upper = (float(parts[2]), math.inf) if parts[1] == ">=" else (0.0, float(parts[2]))
                else:
                    raise ValueError(f"Unsupported LP bound: {line}")
                self.variables.add(name)
                self.bounds[name] = (lower, upper)
            elif section in ("Binary", "General"):
                for name in line.split():
                    self.variables.add(name)
                    self.integer.add(name)
                    if section == "Binary":
                        self.bounds[name] = (0, 1)
        if len(weight_rows) != 1:
            raise ValueError("Expected one definition of weighted_obj.")
        weights, sense, rhs = weight_rows[0]
        if sense != "=" or rhs != 0 or weights.get("weighted_obj") != 1 or set(weights) - {"weighted_obj", "total_stairs", "stair_imbalance"}:
            raise ValueError("Unexpected fairness objective definition.")
        self.lambda1, self.penalty = -weights.get("total_stairs", 0), weights.get("stair_imbalance", 0)
        if not math.isfinite(self.lambda1) or self.lambda1 <= 0 or not math.isfinite(self.penalty) or self.penalty < 0:
            raise ValueError("Invalid fairness weights.")

    def verify(self, solution, extra_constraints=()):
        tolerance = 1e-4
        for name in self.variables:
            if name not in solution or not math.isfinite(solution[name]):
                raise ValueError(f"Missing or invalid solution variable {name}.")
            value = solution[name]
            lower, upper = self.bounds.get(name, (0, math.inf))
            if value < lower - tolerance or value > upper + tolerance:
                raise ValueError(f"Solution violates the bound for {name}.")
            if name in self.integer and abs(value - round(value)) > tolerance:
                raise ValueError(f"Noninteger solution value for {name}.")
        for terms, sense, rhs in self.constraints:
            lhs = sum(coefficient * solution[name] for name, coefficient in terms.items())
            violation = abs(lhs - rhs) if sense == "=" else lhs - rhs if sense == "<=" else rhs - lhs
            if violation > tolerance:
                raise ValueError(f"Solution violates an LP row involving {', '.join(list(terms)[:4])}.")
        for name, floor in extra_constraints:
            if solution[name] < floor - tolerance:
                raise ValueError(f"Solution lost the primary objective {name}.")

    def common_signature(self):
        digest = hashlib.sha256(self.rule.encode())
        for terms, sense, rhs in self.constraints:
            if "weighted_obj" not in terms:
                digest.update(repr((sorted(terms.items()), sense, rhs)).encode())
        digest.update(repr((sorted(self.bounds.items()), sorted(self.integer), sorted(self.variables))).encode())
        return digest.hexdigest()


def positions_from_solution(solution, graph):
    result = []
    for prefix, ids in (("pos_n", graph["nodes"]), ("pos_e", [e["id"] for e in graph["edges"]])):
        if {name[len(prefix):] for name in solution if name.startswith(prefix)} != set(ids):
            raise ValueError("Solution node/edge IDs do not match the graph.")
        values = {item: solution[prefix + item] for item in ids}
        if any(not math.isfinite(v) or abs(v - round(v)) > 1e-4 for v in values.values()):
            raise ValueError("Layout positions must be integers.")
        values = {item: int(round(v)) for item, v in values.items()}
        if set(values.values()) != set(range(len(ids))):
            raise ValueError("Layout positions must be permutations of consecutive indices.")
        result.append(values)
    return tuple(result)


def canonical_solution(source, model, check_counts=True):
    """Rebuild every variable from the physical layout, including after reordering.

    The old exporter changed pos_e* only, leaving x/z/c inconsistent. Rebuilding
    also permits a fair layout to become a valid baseline incumbent and vice versa.
    """
    graph = model.graph
    rows, columns = positions_from_solution(source, graph)
    edges = {e["id"]: (e["u"], e["v"]) for e in graph["edges"]}
    colors = {e["id"]: e["color"] for e in graph["edges"]}
    analysis = analyse_layout(columns, rows, edges, colors, model.rule)
    counts = {"total_triplets": analysis["T"], "total_stairs": analysis["S"],
              "blue_stairs": analysis["classes"]["blue"], "red_stairs": analysis["classes"]["red"],
              "mixed_stairs": analysis["classes"]["mixed"]}
    if check_counts:
        for name, value in counts.items():
            if name not in source or abs(source[name] - value) > 1e-4:
                raise ValueError(f"Model/layout staircase mismatch for {name}: file={source.get(name)}, layout={value}.")
    values = {"pos_n" + n: row for n, row in rows.items()}
    values.update({"pos_e" + e: col for e, col in columns.items()})
    for a in rows:
        for b in rows:
            if a != b:
                values[f"y_{a}_{b}"] = int(rows[a] < rows[b])
    for a in columns:
        for b in columns:
            if a != b:
                values[f"x_e{a}_e{b}"] = int(columns[a] < columns[b])
                # Include both spellings then filter to the actual model. This
                # also supports legacy LPs with numeric-looking edge IDs.
                values[f"z_e{a}_e{b}"] = int(abs(columns[a] - columns[b]) == 1)
    incident = {n: [] for n in rows}
    for edge in graph["edges"]:
        incident[edge["u"]].append(edge)
        incident[edge["v"]].append(edge)
        values[f"L_e{edge['id']}"] = abs(rows[edge["u"]] - rows[edge["v"]])
    for hub, items in incident.items():
        for trio in combinations(items, 3):
            ends = {e["id"]: e["v"] if e["u"] == hub else e["u"] for e in trio}
            if len(set(ends.values())) != 3:
                continue
            for mid in trio:
                left, right = [e for e in trio if e is not mid]
                a, b, c = left["id"], mid["id"], right["id"]
                consecutive = abs(columns[a] - columns[b]) == abs(columns[b] - columns[c]) == 1
                between = min(rows[ends[a]], rows[ends[c]]) < rows[ends[b]] < max(rows[ends[a]], rows[ends[c]])
                values[f"c_n{hub}_e{a}_e{b}_e{c}"] = int(consecutive and between)
    values.update(counts)
    values["stair_imbalance"] = abs(counts["blue_stairs"] - counts["red_stairs"])
    values["imbalance_blue_ge_red"] = int(counts["blue_stairs"] >= counts["red_stairs"])
    values["total_length"] = sum(values[f"L_e{e}"] for e in edges)
    values["weighted_obj"] = model.lambda1 * counts["total_stairs"] - model.penalty * values["stair_imbalance"]
    result = {name: values[name] for name in sorted(model.variables)}
    model.verify(result)
    return result


def write_solution(path, solution, comments=()):
    path = Path(path)
    lines = [f"# {text}" for text in comments]
    lines += [f"{name} {value:.17g}" for name, value in solution.items()]
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    temporary.replace(path)


def write_json(path, data):
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def new_record(with_fairness):
    return {"solution": None, "source": None, "mode": "fair" if with_fairness else "baseline",
            "primary_objective": "weighted_obj" if with_fairness else "total_stairs",
            "primary_proven_optimal": False, "length_proven_optimal": False,
            "primary_upper_bound": None, "stages": [], "improvements": []}


def consider(record, source, model, origin):
    """Adopt a real feasible layout, never merely overwrite a reported count."""
    if not source:
        return False
    candidate = canonical_solution(source, model)
    objective = record["primary_objective"]
    previous = record["solution"]
    if previous:
        delta = candidate[objective] - previous[objective]
        if delta < -1e-4 or (abs(delta) <= 1e-4 and candidate["total_length"] >= previous["total_length"] - 1e-4):
            return False
        if delta > 1e-4 and record["primary_proven_optimal"]:
            raise ValueError(f"A validated layout exceeds a proven {record['mode']} optimum. Check the models/results; comparison aborted.")
        if abs(delta) <= 1e-4 and record["length_proven_optimal"]:
            raise ValueError("A validated layout contradicts a proven length tie-break. Comparison aborted.")
    bound = record["primary_upper_bound"]
    if bound is not None and candidate[objective] > bound + 1e-4:
        raise ValueError("A validated layout exceeds the recorded solver bound. Comparison aborted.")
    record["solution"] = candidate
    record["source"] = origin
    record["length_proven_optimal"] = False
    record["improvements"].append({"source": origin, "primary_value": candidate[objective],
                                   "staircases": int(candidate["total_stairs"]),
                                   "total_edge_length": int(candidate["total_length"])})
    return True


def load_existing(path, model, with_fairness):
    record = new_record(with_fairness)
    if not os.path.exists(path):
        return record
    consider(record, read_solution(path), model, "existing_solution")
    metadata_path = str(Path(path).with_suffix(".stats.json"))
    if os.path.exists(metadata_path):
        try:
            metadata = json.loads(Path(metadata_path).read_text())
        except (ValueError, OSError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        expected = (graph_fingerprint(model.graph), hashlib.sha256(model.text.encode()).hexdigest(),
                    hashlib.sha256(Path(path).read_bytes()).hexdigest())
        actual = tuple(metadata.get(key) for key in ("graph_sha256", "model_sha256", "solution_sha256"))
        if actual == expected:
            record.update(primary_proven_optimal=bool(metadata.get("primary_proven_optimal")),
                          length_proven_optimal=bool(metadata.get("length_proven_optimal")),
                          primary_upper_bound=metadata.get("primary_upper_bound"))
    return record


def solve_model(model, output_path, record, other_start=None, primary_limit=None,
                do_length=True, label=None):
    """Search from the best saved candidates; preserve them if the solver stops."""
    objective = record["primary_objective"]
    label = label or record["mode"]
    limit = TIME_LIMITS[2 if record["mode"] == "fair" else 1] if primary_limit is None else primary_limit
    seeds = [s for s in (record["solution"], other_start) if s]
    if other_start:
        consider(record, other_start, model, "other_model_start")
    if record["solution"]:
        seeds.insert(0, record["solution"])
    stem = str(Path(output_path).with_suffix(""))
    with tempfile.TemporaryDirectory(dir=str(Path(output_path).resolve().parent)) as work:
        starts = []
        for i, source in enumerate(seeds):
            seed = canonical_solution(source, model)
            path = os.path.join(work, f"start{i}.sol")
            write_solution(path, seed)
            starts.append(path)

        def execute(step, sense, obj, constraints, time_limit, start):
            lp, sol = os.path.join(work, step + ".lp"), os.path.join(work, step + ".sol")
            text = make_stage_lp(model.text, sense, obj, constraints)
            Path(lp).write_text(text, encoding="utf-8")
            raw, info = run_gurobi(lp, sol, time_limit, f"{stem}_{step}.log", start_sol=start)
            candidate = None
            if raw:
                model.verify(raw)
                candidate = canonical_solution(raw, model)
                info.update(value=candidate[obj], staircases=int(candidate["total_stairs"]))
            else:
                info.update(value=None, staircases=None)
            info["stage"] = step
            record["stages"].append(info)
            print(f"  {step}: {obj}={info['value']} [{info['status']}, {info['time']:.1f}s]", flush=True)
            return candidate, info

        candidate, info = execute(label, "Maximize", objective, [], limit, starts)
        if candidate:
            consider(record, candidate, model, label)
        if info["status"] == "infeasible" and record["solution"]:
            raise ValueError("Solver reports infeasibility despite a validated feasible start.")
        if info.get("best_bound") is not None:
            old = record["primary_upper_bound"]
            record["primary_upper_bound"] = info["best_bound"] if old is None else min(old, info["best_bound"])
            if record["solution"] and record["solution"][objective] > record["primary_upper_bound"] + 1e-4:
                raise ValueError("Solver bound is below a validated incumbent.")
        if info["proven_optimal"] and candidate:
            if abs(record["solution"][objective] - candidate[objective]) > 1e-4:
                raise ValueError("Solver optimality claim contradicts a better saved incumbent.")
            record["primary_proven_optimal"] = True
            record["primary_upper_bound"] = candidate[objective]
        if not record["solution"]:
            return record
        write_solution(output_path, record["solution"], ["Validated incumbent; final metadata follows after comparison"])
        if do_length:
            score = record["solution"][objective]
            start = os.path.join(work, "length_start.sol")
            write_solution(start, record["solution"])
            candidate, info = execute(label + "_length", "Minimize", "total_length",
                                      [f"keep_primary: {objective} >= {score:.17g}"], TIME_LIMITS[3], start)
            if candidate:
                model.verify(candidate, [(objective, score)])
                consider(record, candidate, model, label + "_length")
                if info["proven_optimal"]:
                    selected = record["solution"]
                    if abs(selected[objective] - candidate[objective]) <= 1e-4 and abs(selected["total_length"] - candidate["total_length"]) <= 1e-4:
                        record["length_proven_optimal"] = True
    return record


def parse_solution(sol_path, graph, rule=None):
    edges = {e["id"]: (e["u"], e["v"]) for e in graph["edges"]}
    ecolor = {e["id"]: e["color"] for e in graph["edges"]}
    stats = {"solution_found": False}
    if not os.path.exists(sol_path):
        return stats
    solution = read_solution(sol_path)
    node_pos, edge_pos = positions_from_solution(solution, graph)

    before = analyse_layout(edge_pos, node_pos, edges, ecolor, rule)
    warnings = []
    for key, val in (("total_triplets", before["T"]), ("total_stairs", before["S"]),
                     ("blue_stairs", before["classes"]["blue"]), ("red_stairs", before["classes"]["red"]),
                     ("mixed_stairs", before["classes"]["mixed"])):
        if key not in solution or abs(solution[key] - val) > 1e-4:
            raise ValueError(f"Model/layout mismatch for {key}: model={solution.get(key)}, layout={val}")

    # final edge order: blue | red | inactive  (node rows untouched, all counts unchanged)
    final_pos = reorder_edges(edge_pos, node_pos, edges, ecolor, rule)
    an = analyse_layout(final_pos, node_pos, edges, ecolor, rule)
    order = sorted(final_pos, key=lambda e: final_pos[e])
    active = an["active"]

    seen_inactive, seen_red, inactive_ok, blue_red_ok = False, False, True, True
    for e in order:
        if e not in active:
            seen_inactive = True
            continue
        if seen_inactive:
            inactive_ok = False
        if ecolor[e] == "red":
            seen_red = True
        if ecolor[e] == "blue" and seen_red:
            blue_red_ok = False

    lengths = {e: abs(node_pos[u] - node_pos[v]) for e, (u, v) in edges.items()}
    cov = lambda c: sum(1 for e in active if ecolor[e] == c)
    tot = lambda c: sum(1 for e in edges if ecolor[e] == c)
    stats.update({
        "solution_found": True, "warnings": warnings,
        "staircases": an["S"], "monotone": an["T"], "non_monotone": an["S"] - an["T"],
        "blue": an["classes"]["blue"], "red": an["classes"]["red"], "mixed": an["classes"]["mixed"],
        "runs": an["runs"], "run_count": len(an["runs"]),
        "edges_in_staircases": {"blue": cov("blue"), "red": cov("red"), "blue_total": tot("blue"), "red_total": tot("red")},
        "total_edge_length": sum(lengths.values()), "longest_edge": max(lengths.values()) if lengths else 0,
        "edge_order": order, "edge_columns": {e: final_pos[e] for e in order},
        "node_order": sorted(node_pos, key=lambda n: node_pos[n]), "node_rows": dict(node_pos),
        "edge_classes": {e: ("inactive" if e not in active else ecolor[e]) for e in order},
        "inactive_last_ok": inactive_ok, "blue_before_red_ok": blue_red_ok,
        "active_edges": len(active), "inactive_edges": len(order) - len(active),
        "raw_solution": solution,
    })
    return stats


def describe(r):
    print(f"STAIRCASES (triplets) counted: {r['staircases']} (strictly monotone)")
    print(f"   Blue: {r['blue']} | Red: {r['red']} | Mixed: {r['mixed']}   (blue-red imbalance {abs(r['blue'] - r['red'])})")
    print(f"   in {r['run_count']} big staircases, edge counts: {[len(x['edges']) for x in r['runs']]}")
    e = r["edges_in_staircases"]
    print(f"   edges inside staircases: blue {e['blue']}/{e['blue_total']}, red {e['red']}/{e['red_total']}")
    print(f"Active edges: {r['active_edges']}, inactive edges: {r['inactive_edges']}   "
          f"(inactive last: {r['inactive_last_ok']}, blue before red: {r['blue_before_red_ok']})")
    print(f"Total edge length: {r['total_edge_length']}  (longest {r['longest_edge']})")
    for w in r["warnings"]:
        print("WARNING:", w)


def export_record(path, model, record):
    if not record["solution"]:
        return {"status": "no_incumbent", "proven_optimal": False, "stages": record["stages"]}
    write_solution(path, record["solution"])
    stats = parse_solution(path, model.graph, model.rule)
    reordered = dict(record["solution"])
    reordered.update({"pos_e" + e: pos for e, pos in stats["edge_columns"].items()})
    reordered.update({"pos_n" + n: pos for n, pos in stats["node_rows"].items()})
    # Reconstruct x/y/z/c, counts, imbalance and lengths, not just positions.
    record["solution"] = canonical_solution(reordered, model)
    solution = record["solution"]
    primary_proven, length_proven = record["primary_proven_optimal"], record["length_proven_optimal"]
    label = ("proven maximum staircase count" if primary_proven else "best-known baseline") if record["mode"] == "baseline" else (
             "proven penalty optimum" if primary_proven else "best-known fair solution")
    comments = [f"Objective value = {solution[record['primary_objective']]:.17g}",
                "quality_objective = total_stairs", "non_monotone = 0", f"edge_class_rule = {model.rule}",
                f"result_label = {label}", f"proven_optimal = {int(primary_proven)}",
                f"length_proven_optimal = {int(length_proven)}",
                f"Staircases counted = {stats['staircases']}; blue/red/mixed = {stats['blue']}/{stats['red']}/{stats['mixed']}",
                f"Total edge length = {stats['total_edge_length']}",
                "All variables reconstructed and checked after display reordering"]
    write_solution(path, solution, comments)
    bound = record["primary_upper_bound"]
    value = solution[record["primary_objective"]]
    gap = None if bound is None else abs(bound - value) / abs(value) if value else (0.0 if abs(bound) <= 1e-6 else None)
    metadata = {key: val for key, val in record.items() if key != "solution"}
    metadata.update(format="edge_penalty_comparison_v2", status="optimal" if primary_proven else "best_known",
                    display_label=label, proven_optimal=primary_proven,
                    fully_proven=primary_proven and length_proven, primary_value=value, primary_gap=gap,
                    quality_objective="total_stairs", staircases=stats["staircases"], monotone=stats["monotone"],
                    blue=stats["blue"], red=stats["red"], mixed=stats["mixed"],
                    total_edge_length=stats["total_edge_length"], edge_order=stats["edge_order"],
                    node_order=stats["node_order"], edge_columns=stats["edge_columns"], node_rows=stats["node_rows"],
                    graph_sha256=graph_fingerprint(model.graph),
                    model_sha256=hashlib.sha256(model.text.encode()).hexdigest(),
                    solution_sha256=hashlib.sha256(Path(path).read_bytes()).hexdigest(),
                    solution_file=str(path), edge_class_rule=model.rule,
                    lambda1=model.lambda1, lambda_stairs=model.penalty)
    write_json(Path(path).with_suffix(".stats.json"), metadata)
    print(f"{label}: {stats['staircases']} staircases; blue={stats['blue']}, red={stats['red']}, mixed={stats['mixed']}")
    print(f"  Length={stats['total_edge_length']}; primary upper bound={bound}; saved {path}")
    return metadata


def solve_pair(graph, baseline_lp, fair_lp, reconcile_only=False, recheck_time_limit=RECHECK_TIME_LIMIT, fresh=False):
    baseline_model, fair_model = LayoutModel(baseline_lp, graph), LayoutModel(fair_lp, graph)
    if baseline_model.common_signature() != fair_model.common_signature():
        raise ValueError("Baseline and fair LPs have different constraints/counting rules. Regenerate both together.")
    if baseline_model.penalty != 0:
        raise ValueError("The baseline LP must have lambda_stairs=0.")
    if not reconcile_only and not (baseline_model.verified_graph_identity and fair_model.verified_graph_identity):
        raise ValueError("Regenerate both LPs with the updated generator before solving. Existing .sol layouts can still be reused.")
    baseline_path, fair_path = str(Path(baseline_lp).with_suffix(".sol")), str(Path(fair_lp).with_suffix(".sol"))
    if fresh and reconcile_only:
        raise ValueError("--fresh and --reconcile-only cannot be used together.")
    baseline = new_record(False) if fresh else load_existing(baseline_path, baseline_model, False)
    fair = new_record(True) if fresh else load_existing(fair_path, fair_model, True)
    if reconcile_only and not (baseline["solution"] or fair["solution"]):
        raise ValueError("--reconcile-only requires at least one existing baseline/fair .sol file.")
    if not reconcile_only:
        baseline = solve_model(baseline_model, baseline_path, baseline, fair["solution"])
        fair = solve_model(fair_model, fair_path, fair, baseline["solution"])
    original_baseline = int(baseline["solution"]["total_stairs"]) if baseline["solution"] else None
    original_fair = int(fair["solution"]["total_stairs"]) if fair["solution"] else None
    improves_count = fair["solution"] is not None and (baseline["solution"] is None or original_fair > original_baseline)
    consider(baseline, fair["solution"], baseline_model, "fair_layout_shared_with_baseline")
    if improves_count:
        print(f"Fair search found {original_fair} staircases; the earlier baseline had {original_baseline}. "
              "The validated fair layout is now also a baseline incumbent.", flush=True)
        if not reconcile_only and recheck_time_limit > 0:
            baseline = solve_model(baseline_model, baseline_path, baseline, fair["solution"],
                                   primary_limit=recheck_time_limit, do_length=False, label="baseline_recheck")
    consider(fair, baseline["solution"], fair_model, "baseline_layout_shared_with_fair")
    if baseline["solution"] and fair["solution"]:
        if baseline["solution"]["total_stairs"] < fair["solution"]["total_stairs"]:
            raise ValueError("Internal comparison error: the final baseline has fewer staircases than the fair layout.")
        converted_baseline = canonical_solution(baseline["solution"], fair_model)
        if fair["solution"]["weighted_obj"] < converted_baseline["weighted_obj"] - 1e-4:
            raise ValueError("Internal comparison error: a better fairness incumbent was discarded.")
    baseline_meta = export_record(baseline_path, baseline_model, baseline)
    fair_meta = export_record(fair_path, fair_model, fair)
    comparison = {"original_baseline_staircases": original_baseline, "original_fair_staircases": original_fair,
                  "baseline_improved_from_fair": improves_count,
                  "baseline_at_least_fair": bool(baseline["solution"] and fair["solution"] and
                                                baseline["solution"]["total_stairs"] >= fair["solution"]["total_stairs"]),
                  "maximum_staircases_proven": baseline["primary_proven_optimal"],
                  "same_feasible_layouts_verified": True, "reconcile_only": reconcile_only}
    # Retain this legacy JSON key for existing viewers. Its label and proof flag
    # explicitly say whether the baseline is actually optimal.
    legacy = dict(baseline_meta, legacy_key_note="'optimal' is a compatibility key; inspect proven_optimal/display_label.")
    return {"baseline": baseline_meta, "optimal": legacy, "fair": fair_meta, "comparison": comparison}


def main():
    global GUROBI_COMMAND, TIME_LIMITS
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", default=INPUT_DIR)
    parser.add_argument("--target", default=TARGET_GRAPH)
    parser.add_argument("--time-limit", type=float, default=None, help="Seconds for each primary search; 0 means unlimited.")
    parser.add_argument("--length-time-limit", type=float, default=TIME_LIMITS[3], help="Seconds per length pass; 0 means unlimited.")
    parser.add_argument("--recheck-time-limit", type=float, default=RECHECK_TIME_LIMIT,
                        help="Extra baseline search when fairness improves the count; 0 skips this extra search.")
    parser.add_argument("--reconcile-only", action="store_true", help="Validate and reconcile existing .sol files without running Gurobi.")
    parser.add_argument("--fresh", action="store_true", help="Start new searches without using existing .sol files or their proof metadata.")
    parser.add_argument("--gurobi-command", default=GUROBI_COMMAND)
    args = parser.parse_args()
    if args.fresh and args.reconcile_only:
        parser.error("--fresh and --reconcile-only cannot be used together")
    for name in ("time_limit", "length_time_limit", "recheck_time_limit"):
        value = getattr(args, name)
        if value is not None and (not math.isfinite(value) or value < 0):
            parser.error(name.replace("_", "-") + " must be finite and nonnegative")
    GUROBI_COMMAND = args.gurobi_command
    if not args.reconcile_only and shutil.which(GUROBI_COMMAND) is None:
        parser.error("gurobi_cl was not found. Activate Gurobi or supply --gurobi-command PATH.")
    TIME_LIMITS = dict(TIME_LIMITS)
    if args.time_limit is not None:
        TIME_LIMITS[1] = TIME_LIMITS[2] = args.time_limit
    TIME_LIMITS[3] = args.length_time_limit
    names = set()
    directory = Path(args.input_dir)
    for suffix in (LP_NO_FAIRNESS, LP_STAIRS_FAIRNESS):
        names.update(path.name[:-len(suffix)] for path in directory.glob(f"{args.target}{suffix}"))
    if not names:
        print("No LP pairs found. Run Fairness_lp_edges_martin.py first.")
        return 1
    summary_path = directory / "edges_summary.json"
    summary = {}
    if summary_path.exists():
        try:
            previous = json.loads(summary_path.read_text())
            if isinstance(previous, dict):
                summary.update(previous)
        except (ValueError, OSError):
            pass
    failures = 0
    for name in sorted(names):
        print(f"\nProcessing {name}", flush=True)
        try:
            graph = load_graph(directory / (name + ".json"))
            if MAX_EDGES and len(graph["edges"]) > MAX_EDGES:
                print(f"Skipping {name}: {len(graph['edges'])} edges exceeds MAX_EDGES={MAX_EDGES}.")
                continue
            result = solve_pair(graph, directory / (name + LP_NO_FAIRNESS), directory / (name + LP_STAIRS_FAIRNESS),
                                args.reconcile_only, args.recheck_time_limit, args.fresh)
            summary[name] = result
            if not result["comparison"]["baseline_at_least_fair"]:
                failures += 1
        except (ValueError, KeyError, TypeError, OSError) as exc:
            failures += 1
            summary[name] = {"status": "error", "message": str(exc)}
            print(f"ERROR: {name}: {exc}", flush=True)
        write_json(summary_path, summary)
    print(f"Saved summary: {summary_path}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())


# =============================================================================
