# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for SaveSync.

Build command:
    pyinstaller savesync.spec

Output: dist/SaveSync-<version>-win-<arch>.exe (e.g. SaveSync-1.4.1-win-AMD64.exe)

La limitazione della singola istanza viene gestita su TRE livelli indipendenti (Defense in Depth):
  1. Livello Tcl (nello script di Splash) — Eseguito DURANTE l'estrazione dei file temporanei, prima che Python esista.
     Utilizza un file di lock con controllo PID (evitando l'apertura di porte TCP).
  2. Livello runtime_splash_hook.py — Eseguito subito dopo l'estrazione completa e immediatamente prima di caricare main.py.
     Utilizza un Named Mutex nativo su Windows e flock su sistemi Unix (meccanismo autoritativo definitivo).
  3. Livello main.py (_acquire_lock) — Meccanismo di fallback per quando l'applicazione viene eseguita direttamente dai sorgenti.
"""
import re
import sys
import sys as _sys
import platform as _platform
from pathlib import Path
import PyInstaller.building.splash_templates as _splash_tpl

block_cipher = None
ROOT = Path(SPECPATH)

# Same versioned-name shape as the AppImage side (packaging/build_appimage.sh
# names its output SaveSync-<version>-<arch>.AppImage from this same
# APP_VERSION constant) so both builds are recognizable as the same release
# sitting side by side in dist/, not a mystery "SaveSync.exe" next to a
# versioned AppImage.
_version_src = (ROOT / 'core' / 'constants.py').read_text(encoding='utf-8')
_version_match = re.search(r'APP_VERSION\s*=\s*["\']([^"\']+)', _version_src)
APP_VERSION = _version_match.group(1) if _version_match else '0.0.0'
_name_match = re.search(r'APP_NAME\s*=\s*["\']([^"\']+)', _version_src)
APP_NAME = _name_match.group(1) if _name_match else 'SaveSync'
_WIN_ARCH = _platform.machine() or 'x64'          # e.g. AMD64 — uname -m's Windows counterpart
EXE_NAME = f'SaveSync-{APP_VERSION}-win-{_WIN_ARCH}'
print(f"[spec] SaveSync {APP_VERSION} — win-{_WIN_ARCH}")

# ── Controllo Tcl Singola Istanza (Iniettato direttamente nello splash script) ──
# Il processo Python principale (tramite runtime_splash_hook) mantiene aperto un handle sul file sentinella.
# Su sistemi Windows, un file aperto in modalità esclusiva non può essere eliminato: usiamo questa proprietà
# tentando un comando `file delete`. Se fallisce, un'altra istanza è attiva -> mostra l'errore e termina.
# Questo approccio è puramente Tcl, non alloca porte di rete ed è istantaneo.

_single_instance_tcl = r"""
set _sentinel ""
if {$::tcl_platform(platform) eq "windows"} {
    catch {set _sentinel [file join $::env(APPDATA) "SaveSync" ".savesync.running"]}
} else {
    catch {
        if {[info exists ::env(XDG_DATA_HOME)] && $::env(XDG_DATA_HOME) ne ""} {
            set _sentinel [file join $::env(XDG_DATA_HOME) "SaveSync" ".savesync.running"]
        } else {
            set _sentinel [file join $::env(HOME) ".local" "share" "SaveSync" ".savesync.running"]
        }
    }
}

if {$_sentinel ne ""} {
    set _already_running 0

    if {[file exists $_sentinel]} {
        # Tenta l'eliminazione: fallisce su Windows se l'handle è bloccato da un'altra istanza attiva
        if {[catch {file delete $_sentinel}]} {
            set _already_running 1
        }
    }

    # Running - but another version (or one from before .savesync.version: 1.5.3 and earlier) is left to Python,
    # which asks whether to close it when this one is newer (instance_handoff.py). The sentinel is that copy's and
    # is left as it is.
    set _left_to_python 0
    if {$_already_running} {
        set _running_version ""
        catch {
            set _vfh [open [file join [file dirname $_sentinel] ".savesync.version"] r]
            set _running_version [string trim [read $_vfh]]
            close $_vfh
        }
        if {$_running_version ne "@APP_VERSION@"} {
            set _already_running 0
            set _left_to_python 1
        }
    }

    if {$_already_running} {
        package require Tk
        wm withdraw .

        set _msg "SaveSync is already running.\nCheck the system tray."
        set _lang "en"
        set _cfg ""

        if {$::tcl_platform(platform) eq "windows"} {
            catch {set _cfg [file join $::env(APPDATA) "SaveSync" "config.json"]}
        } else {
            catch {set _cfg [file join $::env(HOME) ".local" "share" "SaveSync" "config.json"]}
        }

        if {$_cfg ne "" && [file exists $_cfg]} {
            catch {
                set _fh [open $_cfg r]
                set _data [read $_fh]
                close $_fh
                if {[regexp {"language"\s*:\s*"([^"]*)"} $_data -> _lang]} {}
            }
        }

        switch -exact -- $_lang {
            it  {set _msg "SaveSync è già in esecuzione.\nControlla la system tray."}
            es  {set _msg "SaveSync ya está en ejecución.\nRevisa la bandeja del sistema."}
            fr  {set _msg "SaveSync est déjà en cours d'exécution.\nVérifiez la barre des tâches."}
            de  {set _msg "SaveSync läuft bereits.\nÜberprüfen Sie die Taskleiste."}
            pt  {set _msg "SaveSync já está em execução.\nVerifique a bandeja do sistema."}
        }

        tk_messageBox -type ok -icon warning -title "SaveSync" -message $_msg
        exit 1
    }

    # Crea il file sentinella e mantiene l'handle aperto per tutta la vita del processo.
    # Impedisce la cancellazione o la sovrascrittura da parte di processi paralleli.
    if {!$_left_to_python} {
        catch {
            file mkdir [file dirname $_sentinel]
            set ::_savesync_sentinel_fh [open $_sentinel w]
            puts $::_savesync_sentinel_fh [pid]
            flush $::_savesync_sentinel_fh
            # NOTA: Non chiudere l'handle, deve rimanere allocato fino alla chiusura dell'app
        }
    }
}
""".replace("@APP_VERSION@", APP_VERSION)     # (not format(): the script is full of braces)

_datas = [
    (str(ROOT / 'i18n' / 'locales'), 'i18n/locales'),
    (str(ROOT / 'sync' / 'app_credentials.py'), 'sync'),
    (str(ROOT / 'assets' / 'splash.png'), 'assets'),
    (str(ROOT / 'assets' / 'splash_animated.gif'), 'assets'),
    (str(ROOT / 'assets' / 'icon.ico'), 'assets'),
    (str(ROOT / 'assets' / 'icon.png'), 'assets'),
]

# The Tor program that private mode runs (core.p2p.tor), fetched and checked by
# tools/fetch_tor.py. Data, not a binary: PyInstaller would try to trace its libraries.
# Without it the build still works and private mode says the program is missing.
_TOR_DIR = ROOT / 'vendor' / 'tor' / 'windows-x86_64'
if (_TOR_DIR / 'tor.exe').is_file():
    _datas.append((str(_TOR_DIR), 'tor'))
else:
    print('WARNING: vendor/tor/windows-x86_64 is missing - private mode will not work in this build '
          '(python tools/fetch_tor.py windows-x86_64)')

from PyInstaller.utils.hooks import (collect_submodules as _collect_submodules,
                                     collect_dynamic_libs as _collect_dynamic_libs)

# Themes are found by scanning ui.styles at runtime (see
# ui/styles/theme.py::_discover_themes), so nothing imports a new theme
# module by name and PyInstaller's analysis would never see it. Collecting
# the whole package is what lets "drop a module in ui/styles" keep working
# in a frozen build instead of only from source.
_THEME_MODULES = _collect_submodules('ui.styles')

# libtorrent (core.p2p.transfer) is a compiled C++ extension with no
# official PyInstaller hook — unlike numpy/numba/lz4 above, nothing here
# already pulls its binary dependencies in, so they are collected
# explicitly the same defensive way the hiddenimports list below covers
# every lazy-imported package this project relies on.
_LIBTORRENT_BINARIES = _collect_dynamic_libs('libtorrent')

# Qt Multimedia's FFmpeg backend. PyInstaller bundles the plugin
# (plugins/multimedia/ffmpegmediaplugin.dll, via the QtMultimedia hiddenimport
# below) but NOT the libraries that plugin loads: avcodec, avformat, avutil,
# swresample and swscale, which sit beside Qt6Multimedia.dll. The one copy of
# them the build had came from a stray PyQt6 folder, where the plugin never
# looks, so a video in a friend's chat played from source and did nothing from
# the .exe. Taken from the PySide6 that is being built, into the same folder
# as Qt6Multimedia.dll.
import PySide6 as _pyside6
_PYSIDE6_DIR = Path(_pyside6.__file__).resolve().parent
_FFMPEG_BINARIES = [
    (str(_dll), 'PySide6')
    for _pat in ('avcodec-*.dll', 'avformat-*.dll', 'avutil-*.dll',
                 'swresample-*.dll', 'swscale-*.dll')
    for _dll in sorted(_PYSIDE6_DIR.glob(_pat))
]
if len(_FFMPEG_BINARIES) < 5:
    print(f'WARNING: only {len(_FFMPEG_BINARIES)} of the 5 FFmpeg libraries were found next to '
          f'PySide6 ({_PYSIDE6_DIR}) - video in the friends chat will not play in this build')

a = Analysis(
    [str(ROOT / 'main.py')],
    pathex=[str(ROOT)],
    binaries=_LIBTORRENT_BINARIES + _FFMPEG_BINARIES,
    datas=_datas,
    hiddenimports=_THEME_MODULES + [
        'core', 'core.config_transfer', 'core.config_manager', 'core.library',
        'core.backup', 'core.monitor', 'core.watcher', 'core.credentials',
        'core.machine', 'core.save_detector', 'core.startup', 'core.constants',
        'core.resolvers', 'core.game_api', 'core.win_open_files',
        # Save editor + engine codecs (lazy-imported inside format handlers —
        # listed so a frozen build cannot drop one that analysis skipped).
        'core.save_editor', 'core.save_editor.save_editor',
        'core.save_editor.save_hold', 'core.save_editor.base',
        'core.save_editor.json_format', 'core.save_editor.xml_format',
        'core.save_editor.playerprefs_format', 'core.save_editor.naninovel_format',
        'core.save_editor.lzstring_json_format',
        'core.save_editor.rpgmaker_mv_format',
        'core.save_editor.rpgmaker_mz_format',
        'core.save_editor.sugarcube_format',
        'core.save_editor.lcf_format',
        'core.save_editor.rubymarshal_format', 'core.save_editor.keyvalue_format',
        'core.save_editor.gvas_format', 'core.save_editor.renpy_format',
        'core.save_editor.sol_format', 'core.save_editor.qsp_format',
        'core.save_editor.es3_format', 'core.save_editor.rags_format',
        'core.save_editor.kirikiri_format',
        'core.save_editor.wolf_format', 'core.save_editor.alicesoft_format',
        'core.save_editor.artemis_format', 'core.save_editor.tyrano_format',
        'core.save_editor.tads_rec_format', 'core.save_editor.sqlite_format',
        'core.save_editor.steamid_aes_format',
        # Decryptors (moved under crypt/)
        'core.save_editor.crypt', 'core.save_editor.crypt.es3',
        'core.save_editor.crypt.game_keys', 'core.save_editor.crypt.unityfs',
        'core.save_editor.crypt.unreal_crypt', 'core.save_editor.crypt.wolf',
        'core.save_editor.crypt.wolf_lz4', 'core.save_editor.wolf_lz4_format',
        'core.save_editor.crypt.recipes', 'core.save_editor.recipe_format',
        'core.save_editor.crypt.steamid_aes',
        'core.save_editor.crypt.steamid_aes_recipes',
        # SteamIdAesFormat's YAML parsing: lazy-imported (see that module),
        # same reason as the crypto/numba entries elsewhere in this list.
        'yaml',
        'core.engines', 'core.engines.game_engine',
        'core.engines.alicesoft', 'core.engines.artemis',
        'core.engines.gvas', 'core.engines.kirikiri',
        'core.engines.lcf', 'core.engines.rpgmaker', 'core.engines.lzstring',
        'core.engines.naninovel', 'core.engines.qsp',
        'core.engines.rags', 'core.engines.renpy', 'core.engines.renpy_save',
        'core.engines.rubymarshal', 'core.engines.sol', 'core.engines.tyrano',
        'core.engines.wolf', 'core.engines.wolf_lz4', 'core.engines.sqlite_db',
        'core.engines.playerprefs', 'core.engines.tads',
        'core.engines.keyvalue', 'core.engines.xml_save',
        # P2P save transfer: libtorrent itself (native extension, lazy-
        # imported inside core.p2p.transfer for the same reason as every
        # other heavy/optional dependency in this list) plus the dialogs
        # that only ever get imported on demand when the sidebar/backup-row
        # buttons that open them are actually clicked.
        'libtorrent', 'core.p2p', 'core.p2p.transfer', 'core.p2p.paths',
        'core.p2p.secret', 'core.p2p.friends', 'core.p2p.friend_net',
        'core.p2p.markup', 'core.p2p.attachments', 'core.p2p.proxy', 'core.p2p.tls',
        'core.p2p.tor', 'core.p2p.tor_link', 'core.p2p.tor_friends',
        'ui.p2p_friends_service', 'ui.dialogs.p2p_friends_dialog', 'ui.dialogs.p2p_friends_reset', 'ui.dialogs.p2p_send_flow',
        'ui.dialogs.p2p_link_dialog', 'ui.widgets.safe_image', 'ui.widgets.safe_video', 'ui.widgets.stream_device',
        # (played by Qt Multimedia, imported only when a video is played: the
        # FFmpeg backend plugin rides along with it)
        'PySide6.QtMultimedia', 'PySide6.QtMultimediaWidgets',
        'ui.widgets.count_badge',
        'ui.dialogs.p2p_receive_dialog', 'ui.dialogs.p2p_send_dialog',
        'ui.dialogs.p2p_send_confirm_dialog',
        'ui.pages.cheats_page',
        'sync.local_provider',
        'sync.google_drive', 'sync.onedrive_provider', 'sync.dropbox_provider',
        'sync.webdav_provider', 'sync.rclone_provider', 'sync.app_credentials',
        'ui.main_window', 'ui.overlay', 'ui.dialogs.add_game_dialog',
        # exclusive-fullscreen support (Windows): the presenter is imported by the overlay and the pins; the pin
        # mirror is imported inside a function, only when a game is in exclusive fullscreen
        'ui.exclusive_presenter', 'ui.pin_mirror', 'ui.exclusive_app', 'ui.win_band_hook',
        'ui.exclusive_session', 'ui.exclusive_keys',
        'ui.dialogs.auto_scan_dialog', 'ui.dialogs.conflict_dialog',
        'ui.dialogs.cloud_verify_dialog', 'ui.dialogs.restore_dialog',
        'ui.dialogs.config_import_dialog', 'ui.dialogs.credits_dialog',
        'ui.pages.overview_page',
        'ui.pages.library_page', 'ui.pages.sync_page', 'ui.pages.backups_page',
        'ui.pages.settings_page', 'ui.widgets.hotkey_edit',
        'ui.widgets.file_list_widget', 'ui.styles.theme',
        'ui.styles.arrow_icons', 'ui.splash_screen',
        # ui.styles.arrow_icons never imports QtSvg directly — it writes SVG
        # files to disk and references them from QSS via image: url(...),
        # letting Qt's own image-plugin dispatch decode them at paint time.
        # PyInstaller's plugin collector ties the imageformats/qsvg plugin to
        # the QtSvg module specifically (it does NOT bundle every file under
        # plugins/imageformats/ just because QtGui is used — qsvg.dll links
        # against Qt6Svg.dll, which is only pulled in when QtSvg itself is
        # seen as used). With nothing in the app ever importing QtSvg, a
        # frozen build silently drops both Qt6Svg.dll and qsvg.dll, so every
        # chevron/arrow icon (candidate-preview, image carousel, tag nav,
        # exe-version picker) paints as an empty rectangle — works fine from
        # source (full pip install has every plugin on disk) but breaks only
        # in the .exe. This hiddenimport is what pulls both in.
        'PySide6.QtSvg',
        'hotkeys', 'pynput', 'pynput.keyboard._win32', 'pynput.mouse._win32',
        'i18n', 'dateutil', 'dateutil.parser',
        'keyring.backends', 'keyring.backends.Windows',
        'google.auth.transport.requests', 'google_auth_oauthlib.flow',
        'googleapiclient.discovery', 'cryptography.hazmat.primitives.ciphers.aead',
        # core.save_editor.crypt.steamid_aes: PKCS7 padding for SteamID-keyed
        # saves — a submodule this codebase had not exercised before, same
        # caution as the aead entry right above it.
        'cryptography.hazmat.primitives.padding',
        # core.p2p: HKDF / Ed25519 (secret.py), X25519 / scrypt (friends.py) and the
        # TLS certificates (tls.py) are lazy-imported inside functions - same caution.
        'cryptography.hazmat.primitives.kdf.hkdf', 'cryptography.hazmat.primitives.kdf.scrypt',
        'cryptography.hazmat.primitives.asymmetric.x25519', 'cryptography.hazmat.primitives.asymmetric.ed25519',
        'cryptography.hazmat.primitives.serialization', 'cryptography.x509',
        'PIL', 'pillow_avif', 'jaraco.functools', 'jaraco.context', 'jaraco.text',
        # core.engines.wolf_lz4: lz4.block decompresses/recompresses the
        # payload, numpy vectorises its seed search, numba JIT-compiles
        # that same search roughly 3-4x faster when present — all three
        # lazy-imported inside the module, same reason as the crypto
        # entries above (numba's own import is try/except, but is a real
        # requirements.txt dependency now, so analysis needs to see it
        # too). core.save_editor.crypt.recipes additionally lazy-imports
        # lz4.frame (never lz4.block — a generic recipe has no out-of-band
        # size to give a block decoder).
        'lz4', 'lz4.block', 'lz4.frame', 'numpy', 'numba',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[str(ROOT / 'runtime_splash_hook.py')],
    # numpy used to be excluded here as unused dead weight — it is not
    # anymore, see core.engines.wolf_lz4's seed search above.
    excludes=['matplotlib', 'scipy', 'cv2', 'pytest'],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

# ─────────────────────────────────────────────────────────────────────────────
# Splash Screen: animato e dimensionato in base al DPI dello schermo
# ─────────────────────────────────────────────────────────────────────────────
# La logica vive in packaging/splash_frames.py, condivisa con lo spec Linux:
# stessa GIF, stessa tecnica Tcl, stessa regola di scala. Qui restano solo
# il controllo di istanza singola (sopra) e la configurazione di Splash().
#
# I fotogrammi vengono preparati a piu` scale in fase di build e quella
# giusta viene scelta a runtime da `larghezza monitor / 2560` — la stessa
# regola con cui l'applicazione scala il resto dell'interfaccia. Prima la
# dimensione era fissa a 480x300: corretta a 4K con scaling 150% (dove Tk
# non e` DPI-aware e Windows la stira di 1.5), troppo piccola a 4K al 100%
# e troppo grande a 1080p.
_sys.path.insert(0, str(ROOT / 'packaging'))
import splash_frames as _splash_frames               # noqa: E402

_frame0_path = ROOT / 'assets' / 'splash.png'
_gif_animation_tcl = ""

_sets, _delay_ms, _frame0 = _splash_frames.build_frames(
    ROOT / 'assets' / 'splash_animated.gif',
    ROOT / 'build' / '_splash_frame0_runtime.png',
)
if _sets:
    _frame0_path = _frame0
    _gif_animation_tcl = _splash_frames.build_tcl(_sets, _delay_ms)
    for _line in _splash_frames.describe(_sets):
        print(_line)
else:
    print("[spec] WARNING: nessun fotogramma animato — solo splash.png statico")

_original_build_script = _splash_tpl.build_script


def _patched_build_script(**kwargs):
    _script = (_single_instance_tcl
               + _splash_frames.build_pre_tcl()
               + _original_build_script(**kwargs)
               + _gif_animation_tcl)
    _anim = "animated, DPI-sized" if _gif_animation_tcl else "static PNG only"
    print(f"[spec] Tcl splash script assembled: {len(_script) // 1024} KB ({_anim})")
    return _script


_splash_tpl.build_script = _patched_build_script

# Configurazione dell'istanza Splash.
# minify_script=True applica la compressione degli spazi bianchi riducendo il peso dello script finale.
# full_tk=True include i pacchetti Tk essenziali per evitare problemi di inizializzazione dell'immagine su alcune build.
splash = Splash(
    str(_frame0_path),
    binaries=a.binaries,
    datas=a.datas,
    text_pos=None,
    text_size=12,
    text_color='#76b900',
    minify_script=True,
    full_tk=True,
    always_on_top=False,
)

# Ripristino immediato della funzione originale per evitare conflitti o effetti collaterali su build successive
_splash_tpl.build_script = _original_build_script

# ── UPX ──────────────────────────────────────────────────────────────────────
# upx=True below only ever does anything if PyInstaller can find a real upx.exe
# — otherwise it degrades silently (CONF['upx_available'] and kwargs.get('upx'),
# see PyInstaller/building/api.py), no error, no warning in the normal build
# output. That silent case is what this repo was actually shipping: nothing on
# PATH provided upx, so every DLL landed in the .exe with only the fallback
# zlib pass PyInstaller always applies, never UPX's much stronger LZMA packing
# — most visible on the Qt DLLs and on llvmlite's ~115 MB libLLVM, which is
# what pushed the .exe past the AppImage after numba was added.
# packaging/tools/upx/ is a vendored copy (not on PATH, not installed
# system-wide) so the build doesn't depend on the machine having UPX set up —
# CONF is the documented way a spec sets build-phase config (see
# PyInstaller/config.py's own docstring), so this line is what makes
# `pyinstaller savesync.spec` alone enough, no extra --upx-dir flag needed.
from PyInstaller.config import CONF as _CONF
_UPX_DIR = str(ROOT / 'packaging' / 'tools' / 'upx')
_CONF['upx_dir'] = _UPX_DIR
try:
    # Private, underscore-prefixed API — pinned pyinstaller== in
    # requirements.txt is what keeps this from moving out from under a
    # future upgrade; if it ever does, fall back to PyInstaller's own
    # (silent) upx_available detection rather than hard-failing the build.
    from PyInstaller.configure import _check_upx_availability as _check_upx
    _CONF['upx_available'] = _check_upx(_UPX_DIR)
    print(f"[spec] UPX: {'found at ' + _UPX_DIR if _CONF['upx_available'] else 'NOT found — building without it'}")
except ImportError as e:
    print(f"[spec] UPX: _check_upx_availability unavailable ({e}) — "
         f"falling back to PyInstaller's own detection, vendored upx/ may be ignored")

# ── Windows version-info resource ───────────────────────────────────────────
# Without this, Task Manager, the Startup Apps settings page and the exe's
# own Properties dialog have nothing but the on-disk FILENAME to show for the
# process — they only read FileDescription/ProductName from the exe's own
# resources, falling back to the filename when those are absent. That
# filename is EXE_NAME, deliberately versioned (see above), so every update
# changed what those surfaces showed the user instead of a stable "SaveSync".
# This is independent of EXE_NAME — the file on disk keeps its versioned
# name, only the resource metadata Windows actually reads for a display name
# changes.
from PyInstaller.utils.win32.versioninfo import (
    VSVersionInfo, FixedFileInfo, StringFileInfo, StringTable,
    StringStruct, VarFileInfo, VarStruct,
)
_ver_tuple = tuple((list(map(int, re.findall(r'\d+', APP_VERSION))) + [0, 0, 0, 0])[:4])
_version_info = VSVersionInfo(
    ffi=FixedFileInfo(
        filevers=_ver_tuple, prodvers=_ver_tuple,
        mask=0x3F, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0,
        date=(0, 0),
    ),
    kids=[
        StringFileInfo([StringTable('040904B0', [
            StringStruct('CompanyName', APP_NAME),
            StringStruct('FileDescription', APP_NAME),
            StringStruct('FileVersion', APP_VERSION),
            StringStruct('InternalName', APP_NAME),
            StringStruct('OriginalFilename', f'{APP_NAME}.exe'),
            StringStruct('ProductName', APP_NAME),
            StringStruct('ProductVersion', APP_VERSION),
        ])]),
        VarFileInfo([VarStruct('Translation', [1033, 1200])]),
    ],
)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    splash,
    splash.binaries,
    [],
    name=EXE_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    # Where the one-file build unpacks itself. The default is the system temp folder, which
    # cleaning tools sweep: files of a RUNNING program taken out from under it (its
    # translations, images, the Tor program) leave features broken until it is restarted. Under
    # SaveSync's own data folder they are not "temp files" to anyone. The bootloader expands
    # the variable (checked with PyInstaller 6.3.0); the stale ones left by a crash are
    # removed at start (ui.data_guard.clean_stale_runtime).
    runtime_tmpdir=r'%LOCALAPPDATA%\SaveSync\runtime',
    icon=str(ROOT / 'assets' / 'icon.ico'),
    version=_version_info,
)

# ─────────────────────────────────────────────────────────────────────────────
# NOTA DI COMPILAZIONE FONDAMENTALE
# ─────────────────────────────────────────────────────────────────────────────
# Durante lo sviluppo e i test sullo splash screen animato, compila SEMPRE usando il flag `--clean`:
#
#     pyinstaller --clean savesync.spec
#
# PyInstaller tende ad archiviare i file intermedi (.tcl e .res) all'interno della cartella temporanea `build/`.
# Senza l'opzione `--clean`, le modifiche apportate alla logica Tcl o alle stringhe dei commenti qui sopra
# verrebbero ignorate dall'esecutore, continuando a mostrare il vecchio comportamento memorizzato in cache.