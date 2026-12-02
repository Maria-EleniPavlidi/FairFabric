#!/usr/bin/env python3
"""
LP generator for EDGE-colored graphs (nodes are uncolored)  -  same pipeline as before, only the colors changed.

Input  : <INPUT_DIR>/<graph>.json   "nodes": [{"id","label"}],  "edges": [{"source","target","color"}]
         (edge color "blue" / "red"; an edge "id" is optional, the position in the file is used otherwise)
Output : <INPUT_DIR>/<graph>_fairness_l2_0.lp       baseline model  (maximise staircases)
         <INPUT_DIR>/<graph>_fairness_stairs.lp     fair model      (trade staircases against blue/red imbalance)

STAIRCASES ARE TRIPLETS: 3 consecutive edge columns that all start at the same hub node.
  monotone triplet     : the other endpoints are strictly monotone in node rows (hub row irrelevant);
                         k monotone edges = k-2 staircases.
CLASS OF A STAIRCASE comes only from the COLORS OF ITS THREE EDGES (nodes have no color):
  "majority" : blue if >= 2 of the 3 edges are blue, red if >= 2 are red
  "pure"     : blue if all 3 are blue, red if all 3 are red, otherwise mixed (neutral)

Quantities defined in the LP (all exact, linear):
  total_triplets : monotone triplets (sum of c), reported separately
  total_stairs   : strictly monotone staircases, the quality objective
  blue_stairs / red_stairs / mixed_stairs : counted staircases per class
  stair_imbalance: | blue_stairs - red_stairs |
  total_length   : sum over edges of |row(u) - row(v)|
  weighted_obj   : LAMBDA_1 * total_stairs - lambda_stairs * stair_imbalance
Trade-off: every counted staircase is worth LAMBDA_1, one unit of blue/red imbalance costs lambda_stairs.
Raise lambda_stairs for fairer (but possibly fewer) staircases, lower it to stay near the optimum.
"""
import glob
import argparse
import hashlib
import json
import math
import os
import re
from itertools import combinations

# ----------------------------------------------------------------------------
# SETTINGS  (edit here, then run:  python Fairness_lp_edges_martin.py)
# ----------------------------------------------------------------------------
INPUT_DIR = "bicolored-networks_small"   # folder with the <graph>.json files; the .lp files are written here too
TARGET_GRAPH = "*"                       # "*" = every json in the folder, or a single name, e.g. "florentine"
EDGE_CLASS_RULE = "majority"             # "majority" | "pure"
SKIP_UNCOLORED = True                    # skip graphs whose edges have no blue/red color
MAX_EDGES = 100                            # skip graphs with more edges than this (0 = no limit)
LAMBDA_1 = 5.0                           # value of one counted staircase, strictly monotone

MODEL_VARIANTS = [
    {"label": "no_fairness",     "lambda_stairs": 0.0, "suffix": "_fairness_l2_0.lp"},
    {"label": "fair_staircases", "lambda_stairs": 2.5, "suffix": "_fairness_stairs.lp"},
]


def load_graph(path):
    """Same loader as in solve_fairness_lp_edges.py (edge ids must agree)."""
    with open(path, "r") as f:
        data = json.load(f)
    nodes = [str(n["id"]) for n in data["nodes"]]
    raw = data.get("edges", data.get("links"))
    if raw is None:
        raise ValueError(f"{path}: no 'edges' list")
    edges = []
    seen = set()
    for i, e in enumerate(raw):
        eid = str(e.get("id", i))
        if eid in seen:
            raise ValueError(f"{path}: duplicate edge id {eid}")
        seen.add(eid)
        u, v = str(e["source"]), str(e["target"])
        if u == v:
            raise ValueError(f"{path}: self loop at {u}")
        edges.append({"id": eid, "u": u, "v": v, "color": str(e.get("color", "gray")).lower()})
    graph = {"name": data.get("id", os.path.basename(path)), "nodes": nodes, "edges": edges}
    validate_graph(graph)
    return graph


def validate_graph(graph):
    nodes, edges = graph["nodes"], graph["edges"]
    if not nodes or len(nodes) != len(set(nodes)):
        raise ValueError("A graph needs nonempty, distinct node IDs.")
    ids = nodes + [e["id"] for e in edges]
    if any(not re.fullmatch(r"[A-Za-z0-9]+", value) for value in ids):
        raise ValueError("Node and edge IDs must use letters/digits; put descriptive names in labels.")
    if len(edges) != len({e["id"] for e in edges}):
        raise ValueError("Duplicate edge IDs.")
    for edge in edges:
        if edge["u"] not in nodes or edge["v"] not in nodes or edge["u"] == edge["v"]:
            raise ValueError(f"Invalid endpoints for edge {edge['id']}.")


