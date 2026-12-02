#!/bin/bash
set -euo pipefail

# Gwenview telepítése
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y gwenview

# Gwenview desktop fájl ellenőrzése
GWENVIEW_DESKTOP="/usr/share/applications/org.kde.gwenview.desktop"

if [[ ! -f "$GWENVIEW_DESKTOP" ]]; then
    echo "Hiba: nem található: $GWENVIEW_DESKTOP" >&2
    exit 1
fi

# Rendszerszintű MIME-alapértelmezések
MIMEFILE="/etc/xdg/mimeapps.list"

touch "$MIMEFILE"

# Meglévő Gwenview-bejegyzések eltávolítása, hogy ne legyen duplikáció
sed -i '/^image\/\(png\|jpeg\|gif\|webp\|bmp\|tiff\|svg+xml\|heif\|avif\)=org\.kde\.gwenview\.desktop$/d' "$MIMEFILE"

# A [Default Applications] szekció biztosítása
if ! grep -q '^\[Default Applications\]' "$MIMEFILE"; then
    printf '\n[Default Applications]\n' >> "$MIMEFILE"
fi

# Gwenview beállítása alapértelmezett képnézegetőnek
for mime in \
    image/png \
    image/jpeg \
    image/gif \
    image/webp \
    image/bmp \
    image/tiff \
    image/svg+xml \
    image/heif \
    image/avif
do
    if grep -q "^${mime}=" "$MIMEFILE"; then
        sed -i "s|^${mime}=.*|${mime}=org.kde.gwenview.desktop|" "$MIMEFILE"
    else
        sed -i "/^\[Default Applications\]/a ${mime}=org.kde.gwenview.desktop" "$MIMEFILE"
    fi
done

# Asztali alkalmazás-adatbázis frissítése
update-desktop-database /usr/share/applications 2>/dev/null || true

echo "A Gwenview rendszerszinten alapértelmezett képnézegetőként lett beállítva."