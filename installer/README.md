# RdpDeck Windows installer

`RdpDeck.iss` builds the Windows setup with Inno Setup 6.7 or newer. The setup
installs the same app files as the portable zip and detects these dependencies:

| Dependency | Detection | If missing |
| --- | --- | --- |
| Microsoft Visual C++ 2015-2022 x64 | `HKLM64\...\VC\Runtimes\x64\Installed` | runs bundled `vc_redist.x64.exe /install /quiet /norestart` |
| RDPWrap | `rdpwrap.dll` in Program Files and `TermService\Parameters\ServiceDll` | copies the bundled RDPWrap files and runs `RDPWInst.exe -i` |
| Interception | `keyboard.sys`/`mouse.sys`, service keys and the public x64 DLL | copies `interception.dll` to `%PUBLIC%\RdpDeck`, then runs `install-interception.exe /install` |

VC++ is installed automatically when missing. RDPWrap and Interception are
default-checked tasks, shown on the task page; the ready page lists what is
already installed and what will be installed. Unchecking a task skips that
component. RDPWrap can violate the Microsoft EULA, and Interception requires
a reboot; both warnings are shown in the installer.

## Build inputs

The release build must already have produced `dist\RdpDeck.exe` and the
`native\runtime` folder (for example with `scripts\build-release.ps1`). Then
stage these files under `installer\deps\` (this directory is gitignored):

```text
installer\deps\
  vc_redist.x64.exe                         Microsoft official x64 redistributable
  interception\
    install-interception.exe                v1.0.1 command-line installer
    interception.dll                        v1.0.1 x64 library
    LGPL-3.0.txt                            upstream non-commercial license text
  rdpwrap\
    RDPWInst.exe, rdpwrap.dll, rdpwrap.ini  working modern-Windows components
    RDP_CnC.exe, update.bat
```

The RDPWrap components are not committed (nor is the VC++ redistributable).
Use the files from a working local RDPWrap install (the current setup uses the
community mod from `sebaxakerhtc/rdpwrap` with its current `rdpwrap.ini`). The
Interception binaries are from the official `oblitum/Interception` v1.0.1
release; see `NOTICES.md` for license details.

## Compile

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-installer.ps1
```

This produces `releases\RdpDeck-Setup-<version>beta.exe` plus its `.sha256`
sidecar. `scripts\build-installer.ps1` only compiles; it does not download or
prepare the dependency inputs above.

`ChineseSimplified.isl` is the Simplified Chinese Inno Setup message file from
`jrsoftware/issrc` (tag `is-6_7_3`), maintained by Zhenghan Yang; see the
source link in the file header.
