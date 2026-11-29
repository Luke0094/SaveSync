#!/usr/bin/env bash
# ============================================================
#  SaveSync — build a self-contained AppImage (Linux)
#
#  Usage:  ./packaging/build_appimage.sh [--keep-appdir]
#  Output: dist/SaveSync-<version>-<arch>.AppImage
#
#  Needs: python3 >= 3.10 with the project's dependencies, and
#         appimagetool. If appimagetool is not on PATH the script
#         downloads the official release binary into build/ and uses
#         that — nothing is installed system-wide.
# ============================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${HERE}/.." && pwd)"
BUILD="${ROOT}/build/appimage"
APPDIR="${BUILD}/SaveSync.AppDir"
KEEP_APPDIR=0
[ "${1:-}" = "--keep-appdir" ] && KEEP_APPDIR=1

say() { printf '\n\033[1;32m==>\033[0m %s\n' "$1"; }
die() { printf '\n\033[1;31m!!\033[0m %s\n' "$1" >&2; exit 1; }

[ "$(uname -s)" = "Linux" ] || die "AppImages are built on Linux; this is $(uname -s)."

# ── interpreter ─────────────────────────────────────────────────────────
# SAVESYNC_PYTHON names one explicitly. Build machines commonly have
# several — a system python, a pyenv one, the virtualenv that actually
# holds PySide6 — and "whichever comes first on PATH" is the wrong answer
# often enough to be worth an override. /opt/ssenv is tried before the bare
# python3/python fallback for exactly that reason: on this build host, the
# plain "python3" on PATH has PyInstaller and PySide6 (so the checks below
# alone don't catch it) but not numpy/numba/lz4, and PyInstaller does not
# fail the build over a hiddenimport it can't resolve -- it silently drops
# the module (core.engines.wolf_lz4, in this case) and everything that
# imports it, and exits 0. /opt/ssenv is where requirements.txt is actually
# installed, so it is what "just run the script" should mean here.
PY="${SAVESYNC_PYTHON:-}"
for cand in /opt/ssenv/bin/python3 python3 python; do
    [ -n "${PY}" ] && break
    if command -v "${cand}" >/dev/null 2>&1 \
       && "${cand}" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
        PY="${cand}"; break
    fi
done
[ -n "${PY}" ] || die "no Python >= 3.10 on PATH"

"${PY}" -c 'import PyInstaller' 2>/dev/null \
    || die "PyInstaller is not installed for ${PY} (pip install pyinstaller)"
"${PY}" -c 'import PySide6' 2>/dev/null \
    || die "PySide6 is not installed for ${PY} (pip install -r requirements.txt)"
# core.engines.wolf_lz4 imports numpy and lz4 unconditionally (numba is the
# only soft one there, with its own try/except fallback). If ${PY} doesn't
# have them, PyInstaller does NOT fail the build over it -- it just quietly
# drops that whole module, and everything that imports it, from the frozen
# app and exits 0. That shipped a real AppImage with no Wolf RPG save
# support at all and no error anywhere, from running this script with a
# plain system python3 instead of the venv that actually has requirements.txt
# installed -- so this checks it explicitly rather than trusting a silent,
# much-smaller build to mean "smaller," not "broken".
"${PY}" -c 'import numpy' 2>/dev/null \
    || die "numpy is not installed for ${PY} (pip install -r requirements.txt) -- without it PyInstaller silently drops core.engines.wolf_lz4 (Wolf RPG saves) rather than failing the build"
"${PY}" -c 'import lz4' 2>/dev/null \
    || die "lz4 is not installed for ${PY} (pip install -r requirements.txt) -- without it PyInstaller silently drops core.engines.wolf_lz4 (Wolf RPG saves) rather than failing the build"

# The same silent drop, for the P2P feature (friends, chat, transfers): core.p2p
# imports libtorrent lazily and cryptography inside functions, so a build host
# without them freezes an app whose P2P simply is not there - and exits 0.
"${PY}" -c 'import libtorrent' 2>/dev/null \
    || die "libtorrent is not installed for ${PY} (pip install -r requirements.txt) -- without it PyInstaller silently drops P2P transfer and friends rather than failing the build"
