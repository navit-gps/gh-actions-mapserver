#!/bin/bash
set -euo pipefail

# Download initial File of none is available
if ! ls planet-*.pbf 1>/dev/null 2>&1; then
    echo "No existing planet file found. Downloading..."
    wget --continue --progress=dot:giga -O ./planet-initial.osm.pbf https://planet.openstreetmap.org/pbf/planet-latest.osm.pbf
else
    echo "Existing planet file found. Applying updates..."
fi

# Mit osmupdate aktualisieren (resumable, zeigt Progress)
osmupdate planet-initial.osm.pbf planet-work.osm.pbf
echo "Update complete!"
