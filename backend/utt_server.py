"""
UTT Viewer Backend
Run: uvicorn utt_server:app --port 8000

Place the frontend at ./static/index.html.
"""
from __future__ import annotations

from fastapi import FastAPI, HTTPException, Request, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, RedirectResponse
from pyproj import Transformer
import asyncio
import httpx
import math
import io
import json as _json
import os
import re
import struct
import tempfile
from pathlib import Path
from urllib.parse import urlparse

try:
    import ezdxf
    from ezdxf import bbox as _ezbbox
except Exception:
    ezdxf = None
    _ezbbox = None

APP_VERSION = "v11"
app = FastAPI(title="UTT Viewer API", version=APP_VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in os.getenv("UTT_ALLOWED_ORIGINS", "*").split(",") if o.strip()],
    allow_methods=["*"],
    allow_headers=["*"],
)

GRAPHDB_REPOSITORY = os.getenv("UTT_GRAPHDB_REPOSITORY", "UTT_V1")
_GRAPHDB_URL_OVERRIDE = os.getenv("UTT_GRAPHDB_URL", "").strip()
GRAPHDB_HOST = os.getenv("UTT_GRAPHDB_HOST", "localhost").strip() or "localhost"
GRAPHDB_PORT = os.getenv("UTT_GRAPHDB_PORT", "7200").strip() or "7200"
GRAPHDB_BASE_URL = os.getenv("UTT_GRAPHDB_BASE_URL", f"http://{GRAPHDB_HOST}:{GRAPHDB_PORT}").rstrip("/")
GRAPHDB_URL = (_GRAPHDB_URL_OVERRIDE or f"{GRAPHDB_BASE_URL}/repositories/{GRAPHDB_REPOSITORY}").rstrip("/")
GRAPHDB_USER = os.getenv("UTT_GRAPHDB_USER", "")
GRAPHDB_PASSWORD = os.getenv("UTT_GRAPHDB_PASSWORD", "")
GRAPHDB_BOOTSTRAP = os.getenv("UTT_BOOTSTRAP_GRAPHDB", "false").strip().lower() in {"1", "true", "yes", "on"}

def _graphdb_auth():
    return httpx.BasicAuth(GRAPHDB_USER, GRAPHDB_PASSWORD) if GRAPHDB_USER else None

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
UPLOAD_DIR = Path(os.getenv("UTT_UPLOAD_DIR", str(BASE_DIR / "uploads"))).resolve()
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
STATE_DIR = Path(os.getenv("UTT_STATE_DIR", str(BASE_DIR))).resolve()
STATE_DIR.mkdir(parents=True, exist_ok=True)
PENDING_DIR = STATE_DIR / "pending_rdf"
PENDING_DIR.mkdir(parents=True, exist_ok=True)
LOCAL_REGISTRY = STATE_DIR / "local_contributions.json"
BOOTSTRAP_DIR = BASE_DIR / "bootstrap"
BOOTSTRAP_ONTOLOGY = BOOTSTRAP_DIR / "ontology.ttl"
BOOTSTRAP_EXPORT = BOOTSTRAP_DIR / f"{GRAPHDB_REPOSITORY}.trig"


def _repository_config_ttl() -> str:
    return (
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
        "@prefix rep: <http://www.openrdf.org/config/repository#> .\n"
        "@prefix sr: <http://www.openrdf.org/config/repository/sail#> .\n"
        "@prefix sail: <http://www.openrdf.org/config/sail#> .\n"
        "@prefix owlim: <http://www.ontotext.com/trree/owlim#> .\n\n"
        "[] a rep:Repository ;\n"
        f'   rep:repositoryID "{GRAPHDB_REPOSITORY}" ;\n'
        '   rdfs:label "UTT knowledge graph" ;\n'
        "   rep:repositoryImpl [\n"
        '       rep:repositoryType "graphdb:SailRepository" ;\n'
        "       sr:sailImpl [\n"
        '           sail:sailType "graphdb:Sail" ;\n'
        '           owlim:ruleset "rdfsplus-optimized" ;\n'
        '           owlim:entity-index-size "10000000"\n'
        "       ]\n"
        "   ] .\n"
    )


async def _wait_for_graphdb(max_wait_seconds: int = 180) -> None:
    deadline = asyncio.get_running_loop().time() + max_wait_seconds
    last_error = None
    while asyncio.get_running_loop().time() < deadline:
        try:
            async with httpx.AsyncClient(timeout=5.0, auth=_graphdb_auth()) as client:
                r = await client.get(
                    f"{GRAPHDB_BASE_URL}/rest/repositories",
                    headers={"Accept": "application/json"},
                )
                if r.status_code == 200:
                    return
                last_error = f"HTTP {r.status_code}: {r.text[:200]}"
        except Exception as exc:
            last_error = str(exc)
        await asyncio.sleep(3)
    raise RuntimeError(
        f"GraphDB did not become ready at {GRAPHDB_BASE_URL}: {last_error}"
    )


async def _ensure_repository_exists() -> None:
    async with httpx.AsyncClient(timeout=30.0, auth=_graphdb_auth()) as client:
        r = await client.get(
            f"{GRAPHDB_BASE_URL}/rest/repositories",
            headers={"Accept": "application/json"},
        )
        r.raise_for_status()
        try:
            repos = r.json()
        except Exception:
            repos = []
        if any(
            str(item.get("id", "")) == GRAPHDB_REPOSITORY
            for item in repos
            if isinstance(item, dict)
        ):
            return

        config = _repository_config_ttl().encode("utf-8")
        files = {
            "config": (
                "utt-repository-config.ttl",
                config,
                "text/turtle",
            )
        }
        created = await client.post(
            f"{GRAPHDB_BASE_URL}/rest/repositories",
            files=files,
            headers={"Accept": "application/json"},
        )
        if created.status_code not in (200, 201, 204):
            raise RuntimeError(
                f"Could not create GraphDB repository {GRAPHDB_REPOSITORY}: "
                f"HTTP {created.status_code} {created.text[:500]}"
            )


async def _repository_size_explicit() -> int:
    async with httpx.AsyncClient(timeout=30.0, auth=_graphdb_auth()) as client:
        r = await client.get(f"{GRAPHDB_URL}/size")
        if r.status_code == 200:
            try:
                return int(r.text.strip())
            except Exception:
                pass
        q = "SELECT (COUNT(*) AS ?count) WHERE { ?s ?p ?o }"
        r = await client.get(
            GRAPHDB_URL,
            params={"query": q, "infer": "false"},
            headers={"Accept": "application/sparql-results+json"},
        )
        r.raise_for_status()
        return int(r.json()["results"]["bindings"][0]["count"]["value"])


async def _load_bootstrap_file(path: Path) -> None:
    if not path.exists() or path.stat().st_size == 0:
        return
    suffix = path.suffix.lower()
    content_type = {
        ".trig": "application/trig",
        ".ttl": "text/turtle",
        ".nt": "application/n-triples",
        ".nq": "application/n-quads",
        ".rdf": "application/rdf+xml",
        ".xml": "application/rdf+xml",
    }.get(suffix, "application/octet-stream")
    async with httpx.AsyncClient(timeout=180.0, auth=_graphdb_auth()) as client:
        r = await client.post(
            f"{GRAPHDB_URL}/statements",
            content=path.read_bytes(),
            headers={"Content-Type": content_type},
        )
        if r.status_code not in (200, 201, 204):
            raise RuntimeError(
                f"Could not load {path.name} into GraphDB: "
                f"HTTP {r.status_code} {r.text[:500]}"
            )


@app.on_event("startup")
async def _bootstrap_graphdb_on_startup():
    if not GRAPHDB_BOOTSTRAP:
        return
    await _wait_for_graphdb()
    await _ensure_repository_exists()
    size = await _repository_size_explicit()
    if size == 0:
        if BOOTSTRAP_EXPORT.exists() and BOOTSTRAP_EXPORT.stat().st_size > 0:
            await _load_bootstrap_file(BOOTSTRAP_EXPORT)
        elif BOOTSTRAP_ONTOLOGY.exists():
            await _load_bootstrap_file(BOOTSTRAP_ONTOLOGY)


_rd_to_wgs = Transformer.from_crs("EPSG:28992", "EPSG:4326", always_xy=True)
_num = r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?"
_coord_re = re.compile(rf"({_num})\s+({_num})(?:\s+({_num}))?")
_address_cache: dict[tuple[float, float], str] = {}