"${PY}" -c 'import cryptography, yaml' 2>/dev/null \
    || die "cryptography / PyYAML are not installed for ${PY} (pip install -r requirements.txt) -- the friends' keys and the Borderlands save format need them"
# Qt Multimedia plays a received video inside the chat; without the module in
# PySide6 the build still succeeds and the Play button is just never there.
"${PY}" -c 'from PySide6 import QtMultimedia, QtMultimediaWidgets' 2>/dev/null \
    || die "PySide6 has no QtMultimedia / QtMultimediaWidgets for ${PY} (pip install -r requirements.txt) -- chat videos would have no Play button"

VERSION="$("${PY}" - <<'PYEOF'
import re, pathlib
src = pathlib.Path("core/constants.py").read_text(encoding="utf-8")
m = re.search(r'APP_VERSION\s*=\s*["\']([^"\']+)', src)
print(m.group(1) if m else "0.0.0")
PYEOF
)"
ARCH="$(uname -m)"
say "SaveSync ${VERSION} — ${ARCH}"

# ── 0. the Tor program (private mode runs it, see core/p2p/tor.py) ──────
# Fetched from the Tor Project and checked against a pinned SHA-256; it travels inside
# the AppImage, nothing is installed on the user's PC.
cd "${ROOT}"
if [ ! -x "vendor/tor/linux-x86_64/tor" ]; then
    say "Tor (vendor/tor/linux-x86_64)"
    "${PY}" tools/fetch_tor.py linux-x86_64 \
        || die "could not fetch the Tor program (tools/fetch_tor.py): private mode would be missing from this AppImage"
fi

# ── 1. freeze ───────────────────────────────────────────────────────────
say "PyInstaller (onedir)"
cd "${ROOT}"
"${PY}" -m PyInstaller --clean --noconfirm \
    --distpath "${BUILD}/dist" --workpath "${BUILD}/work" \
    "${HERE}/savesync-linux.spec"

[ -x "${BUILD}/dist/savesync/savesync" ] \
    || die "PyInstaller produced no executable at ${BUILD}/dist/savesync/savesync"

# ── 2. lay out the AppDir ───────────────────────────────────────────────
say "AppDir"
rm -rf "${APPDIR}"
mkdir -p "${APPDIR}/usr/bin" \
         "${APPDIR}/usr/share/applications" \
         "${APPDIR}/usr/share/icons/hicolor/256x256/apps"

cp -a "${BUILD}/dist/savesync/." "${APPDIR}/usr/bin/"

# The AppStream id: the .desktop file is installed under it - appimagetool looks the metadata up by the .desktop's
# name, and appstreamcli (which appimagetool runs, and stops on any warning of) wants it named after the id.
APP_ID="io.github.luke0094.savesync"

install -m 755 "${HERE}/AppRun"             "${APPDIR}/AppRun"
install -m 644 "${HERE}/savesync.desktop"   "${APPDIR}/${APP_ID}.desktop"
install -m 644 "${HERE}/savesync.desktop"   "${APPDIR}/usr/share/applications/${APP_ID}.desktop"
install -m 644 "${ROOT}/assets/icon.png"    "${APPDIR}/savesync.png"
install -m 644 "${ROOT}/assets/icon.png"    "${APPDIR}/usr/share/icons/hicolor/256x256/apps/savesync.png"

# AppStream metadata (software centres, appimagetool's check): this version, built today.
mkdir -p "${APPDIR}/usr/share/metainfo"
sed -e "s/@VERSION@/${VERSION}/" -e "s/@DATE@/$(date -u +%Y-%m-%d)/" \
    "${HERE}/savesync.metainfo.xml" > "${APPDIR}/usr/share/metainfo/${APP_ID}.appdata.xml"

