# Routing graph data model

The whole project rests on one graph: **nodes** are points you can stand at
(intersections, building entrances, path junctions), **edges** are walkable
segments between them. Everything else (elevation weighting, lawn shortcuts,
buses) is metadata layered on top of this graph.

## Node

```json
{
  "id": "n_old_main_front",
  "lat": 40.79822,
  "lon": -77.86015,
  "elevation_m": 371.2,
  "type": "junction",
  "name": "Old Main front steps"
}
```

- `id`: stable string id. For OSM-derived nodes, prefix with `osm_` + the OSM
  node id so re-imports don't create duplicates. Hand-added nodes (like a
  lawn-cut corner) get a descriptive `n_...` id.
- `elevation_m`: filled in once, from a DEM/elevation API. This is the field
  the whole "avoid the hill" feature depends on — don't skip it.
- `type`: `junction` | `entrance` | `bus_stop` | `landmark`. Lets the frontend
  decide what's worth labeling on the map vs. what's just graph plumbing.

## Edge

```json
{
  "id": "e_hub_lawn_cut_1",
  "from": "n_hub_east_door",
  "to": "n_pattee_side_door",
  "geometry": [[40.7975, -77.8580], [40.7973, -77.8598]],
  "distance_m": 145,
  "surface": "grass",
  "kind": "shortcut",
  "official": false,
  "notes": "Worn desire path across the HUB lawn. Muddy/closed in winter."
}
```

- `kind`: `sidewalk` | `path` | `stairs` | `shortcut` | `road_crossing`.
  `shortcut` is the "cut through the lawn" category — this is the field that
  makes this app different from Google Maps.
- `official`: false for anything not paved/sanctioned (grass, worn dirt).
  Lets you offer a toggle: "avoid unofficial paths" for people who don't want
  muddy shoes, or in bad weather.
- `distance_m`: computed from `geometry`, don't hand-enter it.
- Elevation gain per edge is *derived*, not stored: `elevation_m` at `to`
  minus `elevation_m` at `from`, looked up from the two nodes at query time.

## Routing cost function (the actual "fastest route" logic)

Given an edge with distance `d`, elevation change `Δh` (positive = uphill),
and `kind`:

```
cost = d
     + uphill_penalty * max(Δh, 0)      # climbing costs extra "distance"
     - downhill_bonus * max(-Δh, 0)     # descending is cheap, not free
     + shortcut_penalty if kind == "shortcut" and avoid_shortcuts
     + closed_penalty   if edge is seasonally/weather closed
```

Tune `uphill_penalty` empirically (start around 5–10, i.e. 1m of climb feels
like 5-10m of flat walking — this is the standard rule of thumb from hiking
pace calculators, e.g. Naismith's rule scaled down for short urban walks).

## Bus layer (kept separate from the walking graph)

Buses aren't graph edges — they're a live overlay plus optional "virtual
edges" for multi-modal routing later:

```json
{
  "route_id": "blue_loop",
  "vehicle_id": "1042",
  "lat": 40.7969,
  "lon": -77.8601,
  "updated_at": "2026-09-17T14:32:10Z",
  "next_stop": "n_bus_hub"
}
```

Polled from TransLoc, not stored permanently — just cached in memory/Redis
with a short TTL and pushed to the frontend.
