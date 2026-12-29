"""Run python3 tools/add_shortcuts.py DOWNLOAD.json after building graph.json."""
import argparse
import json
from pathlib import Path

from graph_builder import _haversine_m

DATA = Path(__file__).resolve().parents[1] / "api" / "data"


def snap(graph, source, saved):
    points = {n["id"]: n for n in source["nodes"]}
    ids = {e["id"] for data in (graph, saved) for e in data["edges"]}
    pairs = {frozenset((e["from"], e["to"])) for data in (graph, saved) for e in data["edges"]}

    def nearest(key):
        point = points[key]

        def distance(n):
            return _haversine_m(point["lat"], point["lon"], n["lat"], n["lon"])

        node = min(graph["nodes"], key=distance)
        if not distance(node) <= 15:
            raise ValueError(f"{key} is more than 15 m from the network. Check the endpoint.")
        return node

    result = []
    for edge in source["edges"]:
        a, b = nearest(edge["from"]), nearest(edge["to"])
        pair = frozenset((a["id"], b["id"]))
        if len(pair) != 2 or pair in pairs or edge["id"] in ids:
            raise ValueError(f"{edge['id']} duplicates a path or ID, or snaps to one node")
        pairs.add(pair)
        ids.add(edge["id"])
        length = _haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
        result.append({**edge, "from": a["id"], "to": b["id"],
                       "distance_m": round(length, 2), "kind": "shortcut",
                       "official": False, "surface": "grass"})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("download", type=Path)
    args = parser.parse_args()
    graph_path = DATA / "graph.json"
    saved_path = DATA / "lawn_shortcuts.json"
    if not graph_path.exists():
        parser.error("Run tools/graph_builder.py first")
    if args.download.resolve() in (graph_path, saved_path):
        parser.error("Use a separate digitizer download")
    graph = json.loads(graph_path.read_text())
    saved = json.loads(saved_path.read_text())
    try:
        edges = snap(graph, json.loads(args.download.read_text()), saved)
    except (KeyError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    for path, data in [(saved_path, saved), (graph_path, graph)]:
        data["edges"].extend(edges)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, indent=2 if path == saved_path else None))
        temp.replace(path)
    print(f"Added {len(edges)} shortcuts. Restart the API to load them.")


if __name__ == "__main__":
    main()
