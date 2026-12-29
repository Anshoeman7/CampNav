"""
Builds data/graph.json from real sources:

  1. OpenStreetMap (via the Overpass API) for the walkable network --
     sidewalks, footpaths, steps -- inside a bounding box around University
     Park.
  2. An elevation API (Open-Elevation, or swap in USGS 3DEP / Google's
     Elevation API) to tag every node with elevation_m.
  3. data/lawn_shortcuts.json -- shortcuts don't exist in OSM, so they're
     maintained by hand (or crowdsourced later) and merged in here.

This script needs outbound network access to overpass-api.de and an
elevation API, which this sandbox doesn't have whitelisted -- run it in
your own environment. It's written so each step is a standalone function
you can test independently.
"""

from __future__ import annotations

import csv
import io
import zipfile

import networkx as nx

import json
import time
from pathlib import Path

import os
import httpx

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
# Open-Elevation is free but rate-limited and occasionally flaky; for a real
# deployment, a paid key (Google, Mapbox) or a local DEM raster is more
# reliable for hundreds of nodes at once.
ELEVATION_URL = "https://api.open-elevation.com/api/v1/lookup"

# University Park campus, widened to cover the full academic core plus
# Westgate/Reber to the south and the edge of downtown State College to the
# east -- adjust further if you want to include East Halls, West Halls, or
# the ag/vet areas further out.
BBOX = {"south": 40.7870, "west": -77.8800, "north": 40.8180, "east": -77.8480}

OVERPASS_QUERY = """
[out:json][timeout:90];
(
  way["highway"~"footway|path|pedestrian|steps|living_street"]
     ({south},{west},{north},{east});
);
out body;
>;
out skel qt;
""".strip()


def headers():
    contact = os.environ.get("CONTACT", "").strip()
    if not contact:
        raise SystemExit("Set CONTACT to your email before building.")
    return {
        "User-Agent": f"psu-campus-navigator/1.0 (student project; {contact})",
        "Referer": "https://campnav-mocha.vercel.app/",
        "Accept": "*/*",
    }


def overpass(query):
    for url in (OVERPASS_URL, "https://lz4.overpass-api.de/api/interpreter"):
        try:
            response = httpx.post(url, headers=headers(), data={"data": query.format(**BBOX)}, timeout=120)
            response.raise_for_status()
            data = response.json()
            if data.get("remark") or not data.get("elements"):
                raise ValueError(data.get("remark", "empty response"))
            return data
        except (httpx.HTTPError, ValueError) as exc:
            print(f"{url} failed: {exc}")
    raise SystemExit("Both Overpass servers failed. Check connectivity and CONTACT.")


def fetch_osm_ways():
    return overpass(OVERPASS_QUERY)


def osm_to_graph_dict(osm_json: dict) -> dict:
    """Convert Overpass's node/way JSON into this project's node/edge schema."""
    nodes_by_id = {}
    for el in osm_json["elements"]:
        if el["type"] == "node":
            nodes_by_id[el["id"]] = {
                "id": f"osm_{el['id']}",
                "lat": el["lat"],
                "lon": el["lon"],
                "elevation_m": None,  # filled in by fetch_elevations()
                "type": "junction",
                "name": el.get("tags", {}).get("name", ""),
            }

    edges = []
    for el in osm_json["elements"]:
        if el["type"] != "way":
            continue
        tags = el.get("tags", {})
        kind = "stairs" if tags.get("highway") == "steps" else "sidewalk"
        node_refs = el["nodes"]
        for a, b in zip(node_refs[:-1], node_refs[1:]):
            if a not in nodes_by_id or b not in nodes_by_id:
                continue
            na, nb = nodes_by_id[a], nodes_by_id[b]
            dist = _haversine_m(na["lat"], na["lon"], nb["lat"], nb["lon"])
            edges.append(
                {
                    "id": f"osm_e_{el['id']}_{a}_{b}",
                    "from": f"osm_{a}",
                    "to": f"osm_{b}",
                    "distance_m": round(dist, 3),
                    "surface": tags.get("surface", "unknown"),
                    "kind": kind,
                    "official": True,
                }
            )

    return {"nodes": list(nodes_by_id.values()), "edges": edges}