def _load_local_registry():
    if not LOCAL_REGISTRY.exists():
        return {}
    try:
        data = _json.loads(LOCAL_REGISTRY.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_local_registry(data):
    tmp = LOCAL_REGISTRY.with_suffix(".tmp")
    tmp.write_text(_json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(LOCAL_REGISTRY)


def _local_pmkl(obs_type):
    return {
        "gas": "#ffd750", "drinkwater": "#0000ff", "elektriciteit": "#ff0000",
        "laagspanning": "#ff0000", "middenspanning": "#ff0000",
        "telecom": "#00ff00", "glasvezelNetwerk": "#00ff00", "cai": "#00ff00",
        "riolering": "#ba38a8", "aansluitleiding": "#ba38a8",
        "openbareVerlichting": "#ff0000", "warmte": "#008080",
    }.get(obs_type, "#918a6f")


def _local_type_labels(obs_type):
    labels = {
        "gas": ("Gas", "Gas"), "drinkwater": ("Drinkwater", "Drinking water"),
        "elektriciteit": ("Elektriciteit", "Electricity"),
        "laagspanning": ("Laagspanning", "Low voltage"),
        "middenspanning": ("Middenspanning", "Medium voltage"),
        "telecom": ("Telecom", "Telecom"), "glasvezelNetwerk": ("Glasvezelnetwerk", "Fibre network"),
        "cai": ("CAI", "CAI / coax"), "riolering": ("Riolering", "Sewer"),
        "aansluitleiding": ("Aansluitleiding", "Connection pipe"),
        "openbareVerlichting": ("Openbare verlichting", "Public lighting"),
        "warmte": ("Warmte", "Heat"),
    }
    return labels.get(obs_type, (obs_type or "Onbekend", obs_type or "Unknown"))


def _local_summary(record):
    return record.get("summary", {})


def _local_detail(record):
    return record.get("detail", {})


async def sparql_query(query: str):
    try:
        async with httpx.AsyncClient(timeout=30.0, auth=_graphdb_auth()) as client:
            resp = await client.get(
                GRAPHDB_URL,
                params={"query": query},
                headers={"Accept": "application/sparql-results+json"},
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"GraphDB niet bereikbaar: {exc}") from exc

    if resp.status_code != 200:
        raise HTTPException(status_code=500, detail=f"GraphDB error: {resp.text}")
    return resp.json()


def val(row, key):
    return row.get(key, {}).get("value", "")


def safe_float(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_wkt_vertices(wkt: str):
    """Return all XY(Z) coordinates from WKT without inventing offsets."""
    if not wkt:
        return []
    out = []
    for x, y, z in _coord_re.findall(wkt):
        out.append((float(x), float(y), float(z) if z else None))
    return out


def polygon_centroid_xy(points):
    """Area centroid for a polygon ring; average fallback for degenerate geometries."""
    if not points:
        return None, None
    xy = [(p[0], p[1]) for p in points]
    if len(xy) > 1 and xy[0] == xy[-1]:
        xy = xy[:-1]
    if len(xy) < 3:
        return sum(x for x, _ in xy) / len(xy), sum(y for _, y in xy) / len(xy)

    # Translate to a local origin first. RD coordinates are large enough that the
    # standard shoelace centroid formula otherwise suffers avoidable cancellation.
    ox, oy = xy[0]
    local = [(x - ox, y - oy) for x, y in xy]
    twice_area = 0.0
    cx_num = 0.0
    cy_num = 0.0
    for i, (x0, y0) in enumerate(local):
        x1, y1 = local[(i + 1) % len(local)]
        cross = x0 * y1 - x1 * y0
        twice_area += cross
        cx_num += (x0 + x1) * cross
        cy_num += (y0 + y1) * cross
    if abs(twice_area) < 1e-12:
        return sum(x for x, _ in xy) / len(xy), sum(y for _, y in xy) / len(xy)
    return ox + cx_num / (3.0 * twice_area), oy + cy_num / (3.0 * twice_area)


def rd_to_wgs84(x, y):
    lon, lat = _rd_to_wgs.transform(x, y)
    return lat, lon


def _xy_to_location(x, y):
    try:
        x, y = float(x), float(y)
    except (TypeError, ValueError):
        return None
    # WGS84 lon/lat
    if 2.5 <= x <= 8.5 and 50.0 <= y <= 54.5:
        return {"lat": y, "lon": x, "source": "CAD WGS84"}
    # Dutch RD New
    if 0 <= x <= 300000 and 280000 <= y <= 650000:
        lat, lon = rd_to_wgs84(x, y)
        return {"lat": lat, "lon": lon, "source": "CAD RD New", "rd_x": x, "rd_y": y}
    return None


_CAD_LAYER_RULES = {
    "waterleiding": ("drinkwater", "Tekst-WA"),
    "leiding ldg": ("gas", "Tekst-LD-gas"),
    "laagspanningskabel": ("laagspanning", "Tekst-LS"),
    "middenspanningskabel": ("middenspanning", "Tekst-MS"),
    "rioolleiding": ("riolering", "Tekst-Riool"),
    "kabel gv": ("glasvezelNetwerk", "Tekst-GV"),
    "mb gv": ("glasvezelNetwerk", "Tekst-GV"),
    "kabel telecom": ("telecom", "Tekst-Telecom"),
    "mb telecom": ("telecom", "Tekst-Telecom"),
    "kabel cai": ("cai", "Tekst-Cai"),
    "mb cai": ("cai", "Tekst-Cai"),
    "ov kabel": ("openbareVerlichting", "Tekst-OV"),
}
_CAD_MATERIAL_ALIASES = {
    "pvc": "pvc", "pe": "pe", "hdpe": "hdpe", "beton": "beton",
    "gij": "gietijzer", "gietijzer": "gietijzer", "staal": "staal",
    "gres": "gres", "ac": "asbestcement", "asbestcement": "asbestcement",
    "koper": "koper", "aluminium": "aluminium", "gplk": "gplk",
    "coax": "coax", "pp": "pp",
}


def _dxf_entity_vertices(entity):
    typ = entity.dxftype()
    if typ == "POLYLINE":
        return [
            (float(v.dxf.location.x), float(v.dxf.location.y), float(v.dxf.location.z))
            for v in entity.vertices
        ]
    if typ == "LWPOLYLINE":
        elev = float(entity.dxf.elevation) if hasattr(entity.dxf, "elevation") else 0.0
        return [(float(x), float(y), elev) for x, y in entity.get_points("xy")]
    if typ == "LINE":
        return [
            (float(entity.dxf.start.x), float(entity.dxf.start.y), float(entity.dxf.start.z)),
            (float(entity.dxf.end.x), float(entity.dxf.end.y), float(entity.dxf.end.z)),
        ]
    return []


def _close_ring(points):
    if not points:
        return []
    if points[0][:2] == points[-1][:2]:
        return list(points)
    return list(points) + [points[0]]


def _cad_polygon_wkt(points):
    ring = _close_ring(points)
    if len(ring) < 4:
        return ""
    coords = ", ".join(f"{x:.3f} {y:.3f} {z:.3f}" for x, y, z in ring)
    return f"<http://www.opengis.net/def/crs/EPSG/0/7415> POLYGON Z (({coords}))"


def _cad_linestring_wkt(points):
    if len(points) < 2:
        return ""
    coords = ", ".join(f"{x:.3f} {y:.3f} {z:.3f}" for x, y, z in points)
    return f"<http://www.opengis.net/def/crs/EPSG/0/7415> LINESTRING Z ({coords})"


def _cad_dimensions(top):
    ring = list(top)
    if len(ring) > 1 and ring[0][:2] == ring[-1][:2]:
        ring = ring[:-1]
    if len(ring) < 3:
        return None, None
    edges = []
    for i, p in enumerate(ring):
        q = ring[(i + 1) % len(ring)]
        d = math.hypot(q[0] - p[0], q[1] - p[1])
        if d > 1e-4:
            edges.append(d)
    if not edges:
        return None, None
    return max(edges), min(edges)


def _parse_cad_utility_text(text):
    clean = str(text or "").strip().replace("Ø", "∅")
    clean = re.sub(r"^∅\s*", "", clean)
    tokens = clean.split()
    diameter = None
    material = ""
    type_desig = ""
    if tokens:
        if re.fullmatch(r"\d+(?:[.,]\d+)?", tokens[0]):
            diameter = float(tokens[0].replace(",", "."))
        elif tokens[0].lower() not in {"onbekend", "unknown"}:
            type_desig = tokens[0]
    for token in tokens[1:]:
        key = token.lower().strip(".,;")
        if key in _CAD_MATERIAL_ALIASES:
            material = _CAD_MATERIAL_ALIASES[key]
            break
    return diameter, material, type_desig


def _inspect_dxf_doc(doc, source_name="upload.dxf"):
    msp = doc.modelspace()
    top = []
    bottom = []
    texts = []
    notes = []
    utility_entities = []
    unknown_utility_layers = []

    for entity in msp:
        layer = str(entity.dxf.layer).strip()
        layer_key = layer.lower()
        vertices = _dxf_entity_vertices(entity)
        if layer_key == "proefsleuf" and vertices:
            top = vertices
        elif layer_key == "proefsleuf-bodem" and vertices:
            bottom = vertices
        elif layer_key in _CAD_LAYER_RULES and vertices:
            utility_entities.append((layer, vertices, _CAD_LAYER_RULES[layer_key]))
        elif vertices and layer_key == "onbekend":
            unknown_utility_layers.append(layer)

        if entity.dxftype() in {"TEXT", "MTEXT"}:
            txt = entity.dxf.text if entity.dxftype() == "TEXT" else entity.text
            ins = entity.dxf.insert
            rec = (layer, str(txt).strip(), (float(ins.x), float(ins.y), float(ins.z)))
            texts.append(rec)
            if layer_key == "opmerking" and str(txt).strip():
                notes.append(str(txt).strip())

    if not top:
        raise ValueError("DXF bevat geen laag 'Proefsleuf'; sleuflocatie kan niet betrouwbaar worden bepaald")

    rd_x, rd_y = polygon_centroid_xy(top)
    lat, lon = rd_to_wgs84(rd_x, rd_y)
    length, width = _cad_dimensions(top)

    top_ring = top[:-1] if len(top) > 1 and top[0][:2] == top[-1][:2] else top
    bottom_ring = bottom[:-1] if len(bottom) > 1 and bottom[0][:2] == bottom[-1][:2] else bottom
    surface = sum(p[2] for p in top_ring) / len(top_ring) if top_ring else None
    floor = sum(p[2] for p in bottom_ring) / len(bottom_ring) if bottom_ring else None
    depth = (surface - floor) if surface is not None and floor is not None else None

    label_candidate = next(
        (n for n in notes if re.match(r"^[A-Za-z]\d+_PS\w+", n, re.I)),
        Path(source_name).stem,
    )

    observations = []
    for index, (layer, vertices, (obs_type, text_layer)) in enumerate(utility_entities):
        mx = sum(p[0] for p in vertices) / len(vertices)
        my = sum(p[1] for p in vertices) / len(vertices)
        candidates = [
            (math.hypot(ins[0] - mx, ins[1] - my), txt)
            for text_layer_name, txt, ins in texts
            if text_layer_name.lower() == text_layer.lower()
        ]
        candidates.sort(key=lambda item: item[0])
        source_text = candidates[0][1] if candidates else ""
        diameter, material, type_desig = _parse_cad_utility_text(source_text)
        z_avg = sum(p[2] for p in vertices) / len(vertices)
        depth_cover = surface - z_avg if surface is not None else None
        observations.append({
            "cadIndex": index,
            "type": obs_type,
            "sourceLayer": layer,
            "sourceText": source_text,
            "diameter": diameter,
            "material": material,
            "typeDesig": type_desig,
            "depthNAP": round(z_avg, 3),
            "depthCover": round(depth_cover, 3) if depth_cover is not None else None,
            "vertices": [{"x": x, "y": y, "z": z} for x, y, z in vertices],
            "wkt": _cad_linestring_wkt(vertices),
        })

    return {
        "sourceFile": Path(source_name).name,
        "labelCandidate": label_candidate,
        "lat": lat,
        "lon": lon,
        "rd_x": rd_x,
        "rd_y": rd_y,
        "length": round(length, 3) if length is not None else None,
        "width": round(width, 3) if width is not None else None,
        "maaiveld": round(surface, 3) if surface is not None else None,
        "bodem": round(floor, 3) if floor is not None else None,
        "depth": round(depth, 3) if depth is not None else None,
        "trenchWkt": _cad_polygon_wkt(top),
        "bottomWkt": _cad_polygon_wkt(bottom),
        "polygon": [[rd_to_wgs84(x, y)[0], rd_to_wgs84(x, y)[1]] for x, y, _z in _close_ring(top)],
        "observations": observations,
        "notes": notes,
        "unknownUtilityLayers": sorted(set(unknown_utility_layers)),
    }


def _inspect_dxf_path(path: Path):
    if path.suffix.lower() != ".dxf" or ezdxf is None:
        return None
    try:
        return _inspect_dxf_doc(ezdxf.readfile(path), path.name)
    except Exception:
        return None


def _infer_dxf_location(path: Path):
    inspection = _inspect_dxf_path(path)
    if not inspection:
        return None
    return {
        "lat": inspection["lat"],
        "lon": inspection["lon"],
        "source": "CAD RD New · Proefsleuf",
        "rd_x": inspection["rd_x"],
        "rd_y": inspection["rd_y"],
    }


def _xy_to_location(x, y, source):
    try:
        x, y = float(x), float(y)
    except (TypeError, ValueError):
        return None
    # Direct WGS84 lon/lat.
    if 2.5 <= x <= 8.5 and 50.0 <= y <= 54.5:
        return {"lat": y, "lon": x, "source": source + " · WGS84"}
    # Dutch RD New coordinates.
    if 0 <= x <= 300000 and 280000 <= y <= 650000:
        lat, lon = rd_to_wgs84(x, y)
        return {"lat": lat, "lon": lon, "source": source + " · RD New", "rd_x": x, "rd_y": y}
    return None


def _infer_ascii_cloud_location(path: Path):
    """Infer a Dutch georeference from common ASCII point-cloud formats without loading the cloud in memory."""
    suffix = path.suffix.lower()
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            x_idx, y_idx = 0, 1
            data_started = suffix not in {".ply", ".pcd"}
            if suffix == ".ply":
                props = []
                is_ascii = False
                for _ in range(300):
                    line = fh.readline()
                    if not line:
                        return None
                    low = line.strip().lower()
                    if low.startswith("format "):
                        is_ascii = "ascii" in low
                    elif low.startswith("property "):
                        parts = low.split()
                        if len(parts) >= 3:
                            props.append(parts[-1])
                    elif low == "end_header":
                        break
                if not is_ascii:
                    return None
                if "x" in props and "y" in props:
                    x_idx, y_idx = props.index("x"), props.index("y")
                data_started = True
            elif suffix == ".pcd":
                fields = []
                ascii_data = False
                for _ in range(300):
                    line = fh.readline()
                    if not line:
                        return None
                    low = line.strip().lower()
                    if low.startswith("fields "):
                        fields = low.split()[1:]
                    elif low.startswith("data "):
                        ascii_data = "ascii" in low
                        break
                if not ascii_data:
                    return None
                if "x" in fields and "y" in fields:
                    x_idx, y_idx = fields.index("x"), fields.index("y")
                data_started = True
            if not data_started:
                return None

            # One valid georeferenced point is enough to identify the dataset location.
            checked = 0
            for line in fh:
                if checked > 20000:
                    break
                line = line.strip()
                if not line or line.startswith(("#", "//")):
                    continue
                vals = re.split(r"[\s,;]+", line)
                if len(vals) <= max(x_idx, y_idx):
                    continue
                try:
                    x, y = float(vals[x_idx]), float(vals[y_idx])
                except ValueError:
                    continue
                checked += 1
                loc = _xy_to_location(x, y, "Puntenwolk")
                if loc:
                    return loc
    except OSError:
        return None
    return None


def _infer_las_location(path: Path):
    """Read LAS bounding-box coordinates from the header; no point-cloud library required."""
    try:
        with path.open("rb") as fh:
            header = fh.read(227)
        if len(header) < 227 or header[:4] != b"LASF":
            return None
        max_x, min_x = struct.unpack_from("<dd", header, 179)
        max_y, min_y = struct.unpack_from("<dd", header, 195)
        return _xy_to_location((min_x + max_x) / 2.0, (min_y + max_y) / 2.0, "LAS puntenwolk")
    except (OSError, struct.error):
        return None


def _infer_pointcloud_location(path: Path):
    suffix = path.suffix.lower()
    if suffix in {".xyz", ".txt", ".asc", ".pts", ".ply", ".pcd"}:
        return _infer_ascii_cloud_location(path)
    if suffix == ".las":
        return _infer_las_location(path)
    return None


def _infer_location_from_uploaded_files(files):
    for fname in files:
        path = UPLOAD_DIR / fname
        loc = _infer_dxf_location(path)
        if loc:
            return loc
        loc = _infer_pointcloud_location(path)
        if loc:
            return loc
    return None


def _first_dxf_inspection(files):
    for fname in files:
        p = UPLOAD_DIR / fname
        if p.suffix.lower() == ".dxf":
            inspection = _inspect_dxf_path(p)
            if inspection:
                return inspection
    return None

def wkt_to_latlngs(wkt: str):
    latlngs = []
    for x, y, _z in parse_wkt_vertices(wkt):
        lat, lon = rd_to_wgs84(x, y)
        latlngs.append([lat, lon])
    return latlngs


async def reverse_geocode(lat, lon):
    # Rounded key prevents repeated PDOK calls for coincident/near-identical trenches.
    key = (round(lat, 6), round(lon, 6))
    if key in _address_cache:
        return _address_cache[key]
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.get(
                "https://api.pdok.nl/bzk/locatieserver/search/v3_1/reverse",
                params={"lat": lat, "lon": lon, "rows": 1, "type": "adres"},
            )
            if resp.status_code == 200:
                data = resp.json()
                docs = data.get("response", {}).get("docs", [])
                if docs:
                    address = docs[0].get("weergavenaam", "")
                    _address_cache[key] = address
                    return address
    except httpx.HTTPError:
        pass
    _address_cache[key] = ""
    return ""


@app.get("/api/health")
async def api_health():
    return {"ok": True, "version": APP_VERSION}


@app.get("/api/version")
async def api_version():
    index_path = STATIC_DIR / "index.html"
    return {
        "version": APP_VERSION,
        "graphdb": GRAPHDB_URL,
        "backendFile": str(Path(__file__).resolve()),
        "frontendFile": str(index_path.resolve()) if index_path.exists() else None,
    }

@app.get("/api/diagnostics")
async def api_diagnostics():
    index_path = STATIC_DIR / "index.html"
    return {
        "version": APP_VERSION,
        "backendFile": str(Path(__file__).resolve()),
        "frontendFile": str(index_path.resolve()) if index_path.exists() else None,
        "frontendExists": index_path.exists(),
        "graphdb": GRAPHDB_URL,
    }


@app.get("/api/graphdb-status")
async def graphdb_status():
    query = """
    PREFIX utt: <https://w3id.org/utt/def/>
    SELECT (COUNT(?t) AS ?count) WHERE { ?t a utt:Proefsleuf }
    """
    try:
        result = await sparql_query(query)
        rows = result.get("results", {}).get("bindings", [])
        count = rows[0].get("count", {}).get("value", "0") if rows else "0"
        return {"ok": True, "repository": GRAPHDB_URL.rsplit("/", 1)[-1], "trenchCount": count}
    except HTTPException as exc:
        raise HTTPException(status_code=503, detail=str(exc.detail)) from exc


@app.get("/api/trenches")
async def get_trenches():
    core_query = """
    PREFIX utt: <https://w3id.org/utt/def/>
    PREFIX geo: <http://www.opengis.net/ont/geosparql#>
    PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
    PREFIX skos: <http://www.w3.org/2004/02/skos/core#>

    SELECT ?trench ?label ?maaiveld ?bodem ?wkt ?length ?width ?depth ?purposeNl ?purposeEn
    WHERE {
      ?trench a utt:Proefsleuf ;
              rdfs:label ?label ;
              utt:sleufGeometrie/geo:asWKT ?wkt .
      OPTIONAL { ?trench utt:maaiveldElevatieNAP ?maaiveld }
      OPTIONAL { ?trench utt:bodemElevatieNAP ?bodem }
      OPTIONAL { ?trench utt:sleufLengte ?length }
      OPTIONAL { ?trench utt:sleufBreedte ?width }
      OPTIONAL { ?trench utt:sleufDiepte ?depth }
      OPTIONAL {
        ?trench utt:doelVanSleuf ?doel .
        OPTIONAL { ?doel skos:prefLabel ?purposeNl . FILTER(lang(?purposeNl)="nl") }
        OPTIONAL { ?doel skos:prefLabel ?purposeEn . FILTER(lang(?purposeEn)="en") }
      }
    }
    """
    theme_query = """
    PREFIX utt: <https://w3id.org/utt/def/>
    PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
    SELECT ?trench ?themaNl ?themaEn WHERE {
      ?obs utt:waargenomenIn ?trench ; utt:waargenomenType ?typeIRI .
      OPTIONAL { ?typeIRI skos:prefLabel ?themaNl . FILTER(lang(?themaNl)="nl") }
      OPTIONAL { ?typeIRI skos:prefLabel ?themaEn . FILTER(lang(?themaEn)="en") }
    }
    """
    result, theme_result = await asyncio.gather(sparql_query(core_query), sparql_query(theme_query))

    theme_map: dict[str, dict[str, list[str]]] = {}
    for row in theme_result.get("results", {}).get("bindings", []):
        iri = val(row, "trench")
        bucket = theme_map.setdefault(iri, {"nl": [], "en": []})
        nl, en = val(row, "themaNl"), val(row, "themaEn")
        if nl and nl not in bucket["nl"]:
            bucket["nl"].append(nl)
        if en and en not in bucket["en"]:
            bucket["en"].append(en)

    base_rows = []
    seen = set()
    for row in result.get("results", {}).get("bindings", []):
        iri = val(row, "trench")
        if not iri or iri in seen:
            continue
        seen.add(iri)
        wkt = val(row, "wkt")
        vertices = parse_wkt_vertices(wkt)
        rd_x, rd_y = polygon_centroid_xy(vertices)
        if rd_x is None:
            continue
        lat, lon = rd_to_wgs84(rd_x, rd_y)
        maaiveld = safe_float(val(row, "maaiveld"))
        bodem = safe_float(val(row, "bodem"))
        depth = safe_float(val(row, "depth"))
        if depth is None and maaiveld is not None and bodem is not None:
            depth = round(maaiveld - bodem, 2)
        themes = theme_map.get(iri, {"nl": [], "en": []})
        base_rows.append((row, iri, wkt, rd_x, rd_y, lat, lon, maaiveld, bodem, depth, themes))

    addresses = await asyncio.gather(
        *(reverse_geocode(item[5], item[6]) for item in base_rows),
        return_exceptions=True,
    )

    trenches = []
    for item, address in zip(base_rows, addresses):
        row, iri, wkt, rd_x, rd_y, lat, lon, maaiveld, bodem, depth, themes = item
        if isinstance(address, Exception):
            address = ""
        trenches.append({
            "iri": iri,
            "label": val(row, "label"),
            "lat": lat,
            "lon": lon,
            "rd_x": rd_x,
            "rd_y": rd_y,
            "maaiveld": maaiveld,
            "bodem": bodem,
            "length": val(row, "length"),
            "width": val(row, "width"),
            "depth": depth,
            "purposeNl": val(row, "purposeNl"),
            "purposeEn": val(row, "purposeEn"),
            "themes": themes["nl"],
            "themesNl": themes["nl"],
            "themesEn": themes["en"],
            "address": address,
            "wkt": wkt,
            "polygon": wkt_to_latlngs(wkt),
        })
    return trenches


@app.get("/api/trench/{trench_id}")
async def get_trench_detail(trench_id: str):
    iri = f"https://w3id.org/utt/data/{trench_id}"

    q_obs = f"""
    PREFIX utt: <https://w3id.org/utt/def/>
    PREFIX geo: <http://www.opengis.net/ont/geosparql#>
    PREFIX skos: <http://www.w3.org/2004/02/skos/core#>

    SELECT ?obs ?typeNl ?typeEn ?typePmkl ?statusNl ?statusEn
           ?diameter ?materialNl ?materialEn ?depthNAP ?depthCover
           ?depthRefNl ?depthRefEn ?supplierCode ?typeDesig ?obsWkt
    WHERE {{
      ?obs utt:waargenomenIn <{iri}> ; utt:waargenomenType ?typeIRI .
      OPTIONAL {{ ?typeIRI skos:prefLabel ?typeNl . FILTER(lang(?typeNl)="nl") }}
      OPTIONAL {{ ?typeIRI skos:prefLabel ?typeEn . FILTER(lang(?typeEn)="en") }}
      OPTIONAL {{ ?typeIRI utt:pmklKleur ?typePmkl }}
      OPTIONAL {{
        ?obs utt:heeftStatus ?sIRI .
        OPTIONAL {{ ?sIRI skos:prefLabel ?statusNl . FILTER(lang(?statusNl)="nl") }}
        OPTIONAL {{ ?sIRI skos:prefLabel ?statusEn . FILTER(lang(?statusEn)="en") }}
      }}
      OPTIONAL {{ ?obs utt:leverancierCode ?supplierCode }}
      OPTIONAL {{
        ?obs utt:heeftKenmerken ?k .
        OPTIONAL {{ ?k utt:waargenomenDiameter ?diameter }}
        OPTIONAL {{ ?k utt:waargenomenMateriaal ?matIRI .
                    OPTIONAL {{ ?matIRI skos:prefLabel ?materialNl . FILTER(lang(?materialNl)="nl") }}
                    OPTIONAL {{ ?matIRI skos:prefLabel ?materialEn . FILTER(lang(?materialEn)="en") }} }}
        OPTIONAL {{ ?k utt:typeAanduiding ?typeDesig }}
      }}
      OPTIONAL {{
        ?obs utt:heeftPositie ?pos .
        OPTIONAL {{ ?pos utt:diepteNAP ?depthNAP }}
        OPTIONAL {{ ?pos utt:diepteTovMaaiveld ?depthCover }}
        OPTIONAL {{ ?pos utt:diepteAangrijpingspunt ?refIRI .
                    OPTIONAL {{ ?refIRI skos:prefLabel ?depthRefNl . FILTER(lang(?depthRefNl)="nl") }}
                    OPTIONAL {{ ?refIRI skos:prefLabel ?depthRefEn . FILTER(lang(?depthRefEn)="en") }} }}
        OPTIONAL {{ ?pos utt:positieGeometrie/geo:asWKT ?obsWkt }}
      }}
    }}
    ORDER BY ?obs
    """
    r_obs = await sparql_query(q_obs)
    observations = []
    for row in r_obs.get("results", {}).get("bindings", []):
        obs = {
            "iri": val(row, "obs"),
            "typeNl": val(row, "typeNl"),
            "typeEn": val(row, "typeEn"),
            "pmklColour": val(row, "typePmkl") or "#888",
            "statusNl": val(row, "statusNl"),
            "statusEn": val(row, "statusEn"),
            "diameter": val(row, "diameter"),
            "materialNl": val(row, "materialNl"),
            "materialEn": val(row, "materialEn"),
            # Backwards compatible Dutch field.
            "material": val(row, "materialNl"),
            "depthNAP": val(row, "depthNAP"),
            "depthCover": val(row, "depthCover"),
            "depthRefNl": val(row, "depthRefNl"),
            "depthRefEn": val(row, "depthRefEn"),
            "supplierCode": val(row, "supplierCode"),
            "typeDesig": val(row, "typeDesig"),
        }
        wkt = val(row, "obsWkt")
        if wkt:
            pts = parse_wkt_vertices(wkt)
            obs["vertices"] = [
                {"x": x, "y": y, "z": z if z is not None else 0.0}
                for x, y, z in pts
            ]
            obs["verticesWgs84"] = [
                {"lat": rd_to_wgs84(x, y)[0], "lon": rd_to_wgs84(x, y)[1], "z": z if z is not None else 0.0}
                for x, y, z in pts
            ]
        observations.append(obs)

    q_prov = f"""
    PREFIX utt: <https://w3id.org/utt/def/>
    PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
    SELECT ?landmeter ?aannemer ?methodeNl ?methodeEn ?datum
    WHERE {{
      <{iri}> utt:geverifieerdDoor ?va .
      OPTIONAL {{ ?va utt:uitgevoerdDoor/utt:actorNaam ?landmeter }}
      OPTIONAL {{ ?va utt:opdrachtVan/utt:actorNaam ?aannemer }}
      OPTIONAL {{
        ?va utt:gebruiktMethode ?mIRI .
        OPTIONAL {{ ?mIRI skos:prefLabel ?methodeNl . FILTER(lang(?methodeNl)="nl") }}
        OPTIONAL {{ ?mIRI skos:prefLabel ?methodeEn . FILTER(lang(?methodeEn)="en") }}
      }}
      OPTIONAL {{ ?va utt:verificatieDatum ?datum }}
    }}
    """
    r_prov = await sparql_query(q_prov)
    prov = {}
    if r_prov.get("results", {}).get("bindings"):
        row = r_prov["results"]["bindings"][0]
        prov = {
            "landmeter": val(row, "landmeter"),
            "aannemer": val(row, "aannemer"),
            "methodeNl": val(row, "methodeNl"),
            "methodeEn": val(row, "methodeEn"),
            "datum": val(row, "datum"),
        }

    q_sup = f"""
    PREFIX utt: <https://w3id.org/utt/def/>
    PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
    PREFIX dcterms: <http://purl.org/dc/terms/>
    SELECT ?ref ?formatNl ?formatEn ?lodNl ?lodEn
    WHERE {{
      <{iri}> utt:heeftOndersteunendeData ?sd .
      ?sd utt:bestandsReferentie ?ref .
      OPTIONAL {{
        ?sd dcterms:format ?fIRI .
        OPTIONAL {{ ?fIRI skos:prefLabel ?formatNl . FILTER(lang(?formatNl)="nl") }}
        OPTIONAL {{ ?fIRI skos:prefLabel ?formatEn . FILTER(lang(?formatEn)="en") }}
      }}
      OPTIONAL {{
        ?sd utt:detailNiveau ?lIRI .
        OPTIONAL {{ ?lIRI skos:prefLabel ?lodNl . FILTER(lang(?lodNl)="nl") }}
        OPTIONAL {{ ?lIRI skos:prefLabel ?lodEn . FILTER(lang(?lodEn)="en") }}
      }}
    }}
    """
    r_sup = await sparql_query(q_sup)
    supporting = [
        {
            "ref": val(r, "ref"),
            "formatNl": val(r, "formatNl"),
            "formatEn": val(r, "formatEn"),
            "lodNl": val(r, "lodNl"),
            "lodEn": val(r, "lodEn"),
        }
        for r in r_sup.get("results", {}).get("bindings", [])
    ]

    q_geom = f"""
    PREFIX utt: <https://w3id.org/utt/def/>
    PREFIX geo: <http://www.opengis.net/ont/geosparql#>
    SELECT ?sleufWkt ?bodemWkt
    WHERE {{
      <{iri}> utt:sleufGeometrie/geo:asWKT ?sleufWkt .
      OPTIONAL {{ <{iri}> utt:bodemGeometrie/geo:asWKT ?bodemWkt }}
    }}
    """
    r_geom = await sparql_query(q_geom)
    geom = {}
    if r_geom.get("results", {}).get("bindings"):
        row = r_geom["results"]["bindings"][0]
        geom = {"sleufWkt": val(row, "sleufWkt"), "bodemWkt": val(row, "bodemWkt")}

    return {
        "trenchIri": iri,
        "observations": observations,
        "provenance": prov,
        "supporting": supporting,
        "geometry": geom,
    }



import datetime as _dt

_wgs_to_rd = Transformer.from_crs("EPSG:4326", "EPSG:28992", always_xy=True)

_DOEL = {
    "klicVerificatie":"https://w3id.org/utt/voc/klicVerificatie",
    "nieuweAanleg":"https://w3id.org/utt/voc/nieuweAanleg",
    "onderhoud":"https://w3id.org/utt/voc/onderhoud",
    "ontwerpOnderzoek":"https://w3id.org/utt/voc/ontwerpOnderzoek",
    "verplaatsing":"https://w3id.org/utt/voc/verplaatsing",
}
_TYPE = {
    "riolering":"https://w3id.org/utt/voc/riolering","drinkwater":"https://w3id.org/utt/voc/drinkwater",
    "gas":"https://w3id.org/utt/voc/gas","elektriciteit":"https://w3id.org/utt/voc/elektriciteit",
    "laagspanning":"https://w3id.org/utt/voc/laagspanning","middenspanning":"https://w3id.org/utt/voc/middenspanning",
    "telecom":"https://w3id.org/utt/voc/telecom","glasvezelNetwerk":"https://w3id.org/utt/voc/glasvezelNetwerk",
    "cai":"https://w3id.org/utt/voc/cai","warmte":"https://w3id.org/utt/voc/warmte",
    "openbareVerlichting":"https://w3id.org/utt/voc/openbareVerlichting",
    "aansluitleiding":"https://w3id.org/utt/voc/aansluitleiding","drainage":"https://w3id.org/utt/voc/drainage",
}
_MAT = {
    "pvc":"https://w3id.org/utt/voc/pvc","pe":"https://w3id.org/utt/voc/pe",
    "hdpe":"https://w3id.org/utt/voc/hdpe","beton":"https://w3id.org/utt/voc/beton",
    "gietijzer":"https://w3id.org/utt/voc/gietijzer","staal":"https://w3id.org/utt/voc/staal",
    "gres":"https://w3id.org/utt/voc/gres","asbestcement":"https://w3id.org/utt/voc/asbestcement",
    "koper":"https://w3id.org/utt/voc/koper","aluminium":"https://w3id.org/utt/voc/aluminium",
    "glasvezel":"https://w3id.org/utt/voc/glasvezel","gplk":"https://w3id.org/utt/voc/gplk",
    "coax":"https://w3id.org/utt/voc/coax","pp":"https://w3id.org/utt/voc/pp",
    "gelineerd":"https://w3id.org/utt/voc/gelineerd",
}
_REF = {
    "bovenkant":"https://w3id.org/utt/voc/bovenkant","hart":"https://w3id.org/utt/voc/hart",
    "onderkant":"https://w3id.org/utt/voc/onderkant","bob":"https://w3id.org/utt/voc/bob",
}
_METHOD = {
    "gnssRtk":"https://w3id.org/utt/voc/gnssRtk","totaalstation":"https://w3id.org/utt/voc/totaalstation",
    "lidar":"https://w3id.org/utt/voc/lidar","handmatig":"https://w3id.org/utt/voc/handmatig",
    "fotogrammetrie":"https://w3id.org/utt/voc/fotogrammetrie","gecombineerd":"https://w3id.org/utt/voc/gecombineerd",
}


@app.post("/api/inspect-dxf")
async def inspect_dxf_upload(request: Request, filename: str = Query("upload.dxf", max_length=255)):
    if ezdxf is None:
        raise HTTPException(status_code=503, detail="ezdxf is niet geïnstalleerd")
    raw = await request.body()
    if not raw:
        raise HTTPException(status_code=400, detail="Leeg DXF-bestand")
    if len(raw) > 30 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="DXF is te groot voor vooranalyse")
    tmp_path = None
    try:
        # ezdxf.read(StringIO(...)) loses entities for these survey DXFs; readfile()
        # preserves the actual layer/entity structure, so inspect the raw upload via a temp file.
        with tempfile.NamedTemporaryFile(dir=UPLOAD_DIR, suffix=".dxf", delete=False) as tmp:
            tmp.write(raw)
            tmp_path = Path(tmp.name)
        doc = ezdxf.readfile(tmp_path)
        return _inspect_dxf_doc(doc, Path(filename).name)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"DXF kon niet worden gelezen: {exc}") from exc
    finally:
        if tmp_path:
            tmp_path.unlink(missing_ok=True)


@app.post("/api/upload-trench")
async def upload_trench_metadata(request: Request):
    """Store a field/office contribution as UTT RDF and link its uploaded source files."""
    body = await request.json()

    required = {
        "datum": "Datum",
        "doel": "Doel",
        "methode": "Meetmethode",
        "contributor": "Bijdrager / organisatie",
    }
    missing = [label for key, label in required.items() if body.get(key) in (None, "")]
    files = [Path(str(f)).name for f in body.get("files", []) if str(f).strip()]
    if not files:
        missing.append("Bronbestand")
    if missing:
        raise HTTPException(status_code=422, detail="Verplichte velden ontbreken: " + ", ".join(missing))

    lat_raw, lon_raw = body.get("lat"), body.get("lon")
    lat = lon = None
    location_source = "form"
    if lat_raw not in (None, "") or lon_raw not in (None, ""):
        if lat_raw in (None, "") or lon_raw in (None, ""):
            raise HTTPException(status_code=422, detail="Latitude en longitude moeten samen worden opgegeven")
        try:
            lat, lon = float(lat_raw), float(lon_raw)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="Ongeldige latitude/longitude")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise HTTPException(status_code=422, detail="Latitude/longitude buiten geldig bereik")

    if body.get("doel") not in _DOEL:
        raise HTTPException(status_code=422, detail="Onbekend doel")
    if body.get("methode") not in _METHOD:
        raise HTTPException(status_code=422, detail="Onbekende meetmethode")

    # Every file in the metadata must already have been uploaded successfully.
    absent = [f for f in files if not (UPLOAD_DIR / f).is_file()]
    if absent:
        raise HTTPException(status_code=422, detail="Bestand niet gevonden op server: " + ", ".join(absent))

    cad_inspection = _first_dxf_inspection(files)

    if cad_inspection:
        lat = float(cad_inspection["lat"])
        lon = float(cad_inspection["lon"])
        location_source = "DXF · RD New · Proefsleuf"
    elif lat is None or lon is None:
        inferred = _infer_location_from_uploaded_files(files)
        if not inferred:
            raise HTTPException(status_code=422, detail="Geen bruikbare georeferentie in het bronbestand gevonden. Kies de sleuflocatie op de kaart.")
        lat, lon = inferred["lat"], inferred["lon"]
        location_source = inferred["source"]

    requested_label = str(body.get("label") or "").strip()
    if requested_label:
        label = requested_label[:120]
    else:
        # Fallback only: the frontend normally supplies the editable filename stem.
        # Remove the server collision timestamp when possible.
        fallback_stem = Path(files[0]).stem
        fallback_stem = re.sub(r"_\d{20}$", "", fallback_stem)
        label = fallback_stem[:120] or "upload"
    contributor = str(body["contributor"]).strip()[:180]
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", label).strip("_") or "upload"
    trench_id = slug
    iri = f"https://w3id.org/utt/data/{trench_id}"
    exists_q = f"PREFIX utt: <https://w3id.org/utt/def/>\nASK {{ <{iri}> a utt:Proefsleuf }}"
    exists_result = await sparql_query(exists_q)
    if exists_result.get("boolean"):
        raise HTTPException(status_code=409, detail=f"{label} bestaat al in GraphDB. Verwijder of hernoem die proefsleuf voordat je opnieuw uploadt.")
    rd_x, rd_y = _wgs_to_rd.transform(lon, lat)

    U = "https://w3id.org/utt/def/"
    XSD = "http://www.w3.org/2001/XMLSchema#"
    GEO = "http://www.opengis.net/ont/geosparql#"
    RDFS = "http://www.w3.org/2000/01/rdf-schema#"
    DCT = "http://purl.org/dc/terms/"

    def lit(value):
        # JSON string escaping is valid for the string escapes used in SPARQL literals.
        return _json.dumps(str(value), ensure_ascii=False)

    triples = []
    a = triples.append
    a(f'<{iri}> a <{U}Proefsleuf> .')
    a(f'<{iri}> <{RDFS}label> {lit(label)} .')
    a(f'<{iri}> <{U}doelVanSleuf> <{_DOEL[body["doel"]]}> .')
    a(f'<{iri}> <{DCT}creator> {lit(contributor)} .')

    # Dimensions: contributor values take precedence; otherwise use values measured in the DXF.
    cad_field_map = {"lengte": "length", "breedte": "width", "diepte": "depth"}
    for prop, field in (("sleufLengte", "lengte"), ("sleufBreedte", "breedte"), ("sleufDiepte", "diepte")):
        v = body.get(field)
        if v in (None, "") and cad_inspection:
            v = cad_inspection.get(cad_field_map[field])
        if v not in (None, ""):
            try:
                fv = float(v)
                if fv < 0:
                    raise ValueError
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail=f"Ongeldige waarde voor {field}")
            a(f'<{iri}> <{U}{prop}> "{fv}"^^<{XSD}decimal> .')

    # Real NAP elevations are stored when the CAD contains them. They are never invented from relative depth.
    if cad_inspection and cad_inspection.get("maaiveld") is not None:
        a(f'<{iri}> <{U}maaiveldElevatieNAP> "{float(cad_inspection["maaiveld"])}"^^<{XSD}decimal> .')
    if cad_inspection and cad_inspection.get("bodem") is not None:
        a(f'<{iri}> <{U}bodemElevatieNAP> "{float(cad_inspection["bodem"])}"^^<{XSD}decimal> .')

    # Use the real Proefsleuf polygon from DXF when present; otherwise keep a georeferenced point.
    gm = f"{iri}_sleufGeom"
    a(f'<{gm}> a <{GEO}Geometry> .')
    a(f'<{gm}> <{U}coordinaatstelsel> <https://w3id.org/utt/voc/rdNewNap> .')
    if cad_inspection and cad_inspection.get("trenchWkt"):
        wkt = cad_inspection["trenchWkt"]
    else:
        wkt = f"<http://www.opengis.net/def/crs/EPSG/0/28992> POINT ({rd_x:.3f} {rd_y:.3f})"
    a(f'<{gm}> <{GEO}asWKT> {lit(wkt)}^^<{GEO}wktLiteral> .')
    a(f'<{iri}> <{U}sleufGeometrie> <{gm}> .')

    if cad_inspection and cad_inspection.get("bottomWkt"):
        bg = f"{iri}_bodemGeom"
        a(f'<{bg}> a <{GEO}Geometry> .')
        a(f'<{bg}> <{U}coordinaatstelsel> <https://w3id.org/utt/voc/rdNewNap> .')
        a(f'<{bg}> <{GEO}asWKT> {lit(cad_inspection["bottomWkt"])}^^<{GEO}wktLiteral> .')
        a(f'<{iri}> <{U}bodemGeometrie> <{bg}> .')

    if cad_inspection:
        for note in cad_inspection.get("notes", []):
            if note:
                a(f'<{iri}> <{RDFS}comment> {lit(note)} .')

    # Verification/provenance activity.
    va = f"{iri}_verificatie"
    a(f'<{va}> a <{U}VerificatieActiviteit> .')
    datum = str(body["datum"])
    try:
        _dt.date.fromisoformat(datum)
    except ValueError:
        raise HTTPException(status_code=422, detail="Datum moet YYYY-MM-DD zijn")
    a(f'<{va}> <{U}verificatieDatum> "{datum}T00:00:00"^^<{XSD}dateTime> .')
    a(f'<{va}> <{U}gebruiktMethode> <{_METHOD[body["methode"]]}> .')
    a(f'<{va}> <{DCT}creator> {lit(contributor)} .')
    a(f'<{iri}> <{U}geverifieerdDoor> <{va}> .')

    lm = str(body.get("landmeter", "")).strip()
    if lm:
        li = f"{iri}_landmeter"
        a(f'<{li}> a <{U}Landmeter> .')
        a(f'<{li}> <{U}actorNaam> {lit(lm)}^^<{XSD}string> .')
        a(f'<{va}> <{U}uitgevoerdDoor> <{li}> .')
    an = str(body.get("aannemer", "")).strip()
    if an:
        ai = f"{iri}_aannemer"
        a(f'<{ai}> a <{U}Aannemer> .')
        a(f'<{ai}> <{U}actorNaam> {lit(an)}^^<{XSD}string> .')
        a(f'<{va}> <{U}opdrachtVan> <{ai}> .')

    # Source files remain supporting evidence; no utility semantics are invented from filenames.
    for idx, fname in enumerate(files, 1):
        sd = f"{iri}_sd_{idx:02d}"
        a(f'<{sd}> a <{U}OndersteunendeData> .')
        a(f'<{sd}> <{U}bestandsReferentie> {lit(fname)}^^<{XSD}anyURI> .')
        ext = Path(fname).suffix.lower()
        if ext in {".dxf", ".dwg"}:
            a(f'<{sd}> <{DCT}format> <https://w3id.org/utt/voc/cadTekening> .')
            a(f'<{sd}> <{U}detailNiveau> <https://w3id.org/utt/voc/lodLijn> .')
        elif ext in {".ply", ".pcd", ".xyz", ".txt", ".asc", ".pts", ".las", ".laz", ".e57"}:
            a(f'<{sd}> <{DCT}format> <https://w3id.org/utt/voc/puntenwolk> .')
            a(f'<{sd}> <{U}detailNiveau> <https://w3id.org/utt/voc/lodPunt> .')
        elif ext in {".jpg", ".jpeg", ".png"}:
            a(f'<{sd}> <{DCT}format> <https://w3id.org/utt/voc/foto> .')
        elif ext == ".pdf":
            a(f'<{sd}> <{DCT}format> <https://w3id.org/utt/voc/pdfRapport> .')
        elif ext in {".geojson", ".json", ".csv"}:
            a(f'<{sd}> <{DCT}format> <https://w3id.org/utt/voc/gisBestand> .')
        a(f'<{iri}> <{U}heeftOndersteunendeData> <{sd}> .')

    # CAD observations are pre-populated in the form. If the client sends none, use the DXF observations directly.
    observations_input = body.get("observations", [])
    if (not observations_input) and cad_inspection:
        observations_input = cad_inspection.get("observations", [])

    cad_obs_by_index = {}
    if cad_inspection:
        cad_obs_by_index = {int(o.get("cadIndex", i)): o for i, o in enumerate(cad_inspection.get("observations", []))}

    for i, obs in enumerate(observations_input):
        if not isinstance(obs, dict):
            continue
        cad_index_raw = obs.get("cadIndex")
        try:
            cad_index = int(cad_index_raw) if cad_index_raw not in (None, "") else None
        except (TypeError, ValueError):
            cad_index = None
        cad_obs = cad_obs_by_index.get(cad_index) if cad_index is not None else None

        w = f"{iri}_W{i+1:02d}"
        a(f'<{w}> a <{U}Waarneming> .')
        a(f'<{w}> <{U}waargenomenIn> <{iri}> .')
        a(f'<{iri}> <{U}heeftWaarneming> <{w}> .')
        a(f'<{w}> <{U}heeftStatus> <https://w3id.org/utt/voc/onbekend> .')

        ot = str(obs.get("type") or (cad_obs or {}).get("type") or "")
        if ot in _TYPE:
            a(f'<{w}> <{U}waargenomenType> <{_TYPE[ot]}> .')

        k = f"{w}_kenm"
        kenm = []
        dm = obs.get("diameter")
        if dm in (None, "") and cad_obs:
            dm = cad_obs.get("diameter")
        if dm not in (None, ""):
            try:
                fdm = float(dm)
                if fdm < 0:
                    raise ValueError
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail=f"Ongeldige diameter in waarneming {i+1}")
            kenm.append(f'<{k}> <{U}waargenomenDiameter> "{fdm}"^^<{XSD}decimal> .')

        mt = str(obs.get("material") or (cad_obs or {}).get("material") or "")
        if mt in _MAT:
            kenm.append(f'<{k}> <{U}waargenomenMateriaal> <{_MAT[mt]}> .')

        type_desig = str(obs.get("typeDesig") or (cad_obs or {}).get("typeDesig") or "").strip()
        if type_desig:
            kenm.append(f'<{k}> <{U}typeAanduiding> {lit(type_desig)} .')

        if kenm:
            a(f'<{k}> a <{U}WaargenomenKenmerken> .')
            triples.extend(kenm)
            a(f'<{w}> <{U}heeftKenmerken> <{k}> .')

        p = f"{w}_pos"
        pos_triples = []
        dc = obs.get("depthCover")
        if dc in (None, "") and cad_obs:
            dc = cad_obs.get("depthCover")
        if dc not in (None, ""):
            try:
                fdc = float(dc)
                if fdc < 0:
                    raise ValueError
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail=f"Ongeldige diepte in waarneming {i+1}")
            pos_triples.append(f'<{p}> <{U}diepteTovMaaiveld> "{fdc}"^^<{XSD}decimal> .')

        depth_nap = obs.get("depthNAP")
        if depth_nap in (None, "") and cad_obs:
            depth_nap = cad_obs.get("depthNAP")
        if depth_nap not in (None, ""):
            try:
                fdn = float(depth_nap)
            except (TypeError, ValueError):
                fdn = None
            if fdn is not None:
                pos_triples.append(f'<{p}> <{U}diepteNAP> "{fdn}"^^<{XSD}decimal> .')

        rf = str(obs.get("refPoint", ""))
        if rf in _REF:
            pos_triples.append(f'<{p}> <{U}diepteAangrijpingspunt> <{_REF[rf]}> .')

        obs_wkt = str(obs.get("wkt") or (cad_obs or {}).get("wkt") or "")
        if obs_wkt:
            pg = f"{p}_geom"
            a(f'<{pg}> a <{GEO}Geometry> .')
            a(f'<{pg}> <{U}coordinaatstelsel> <https://w3id.org/utt/voc/rdNewNap> .')
            a(f'<{pg}> <{GEO}asWKT> {lit(obs_wkt)}^^<{GEO}wktLiteral> .')
            pos_triples.append(f'<{p}> <{U}positieGeometrie> <{pg}> .')

        if pos_triples:
            a(f'<{p}> a <{U}WaargenomenPositie> .')
            triples.extend(pos_triples)
            a(f'<{w}> <{U}heeftPositie> <{p}> .')

    # The ontology is the system of record. A contribution is successful only when
    # GraphDB stores the RDF and the exact Proefsleuf can be queried back.
    turtle_payload = "\n".join(triples) + "\n"
    try:
        async with httpx.AsyncClient(timeout=45.0, auth=_graphdb_auth()) as client:
            resp = await client.post(
                GRAPHDB_URL + "/statements",
                content=turtle_payload.encode("utf-8"),
                headers={"Content-Type": "text/turtle; charset=utf-8"},
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"GraphDB write niet bereikbaar: {exc}") from exc

    if resp.status_code not in (200, 201, 204):
        message = (resp.text or "").strip().replace("\n", " ")[:1200]
        raise HTTPException(
            status_code=502,
            detail=f"GraphDB write mislukt (HTTP {resp.status_code}): {message or 'geen fouttekst'}",
        )

    verify_query = f"""
    PREFIX utt: <https://w3id.org/utt/def/>
    PREFIX geo: <http://www.opengis.net/ont/geosparql#>
    PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
    SELECT ?label ?wkt WHERE {{
      <{iri}> a utt:Proefsleuf ; rdfs:label ?label ; utt:sleufGeometrie/geo:asWKT ?wkt .
    }} LIMIT 1
    """
    verified = None
    rows = []
    last_verify_error = None
    for attempt in range(4):
        if attempt:
            await asyncio.sleep(0.25 * attempt)
        try:
            verified = await sparql_query(verify_query)
            rows = verified.get("results", {}).get("bindings", [])
            if rows:
                break
        except HTTPException as exc:
            last_verify_error = exc
    if not rows:
        if last_verify_error is not None:
            raise HTTPException(status_code=502, detail=f"GraphDB write ontvangen, maar verificatiequery mislukte: {last_verify_error.detail}") from last_verify_error
        raise HTTPException(status_code=502, detail=f"GraphDB accepteerde de Turtle-write voor {iri}, maar dezelfde Proefsleuf is niet terug te queryen uit repository {GRAPHDB_URL}.")

    return {
        "status": "ok",
        "trenchId": trench_id, "iri": iri, "label": label, "tripleCount": len(triples), "files": files,
        "lat": lat, "lon": lon, "locationSource": location_source,
        "cadObservationCount": len(cad_inspection.get("observations", [])) if cad_inspection else 0,
        "cadDetected": bool(cad_inspection), "graphdbSynced": True, "backendVersion": APP_VERSION,
    }

