#!/usr/bin/env bash
set -euo pipefail
# Supports Debian/Ubuntu-based images. Run once per fresh container.
ready=true
command -v libreoffice >/dev/null || ready=false
for package in libpango-1.0-0 libpangoft2-1.0-0 fonts-liberation fonts-dejavu-core; do
    [[ "$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)" == "install ok installed" ]] || ready=false
done
if $ready; then exit 0; fi
if ! command -v apt-get >/dev/null; then
    echo "Install LibreOffice Writer, Pango and Liberation/DejaVu fonts using your distribution package manager." >&2
    exit 1
fi
if [[ "$(id -u)" == 0 ]]; then
    APT=(apt-get)
elif command -v sudo >/dev/null && sudo -n true; then
    APT=(sudo -n apt-get)
else
    echo "Root or non-interactive sudo required for system dependencies." >&2
    exit 1
fi
"${APT[@]}" update -qq
DEBIAN_FRONTEND=noninteractive "${APT[@]}" install -y -qq --no-install-recommends \
    libreoffice-writer fonts-liberation fonts-dejavu-core \
    libpango-1.0-0 libpangoft2-1.0-0