def fetch_elevations(nodes: list[dict], batch_size: int = 80) -> None:
    """Fill in elevation_m for each node in place, batching API calls.
    Open-Elevation's free tier can be slow or occasionally time out under
    load -- a failed batch is logged and skipped rather than aborting the
    whole build, since routing.py already treats missing elevation as
    'skip the elevation term for this edge' rather than erroring."""
    total_batches = (len(nodes) + batch_size - 1) // batch_size
    for i in range(0, len(nodes), batch_size):
        batch = nodes[i : i + batch_size]
        batch_num = i // batch_size + 1
        payload = {
            "locations": [{"latitude": n["lat"], "longitude": n["lon"]} for n in batch]
        }
        try:
            resp = httpx.post(ELEVATION_URL, headers=headers(), json=payload, timeout=60)
            resp.raise_for_status()
            results = resp.json()["results"]
            for node, result in zip(batch, results):
                node["elevation_m"] = result["elevation"]
            print(f"  elevation batch {batch_num}/{total_batches} OK ({len(batch)} nodes)")
        except Exception as exc:
            print(f"  elevation batch {batch_num}/{total_batches} FAILED, leaving elevation_m unset: {exc}")
        time.sleep(1)  # be polite to the free tier


def merge_lawn_shortcuts(graph: dict, shortcuts_path: str | Path) -> dict:
    """Merge hand-digitized shortcut nodes/edges (data/lawn_shortcuts.json)
    into the OSM-derived graph. Shortcut node ids should not collide with
    osm_* ids -- use the n_ prefix, as in data/sample_graph.json."""
    extra = json.loads(Path(shortcuts_path).read_text())
    graph["nodes"].extend(extra.get("nodes", []))
    graph["edges"].extend(extra.get("edges", []))
    return graph


def _haversine_m(lat1, lon1, lat2, lon2) -> float:
    from math import radians, sin, cos, sqrt, atan2

    r = 6_371_000  # Earth radius, meters
    dlat, dlon = radians(lat2 - lat1), radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    return r * 2 * atan2(sqrt(a), sqrt(1 - a))


PLACE_QUERY = """
[out:json][timeout:90];
(
  nwr["building"]["name"]({south},{west},{north},{east});
  nwr["amenity"]["name"]({south},{west},{north},{east});
  nwr["tourism"]["name"]({south},{west},{north},{east});
);
out center;
"""


def stops():
    response = httpx.get("https://catabus.com/wp-content/uploads/google_transit.zip",
                         headers=headers(), follow_redirects=True, timeout=60)
    response.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        rows = csv.DictReader(io.StringIO(archive.read("stops.txt").decode("utf-8-sig")))
        for row in rows:
            if row.get("stop_lat") and row.get("stop_lon") and row.get("stop_name"):
                yield float(row["stop_lat"]), float(row["stop_lon"]), row["stop_name"], "bus_stop"


def places(data):
    for item in data["elements"]:
        point = item.get("center", item)
        tags = item.get("tags", {})
        if "lat" in point and tags.get("name"):
            kind = "entrance" if "building" in tags else "landmark"
            yield point["lat"], point["lon"], tags["name"], kind


def snap_names(g, records):
    # A thousandth of a degree spans at least 84 m here.
    cells = {}
    for node in g.nodes.values():
        key = int(node["lat"] * 1000), int(node["lon"] * 1000)
        cells.setdefault(key, []).append(node)
    for lat, lon, name, kind in records:
        x, y = int(lat * 1000), int(lon * 1000)
        nearby = [n for i in range(x-1, x+2) for j in range(y-1, y+2)
                  for n in cells.get((i, j), []) if not n.get("name")]
        if nearby:
            def distance(n):
                return _haversine_m(lat, lon, n["lat"], n["lon"])
            node = min(nearby, key=distance)
            if distance(node) <= (40 if kind == "bus_stop" else 60):
                node.update(name=name, type=kind)