async def _sparql_update(update: str):
    try:
        async with httpx.AsyncClient(timeout=45.0, auth=_graphdb_auth()) as client:
            resp = await client.post(GRAPHDB_URL + "/statements", content=update.encode("utf-8"), headers={"Content-Type": "application/sparql-update; charset=utf-8"})
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"GraphDB update niet bereikbaar: {exc}") from exc
    if resp.status_code not in (200, 201, 204):
        msg = (resp.text or "").strip().replace("\n", " ")[:1200]
        raise HTTPException(status_code=502, detail=f"GraphDB update mislukt (HTTP {resp.status_code}): {msg or 'geen fouttekst'}")


@app.post("/api/upload")
async def upload_contribution(request: Request, filename: str = Query(..., min_length=1, max_length=255)):
    """Simple contribution upload. Keeps upload and browsing in one interface."""
    clean_name = Path(filename).name
    if not clean_name:
        raise HTTPException(status_code=400, detail="Ongeldige bestandsnaam")
    target = UPLOAD_DIR / clean_name
    if target.exists():
        stem, suffix = target.stem, target.suffix
        stamp = _dt.datetime.now().strftime("%Y%m%d%H%M%S%f")
        target = UPLOAD_DIR / f"{stem}_{stamp}{suffix}"
    total = 0
    with target.open("wb") as fh:
        async for chunk in request.stream():
            total += len(chunk)
            if total > 750 * 1024 * 1024:
                fh.close()
                target.unlink(missing_ok=True)
                raise HTTPException(status_code=413, detail="Bestand is groter dan 750 MB")
            fh.write(chunk)
    return {"ok": True, "fileName": clean_name, "bytes": total, "storedAs": str(target.name)}


