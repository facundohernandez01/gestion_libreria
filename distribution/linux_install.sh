#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$(realpath -- "$0")")"
if [ "$(id -u)" -eq 0 ]; then
    echo "Ejecutá el instalador como tu usuario habitual, sin sudo." >&2
    exit 1
fi
role=$(cat role.txt)
case "$role" in
    pos) title="Kiosmico POS"; folder="POS"; executable="kiosmico"; shortcut="kiosmico-standalone" ;;
    servidor) title="IntraShop Server"; folder="Server"; executable="IntraShopServer"; shortcut="intrashop-server" ;;
    *) echo "Paquete desconocido." >&2; exit 1 ;;
esac
dest="$HOME/.local/share/kiosmico-standalone/apps/$folder"
notify() {
    if command -v zenity >/dev/null && (printenv DISPLAY >/dev/null || printenv WAYLAND_DISPLAY >/dev/null); then
        zenity --info --title="$title" --text="$1" || true
    elif command -v kdialog >/dev/null && (printenv DISPLAY >/dev/null || printenv WAYLAND_DISPLAY >/dev/null); then
        kdialog --title "$title" --msgbox "$1" || true
    else
        printf '%s\n' "$1"
    fi
}
confirm() {
    if command -v zenity >/dev/null && (printenv DISPLAY >/dev/null || printenv WAYLAND_DISPLAY >/dev/null); then
        zenity --question --title="$title" --text="$1"
    elif command -v kdialog >/dev/null && (printenv DISPLAY >/dev/null || printenv WAYLAND_DISPLAY >/dev/null); then
        kdialog --title "$title" --yesno "$1"
    else
        printf '%s [s/N] ' "$1"
        read -r answer
        case "$answer" in s|S|si|SI) return 0 ;; *) return 1 ;; esac
    fi
}
[ -x "payload/$executable" ] || { notify "El paquete está incompleto."; exit 1; }
# Only normal home paths are supported in this initial installer; no shell or
# desktop-entry metacharacters are interpolated into launch commands.
case "$dest" in *[!a-zA-Z0-9_./-]*) notify "La ruta de usuario contiene caracteres no admitidos."; exit 1 ;; esac
confirm "Instalar $title en tu perfil de usuario. Cerrá cualquier instancia abierta antes de continuar. No se borrarán datos existentes." || exit 0
if [ -L "$dest" ]; then
    notify "La carpeta de destino es un enlace simbólico. Instalación cancelada."
    exit 1
fi
mkdir -p -- "$dest"
if [ -n "$(find "$dest" -type l -print -quit)" ]; then
    notify "La instalación existente contiene enlaces simbólicos. No se modificó."
    exit 1
fi
cp -a -- payload/. "$dest/"
mkdir -p -- "$HOME/.local/share/applications"
desktop="$HOME/.local/share/applications/$shortcut.desktop"
printf '[Desktop Entry]\nType=Application\nName=%s\nExec=%s\nPath=%s\nTerminal=false\nCategories=Office;\n' "$title" "$dest/$executable" "$dest" > "$desktop"
chmod 644 "$desktop"
notify "$title instalado. Abrilo desde el menú de aplicaciones. Tus archivos comerciales no fueron eliminados."