def connected(graph):
    g = nx.Graph()
    for n in graph["nodes"]:
        g.add_node(n["id"], **n)
    for e in graph["edges"]:
        a, b = e["from"], e["to"]
        if a in g and b in g and a != b:
            g.add_edge(a, b, **e)
    if not g.number_of_edges():
        raise ValueError("No walkable edges found")
    return g.subgraph(max(nx.connected_components(g), key=len)).copy()


def sizes(g):
    def size(obj):
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode())
    edges = [[round(g.nodes[k][axis], 5) for k in (a, b) for axis in ("lat", "lon")]
             + [e["kind"]] for a, b, e in g.edges(data=True)]
    nodes, network = size(list(g.nodes.values())), size({"edges": edges})
    print(f"/api/nodes {nodes} bytes, /api/network {network} bytes")
    return max(nodes, network)


def compact(g):
    limit = 2_000_000
    if sizes(g) <= limit:
        return
    for n in g.nodes.values():
        for axis in ("lat", "lon"):
            n[axis] = round(n[axis], 5)
    if sizes(g) <= limit:
        return
    candidates = []
    for k, n in g.nodes(data=True):
        if g.degree(k) != 2 or n["name"] or n["type"] != "junction":
            continue
        a, b = g[k]
        direct = _haversine_m(g.nodes[a]["lat"], g.nodes[a]["lon"],
                              g.nodes[b]["lat"], g.nodes[b]["lon"])
        candidates.append((sum(e["distance_m"] for e in g[k].values()) - direct, k))
    count = 0
    for _, k in sorted(candidates):
        a, b = g[k]
        pair = [g[k][a], g[k][b]]
        # Preserve digitized endpoints for future builds.
        if g.has_edge(a, b) or any(e["kind"] == "shortcut" for e in pair):
            continue
        edge = max(pair, key=lambda e: e["kind"] == "stairs").copy()
        edge.update({"from": a, "to": b, "distance_m": round(sum(e["distance_m"] for e in pair), 3)})
        g.remove_node(k)
        g.add_edge(a, b, **edge)
        count += 1
        if count % 500 == 0 and sizes(g) <= limit:
            return
    if sizes(g) > limit:
        print("WARNING: payload still exceeds 2 MB")


def build(output_path: str | Path, shortcuts_path: str | Path | None = None) -> None:
    graph = osm_to_graph_dict(fetch_osm_ways())
    if shortcuts_path and Path(shortcuts_path).exists():
        merge_lawn_shortcuts(graph, shortcuts_path)
    g = connected(graph)
    time.sleep(3)
    records = sorted(places(overpass(PLACE_QUERY)), key=lambda p: p[3])
    snap_names(g, records)
    snap_names(g, stops())
    fetch_elevations([n for n in g.nodes.values() if n["elevation_m"] is None])
    compact(g)
    nodes = list(g.nodes.values())
    covered = sum(n["elevation_m"] is not None for n in nodes)
    print(f"Elevation: {covered}/{len(nodes)} ({covered/len(nodes):.1%})")
    if covered < .9 * len(nodes):
        print("WARNING: ELEVATION COVERAGE BELOW 90%")
    print(f"Named places: {sum(bool(n['name']) for n in nodes)}")
    result = dict(nodes=nodes, edges=list(g.edges.values()))
    Path(output_path).write_text(json.dumps(result, separators=(",", ":")))
    print(f"Wrote {len(g)} nodes / {g.number_of_edges()} edges to {output_path}")


if __name__ == "__main__":
    # Run from anywhere:  python3 tools/graph_builder.py
    # Writes api/data/graph.json, which api/index.py prefers over the sample graph.
    data_dir = Path(__file__).resolve().parent.parent / "api" / "data"
    build(
        data_dir / "graph.json",
        shortcuts_path=data_dir / "lawn_shortcuts.json",
    )