@app.delete("/api/trench/{trench_id}")
async def delete_trench(trench_id: str):
    clean = re.sub(r"[^A-Za-z0-9_-]+", "", trench_id)
    if not clean or clean != trench_id:
        raise HTTPException(status_code=400, detail="Ongeldige proefsleuf-ID")
    iri = f"https://w3id.org/utt/data/{clean}"
    ask = await sparql_query(f"PREFIX utt: <https://w3id.org/utt/def/>\nASK {{ <{iri}> a utt:Proefsleuf }}")
    if not ask.get("boolean"):
        raise HTTPException(status_code=404, detail="Proefsleuf niet gevonden in GraphDB")
    refs_q = f"PREFIX utt: <https://w3id.org/utt/def/>\nSELECT ?ref WHERE {{ <{iri}> utt:heeftOndersteunendeData/utt:bestandsReferentie ?ref }}"
    refs_data = await sparql_query(refs_q)
    refs = [val(r, "ref") for r in refs_data.get("results", {}).get("bindings", []) if val(r, "ref")]
    update = f"DELETE {{ ?s ?p ?o }} WHERE {{\n  ?s ?p ?o .\n  FILTER(?s = <{iri}> || STRSTARTS(STR(?s), CONCAT(STR(<{iri}>), '_')))\n}}"
    await _sparql_update(update)
    verify = await sparql_query(f"PREFIX utt: <https://w3id.org/utt/def/>\nASK {{ <{iri}> a utt:Proefsleuf }}")
    if verify.get("boolean"):
        raise HTTPException(status_code=502, detail="GraphDB heeft de proefsleuf niet verwijderd")
    deleted_files = []
    for ref in refs:
        candidate = UPLOAD_DIR / Path(ref).name
        if candidate.is_file():
            try:
                candidate.unlink(); deleted_files.append(candidate.name)
            except OSError:
                pass
    return {"ok": True, "trenchId": clean, "deletedFiles": deleted_files}