def graph_fingerprint(graph):
    payload = {"nodes": graph["nodes"], "edges": graph["edges"]}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode("utf-8")).hexdigest()


def staircase_class(colors, rule=None):
    rule = rule or EDGE_CLASS_RULE
    nb, nr = colors.count("blue"), colors.count("red")
    if rule == "pure":
        return "blue" if nb == 3 else "red" if nr == 3 else "mixed"
    return "blue" if nb >= 2 else "red" if nr >= 2 else "mixed"


class EdgeStaircaseLP:
    def __init__(self, graph, lambda_stairs=0.0):
        validate_graph(graph)
        self.graph = graph
        self.lambda_stairs = float(lambda_stairs)
        if not math.isfinite(LAMBDA_1) or LAMBDA_1 <= 0 or not math.isfinite(self.lambda_stairs) or self.lambda_stairs < 0:
            raise ValueError("LAMBDA_1 must be positive and lambda_stairs nonnegative; both must be finite.")
        if EDGE_CLASS_RULE not in ("majority", "pure"):
            raise ValueError("EDGE_CLASS_RULE must be majority or pure.")
        self.nodes = graph["nodes"]
        self.edges = graph["edges"]
        self.M = len(self.edges) + 1
        self.constraints, self.bounds = [], []
        self.binary_vars, self.general_vars = set(), set()
        self.c_vars = set()
        self.edge_length_vars = []

    # ------------------------------------------------------------------ naming
    def add_constraint(self, c):
        self.constraints.append(c)

    def add_bound(self, b):
        self.bounds.append(b)

    def get_x(self, a, b):
        var = f"x_e{a}_e{b}"
        self.binary_vars.add(var)
        return var

    def get_y(self, a, b):
        var = f"y_{a}_{b}"
        self.binary_vars.add(var)
        return var

    def get_z(self, a, b):
        a_s, b_s = str(a), str(b)
        try:
            if (int(a_s), a_s) > (int(b_s), b_s):
                a_s, b_s = b_s, a_s
        except ValueError:
            if a_s > b_s:
                a_s, b_s = b_s, a_s
        var = f"z_e{a_s}_e{b_s}"
        self.binary_vars.add(var)
        return var

    def get_c(self, hub, e_left, e_mid, e_right):
        var = f"c_n{hub}_e{e_left}_e{e_mid}_e{e_right}"
        self.binary_vars.add(var)
        self.c_vars.add(var)
        return var

    def get_pos(self, e):
        var = f"pos_e{e}"
        self.general_vars.add(var)
        return var

    def get_node_pos(self, n):
        var = f"pos_n{n}"
        self.general_vars.add(var)
        return var

    # ------------------------------------------------------------------ model
    def build(self):
        edge_ids = [e["id"] for e in self.edges]
        node_ids = self.nodes
        by_id = {e["id"]: e for e in self.edges}

        # 1. precedence antisymmetry
        for a, b in combinations(edge_ids, 2):
            self.add_constraint(f"{self.get_x(a, b)} + {self.get_x(b, a)} = 1")
        for a, b in combinations(node_ids, 2):
            self.add_constraint(f"{self.get_y(a, b)} + {self.get_y(b, a)} = 1")

        # 2. node position = number of nodes before it
        for nid in node_ids:
            terms = [self.get_y(beta, nid) for beta in node_ids if beta != nid]
            if terms:
                self.add_constraint(f"{self.get_node_pos(nid)} - {' - '.join(terms)} = 0")
            else:
                self.add_constraint(f"{self.get_node_pos(nid)} = 0")
            self.add_bound(f"0 <= {self.get_node_pos(nid)} <= {len(node_ids) - 1}")

        # 3. Exact edge length, also in time-limited incumbents and saved starts.
        for e in self.edges:
            pu, pv = self.get_node_pos(e["u"]), self.get_node_pos(e["v"])
            var = f"L_e{e['id']}"
            self.general_vars.add(var)
            self.add_bound(f"0 <= {var} <= {len(node_ids) - 1}")
            self.add_constraint(f"{var} - {pu} + {pv} >= 0")
            self.add_constraint(f"{var} - {pv} + {pu} >= 0")
            big_m = 2 * (len(node_ids) - 1)
            precedence = self.get_y(e["u"], e["v"])
            self.add_constraint(f"{var} - {pv} + {pu} + {big_m} {precedence} <= {big_m}")
            self.add_constraint(f"{var} - {pu} + {pv} - {big_m} {precedence} <= 0")
            self.edge_length_vars.append(var)

        # 4. transitivity
        for a, b, c in combinations(edge_ids, 3):
            self.add_constraint(f"{self.get_x(a, b)} + {self.get_x(b, c)} - {self.get_x(a, c)} <= 1")
            self.add_constraint(f"{self.get_x(a, b)} + {self.get_x(b, c)} - {self.get_x(a, c)} >= 0")
        for a, b, c in combinations(node_ids, 3):
            self.add_constraint(f"{self.get_y(a, b)} + {self.get_y(b, c)} - {self.get_y(a, c)} <= 1")
            self.add_constraint(f"{self.get_y(a, b)} + {self.get_y(b, c)} - {self.get_y(a, c)} >= 0")

        # 5. edge position = number of edges before it
        for alpha in edge_ids:
            terms = [self.get_x(beta, alpha) for beta in edge_ids if beta != alpha]
            if terms:
                self.add_constraint(f"{self.get_pos(alpha)} - {' - '.join(terms)} = 0")
            else:
                self.add_constraint(f"{self.get_pos(alpha)} = 0")
            self.add_bound(f"0 <= {self.get_pos(alpha)} <= {len(edge_ids) - 1}")

        # 6. consecutiveness  z = 1  <=>  the two edges are in neighbouring columns
        z_vars = []
        for a, b in combinations(edge_ids, 2):
            z = self.get_z(a, b)
            z_vars.append(z)
            pa, pb = self.get_pos(a), self.get_pos(b)
            self.add_constraint(f"{pa} - {pb} + {self.M} {z} <= {self.M + 1}")
            self.add_constraint(f"{pb} - {pa} + {self.M} {z} <= {self.M + 1}")
        if z_vars:
            self.add_constraint(f"{' + '.join(z_vars)} = {len(edge_ids) - 1}")

        # 7. monotone triplets: three c-variables per unordered triple (any of the 3 edges may be in the middle)
        incident = {n: [] for n in node_ids}
        for e in self.edges:
            incident[e["u"]].append(e)
            incident[e["v"]].append(e)

        def other(e, hub):
            return e["v"] if e["u"] == hub else e["u"]

        windows = []  # (indicator, middle edge, edge colors)
        for hub in node_ids:
            for trio in combinations(incident[hub], 3):
                ends = {e["id"]: other(e, hub) for e in trio}
                if len(set(ends.values())) < 3:
                    continue
                for mid in trio:
                    left, right = [e for e in trio if e is not mid]
                    m_id, l_id, r_id = mid["id"], left["id"], right["id"]
                    b, a, c_node = ends[m_id], ends[l_id], ends[r_id]
                    c_var = self.get_c(hub, l_id, m_id, r_id)
                    z1, z2 = self.get_z(l_id, m_id), self.get_z(m_id, r_id)
                    y_ba, y_bc = self.get_y(b, a), self.get_y(b, c_node)
                    # c = 1  =>  consecutive and the middle endpoint lies between the other two
                    self.add_constraint(f"{c_var} - {z1} <= 0")
                    self.add_constraint(f"{c_var} - {z2} <= 0")
                    self.add_constraint(f"{c_var} - {y_ba} - {y_bc} <= 0")
                    self.add_constraint(f"{c_var} + {y_ba} + {y_bc} <= 2")
                    # consecutive and monotone  =>  c = 1   (c is exactly the indicator)
                    self.add_constraint(f"{z1} + {z2} + {y_ba} - {y_bc} - {c_var} <= 2")
                    self.add_constraint(f"{z1} + {z2} - {y_ba} + {y_bc} - {c_var} <= 2")
                    windows.append((c_var, m_id, [by_id[x]["color"] for x in (l_id, m_id, r_id)]))

        all_c = sorted(self.c_vars)
        self.add_constraint(f"total_triplets - {' - '.join(all_c)} = 0" if all_c else "total_triplets = 0")

        # 7b. Only strictly monotone triplets contribute.
        by_middle = {eid: [] for eid in edge_ids}
        by_class = {"blue": [], "red": [], "mixed": []}
        for c_var, middle, colors in windows:
            by_middle[middle].append(c_var)
            by_class[staircase_class(colors)].append(c_var)

        # Each column can be the middle of at most one counted window.
        for indicators in by_middle.values():
            if len(indicators) > 1:
                self.add_constraint(f"{' + '.join(indicators)} <= 1")
        self.add_bound(f"0 <= total_stairs <= {max(0, len(edge_ids) - 2)}")

        def sum_eq(lhs, variables):
            return f"{lhs} - {' - '.join(variables)} = 0" if variables else f"{lhs} = 0"

        self.add_constraint("total_stairs - total_triplets = 0")
        self.add_constraint(sum_eq("blue_stairs", by_class["blue"]))
        self.add_constraint(sum_eq("red_stairs", by_class["red"]))
        self.add_constraint(sum_eq("mixed_stairs", by_class["mixed"]))

        # 7c. blue/red imbalance of the counted staircases (mixed ones are neutral)
        self.add_constraint("stair_imbalance - blue_stairs + red_stairs >= 0")
        self.add_constraint("stair_imbalance - red_stairs + blue_stairs >= 0")
        max_stairs = max(0, len(edge_ids) - 2)
        self.binary_vars.add("imbalance_blue_ge_red")
        self.add_bound(f"0 <= stair_imbalance <= {max_stairs}")
        self.add_constraint(f"stair_imbalance - blue_stairs + red_stairs + {2 * max_stairs} imbalance_blue_ge_red <= {2 * max_stairs}")
        self.add_constraint(f"stair_imbalance + blue_stairs - red_stairs - {2 * max_stairs} imbalance_blue_ge_red <= 0")

        # 7d. total edge length
        self.add_constraint(sum_eq("total_length", self.edge_length_vars))

        # 7e. weighted objective of the fair model (may be negative -> free variable)
        self.add_constraint(f"weighted_obj - {LAMBDA_1:.17g} total_stairs + {self.lambda_stairs:.17g} stair_imbalance = 0")
        self.add_bound("weighted_obj free")

    # -------------------------------------------------------------- objective
    def to_lp(self):
        # The solver performs a separate length pass while retaining the primary
        # objective. No small floating-point length penalty is needed in this LP.
        objective = "weighted_obj" if self.lambda_stairs else "total_stairs"
        lines = [
            "\\ edge-colored staircase model (nodes uncolored)",
            "\\ COUNT_NON_MONOTONE = 0",
            f"\\ EDGE_CLASS_RULE = {EDGE_CLASS_RULE}",
            "\\ QUALITY_OBJECTIVE = total_stairs",
            "\\ EDGE_STAIRCASE_MODEL = 2",
            f"\\ graph_sha256 = {graph_fingerprint(self.graph)}",
            f"\\ LAMBDA_1 = {LAMBDA_1:.17g}",
            f"\\ LAMBDA_STAIRS = {self.lambda_stairs:.17g}",
            "Maximize",
            "  " + objective,
            "\nSubject To",
        ]
        lines += [f"  {c}" for c in self.constraints]
        lines.append("\nBounds")
        lines += [f"  {b}" for b in self.bounds]
        if self.binary_vars:
            lines.append("\nBinary")
            lines += [f"  {v}" for v in sorted(self.binary_vars)]
        if self.general_vars:
            lines.append("\nGeneral")
            lines += [f"  {v}" for v in sorted(self.general_vars)]
        lines.append("\nEnd")
        return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", default=INPUT_DIR)
    parser.add_argument("--target", default=TARGET_GRAPH)
    args = parser.parse_args()
    files = sorted(glob.glob(os.path.join(args.input_dir, f"{args.target}.json")))
    if not files:
        print(f"No json files found in {args.input_dir} (target = {args.target}).")
        return
    for path in files:
        base = os.path.basename(path)
        if base.endswith(("_stats.json", "_summary.json")) or "summary" in base:
            continue
        try:
            graph = load_graph(path)
        except (KeyError, TypeError, ValueError) as err:       # ValueError includes JSON decode errors
            print(f"Skipped {path}: not a usable graph file ({type(err).__name__}: {err})")
            continue
        if SKIP_UNCOLORED and not any(e["color"] in ("blue", "red") for e in graph["edges"]):
            print(f"Skipped {path}: its edges have no blue/red colors (node-colored graph?)")
            continue
        if MAX_EDGES and len(graph["edges"]) > MAX_EDGES:
            print(f"Skipped {path}: {len(graph['edges'])} edges > MAX_EDGES = {MAX_EDGES}")
            continue
        for variant in MODEL_VARIANTS:
            model = EdgeStaircaseLP(graph, lambda_stairs=variant["lambda_stairs"])
            model.build()
            out = path[:-len(".json")] + variant["suffix"]
            with open(out, "w") as f:
                f.write(model.to_lp())
            print(f"Created LP: {out}   ({len(graph['nodes'])} nodes, {len(graph['edges'])} edges, "
                  f"{len(model.binary_vars)} binary variables, {len(model.constraints)} constraints)")


if __name__ == "__main__":
    main()
