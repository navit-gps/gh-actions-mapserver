#!/usr/bin/env python3
import argparse
import glob
import json
import math
import os
import subprocess
import sys

# Großzügige Bounding-Boxes [min_lon, min_lat, max_lon, max_lat] mit deutlicher Überlappung,
# damit grenzüberschreitende Wege (complete_ways) an Kontinentalgrenzen (z. B. Türkei, Ägypten, Mittelamerika) nicht abreißen.
CONTINENTS = {
    "europe":        [-32.0, 27.0, 48.0, 72.0],
    "asia":          [24.0, -12.0, 180.0, 82.0],
    "africa":        [-26.0, -36.0, 64.0, 38.5],
    "north_america": [-172.0, 5.0, -10.0, 84.0],
    "south_america": [-93.0, -57.0, -28.0, 16.0],
    "oceania":       [110.0, -55.0, 180.0, 10.0],
    "antarctica":    [-180.0, -90.0, 180.0, -60.0],
}


def parse_args():
    parser = argparse.ArgumentParser(
        description="Gesamt-Pipeline: Extrahiert Landesgrenzen, teilt die Planet-PBF mit Überlappung in Kontinente (-s simple) und exportiert alle Länder (-s complete_ways).",
        epilog="Beispiele:\n"
               "  Komplettlauf:  python3 osm_world_pipeline.py -i planet-latest.osm.pbf -c 2\n"
               "  Ohne Borders:  python3 osm_world_pipeline.py -i planet-latest.osm.pbf -c 2 --skip-borders --skip-existing",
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
        default=2,
        help="Anzahl der Länder pro Durchlauf bei complete_ways (Standard: 2 für 6 GB RAM, 0 = alle)"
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
        "--dry-run",
        action="store_true",
        help="Erzeugt in Schritt 3 nur die JSON-Konfigurationsdateien ohne osmium extract auszuführen"
    )
    return parser.parse_args()