@app.delete("/api/upload")
async def delete_pending_upload(filename: str = Query(..., min_length=1, max_length=255)):
    """Delete a file that was uploaded during a contribution that did not publish."""
    clean_name = Path(filename).name
    target = UPLOAD_DIR / clean_name
    if not target.is_file():
        return {"ok": True, "deleted": False}
    target.unlink()
    return {"ok": True, "deleted": True}


def _safe_local_candidate(ref: str):
    # Only allow files beneath the app directory/static/uploads.
    candidates = []
    p = Path(ref)
    if not p.is_absolute():
        candidates.extend([UPLOAD_DIR / p, UPLOAD_DIR / p.name, BASE_DIR / p, STATIC_DIR / p, STATIC_DIR / p.name])
    allowed_roots = [BASE_DIR.resolve(), STATIC_DIR.resolve(), UPLOAD_DIR.resolve()]
    for c in candidates:
        try:
            resolved = c.resolve()
        except OSError:
            continue
        if not resolved.is_file():
            continue
        if any(os.path.commonpath([str(resolved), str(root)]) == str(root) for root in allowed_roots):
            return resolved
    return None


@app.get("/api/supporting")
async def download_supporting(ref: str = Query(..., min_length=1, max_length=2048)):
    parsed = urlparse(ref)
    if parsed.scheme in {"http", "https"}:
        return RedirectResponse(ref)
    file_path = _safe_local_candidate(ref)
    if not file_path:
        raise HTTPException(status_code=404, detail="Ondersteunend bestand niet gevonden")
    return FileResponse(file_path, filename=file_path.name)


if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
async def root():
    index = STATIC_DIR / "index.html"
    if index.exists():
        return FileResponse(index, headers={
            'Cache-Control':'no-store, no-cache, must-revalidate',
            'Pragma':'no-cache', 'Expires':'0', 'X-UTT-Version': APP_VERSION
        })
    return {"message": "UTT Viewer API", "version": APP_VERSION, "hint": "Plaats index.html in ./static/index.html"}
