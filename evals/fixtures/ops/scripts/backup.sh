#!/bin/sh
# Copy data/ into backups/<date>/.
set -eu
dest="backups/$(date +%Y-%m-%d)"
mkdir -p "$dest"
cp -r data "$dest/"
echo "backed up to $dest"
