# Third-Party Notices

RdpDeck's own source code is licensed under the MIT License (see `LICENSE`).
It depends on the following third-party components. **None of these binaries
are committed to this repository** — obtain them via `scripts/fetch-deps.ps1`
or your package manager, and respect their licenses.

## FreeRDP
- License: Apache License 2.0
- Project: https://github.com/FreeRDP/FreeRDP
- Provides: `freerdp3.dll`, `freerdp-client3.dll`, `wfreerdp-client3.dll`,
  `winpr3.dll`, `winpr-tools3.dll`
- The native host (`native/src/host.cpp`) links against FreeRDP.

## FFmpeg
- License: LGPL 2.1+ (or GPL if built with GPL-enabled components — check your build)
- Project: https://ffmpeg.org/
- Provides: `avcodec-*`, `avformat-*`, `avutil-*`, `swscale-*`, `swresample-*`
- Used by FreeRDP for audio/video codec handling. If you distribute a build
  that includes FFmpeg, comply with LGPL/GPL (provide license text, and for
  GPL, corresponding source).

## OpenSSL 3.x
- License: Apache License 2.0
- Project: https://www.openssl.org/
- Provides: `libcrypto-3-x64.dll`, `libssl-3-x64.dll`, `ossl-modules/legacy.dll`

## zlib
- License: zlib License
- Project: https://zlib.net/
- Provides: `zlib.dll`

## Microsoft Visual C++ Runtime
- License: Microsoft Visual C++ Redistributable terms (proprietary, redistributable)
- Provides: `msvcp140*.dll`, `vcruntime140*.dll`, `concrt140.dll`
- Install the official VC++ Redistributable rather than bundling these DLLs.

## Interception (input isolation driver)
- License: MIT
- Project: https://github.com/oblitum/Interception
- A separate kernel driver, installed by the user. Not part of this repo.

## RDP Wrapper (RDPWrap)
- Author: Stas'M Corp / sebaxakerhtc mod
- Project: https://github.com/stascorp/rdpwrap
- **Freeware, not open-source licensed; NOT bundled here.** Users install it
  separately. RDPWrap patches Microsoft's `termsrv.dll` to enable multiple
  RDP sessions on client Windows. This may conflict with your Microsoft EULA —
  see the disclaimer in `README.md`. Use at your own risk and discretion.

## Microsoft termsrv.dll / Windows updates
- **Not redistributed.** `termsrv.dll` and Windows update packages (.msu) are
  Microsoft copyrighted binaries and must never be committed or redistributed.
