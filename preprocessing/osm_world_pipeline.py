#!/usr/bin/env python3
import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

import osmium

# Lückenlose Welt-Partitionierung mit mind. 4° Überlappung (min_lon > max_lon = über Datumsgrenze ±180°)
CONTINENTS = {
    "europe":        [-36.0, 27.0, 48.0, 90.0],
    "asia":          [24.0, -12.0, -168.0, 90.0],
    "africa":        [-36.0, -62.0, 98.0, 38.5],
    "north_america": [170.0, 5.0, -10.0, 90.0],
    "south_america": [-124.0, -62.0, -24.0, 16.0],
    "oceania":       [94.0, -62.0, -118.0, 15.0],
    "antarctica":    [-180.0, -90.0, 180.0, -58.0],
}

MAX_CACHE_AGE = 14 * 24 * 3600
BASE_OVERHEAD_MB = 600.0
GRID_STEP_DEG = 1.0  # 1° x 1° Kacheln (360 x 180 = 64.800 Kacheln)
MB_PER_100K_NODES = 12.0  # ~12 MB RAM pro 100.000 Nodes unter complete_ways


def parse_args():
    parser = argparse.ArgumentParser(
        description="Gesamt-Pipeline: Extrahiert Landesgrenzen, berechnet Node-Density-Tiles via C++ Wrapper, teilt die Planet-PBF in Kontinente (-s simple) und exportiert alle Länder (-s complete_ways).",
        epilog="Beispiele:\n"
               "  Komplettlauf:  python3 osm_world_pipeline.py -i planet-latest.osm.pbf\n"
               "  Ohne Borders:  python3 osm_world_pipeline.py -i planet-latest.osm.pbf --skip-borders --skip-existing",
        formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument(
        "-i", "--input",
        required=True,
        help="Pfad zur großen Eingabe-PBF-Datei (z. B. planet-latest.osm.pbf)"
    )
    parser.add_argument(
        "-b", "--borders-dir",
        default="borders",
        help="Ordner für die einzelnen Grenz-PBFs (Standard: ./borders)"
    )
    parser.add_argument(
        "--border-cache-dir",
        default="/mnt/navit-mapserver/border-cache",
        help="Fallback-Cache für valide Grenzen & Density-Grid (Standard: /mnt/navit-mapserver/border-cache)"
    )
    parser.add_argument(
        "--continents-dir",
        default="continents",
        help="Ordner für die überlappenden Kontinent-PBFs (Standard: ./continents)"
    )
    parser.add_argument(
        "-o", "--output-dir",
        default="countries",
        help="Zielordner für die fertigen Länder-PBFs (Standard: ./countries)"
    )
    parser.add_argument(
        "-t", "--temp-file",
        default="all-borders.tmp.osm.pbf",
        help="Pfad für temporäre Gesamt-Grenzdatei in Schritt 1 (Standard: ./all-borders.tmp.osm.pbf)"
    )
    parser.add_argument(
        "--keep-temp",
        action="store_true",
        help="Temporäre Gesamt-Grenzdatei aus Schritt 1 nicht löschen"
    )
    parser.add_argument(
        "-c", "--chunk-size",
        type=int,
        default=0,
        help="Feste Anzahl Länder pro Durchlauf (Standard: 0 = Node-Density-Batching; 1 = immer 1er-Batches)"
    )
    parser.add_argument(
        "--max-ram-mb",
        type=int,
        default=8000,
        help="RAM-Budget pro Durchlauf in MB für Node-Density-Batching (Standard: 8000 für 10 GB VM-RAM)"
    )
    parser.add_argument(
        "--continent-chunk-size",
        type=int,
        default=2,
        help="Anzahl der Kontinente pro Durchlauf in Schritt 2 (Standard: 2 für 6 GB RAM)"
    )
    parser.add_argument(
        "-s", "--strategy",
        default="complete_ways",
        choices=["complete_ways", "simple", "smart"],
        help="Extraktionsstrategie für die Länder in Schritt 3 (Standard: complete_ways)"
    )
    parser.add_argument(
        "--max-size-mb",
        type=int,
        default=2048,
        help="Maximale Dateigröße in MB vor automatischem Sub-Split (Standard: 2048)"
    )
    parser.add_argument(
        "--skip-borders",
        action="store_true",
        help="Schritt 1 überspringen, falls borders/ bereits existiert"
    )
    parser.add_argument(
        "--skip-continents",
        action="store_true",
        help="Schritt 2 überspringen und Länder direkt aus --input schneiden"
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Bereits vorhandene Länder-PBFs in --output-dir überspringen (Resume)"
    )
    parser.add_argument(
        "--refresh-density",
        action="store_true",
        help="Erzwingt Neuberechnung der Node-Density-Map (1x Scan aller Nodes)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Erzeugt in Schritt 3 nur die JSON-Konfigurationsdateien ohne osmium extract auszuführen"
    )
    return parser.parse_args()


def slugify(text):
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss"), ("Ä", "ae"), ("Ö", "oe"), ("Ü", "ue")):
        text = text.replace(a, b)
    s = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-") or "unknown"


def load_json_file(path):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_json_file(path, data):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def compute_or_load_node_density(planet_file, grid_path, force_refresh=False):
    """
    Zählt genau 1x alle Nodes im Planet-PBF via C++ Wrapper (run_planet_density.sh -> planet_density.cpp)
    in 1°x1° Kacheln und cached das Ergebnis dauerhaft als JSON-Dict.
    """
    planet_mtime = os.path.getmtime(planet_file)
    if not force_refresh and os.path.exists(grid_path):
        grid_mtime = os.path.getmtime(grid_path)
        if grid_mtime >= planet_mtime and (time.time() - grid_mtime) <= MAX_CACHE_AGE:
            data = load_json_file(grid_path)
            if data.get("tiles"):
                print(f"Nutze gecachte Node-Density-Map ({len(data['tiles'])} aktive 1°-Kacheln) aus '{grid_path}'.")
                return data["tiles"]

    wrapper_sh = Path(__file__).resolve().parent / "run_planet_density.sh"
    if not wrapper_sh.exists():
        print(f"Fehler: C++ Wrapper-Skript '{wrapper_sh}' nicht gefunden.", file=sys.stderr)
        sys.exit(1)

    print(f"\n=== NODE-DENSITY-ANALYSE (C++ Wrapper): Einmaliger 1°-Kachel-Scan über '{os.path.basename(planet_file)}' ===")
    start_t = time.time()
    w_bins = int(360 / GRID_STEP_DEG)
    h_bins = int(180 / GRID_STEP_DEG)
    inv_step = 1.0 / GRID_STEP_DEG

    raw_cpp_json = f"{grid_path}.cpp.tmp.json"
    os.makedirs(os.path.dirname(os.path.abspath(raw_cpp_json)), exist_ok=True)
    try:
        subprocess.run(["bash", str(wrapper_sh), str(planet_file), raw_cpp_json], check=True)
        cpp_data = load_json_file(raw_cpp_json)
        if not isinstance(cpp_data.get("grid"), list) or len(cpp_data["grid"]) != w_bins:
            print(f"Fehler: Ungültige JSON-Ausgabe von '{wrapper_sh}'.", file=sys.stderr)
            sys.exit(1)
        grid = cpp_data["grid"]
        total_nodes = int(cpp_data.get("total_nodes", 0))
    except subprocess.CalledProcessError as e:
        print(f"Fehler bei Ausführung von '{wrapper_sh}': {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        if os.path.exists(raw_cpp_json):
            os.remove(raw_cpp_json)

    tiles = {}
    for gx in range(w_bins):
        lon_idx = int(gx - (180.0 * inv_step))
        col = grid[gx]
        for gy in range(h_bins):
            cnt = col[gy]
            if cnt > 0:
                lat_idx = int(gy - (90.0 * inv_step))
                tiles[f"{lon_idx}:{lat_idx}"] = cnt

    elapsed = time.time() - start_t
    print(f"Node-Density-Scan abgeschlossen in {elapsed:.1f}s: {total_nodes:,} Nodes in {len(tiles):,} Kacheln erfasst.")
    save_json_file(grid_path, {
        "grid_step_deg": GRID_STEP_DEG,
        "total_nodes": total_nodes,
        "planet_mtime": planet_mtime,
        "created": int(time.time()),
        "tiles": tiles
    })
    return tiles


def get_polygon_nodes(border_pbf, density_tiles):
    """
    Streaming-Ansatz: Nimmt nur BBox aus Datei-Header und schätzt Grid-Kacheln.
    Vermeidet Memory-Leak durch osmium.FileProcessor Loop bei großen PBFs.
    Border-PBFs sind klein (wenige KB), daher akzeptable Schätzung.
    """
    if not density_tiles:
        return 0

    # BBox aus Datei-Header - sehr schnell, kein RAM-Overhead
    try:
        result = subprocess.run(
            ["osmium", "fileinfo", "-e", "-g", "data.bbox"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30
        )
        if result.returncode == 0 and result.stdout.strip():
            parts = result.stdout.strip().split()
            bbox = {
                "min_lon": float(parts[0]),
                "max_lon": float(parts[2]),
                "min_lat": float(parts[1]),
                "max_lat": float(parts[3]) if len(parts) > 3 else float(parts[-1])
            }
        else:
            # Fallback: pyosmium Header-Box (leer = Weltweite Abdeckung)
            with osmium.FileProcessor(str(border_pbf)) as fp:
                bbox = fp.header().box.to_tuple()
    except Exception:
        # Ultimate Fallback: Weltweite Abdeckung
        bbox = (-180.0, -90.0, 180.0, 90.0)

    min_lon, max_lon, min_lat, max_lat = bbox

    # Grid-Kacheln im BBox berechnen - kein Loop über Nodes!
    poly_cells = set()
    gx_lo = int(math.floor(min_lon / GRID_STEP_DEG))
    gy_lo = int(math.floor(min_lat / GRID_STEP_DEG))
    gx_hi = int(math.ceil(max_lon / GRID_STEP_DEG))
    gy_hi = int(math.ceil(max_lat / GRID_STEP_DEG))

    for gx in range(gx_lo, gx_hi + 1):
        for gy in range(gy_lo, gy_hi + 1):
            poly_cells.add((gx, gy))

    by_y = {}
    for gx, gy in poly_cells:
        by_y.setdefault(gy, []).append(gx)

    filled_cells = set(poly_cells)
    for gy, xs in by_y.items():
        if len(xs) >= 2:
            x_lo, x_hi = min(xs), max(xs)
            if (x_hi - x_lo) < 180:
                for gx in range(x_lo, x_hi + 1):
                    filled_cells.add((gx, gy))

    return sum(density_tiles.get(f"{gx}:{gy}", 0) for gx, gy in filled_cells)


def build_country_node_index(border_files, density_tiles):
    """
    Berechnet für alle Grenz-PBFs einmalig die (node_sum, est_net_ram_mb) als Dict {border_path: (nodes, net_mb)},
    damit auch Sub-Splits und alle Buckets ohne erneutes Lesen darauf zugreifen.
    """
    index = {}
    for border_path in border_files:
        pbf_kb = os.path.getsize(border_path) / 1024.0
        node_sum = get_polygon_nodes(border_path, density_tiles)
        if node_sum > 0:
            est_mb = (node_sum / 100_000.0 + pbf_kb * 0.05) * MB_PER_100K_NODES
        else:
            bbox = get_bbox_from_pbf(border_path)
            area = abs((bbox[2] - bbox[0]) * (bbox[3] - bbox[1])) if bbox else 0.0
            est_mb = ((area ** 0.5) * 15.0 + pbf_kb * 0.2) * MB_PER_100K_NODES
        index[border_path] = (node_sum, round(max(80.0, est_mb), 1))
    return index


def validate_and_cache_borders(borders_dir, cache_dir):
    """Validiert Grenz-PBFs per osmium export und nutzt bis zu 14 Tage alte Cache-Fallbacks bei Fehlern."""
    b_root, c_root = Path(borders_dir), Path(cache_dir)
    c_root.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for pbf in sorted(b_root.rglob("*.osm.pbf")):
        if ".tmp." in pbf.name:
            continue
        rel = pbf.relative_to(b_root)
        cached = c_root / rel
        cached.parent.mkdir(parents=True, exist_ok=True)
        res = subprocess.run(
            ["osmium", "export", "--geometry-types=polygon", "--output-format=geojsonseq", str(pbf)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        if pbf.stat().st_size > 0 and res.returncode == 0 and res.stdout.strip():
            shutil.copy2(pbf, cached)
            os.utime(cached, (now, now))
        elif cached.exists() and (now - cached.stat().st_mtime) <= MAX_CACHE_AGE:
            print(f"  ♻️ Cache-Fallback für ungültige Grenze: {rel}")
            shutil.copy2(cached, pbf)
        else:
            print(f"  ❌ Ungültige Grenze ohne gültigen Cache entfernt: {rel}")
            pbf.unlink(missing_ok=True)
    for cached in c_root.rglob("*.osm.pbf"):
        if (now - cached.stat().st_mtime) > MAX_CACHE_AGE:
            cached.unlink(missing_ok=True)


def parse_relations(pbf_file, target_levels):
    """Liest Relation-Metadaten direkt über pyosmium aus."""
    rels = []
    for r in osmium.FileProcessor(str(pbf_file)).with_filter(osmium.filter.EntityFilter(osmium.osm.RELATION)):
        tags = r.tags
        lvl_str = tags.get("admin_level", "")
        lvl = int(lvl_str) if lvl_str.isdigit() else 0
        if lvl not in target_levels:
            continue
        iso1 = (tags.get("ISO3166-1") or tags.get("ISO3166-1:alpha2") or "").replace("/", "_").strip()
        iso2 = (tags.get("ISO3166-2") or "").replace("/", "_").strip()
        raw_name = (
            (tags.get("name:en") or tags.get("int_name") or tags.get("name"))
            if lvl == 2
            else (tags.get("name") or tags.get("name:en"))
        )
        rel_id_str = f"r{r.id}"
        rels.append({
            "rel_id": rel_id_str,
            "level": lvl,
            "iso1": iso1,
            "iso2": iso2,
            "slug": slugify(raw_name or iso2 or iso1 or rel_id_str),
        })
    return rels


def split_border_next_level(source_pbf, parent_border_pbf, target_subdir):
    """Extrahiert die nächste verfügbare admin_level-Ebene (z.B. 2->3 oder 2->4->5) in target_subdir."""
    parents = parse_relations(parent_border_pbf, {2, 3, 4, 5})
    if not parents:
        return []
    parent = min(parents, key=lambda r: r["level"])
    p_lvl = parent["level"]
    cand_levels = set(range(p_lvl + 1, min(p_lvl + 4, 7)))

    tmp_sub = f"{parent_border_pbf}.sub.tmp.osm.pbf"
    subprocess.run(
        [
            "osmium", "tags-filter",
            str(source_pbf),
            "r/boundary=administrative",
            f"r/admin_level={','.join(map(str, cand_levels))}",
            "--output-format", "pbf,add_metadata=false,pbf_compression=lz4",
            "-o", tmp_sub,
            "--overwrite"
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )
    try:
        kids = parse_relations(tmp_sub, cand_levels)
        if p_lvl == 2 and parent["iso1"]:
            kids = [r for r in kids if r["iso1"] == parent["iso1"] or r["iso2"].startswith(f"{parent['iso1']}-")]
        elif p_lvl >= 3 and kids:
            clip_tmp = f"{parent_border_pbf}.clip.tmp.osm.pbf"
            subprocess.run(
                [
                    "osmium", "extract",
                    "-p", str(parent_border_pbf),
                    "-s", "simple",
                    "--output-format", "pbf,add_metadata=false,pbf_compression=lz4",
                    tmp_sub,
                    "-o", clip_tmp,
                    "--overwrite"
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            valid_ids = {r["rel_id"] for r in parse_relations(clip_tmp, cand_levels)}
            os.remove(clip_tmp)
            kids = [r for r in kids if r["rel_id"] in valid_ids]

        if not kids:
            return []
        next_lvl = min(r["level"] for r in kids)
        chosen = [r for r in kids if r["level"] == next_lvl]

        os.makedirs(target_subdir, exist_ok=True)
        out_files = []
        for k in chosen:
            out_pbf = os.path.join(target_subdir, f"{k['slug']}.osm.pbf")
            if os.path.exists(out_pbf):
                out_pbf = os.path.join(target_subdir, f"{k['slug']}-{slugify(k['iso2'] or k['rel_id'])}.osm.pbf")
            subprocess.run(
                [
                    "osmium", "getid",
                    "-r", "-t",
                    "--output-format", "pbf,add_metadata=false,pbf_compression=lz4",
                    tmp_sub, k["rel_id"],
                    "-o", out_pbf,
                    "--overwrite"
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            out_files.append(out_pbf)
        return out_files
    finally:
        if os.path.exists(tmp_sub):
            os.remove(tmp_sub)


def step1_extract_borders(planet_file, borders_dir, temp_file, keep_temp, cache_dir):
    print("\n=== SCHRITT 1: Alle Landesgrenzen (admin_level=2) extrahieren ===")
    os.makedirs(borders_dir, exist_ok=True)

    try:
        print(f"1/3: Filtere alle Staatsgrenzen aus '{planet_file}'...")
        subprocess.run(
            [
                "osmium", "tags-filter",
                planet_file,
                "r/boundary=administrative",
                "r/admin_level=2,3,4,5,6",
                "--output-format", "pbf,add_metadata=false,pbf_compression=lz4",
                "-o", temp_file,
                "--overwrite"
            ],
            check=True
        )

        print("2/3: Lese Länder-Relationen und ISO-Codes aus...")
        countries = parse_relations(temp_file, {2})

        seen_codes = set()
        count = 0

        print(f"::group::3/3: Erstelle einzelne Grenz-PBFs in '{borders_dir}/'...")
        for c in countries:
            iso = c["iso1"]
            if not iso:
                continue

            iso_clean = iso.replace("/", "_").strip()
            if iso_clean in seen_codes:
                continue

            seen_codes.add(iso_clean)
            border_file = os.path.join(borders_dir, f"{c['slug']}.osm.pbf")
            if os.path.exists(border_file):
                border_file = os.path.join(borders_dir, f"{c['slug']}-{slugify(iso_clean)}.osm.pbf")

            subprocess.run(
                [
                    "osmium", "getid",
                    "-r", "-t",
                    "--output-format", "pbf,add_metadata=false,pbf_compression=lz4",
                    temp_file, c["rel_id"],
                    "-o", border_file,
                    "--overwrite"
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )

            # Wenn Land nicht in einen Kontinent passt (z.B. FR, NL, US, RU), rekursiv in Sub-Ordner aufteilen
            queue = [border_file]
            while queue:
                cur = queue.pop(0)
                if match_continent(get_bbox_from_pbf(cur), cur) is not None:
                    continue
                rels = parse_relations(cur, {2, 3, 4, 5})
                if not rels or min(r["level"] for r in rels) > 5:
                    continue
                sub_dir = cur.replace(".osm.pbf", "")
                kids = split_border_next_level(temp_file, cur, sub_dir)
                if kids and any(match_continent(get_bbox_from_pbf(k), k) is not None for k in kids):
                    os.remove(cur)
                    queue.extend(kids)

            count += 1
            print(f"  [{count}] Erstellt: {c['slug']} ({c['rel_id']})")

        validate_and_cache_borders(borders_dir, cache_dir)
        print("::endgroup::")
        print(f"Schritt 1 abgeschlossen: {count} Grenz-PBFs in '{borders_dir}/' erstellt.")

    finally:
        if not keep_temp and os.path.exists(temp_file):
            os.remove(temp_file)


def step2_split_continents(planet_file, continents_dir, continent_chunk_size):
    print("::group::=== SCHRITT 2: Kontinent-Split mit Überlappung (-s simple) ===")
    os.makedirs(continents_dir, exist_ok=True)

    pending = []
    for name, bbox in CONTINENTS.items():
        out_file = os.path.join(continents_dir, f"{name}.osm.pbf")
        if os.path.exists(out_file) and os.path.getsize(out_file) > 0:
            print(f"  Überspringe existierenden Kontinent: {out_file}")
            continue
        x1, y1, x2, y2 = bbox
        if x1 <= x2:
            ext = {"output": out_file, "output_format": "pbf,add_metadata=false,pbf_compression=lz4", "bbox": bbox}
        else:
            rect = lambda a, b: [[[a, y1], [b, y1], [b, y2], [a, y2], [a, y1]]]
            ext = {
                "output": out_file,
                "output_format": "pbf,add_metadata=false,pbf_compression=lz4",
                "multipolygon": [rect(x1, 180.0), rect(-180.0, x2)]
            }
        pending.append({
            "name": name,
            "extract": ext
        })

    if not pending:
        print("Alle Kontinent-Dateien sind bereits vorhanden.")
        return

    c_size = continent_chunk_size if continent_chunk_size > 0 else len(pending)
    num_chunks = math.ceil(len(pending) / c_size)

    for i in range(num_chunks):
        chunk = pending[i * c_size : (i + 1) * c_size]
        names = [x["name"] for x in chunk]
        extracts = [x["extract"] for x in chunk]
        config_file = os.path.join(continents_dir, f"continents_part_{i + 1}_of_{num_chunks}.json")

        with open(config_file, "w", encoding="utf-8") as f:
            json.dump({"extracts": extracts}, f, indent=2)

        print(f"Schneide Kontinent-Paket {i + 1}/{num_chunks} ({', '.join(names)}) mit '-s simple'...")
        try:
            subprocess.run(
                [
                    "osmium", "extract",
                    "-s", "simple",
                    "-c", config_file,
                    planet_file,
                    "--overwrite"
                ],
                check=True
            )
            os.remove(config_file)
        except subprocess.CalledProcessError as e:
            print(f"Fehler beim Kontinent-Split ({', '.join(names)}): {e}", file=sys.stderr)
            sys.exit(1)

    print("::endgroup::")


def get_bbox_from_pbf(pbf_file):
    """Liest die Bounding Box eines Landes aus der Grenz-PBF aus (via osmium fileinfo)."""
    out = subprocess.check_output(
        ["osmium", "fileinfo", "-e", "-g", "data.bbox", pbf_file],
        text=True
    ).strip()
    if not out or out == "()":
        return None
    return [float(x) for x in out.strip("()").split(",")]


def make_batches(entries, chunk_size, max_ram_mb=8000, country_node_index=None, density_tiles=None):
    """
    Erstellt Batches und gibt eine Liste von (chunk_entries, total_nodes, est_total_ram_mb) zurück.
    Nutzt das vorberechnete country_node_index-Dict ohne erneuten Scan.
    """
    country_node_index = country_node_index if country_node_index is not None else {}
    items = []
    for e in entries:
        b_path = e["polygon"]["file_name"]
        if b_path not in country_node_index:
            country_node_index.update(build_country_node_index([b_path], density_tiles))
        nodes, net_mb = country_node_index[b_path]
        items.append((net_mb, nodes, e))

    if chunk_size > 0:
        batches = []
        for i in range(math.ceil(len(items) / chunk_size)):
            part = items[i * chunk_size : (i + 1) * chunk_size]
            batches.append((
                [x[2] for x in part],
                sum(x[1] for x in part),
                round(BASE_OVERHEAD_MB + sum(x[0] for x in part), 1)
            ))
        return batches

    usable_net_budget = max(1200.0, float(max_ram_mb) - BASE_OVERHEAD_MB)
    items.sort(key=lambda x: x[0], reverse=True)

    packed = []  # Liste aus [entries_list, net_load_mb, node_sum, is_forced_single]
    for net_cost_mb, nodes, e in items:
        is_heavy = net_cost_mb >= usable_net_budget * 0.45 or nodes >= 25_000_000
        if is_heavy:
            packed.append([[e], net_cost_mb, nodes, True])
            continue

        for b in packed:
            if b[3]:
                continue
            if len(b[0]) < 4 and b[1] + net_cost_mb <= usable_net_budget:
                b[0].append(e)
                b[1] += net_cost_mb
                b[2] += nodes
                break
        else:
            packed.append([[e], net_cost_mb, nodes, False])

    return [(b[0], b[2], round(BASE_OVERHEAD_MB + b[1], 1)) for b in packed]


def match_continent(country_bbox, border_pbf=None):
    """Ordnet ein Land einem Kontinent zu, wenn dessen überlappende BBox das Land komplett umschließt."""
    if not country_bbox:
        return None
    c_min_lon, c_min_lat, c_max_lon, c_max_lat = country_bbox

    for name, (b_min_lon, b_min_lat, b_max_lon, b_max_lat) in CONTINENTS.items():
        if c_min_lat < b_min_lat or c_max_lat > b_max_lat:
            continue
        if b_min_lon <= b_max_lon:
            if c_min_lon >= b_min_lon and c_max_lon <= b_max_lon:
                return name
        else:
            if (c_min_lon >= b_min_lon and c_max_lon <= 180.0) or (c_min_lon >= -180.0 and c_max_lon <= b_max_lon):
                return name
            if border_pbf:
                fp = osmium.FileProcessor(str(border_pbf)).with_filter(osmium.filter.EntityFilter(osmium.osm.NODE))
                for n in fp:
                    loc = n.location
                    if loc.valid() and b_max_lon < loc.lon < b_min_lon:
                        break
                else:
                    return name
    return None


def step3_extract_countries(planet_file, borders_dir, continents_dir, output_dir, chunk_size, strategy, use_continents, skip_existing, dry_run, max_size_mb=2048, max_ram_mb=8000, density_tiles=None):
    print(f"\n=== SCHRITT 3: Länder-Export (-s {strategy}, Budget: {max_ram_mb} MB) ===")
    border_files = sorted(str(p) for p in Path(borders_dir).rglob("*.osm.pbf") if ".tmp." not in p.name)
    if not border_files:
        print(f"Fehler: Keine *.osm.pbf Dateien in '{borders_dir}' gefunden.", file=sys.stderr)
        sys.exit(1)

    os.makedirs(output_dir, exist_ok=True)
    country_node_index = build_country_node_index(border_files, density_tiles)

    buckets = {name: [] for name in CONTINENTS}
    buckets["planet"] = []
    exported_items = []

    skipped = 0
    for border_path in border_files:
        rel_parts = Path(border_path).relative_to(borders_dir).with_suffix("").with_suffix("").parts
        cont = "planet"
        if use_continents:
            bbox = get_bbox_from_pbf(border_path)
            matched = match_continent(bbox, border_path)
            if matched and os.path.exists(os.path.join(continents_dir, f"{matched}.osm.pbf")):
                cont = matched

        out_path = os.path.join(output_dir, f"{cont.replace('_', '-')}-{'-'.join(rel_parts)}.osm.pbf")

        if skip_existing and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            skipped += 1
            continue

        entry = {
            "output": out_path,
            "output_format": "pbf,add_metadata=false",
            "polygon": {
                "file_name": border_path,
                "file_type": "osm"
            }
        }

        buckets[cont].append(entry)
        exported_items.append((border_path, out_path, cont))

    if skipped:
        print(f"Info: {skipped} bereits vorhandene Länder wurden übersprungen (--skip-existing).")

    for c_index, (source_name, entries) in enumerate(buckets.items()):
        if not entries:
            continue

        source_pbf = planet_file if source_name == "planet" else os.path.join(continents_dir, f"{source_name}.osm.pbf")
        batches = make_batches(entries, chunk_size, max_ram_mb=max_ram_mb, country_node_index=country_node_index, density_tiles=density_tiles)
        num_chunks = len(batches)
        single_count = sum(1 for chunk, _, _ in batches if len(chunk) == 1)

        print(f"::group::Quelle: '{source_name}' ({os.path.basename(source_pbf)}) -> {len(entries)} Länder in {num_chunks} Durchläufen ({single_count}x 1er-Batch)")

        for i, (chunk, chunk_nodes, est_total) in enumerate(batches):
            print(f"Extracting Set {i + 1}/{num_chunks} from Continent {source_name} ({c_index+1}/{len(buckets.items())}) [~{chunk_nodes/1e6:.1f}M Nodes | Schätzung: ~{est_total:.0f} MB]")
            config_file = f"extracts_{source_name}_part_{i + 1}_of_{num_chunks}.json"

            with open(config_file, "w", encoding="utf-8") as f:
                json.dump({"extracts": chunk}, f, indent=2)

            isos_in_chunk = [os.path.basename(x["output"]).replace(".osm.pbf", "") for x in chunk]
            print(f"  --- [{source_name}] Durchlauf {i + 1}/{num_chunks} ({len(chunk)}x): {', '.join(isos_in_chunk)} ---")

            if dry_run:
                continue

            try:
                subprocess.run(
                    [
                        "osmium", "extract",
                        "-s", strategy,
                        "-c", config_file,
                        source_pbf,
                        "--overwrite"
                    ],
                    check=True
                )
                os.remove(config_file)
            except subprocess.CalledProcessError as e:
                print(f"Fehler bei [{source_name}] Durchlauf {i + 1}: {e}", file=sys.stderr)
                print(f"Die Config '{config_file}' wurde zur Fehlersuche behalten.", file=sys.stderr)
                sys.exit(1)

        print("::endgroup::")

    # Rekursiver Größen-Split (> max_size_mb) direkt aus den exportierten Dateien
    if dry_run:
        return

    queue = list(exported_items)
    while queue:
        b_path, out_path, cont = queue.pop(0)
        if not os.path.exists(out_path) or os.path.getsize(out_path) <= max_size_mb * 1024 * 1024:
            continue

        sub_dir = b_path.replace(".osm.pbf", "")
        kids = split_border_next_level(out_path, b_path, sub_dir)
        if not kids:
            continue

        print(f"\nGrößen-Split {os.path.basename(out_path)} -> {len(kids)} Sub-Regionen")
        sub_entries = []
        for k_path in kids:
            rel_parts = Path(k_path).relative_to(borders_dir).with_suffix("").with_suffix("").parts
            sub_out = os.path.join(output_dir, f"{cont.replace('_', '-')}-{'-'.join(rel_parts)}.osm.pbf")
            sub_entries.append({
                "output": sub_out,
                "output_format": "pbf,add_metadata=false",
                "polygon": {"file_name": k_path, "file_type": "osm"}
            })
            queue.append((k_path, sub_out, cont))

        sub_batches = make_batches(sub_entries, chunk_size, max_ram_mb=max_ram_mb, country_node_index=country_node_index, density_tiles=density_tiles)
        num_chunks = len(sub_batches)
        for i, (chunk, _, _) in enumerate(sub_batches):
            cfg = f"extracts_split_{slugify(os.path.basename(sub_dir))}_part_{i + 1}_of_{num_chunks}.json"
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"extracts": chunk}, f, indent=2)
            try:
                subprocess.run(["osmium", "extract", "-s", strategy, "-c", cfg, out_path, "--overwrite"], check=True)
                os.remove(cfg)
            except subprocess.CalledProcessError as e:
                print(f"Fehler beim Split von {os.path.basename(out_path)}: {e}", file=sys.stderr)
                sys.exit(1)

        os.remove(out_path)
        if os.path.exists(b_path):
            os.remove(b_path)


def main():
    args = parse_args()

    if not os.path.exists(args.input):
        print(f"Fehler: Eingabedatei '{args.input}' nicht gefunden.", file=sys.stderr)
        sys.exit(1)

    grid_path = os.path.join(args.border_cache_dir, "node-density-1deg.json")

    if not args.skip_borders:
        step1_extract_borders(args.input, args.borders_dir, args.temp_file, args.keep_temp, args.border_cache_dir)
    else:
        validate_and_cache_borders(args.borders_dir, args.border_cache_dir)

    density_tiles = compute_or_load_node_density(args.input, grid_path, force_refresh=args.refresh_density)

    if not args.skip_continents:
        step2_split_continents(args.input, args.continents_dir, args.continent_chunk_size)

    step3_extract_countries(
        planet_file=args.input,
        borders_dir=args.borders_dir,
        continents_dir=args.continents_dir,
        output_dir=args.output_dir,
        chunk_size=args.chunk_size,
        strategy=args.strategy,
        use_continents=(not args.skip_continents),
        skip_existing=args.skip_existing,
        dry_run=args.dry_run,
        max_size_mb=args.max_size_mb,
        max_ram_mb=args.max_ram_mb,
        density_tiles=density_tiles
    )

    if args.dry_run:
        print("\nDry-Run abgeschlossen. JSON-Dateien wurden erstellt.")
    else:
        print(f"\nFertig! Alle Länder liegen in '{args.output_dir}/'.")


if __name__ == "__main__":
    main()