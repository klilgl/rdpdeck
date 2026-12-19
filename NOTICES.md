# Third-Party Notices

RdpDeck's own source code is licensed under the **GNU GPLv3** (see `LICENSE`).
Derivative works distributed to others must be licensed under the same terms.
It depends on the following third-party components. **None of these binaries
are committed to this repository** — obtain them via `scripts/fetch-deps.ps1`
or your package manager, and respect their licenses. Release packages (zip) do
ship the runtime DLLs; the FFmpeg obligations that follow from that are spelled
out in `COMPLIANCE.md`. The optional Windows installer (`RdpDeck-Setup-*.exe`)
may additionally carry the dependency installers described below.

## FreeRDP
- License: Apache License 2.0
- Project: https://github.com/FreeRDP/FreeRDP
- Provides: `freerdp3.dll`, `freerdp-client3.dll`, `wfreerdp-client3.dll`,
  `winpr3.dll`, `winpr-tools3.dll`
- The native host (`native/src/host.cpp`) links against FreeRDP.
- **Modified build (Apache-2.0 §4(b))**: the `freerdp-client3.dll` shipped in
  release packages is built from FreeRDP 3.34.2 **with**
  `patches/freerdp-3.34.2-drdynvc-flush.patch` applied (it replays dynamic-channel
  events that arrive before the client installed `OnChannelConnected`, which
  otherwise shows up as a permanently white GFX screen). The modified source
  files carry `RdpDeck patch:` notices, and the patch itself is published in this
  repository under `patches/`. Building against unmodified FreeRDP is supported:
  the symbol is resolved at runtime and simply logs a warning when missing.

## FFmpeg
- License of the binaries shipped in release packages: **GPLv3**
  (gyan.dev build; `ProductVersion` is `9.1-full_build-www.gyan.dev`)
- Project: https://ffmpeg.org/
- Provides: `avcodec-*`, `avformat-*`, `avutil-*`, `swscale-*`, `swresample-*`
- Used by FreeRDP for codec handling. Because the shipped build is GPLv3, the
  release package also ships `LICENSE` (GPLv3 text) and `COMPLIANCE.md`, which give
  the corresponding source (commit `74e4393595`) and a written offer (GPLv3 §6b).
- If you rebuild a decoder-only FFmpeg (`--disable-everything`, no x264/x265),
  that build is LGPL 2.1+ — update this notice and `COMPLIANCE.md` accordingly.

## OpenSSL 3.x
- License: Apache License 2.0
- Project: https://www.openssl.org/
- Provides: `libcrypto-3-x64.dll`, `libssl-3-x64.dll`, `ossl-modules/legacy.dll`

## zlib
- License: zlib License
- Project: https://zlib.net/
- Provides: `zlib.dll`

## Qt for Python (PySide6) / Qt 6
- License: **LGPLv3** (Qt for Python / PySide6; Qt 6 itself is LGPLv3 / GPLv3 / commercial)
- Project: https://doc.qt.io/qtforpython-6/ &middot; https://www.qt.io/qt-6
- Used by: `rdpdeck/qtgui.py` (the graphical interface). Installed via
  `pip install PySide6` (`requirements.txt`); not committed here.
- Release packages are built with PySide6 6.12.1 / Qt 6.12.1; PyInstaller
  bundles the Qt runtime (Qt6Core / Qt6Gui / Qt6Widgets, platforms plugin, etc.)
  inside the exe.
  RdpDeck itself is GPLv3, so LGPLv3 PySide6 is compatible; the Qt libraries
  remain dynamically linked and replaceable (LGPLv3 section 4). If you
  redistribute a build, keep this notice and `LICENSE.LGPLv3` (the LGPLv3 text
  is included in release packages).

## Microsoft Visual C++ Runtime
- License: Microsoft Visual C++ Redistributable terms (proprietary, redistributable)
- Provides: `msvcp140*.dll`, `vcruntime140*.dll`, `concrt140.dll`
- The Windows installer includes Microsoft's official `vc_redist.x64.exe` and
  runs it silently if the runtime is not detected. The `native/runtime` folder
  also ships the VC++ runtime DLLs used by the native host.

## Interception (input isolation driver)
- License: dual-licensed. Non-commercial use is under LGPLv3 for the library and
  its source, with permission to redistribute the official binary assets once
  communication with the drivers happens through the library/API. Commercial
  use requires a separate commercial license from the author.
- Project: https://github.com/oblitum/Interception
- The Windows installer bundles the official command-line installer and x64
  `interception.dll` for optional installation. LGPLv3 text is included in the
  package (`LICENSE.LGPLv3` and `docs/licenses/Interception-LGPL-3.0.txt`).
- The driver is a separate kernel filter and requires a reboot after install.
  Commercial users must obtain the appropriate upstream license.

## RDP Wrapper (RDPWrap)
- License: Apache License 2.0 (upstream `stascorp/rdpwrap` and the
  `sebaxakerhtc/rdpwrap` community mod used for current Windows builds)
- Project: https://github.com/stascorp/rdpwrap and
  https://github.com/sebaxakerhtc/rdpwrap
- The RDPWrap components (RDPWInst, rdpwrap.dll, rdpwrap.ini, RDP_CnC) are not
  committed to this repository. The optional Windows installer includes them
  and installs them when RDPWrap is detected as missing.
- RDPWrap patches Microsoft's `termsrv.dll` to enable multiple RDP sessions on
  client Windows. This may conflict with your Microsoft EULA — see the
  disclaimer in `README.md`. Use at your own risk and discretion.

## Microsoft termsrv.dll / Windows updates
- **Not redistributed.** `termsrv.dll` and Windows update packages (.msu) are
  Microsoft copyrighted binaries and must never be committed or redistributed.
