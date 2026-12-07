#!/bin/bash

set -xeu

export LC_ALL=C

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOT_PIOREACTOR="${1:-/home/pioreactor/.pioreactor}"
CONFIG="$DOT_PIOREACTOR/config.ini"

install -d -o pioreactor -g www-data -m 0755 "$DOT_PIOREACTOR/ui/charts" "$DOT_PIOREACTOR/exportable_datasets"
# The growth-rate and normalized-OD charts gain the auxiliary OD device overlays.
for chart in 01_implied_growth_rate.yaml 04_normalized_od.yaml 11_tvp_optical_density.yaml 12_tvp_density.yaml; do
    install -o pioreactor -g www-data -m 0644 "$SCRIPT_DIR/$chart" "$DOT_PIOREACTOR/ui/charts/$chart"
done
install -o pioreactor -g www-data -m 0644 "$SCRIPT_DIR/29_aux_od_readings.yaml" \
    "$DOT_PIOREACTOR/exportable_datasets/29_aux_od_readings.yaml"

# Hidden by default; keep any choice the user already made.
for key in tvp_optical_density tvp_density; do
    if ! sudo -u pioreactor /opt/pioreactor/venv/bin/crudini --get "$CONFIG" ui.overview.charts "$key" >/dev/null 2>&1; then
        sudo -u pioreactor /opt/pioreactor/venv/bin/crudini --set "$CONFIG" ui.overview.charts "$key" 0
    fi
done