def step1_extract_borders(planet_file, borders_dir, temp_file, keep_temp):
    print("\n=== SCHRITT 1: Alle Landesgrenzen (admin_level=2) extrahieren ===")
    os.makedirs(borders_dir, exist_ok=True)

    try:
        print(f"::group::1/3: Filtere alle Staatsgrenzen aus '{planet_file}'...")
        subprocess.run(
            [
                "osmium", "tags-filter",
                planet_file,
                "r/boundary=administrative",
                "r/admin_level=2",
                "-o", temp_file,
                "--overwrite"
            ],
            check=True
        )

        print("::endgroup::")
        print("::group::2/3: Lese Länder-Relationen und ISO-Codes aus...")
        opl_output = subprocess.check_output(
            ["osmium", "cat", "-t", "relation", "-f", "opl", temp_file],
            text=True
        )

        seen_codes = set()
        count = 0

        print("::endgroup::")
        print(f"::group::3/3: Erstelle einzelne Grenz-PBFs in '{borders_dir}/'...")
        for line in opl_output.splitlines():
            if not line.startswith("r"):
                continue

            parts = line.split(" ")
            rel_id = parts[0]

            tags_part = next((p[1:] for p in parts if p.startswith("T")), "")
            tags = dict(item.split("=", 1) for item in tags_part.split(",") if "=" in item)

            iso = tags.get("ISO3166-1") or tags.get("ISO3166-1:alpha2")
            if not iso:
                continue

            iso_clean = iso.replace("/", "_").strip()
            if iso_clean in seen_codes:
                continue

            seen_codes.add(iso_clean)
            border_file = os.path.join(borders_dir, f"{iso_clean}.osm.pbf")

            subprocess.run(
                [
                    "osmium", "getid",
                    "-r", "-t",
                    temp_file, rel_id,
                    "-o", border_file,
                    "--overwrite"
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            count += 1
            print(f"  [{count}] Erstellt: {border_file} ({rel_id})")

        print("::endgroup::") 
        print(f"Schritt 1 abgeschlossen: {count} Grenz-PBFs in '{borders_dir}/' erstellt.")

    finally:
        if not keep_temp and os.path.exists(temp_file):
            os.remove(temp_file)


def step2_split_continents(planet_file, continents_dir, continent_chunk_size):
    print("\n=== SCHRITT 2: Kontinent-Split mit Überlappung (-s simple) ===")
    os.makedirs(continents_dir, exist_ok=True)

    pending = []
    for name, bbox in CONTINENTS.items():
        out_file = os.path.join(continents_dir, f"{name}.osm.pbf")
        if os.path.exists(out_file) and os.path.getsize(out_file) > 0:
            print(f"  Überspringe existierenden Kontinent: {out_file}")
            continue
        pending.append({
            "name": name,
            "extract": {
                "output": out_file,
                "bbox": bbox
            }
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

        with open(config_file, "w") as f:
            json.dump({"extracts": extracts}, f, indent=2)

        print(f"::group::Schneide Kontinent-Paket {i + 1}/{num_chunks} ({', '.join(names)}) mit '-s simple'...")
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
    """Liest die Bounding Box eines Landes aus der Grenz-PBF aus."""
    out = subprocess.check_output(
        ["osmium", "fileinfo", "-e", "-g", "data.bbox", pbf_file],
        text=True
    ).strip()
    if not out or out == "()":
        return None
    return [float(x) for x in out.strip("()").split(",")]


def match_continent(country_bbox):
    """Ordnet ein Land einem Kontinent zu, wenn dessen überlappende BBox das Land komplett umschließt."""
    if not country_bbox:
        return None
    c_min_lon, c_min_lat, c_max_lon, c_max_lat = country_bbox

    # Länder über die Datumsgrenze (z. B. Russland, Fidschi, Kiribati) direkt aus Planet schneiden
    if c_min_lon < -170.0 and c_max_lon > 170.0:
        return None

    for name, (b_min_lon, b_min_lat, b_max_lon, b_max_lat) in CONTINENTS.items():
        if (c_min_lon >= b_min_lon and c_max_lon <= b_max_lon and
                c_min_lat >= b_min_lat and c_max_lat <= b_max_lat):
            return name
    return None


def step3_extract_countries(planet_file, borders_dir, continents_dir, output_dir, chunk_size, strategy, use_continents, skip_existing, dry_run):
    print(f"\n=== SCHRITT 3: Länder-Export (-s {strategy}) ===")
    border_files = sorted(glob.glob(os.path.join(borders_dir, "*.osm.pbf")))
    if not border_files:
        print(f"Fehler: Keine *.osm.pbf Dateien in '{borders_dir}' gefunden.", file=sys.stderr)
        sys.exit(1)

    os.makedirs(output_dir, exist_ok=True)

    buckets = {name: [] for name in CONTINENTS}
    buckets["planet"] = []

    skipped = 0
    for border_path in border_files:
        iso = os.path.basename(border_path).replace(".osm.pbf", "")
        out_path = os.path.join(output_dir, f"{iso}.osm.pbf")

        if skip_existing and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            skipped += 1
            continue

        entry = {
            "output": out_path,
            "polygon": {
                "file_name": border_path,
                "file_type": "osm"
            }
        }

        if use_continents:
            bbox = get_bbox_from_pbf(border_path)
            cont = match_continent(bbox)
            cont_file = os.path.join(continents_dir, f"{cont}.osm.pbf") if cont else ""
            if cont and os.path.exists(cont_file):
                buckets[cont].append(entry)
            else:
                buckets["planet"].append(entry)
        else:
            buckets["planet"].append(entry)

    if skipped:
        print(f"Info: {skipped} bereits vorhandene Länder wurden übersprungen (--skip-existing).")

    for c_index, (source_name, entries) in enumerate(buckets.items()):
        if not entries:
            continue

        source_pbf = planet_file if source_name == "planet" else os.path.join(continents_dir, f"{source_name}.osm.pbf")
        c_size = chunk_size if chunk_size > 0 else len(entries)
        num_chunks = math.ceil(len(entries) / c_size)

        print(f"\nQuelle: '{source_name}' ({os.path.basename(source_pbf)}) -> {len(entries)} Länder in {num_chunks} Durchlauf/Durchläufen (max. {c_size} pro Durchlauf)")

        for i in range(num_chunks):
            print(f"::group::Extracting Set {i + 1}/{num_chunks} from Continent {source_name} ({c_index}/{len(buckets.items())})")
            chunk = entries[i * c_size : (i + 1) * c_size]
            config_file = f"extracts_{source_name}_part_{i + 1}_of_{num_chunks}.json"

            with open(config_file, "w") as f:
                json.dump({"extracts": chunk}, f, indent=2)

            isos_in_chunk = [os.path.basename(x["output"]).replace(".osm.pbf", "") for x in chunk]
            print(f"  --- [{source_name}] Durchlauf {i + 1}/{num_chunks}: {', '.join(isos_in_chunk)} ---")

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


def main():
    args = parse_args()

    if not os.path.exists(args.input):
        print(f"Fehler: Eingabedatei '{args.input}' nicht gefunden.", file=sys.stderr)
        sys.exit(1)

    if not args.skip_borders:
        step1_extract_borders(args.input, args.borders_dir, args.temp_file, args.keep_temp)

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
        dry_run=args.dry_run
    )

    if args.dry_run:
        print("\nDry-Run abgeschlossen. JSON-Dateien wurden erstellt.")
    else:
        print(f"\nFertig! Alle Länder liegen in '{args.output_dir}/'.")


if __name__ == "__main__":
    main()