# ── fonts ───────────────────────────────────────────────────────────────
# Bundled, and not left to the host. Measured on a clean Ubuntu 24.04: with
# no emoji font installed every icon in the interface (folder, disk, bin,
# refresh) renders as an empty box, and with no CJK font a Japanese title
# or path does the same — which for a library of visual novels is most of
# it. A self-contained build that looks broken on a machine that happens to
# lack two font packages is not self-contained.
#
# Skipped with a word when the build host has not got them, rather than
# failing: the AppImage still works, it just falls back to whatever the
# user's system provides.
say "fonts"
FONT_DIR="${APPDIR}/usr/share/fonts/truetype/savesync"
mkdir -p "${FONT_DIR}"
FOUND_FONTS=0
FONT_SOURCES="
/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf
/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc
/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc
/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc
"
for font in ${FONT_SOURCES}; do
    if [ -f "${font}" ]; then
        cp -f "${font}" "${FONT_DIR}/" && FOUND_FONTS=$((FOUND_FONTS + 1))
    fi
done
if [ "${FOUND_FONTS}" -eq 0 ]; then
    rmdir "${FONT_DIR}" 2>/dev/null || true
    echo "   no Noto emoji/CJK font on this build host — the AppImage will"
    echo "   use whatever the target system has. Install"
    echo "   fonts-noto-color-emoji and fonts-noto-cjk, then rebuild."
else
    echo "   bundled ${FOUND_FONTS} font file(s)"
fi

# appimagetool insists on both, and gives an unhelpful error when either is
# missing — checked here so the message names the file.
[ -f "${APPDIR}/${APP_ID}.desktop" ] || die "AppDir has no .desktop at its root"
[ -f "${APPDIR}/savesync.png" ]     || die "AppDir has no icon at its root"

# ── 3. appimagetool ─────────────────────────────────────────────────────
TOOL="$(command -v appimagetool || true)"
if [ -z "${TOOL}" ]; then
    TOOL="${ROOT}/build/appimagetool-${ARCH}.AppImage"
    if [ ! -x "${TOOL}" ]; then
        say "fetching appimagetool"
        URL="${APPIMAGETOOL_URL:-https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-${ARCH}.AppImage}"
        mkdir -p "${ROOT}/build"
        if command -v curl >/dev/null 2>&1; then
            curl -fL --retry 3 -o "${TOOL}" "${URL}"
        elif command -v wget >/dev/null 2>&1; then
            wget -O "${TOOL}" "${URL}"
        else
            die "neither curl nor wget available, and appimagetool is not on PATH"
        fi
        chmod +x "${TOOL}"
    fi
    # A downloaded program is run below: check it. APPIMAGETOOL_SHA256 (and APPIMAGETOOL_URL to fetch a fixed release
    # instead of "continuous") pins it; without one, its hash is printed so it can be pinned for the next build.
    if command -v sha256sum >/dev/null 2>&1; then
        GOT="$(sha256sum "${TOOL}" | cut -d' ' -f1)"
        if [ -n "${APPIMAGETOOL_SHA256:-}" ]; then
            [ "${GOT}" = "${APPIMAGETOOL_SHA256}" ] || { rm -f "${TOOL}"; die "appimagetool checksum mismatch (got ${GOT})"; }
            say "appimagetool checksum verified"
        else
            say "WARNING: appimagetool not pinned - sha256 ${GOT}; set APPIMAGETOOL_SHA256 to verify it on the next build"
        fi
    fi
fi

# FUSE is not available in every container. appimagetool can run without
# it once extracted, which is what --appimage-extract-and-run does.
export APPIMAGE_EXTRACT_AND_RUN=1

say "appimagetool"
mkdir -p "${ROOT}/dist"
OUT="${ROOT}/dist/SaveSync-${VERSION}-${ARCH}.AppImage"
rm -f "${OUT}"
ARCH="${ARCH}" "${TOOL}" "${APPDIR}" "${OUT}"

[ -f "${OUT}" ] || die "appimagetool produced no file"
chmod +x "${OUT}"

if [ "${KEEP_APPDIR}" -eq 0 ]; then
    rm -rf "${BUILD}/dist" "${BUILD}/work"
fi

say "done"
printf '   %s  (%s)\n\n' "${OUT}" "$(du -h "${OUT}" | cut -f1)"
printf 'Run it with:  %s\n' "${OUT}"
printf 'Wayland/X11 is chosen by Qt; force one with SAVESYNC_QT_PLATFORM=xcb\n'
