from importlib import import_module
from pathlib import Path
import sys

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
api = import_module("api.index")
client = TestClient(api.app)


def setup_module():
    global original
    original = api.GRAPH, api.GRAPH_SOURCE
    api.GRAPH, api.GRAPH_SOURCE = api.load_graph(api.DATA_DIR / "sample_graph.json")


def teardown_module():
    api.GRAPH, api.GRAPH_SOURCE = original


def route(start="n_old_main", end="n_allen_st_gates", **options):
    return client.get("/api/route", params=dict(start=start, end=end, **options))


def test_health():
    assert client.get("/api/health").json() == dict(
        ok=True, graph="sample_graph.json", nodes=10, edges=api.GRAPH.number_of_edges()
    )


def test_shortcuts():
    for avoid, distance in [(False, 655), (True, 940)]:
        result = route(avoid_shortcuts=avoid).json()
        assert result["total_distance_m"] == distance
        assert result["uses_shortcut"] is (not avoid)


def test_hills():
    short, gentle = [route("n_pattee_side", "n_business_bldg", uphill_penalty=p).json()
                     for p in (0, 20)]
    assert short["path"] != gentle["path"]
    assert short["total_elevation_gain_m"] > gentle["total_elevation_gain_m"]


def test_invalid():
    assert route(end="n_old_main").status_code == 400
    assert route(start="missing").status_code == 404


def test_vehicles():
    vehicle = dict(Trip=dict(RouteId="1"), Vehicle=dict(Id="7"), StopId="A",
                   Timestamp=123, Position=dict(Latitude=40.8, Longitude=-77.86,
                                                Bearing=45, Speed=3))
    assert api.parse_vehicle_positions({"Entities": [{}, {"Vehicle": vehicle}]}, {"1": "Loop"}) == [
        dict(vehicle_id="7", route_id="1", route_name="Loop", lat=40.8, lon=-77.86,
             bearing=45, speed_mps=3, current_stop_id="A", updated_at=123)
    ]
