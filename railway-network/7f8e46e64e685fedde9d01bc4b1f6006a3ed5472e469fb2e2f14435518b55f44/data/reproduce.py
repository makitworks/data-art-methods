import hashlib
import json
import sys
from pathlib import Path
EDITION = json.loads(Path(__file__).with_name('edition.json').read_text())

import math
from dataclasses import dataclass
from itertools import pairwise
@dataclass(frozen=True)
class MapViewport:
    left: float
    top: float
    width: float
    height: float

    @property
    def right(self):
        return self.left + self.width

    @property
    def bottom(self):
        return self.top + self.height

    @property
    def extent(self):
        return self.left, self.right, self.bottom, self.top

    def pixel_size(self, dpi):
        return max(1, round(self.width / 25.4 * dpi)), max(1, round(self.height / 25.4 * dpi))

    @classmethod
    def from_bbox(cls, bbox):
        south, west, north, east = bbox
        if not all(math.isfinite(v) for v in bbox) or not (-90 < south < north < 90 and -180 <= west < east <= 180):
            raise ValueError("Invalid geographic viewport bbox")
        width = (east - west) * math.cos(math.radians((south + north) / 2))
        height = north - south
        scale = min(MAP_FRAME.width / width, MAP_FRAME.height / height)
        width, height = width * scale, height * scale
        return cls(MAP_FRAME.left + (MAP_FRAME.width - width) / 2,
                   MAP_FRAME.top + (MAP_FRAME.height - height) / 2, width, height)

    def clip_segment(self, a, b):
        x0, y0 = a
        dx, dy = b[0] - x0, b[1] - y0
        t0, t1 = 0.0, 1.0
        for p, q in ((-dx, x0 - self.left), (dx, self.right - x0),
                     (-dy, y0 - self.top), (dy, self.bottom - y0)):
            if p == 0:
                if q < 0:
                    return None
                continue
            ratio = q / p
            if p < 0:
                if ratio > t1:
                    return None
                t0 = max(t0, ratio)
            else:
                if ratio < t0:
                    return None
                t1 = min(t1, ratio)
        return [(x0 + t0 * dx, y0 + t0 * dy), (x0 + t1 * dx, y0 + t1 * dy)]
MAP_FRAME = MapViewport(left=31.0, top=53.0, width=358.0, height=443.0)

class Geometry:
    bbox = EDITION['parameters']['bbox']
    viewport = MapViewport.from_bbox(bbox)

    def network_geometry(self, payload):
        elements = payload["elements"]
        nodes = {item["id"]: item for item in elements if item.get("type") == "node"}
        ways = {item["id"]: item for item in elements if item.get("type") == "way"}
        relations = [item for item in elements if item.get("type") == "relation"]
        stations = [
            item for item in nodes.values()
            if item.get("tags", {}).get("railway") in {"station", "halt"}
        ]

        route_segments = {}
        route_members = []
        for relation in relations:
            routes = []
            for member in relation.get("members", []):
                if member.get("type") != "way" or member.get("role") in {"platform", "stop"}:
                    continue
                way_id = member["ref"]
                if way_id not in ways:
                    continue
                if way_id not in route_segments:
                    points = self.line_points(ways[way_id].get("nodes", []), nodes)
                    route_segments[way_id] = self.clipped_segments(points) if points else None
                routes.append((way_id, route_segments[way_id]))
            route_members.append(routes)
        coast_lines = []
        for way in ways.values():
            if way.get("tags", {}).get("natural") == "coastline":
                points = self.line_points(way.get("nodes", []), nodes)
                if points:
                    coast_lines.extend(self.clipped_segments(points))
        station_points = [self.project(item["lon"], item["lat"]) for item in stations]
        return relations, route_members, coast_lines, station_points

    def context_geometry(self, payload: dict) -> dict[str, object]:
        elements = payload["elements"]
        nodes = {item["id"]: item for item in elements if item.get("type") == "node"}
        roads: dict[str, list] = {
            key: [] for key in ("motorway", "trunk", "primary", "secondary")
        }
        rivers = []
        water_outlines = []
        water_polygons = []

        for way in (item for item in elements if item.get("type") == "way"):
            points = self.line_points(way.get("nodes", []), nodes)
            if not points:
                continue
            tags = way.get("tags", {})
            highway = tags.get("highway")
            if highway in roads:
                roads[highway].extend(self.clipped_segments(points))
            if tags.get("waterway") in {"river", "canal"}:
                rivers.extend(self.clipped_segments(points))
            if tags.get("natural") == "water":
                water_outlines.extend(self.clipped_segments(points))
                if len(points) >= 4 and points[0] == points[-1]:
                    water_polygons.append(points)

        return {
            "roads": roads,
            "rivers": rivers,
            "water_outlines": water_outlines,
            "water_polygons": water_polygons,
        }

    def project(self, lon: float, lat: float) -> tuple[float, float]:
        south, west, north, east = self.bbox
        x = self.viewport.left + (lon - west) / (east - west) * self.viewport.width
        y = self.viewport.top + (north - lat) / (north - south) * self.viewport.height
        return x, y

    def line_points(self, node_ids: list[int], nodes: dict[int, dict]):
        points = [nodes[node_id] for node_id in node_ids if node_id in nodes]
        if len(points) < 2:
            return None
        return [self.project(point["lon"], point["lat"]) for point in points]

    def clipped_segments(self, points):
        return [
            segment for a, b in pairwise(points)
            if (segment := self.viewport.clip_segment(a, b))
        ]

def railway(inputs):
    g = Geometry()
    _, routes, coast, stations = g.network_geometry(inputs[0])
    return [routes, coast, stations, g.context_geometry(inputs[1])]


def source_fingerprint(response, *, points_only):
    if response.get("remark") or not isinstance(response.get("elements"), list):
        raise ValueError("Incomplete Overpass response")
    elements = response["elements"]
    if points_only:
        by_id = {(row["type"], row["id"]): (row.get("lat"), row.get("lon"), row.get("center")) for row in elements}
        if len(by_id) != len(elements):
            raise ValueError("Duplicate OSM IDs")
        records = [[*key, *coords] for key, coords in sorted(by_id.items())]
    else:
        records = sorted(json.dumps(row, sort_keys=True, separators=(",", ":")) for row in elements)
    return hashlib.sha256(json.dumps(records, separators=(",", ":")).encode()).hexdigest()

points_only = False
if len(sys.argv) != len(EDITION["sources"]) + 1:
    raise SystemExit("Supply the Overpass JSON files in README order")
inputs = [json.loads(Path(path).read_bytes()) for path in sys.argv[1:]]
for data, source in zip(inputs, EDITION["sources"], strict=True):
    if source_fingerprint(data, points_only=points_only) != source["features_sha256"]:
        raise SystemExit("Source fingerprint differs from the recorded edition")
result = railway(inputs)
raw = json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
if hashlib.sha256(raw).hexdigest() != EDITION["data_sha256"]:
    raise SystemExit("Reproduced output differs from the production data")
sys.stdout.buffer.write(raw)
