"""
PSU Campus Navigator API (FastAPI, deployed as a single Vercel Python function).

Endpoints (all also available without the /api prefix for local use):
  GET /api/health
  GET /api/nodes       every routable point (id, name, type, lat, lon, elevation)
  GET /api/network     every walkable edge, compact, for drawing the path network
  GET /api/route       elevation- and shortcut-aware route between two node ids
  GET /api/buses       live CATA vehicle positions (public GTFS-Realtime feed)
  GET /api/buses/routes  route_id -> route name

The walking graph is api/data/graph.json when it exists (built by
tools/graph_builder.py), otherwise api/data/sample_graph.json.

Everything lives in this one file on purpose: files next to a Vercel function
in api/ are treated as functions themselves, so a separate routing module
would need extra care. Keep it simple.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

import httpx
import networkx as nx
from fastapi import APIRouter, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DATA_DIR = HERE / "data"

# --- live bus feed (CATA publishes GTFS-Realtime openly, no key needed) ------
CATA_REALTIME = "http://realtime.catabus.com/InfoPoint/GTFS-Realtime.ashx"
CATA_GTFS_STATIC = "https://catabus.com/wp-content/uploads/google_transit.zip"
BUS_CACHE_SECONDS = 5          # don't hammer CATA if many people poll at once
ROUTE_NAMES_TTL = 24 * 60 * 60

# --- walking model -----------------------------------------------------------
WALK_SPEED_MPS = 1.4           # ~5 km/h on the flat
SECONDS_PER_METER_CLIMBED = 6  # Naismith-style: ~1 extra minute per 10 m up


# ============================================================================
# Routing engine
# ============================================================================
@dataclass
class RouteOptions:
    uphill_penalty: float = 8.0     # felt-distance meters added per meter climbed
    downhill_bonus: float = 2.0     # felt-distance meters saved per meter descended
    avoid_shortcuts: bool = False
    shortcut_penalty_m: float = 400.0
    avoid_stairs: bool = False


def load_graph(path: Path = DATA_DIR / "graph.json") -> tuple[nx.Graph, str]:
    if not path.exists():
        path = DATA_DIR / "sample_graph.json"
    data = json.loads(path.read_text())

    g = nx.Graph()
    for node in data["nodes"]:
        g.add_node(node["id"], **node)
    for edge in data["edges"]:
        # skip edges whose endpoints are missing (e.g. template placeholders)
        if edge["from"] in g and edge["to"] in g:
            g.add_edge(edge["from"], edge["to"], **edge)
    return g, path.name


def edge_cost(g: nx.Graph, u: str, v: str, edge: dict, opts: RouteOptions) -> float:
    cost = float(edge.get("distance_m", 0))

    eu, ev = g.nodes[u].get("elevation_m"), g.nodes[v].get("elevation_m")
    if eu is not None and ev is not None:
        dh = ev - eu  # positive when walking u -> v uphill
        cost += opts.uphill_penalty * dh if dh > 0 else -opts.downhill_bonus * (-dh)

    kind = edge.get("kind")
    if kind == "shortcut" and opts.avoid_shortcuts:
        cost += opts.shortcut_penalty_m
    if kind == "stairs" and opts.avoid_stairs:
        cost += opts.shortcut_penalty_m

    return max(cost, 1.0)


def shortest_route(g: nx.Graph, start: str, end: str, opts: RouteOptions) -> dict:
    path = nx.shortest_path(
        g, start, end, weight=lambda u, v, e: edge_cost(g, u, v, e, opts)
    )

    profile, segments = [], []
    total = gain = loss = 0.0
    uses_shortcut = False

    def point(node_id: str, d: float) -> dict:
        n = g.nodes[node_id]
        return {"d": round(d, 1), "e": n.get("elevation_m"), "lat": n["lat"], "lon": n["lon"]}

    profile.append(point(path[0], 0.0))
    for u, v in zip(path[:-1], path[1:]):
        edge = g.edges[u, v]
        dist = float(edge.get("distance_m", 0))
        d0, total = total, total + dist

        eu, ev = g.nodes[u].get("elevation_m"), g.nodes[v].get("elevation_m")
        if eu is not None and ev is not None:
            if ev > eu:
                gain += ev - eu
            else:
                loss += eu - ev

        if edge.get("kind") == "shortcut":
            uses_shortcut = True

        segments.append(
            {
                "from": u,
                "to": v,
                "from_name": g.nodes[u].get("name") or "",
                "to_name": g.nodes[v].get("name") or "",
                "distance_m": round(dist, 1),
                "d0": round(d0, 1),
                "d1": round(total, 1),
                "kind": edge.get("kind"),
                "official": edge.get("official"),
                "notes": edge.get("notes"),
            }
        )
        profile.append(point(v, total))

    duration_s = total / WALK_SPEED_MPS + gain * SECONDS_PER_METER_CLIMBED
    return {
        "path": path,
        "segments": segments,
        "profile": profile,
        "total_distance_m": round(total, 1),
        "total_elevation_gain_m": round(gain, 1),
        "total_elevation_loss_m": round(loss, 1),
        "duration_s": round(duration_s),
        "uses_shortcut": uses_shortcut,
    }


GRAPH, GRAPH_SOURCE = load_graph()
_network_cache: dict | None = None


# ============================================================================
# Live buses
# ============================================================================
_route_names: dict[str, str] = {}
_route_names_at = 0.0
_bus_cache: dict | None = None
_bus_cache_at = 0.0


async def refresh_route_names() -> dict[str, str]:
    global _route_names, _route_names_at
    if _route_names and time.time() - _route_names_at < ROUTE_NAMES_TTL:
        return _route_names

    async with httpx.AsyncClient(timeout=8, follow_redirects=True) as client:
        resp = await client.get(CATA_GTFS_STATIC)
        resp.raise_for_status()

    names: dict[str, str] = {}
    with zipfile.ZipFile(io.BytesIO(resp.content)) as z:
        with z.open("routes.txt") as f:
            for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                names[row["route_id"]] = (
                    row.get("route_long_name") or row.get("route_short_name") or row["route_id"]
                )
    _route_names, _route_names_at = names, time.time()
    return names


def parse_vehicle_positions(raw: dict, route_names: dict[str, str]) -> list[dict]:
    vehicles = []
    for entity in raw.get("Entities", []):
        v = entity.get("Vehicle")
        if not v:
            continue
        trip = v.get("Trip") or {}
        pos = v.get("Position") or {}
        route_id = trip.get("RouteId")
        vehicles.append(
            {
                "vehicle_id": (v.get("Vehicle") or {}).get("Id"),
                "route_id": route_id,
                "route_name": route_names.get(route_id, route_id),
                "lat": pos.get("Latitude"),
                "lon": pos.get("Longitude"),
                "bearing": pos.get("Bearing"),
                "speed_mps": pos.get("Speed"),
                "current_stop_id": v.get("StopId"),
                "updated_at": v.get("Timestamp"),
            }
        )
    return vehicles


# ============================================================================
# HTTP API
# ============================================================================
router = APIRouter()


@router.get("/health")
def health():
    return {
        "ok": True,
        "graph": GRAPH_SOURCE,
        "nodes": GRAPH.number_of_nodes(),
        "edges": GRAPH.number_of_edges(),
    }


@router.get("/nodes")
def list_nodes():
    return [
        {
            "id": n,
            "name": d.get("name") or "",
            "type": d.get("type"),
            "lat": d["lat"],
            "lon": d["lon"],
            "elevation_m": d.get("elevation_m"),
        }
        for n, d in GRAPH.nodes(data=True)
    ]


@router.get("/network")
def network():
    """Compact edge list for drawing: [lat1, lon1, lat2, lon2, kind]."""
    global _network_cache
    if _network_cache is None:
        edges = []
        for u, v, d in GRAPH.edges(data=True):
            a, b = GRAPH.nodes[u], GRAPH.nodes[v]
            edges.append(
                [round(a["lat"], 5), round(a["lon"], 5), round(b["lat"], 5), round(b["lon"], 5), d.get("kind") or "sidewalk"]
            )
        _network_cache = {"edges": edges}
    return _network_cache


@router.get("/route")
def get_route(
    start: str = Query(..., description="Start node id"),
    end: str = Query(..., description="End node id"),
    avoid_shortcuts: bool = Query(False, description="Stick to paved/official paths"),
    uphill_penalty: float = Query(8.0, ge=0, le=50),
):
    if start not in GRAPH or end not in GRAPH:
        raise HTTPException(status_code=404, detail="Unknown start or end point.")
    if start == end:
        raise HTTPException(status_code=400, detail="Start and destination are the same place.")

    opts = RouteOptions(avoid_shortcuts=avoid_shortcuts, uphill_penalty=uphill_penalty)
    try:
        return shortest_route(GRAPH, start, end, opts)
    except nx.NetworkXNoPath:
        raise HTTPException(status_code=404, detail="No walkable connection between those two places.")


@router.get("/buses")
async def get_buses():
    global _bus_cache, _bus_cache_at
    if _bus_cache and time.time() - _bus_cache_at < BUS_CACHE_SECONDS:
        return _bus_cache

    try:
        async with httpx.AsyncClient(timeout=8) as client:
            resp = await client.get(CATA_REALTIME, params={"Type": "VehiclePosition", "debug": "true"})
            resp.raise_for_status()
            raw = resp.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"CATA bus feed unavailable: {exc}")

    try:
        names = await refresh_route_names()
    except Exception:
        names = _route_names  # stale names beat no names; may be empty

    _bus_cache = {"vehicles": parse_vehicle_positions(raw, names), "fetched_at": int(time.time())}
    _bus_cache_at = time.time()
    return _bus_cache


@router.get("/buses/routes")
async def bus_routes():
    try:
        return await refresh_route_names()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not fetch CATA schedule data: {exc}")


app = FastAPI(
    title="PSU Campus Navigator API",
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
)
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["GET"], allow_headers=["*"]
)
app.include_router(router, prefix="/api")
app.include_router(router, include_in_schema=False)  # same routes without /api, in case a rewrite strips it

# Local dev convenience: `uvicorn api.index:app --reload` also serves the
# frontend. On Vercel, public/ is served by the CDN instead.
if (ROOT / "public").exists():
    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=ROOT / "public", html=True), name="site")
