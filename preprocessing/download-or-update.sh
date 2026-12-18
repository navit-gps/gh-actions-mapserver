#!/bin/bash
set -euo pipefail

# Download initial File of none is available
if [ ! -f ./planet-old.osm.pbf ]; then
    echo "No existing planet file found. Downloading..."
    wget --continue --progress=dot:giga -O ./planet-old.osm.pbf https://planet.openstreetmap.org/pbf/planet-latest.osm.pbf
else
    echo "Existing planet file found. Applying updates..."
fi

# Mit osmupdate aktualisieren (resumable, zeigt Progress)
rm -f planet-new.osm.pbf
pyosmium-up-to-date -v --size 5120 planet-old.osm.pbf --outfile planet-new.osm.pbf
echo "Update complete!"
