"""Generate the common BioFabric ILP for the three-stage minority-priority solver."""
import argparse
import hashlib
import json
from pathlib import Path
from itertools import combinations

INPUT_DIR = "examples"
TARGET_GRAPH = "*"

LP_SUFFIX = "_minority.lp"

# One staircase is a monotone window of THREE consecutive edge columns at a
# common centre. A monotone run of k edges gives k-2 overlapping staircases.
# The centre's row and gaps between opposite endpoint rows do not matter.
# Colour rule retained from the existing model:
#   red  = red centre and at least one red opposite endpoint;
#   blue = blue centre and at least one blue opposite endpoint;
#   otherwise mixed (or other for an unrecognised centre colour).
# red_units / blue_units count these triplets, not adjacent pairs.
# The solver uses this same feasible region in all three stages, adding only
# the fixed minority count in stage 3. No graph nodes or edges are removed.


def graph_fingerprint(graph):
    data = json.dumps(graph, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def validate_graph(graph):
    """Check assumptions required by the layout model and readable LP variable names."""
    import re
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


def load_graph(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

def node_color_map(graph):
    return {str(n["id"]): n.get("color", "unknown").lower() for n in graph["nodes"]}

def get_incident_edges(graph, node_id):
    nid = str(node_id)
    return [e for e in graph["links"] if str(e["source"]) == nid or str(e["target"]) == nid]

def get_other_end(edge, center_id):
    if str(edge["source"]) == str(center_id):
        return str(edge["target"])
    return str(edge["source"])


class FairnessBiofabricLP:
    def __init__(self, graph):
        validate_graph(graph)
        self.graph = graph
        self.nodes = graph["nodes"]
        self.edges = graph["links"]
        self.color = node_color_map(graph)
        self.M = len(self.edges) + 1

        self.constraints = []
        self.bounds = []
        self.binary_vars = set()
        self.general_vars = set()
        self.c_vars = set()
        self.edge_length_vars = []

    # ------------------------------------------------------------------ utils
    def add_constraint(self, c):
        self.constraints.append(c)

    def add_bound(self, b):
        self.bounds.append(b)

    def get_x(self, a, b):
        if a == b: return "0"
        var = f"x_e{a}_e{b}"
        self.binary_vars.add(var)
        return var

    def get_y(self, a, b):
        if a == b: return "0"
        var = f"y_{a}_{b}"
        self.binary_vars.add(var)
        return var

    def get_z(self, a, b):
        if a == b: return "0"
        a_s, b_s = str(a), str(b)
        if a_s > b_s:
            a_s, b_s = b_s, a_s
        var = f"z_e{a_s}_e{b_s}"
        self.binary_vars.add(var)
        return var

    def get_c(self, center, e_left, e_mid, e_right):
        """c = 1  <=>  edges (e_left, e_mid, e_right), all incident to `center`,
        are consecutive with e_mid in the MIDDLE and their other endpoints are
        monotone.  e_left / e_right are only a naming convention (unordered)."""
        var = f"c_n{center}_e{e_left}_e{e_mid}_e{e_right}"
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
        edge_ids = [str(e["id"]) for e in self.edges]
        node_ids = [str(n["id"]) for n in self.nodes]

        # 1. Precedence antisymmetry
        for a, b in combinations(edge_ids, 2):
            self.add_constraint(f"{self.get_x(a,b)} + {self.get_x(b,a)} = 1")
        for a, b in combinations(node_ids, 2):
            self.add_constraint(f"{self.get_y(a,b)} + {self.get_y(b,a)} = 1")

        # Reversing either layout order preserves every staircase color and edge length.
        if len(edge_ids) >= 2:
            self.add_constraint(f"{self.get_x(*edge_ids[:2])} = 1")
        if len(node_ids) >= 2:
            self.add_constraint(f"{self.get_y(*node_ids[:2])} = 1")

        # 2. Node position via linear-ordering sum
        for nid in node_ids:
            terms = [self.get_y(beta, nid) for beta in node_ids if beta != nid]
            if terms:
                self.add_constraint(f"{self.get_node_pos(nid)} - {' - '.join(terms)} = 0")
            else:
                self.add_constraint(f"{self.get_node_pos(nid)} = 0")
            self.add_bound(f"0 <= {self.get_node_pos(nid)} <= {len(node_ids)-1}")

        # 3. Edge length  L_e >= |pos(u) - pos(v)|  (minimised in the objective)
        self.edge_length_vars = []
        for e in self.edges:
            eid = str(e["id"])
            u, v = str(e["source"]), str(e["target"])
            pu, pv = self.get_node_pos(u), self.get_node_pos(v)
            var_name = f"L_e{eid}"
            self.general_vars.add(var_name)
            self.add_bound(f"0 <= {var_name} <= {len(node_ids) - 1}")
            self.add_constraint(f"{var_name} - {pu} + {pv} >= 0")
            self.add_constraint(f"{var_name} - {pv} + {pu} >= 0")
            self.edge_length_vars.append(var_name)

        # 4. Transitivity
        for a, b, c in combinations(edge_ids, 3):
            self.add_constraint(f"{self.get_x(a,b)} + {self.get_x(b,c)} - {self.get_x(a,c)} <= 1")
            self.add_constraint(f"{self.get_x(a,b)} + {self.get_x(b,c)} - {self.get_x(a,c)} >= 0")
        for a, b, c in combinations(node_ids, 3):
            self.add_constraint(f"{self.get_y(a,b)} + {self.get_y(b,c)} - {self.get_y(a,c)} <= 1")
            self.add_constraint(f"{self.get_y(a,b)} + {self.get_y(b,c)} - {self.get_y(a,c)} >= 0")

        # 5. Edge position
        for alpha in edge_ids:
            terms = [self.get_x(beta, alpha) for beta in edge_ids if beta != alpha]
            if terms:
                self.add_constraint(f"{self.get_pos(alpha)} - {' - '.join(terms)} = 0")
            else:
                self.add_constraint(f"{self.get_pos(alpha)} = 0")
            self.add_bound(f"0 <= {self.get_pos(alpha)} <= {len(edge_ids)-1}")

        # 6. Consecutiveness  (z = 1  =>  |pos_a - pos_b| <= 1)
        z_vars = []
        for a, b in combinations(edge_ids, 2):
            z = self.get_z(a, b)
            z_vars.append(z)
            pa, pb = self.get_pos(a), self.get_pos(b)
            self.add_constraint(f"{pa} - {pb} + {self.M} {z} <= {self.M + 1}")
            self.add_constraint(f"{pb} - {pa} + {self.M} {z} <= {self.M + 1}")
        if z_vars:
            # exactly |E|-1 neighbouring pairs exist  =>  z = 1  <=>  consecutive
            self.add_constraint(f"{' + '.join(z_vars)} = {len(edge_ids) - 1}")

        # 7. Staircase triplets: every unordered triple of edges at a node can form a
        #    staircase with ANY of its three edges in the middle -> three c-variables per triple.
        middle_triplets = {eid: [] for eid in edge_ids}
        blue_units, red_units = [], []

        for center in self.nodes:
            cid = str(center["id"])
            incident = get_incident_edges(self.graph, cid)
            if len(incident) < 3:
                continue

            for trio in combinations(incident, 3):
                ends = {str(e["id"]): get_other_end(e, cid) for e in trio}
                if len(set(ends.values())) < 3:
                    continue

                for mid in trio:
                    left, right = [e for e in trio if e is not mid]
                    m_id, l_id, r_id = str(mid["id"]), str(left["id"]), str(right["id"])
                    b, a, c_node = ends[m_id], ends[l_id], ends[r_id]

                    c_var = self.get_c(cid, l_id, m_id, r_id)
                    z1 = self.get_z(l_id, m_id)
                    z2 = self.get_z(m_id, r_id)
                    y_ba = self.get_y(b, a)
                    y_bc = self.get_y(b, c_node)

                    # c = 1  =>  consecutive and the middle endpoint lies between the other two
                    self.add_constraint(f"{c_var} - {z1} <= 0")
                    self.add_constraint(f"{c_var} - {z2} <= 0")
                    self.add_constraint(f"{c_var} - {y_ba} - {y_bc} <= 0")
                    self.add_constraint(f"{c_var} + {y_ba} + {y_bc} <= 2")
                    # consecutive and monotone  =>  c = 1  (c is exactly the staircase indicator)
                    self.add_constraint(f"{z1} + {z2} + {y_ba} - {y_bc} - {c_var} <= 2")
                    self.add_constraint(f"{z1} + {z2} - {y_ba} + {y_bc} - {c_var} <= 2")

                    middle_triplets[m_id].append(c_var)
                    neighbour_colors = [self.color[n] for n in (a, b, c_node)]
                    if self.color[cid] == "blue" and "blue" in neighbour_colors:
                        blue_units.append(c_var)
                    elif self.color[cid] == "red" and "red" in neighbour_colors:
                        red_units.append(c_var)

        # An edge is the middle of at most one staircase window.
        for triplets in middle_triplets.values():
            if len(triplets) > 1:
                self.add_constraint(f"{' + '.join(triplets)} <= 1")

        # 7b. Number of triplets (the paper's objective)
        all_c = sorted(self.c_vars)
        if all_c:
            self.add_constraint(f"total_triplets - {' - '.join(all_c)} = 0")
        else:
            self.add_constraint("total_triplets = 0")

        def sum_eq(lhs, variables):
            return f"{lhs} - {' - '.join(variables)} = 0" if variables else f"{lhs} = 0"

        self.add_constraint("total_units - total_triplets = 0")
        self.add_constraint(sum_eq("blue_units", blue_units))
        self.add_constraint(sum_eq("red_units", red_units))

        self.add_bound(f"0 <= total_triplets <= {max(0, len(edge_ids) - 2)}")

        # 7d. Total edge length
        if self.edge_length_vars:
            self.add_constraint(f"total_length - {' - '.join(self.edge_length_vars)} = 0")
        else:
            self.add_constraint("total_length = 0")

    # -------------------------------------------------------------- objective
    def to_lp(self):
        # Default objective is stage 1. The solver replaces it for stages 2 and 3.
        lines = ["\\ BioFabric minority-priority base model v1",
                 f"\\ graph_sha256 {graph_fingerprint(self.graph)}", "Maximize", "  red_units"]
        lines.append("\nSubject To")
        for c in self.constraints:
            lines.append(f"  {c}")

        lines.append("\nBounds")
        for b in self.bounds:
            lines.append(f"  {b}")

        if self.binary_vars:
            lines.append("\nBinary")
            for v in sorted(self.binary_vars):
                lines.append(f"  {v}")

        if self.general_vars:
            lines.append("\nGeneral")
            for v in sorted(self.general_vars):
                lines.append(f"  {v}")

        lines.append("\nEnd")
        return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", default=INPUT_DIR)
    parser.add_argument("--target", default=TARGET_GRAPH, help="Graph filename stem or glob, without .json")
    args = parser.parse_args()
    created = 0
    failures = 0
    for path in sorted(Path(args.input_dir).glob(f"{args.target}.json")):
        try:
            graph = load_graph(path)
            if not isinstance(graph, dict) or "nodes" not in graph or "links" not in graph:
                continue  # Generated summaries are not input graphs.
            model = FairnessBiofabricLP(graph)
            model.build()
            output_path = path.with_name(path.stem + LP_SUFFIX)
            output_path.write_text(model.to_lp() + "\n", encoding="utf-8")
            created += 1
            print(f"Created LP: {output_path}")
        except (ValueError, KeyError, TypeError, OSError) as exc:
            failures += 1
            print(f"ERROR: {path}: {exc}")
    if not created:
        print(f"No graph LPs created in {args.input_dir} for target {args.target!r}.")
    return 1 if failures or not created else 0

if __name__ == "__main__":
    raise SystemExit(main())
