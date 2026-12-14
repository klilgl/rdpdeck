# 获取第三方运行时依赖（不提交二进制，按需下载）。
# 用法：右键“使用 PowerShell 运行”，或 pwsh -File scripts/fetch-deps.ps1
# 需要：网络访问 GitHub；构建 host.dll 还需 CMake + MSVC。
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$runtime = Join-Path $root 'native\runtime'
New-Item -ItemType Directory -Force -Path $runtime | Out-Null

Write-Host '=== 1) FreeRDP Windows 运行时（含 FreeRDP/FFmpeg/OpenSSL/zlib DLL）==='
# FreeRDP 官方 Windows 构建随带 freerdp/winpr + ffmpeg + openssl + zlib。
# 从 GitHub releases 取最新 Windows x64 资产。
try {
    $rel = Invoke-RestMethod -Uri 'https://api.github.com/repos/FreeRDP/FreeRDP/releases/latest' -UseBasicParsing
    $asset = $rel.assets | Where-Object { $_.name -match 'Windows' -and $_.name -match 'x64' -and $_.name -match '\.zip$' } | Select-Object -First 1
    if (-not $asset) {
        Write-Warning '未在最新 release 找到 Windows x64 zip。请手动到 https://github.com/FreeRDP/FreeRDP/releases 下载 Windows 构建，把 bin 下 DLL 解压到 native/runtime。'
    } else {
        $zip = Join-Path $env:TEMP $asset.name
        Write-Host "下载 $($asset.name) ..."
        Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $zip -UseBasicParsing
        $tmp = Join-Path $env:TEMP 'freerdp-extract'
        Expand-Archive $zip -DestinationPath $tmp -Force
        Get-ChildItem $tmp -Recurse -Filter '*.dll' | Where-Object { $_.Name -match 'freerdp|winpr|avcodec|avformat|avutil|swscale|swresample|libcrypto|libssl|zlib' } | ForEach-Object {
            Copy-Item $_.FullName $runtime -Force
        }
        Write-Host "已复制 DLL 到 $runtime"
    }
} catch {
    Write-Warning "FreeRDP 下载失败：$($_.Exception.Message)。可手动下载 Windows 构建解压 DLL 到 native/runtime。"
}

Write-Host ''
Write-Host '=== 2) Microsoft VC++ 运行时 ==='
Write-Host '请安装官方 Visual C++ Redistributable (x64)：https://aka.ms/vs/17/release/vc_redist.x64.exe'
Write-Host '（不建议随包分发 msvcp140/vcruntime140 等 DLL。）'

Write-Host ''
Write-Host '=== 3) 构建原生宿主 rdpdeck_host.dll ==='
Write-Host '需要 CMake + MSVC + FreeRDP 开发库。参考 native/CMakeLists.txt：'
Write-Host '  cmake -S native -B native/build -DCMAKE_PREFIX_PATH=<FreeRDP-devel>'
Write-Host '  cmake --build native/build --config Release'
Write-Host '产物 rdpdeck_host.dll 放入 native/runtime。'

Write-Host ''
Write-Host '=== 4) 用户侧另行安装（不在本仓库）==='
Write-Host '  - RDPWrap（多会话）：https://github.com/stascorp/rdpwrap  （注意 EULA，自担风险）'
Write-Host '  - Interception（输入隔离驱动）：https://github.com/oblitum/Interception'
Write-Host '完成。'
