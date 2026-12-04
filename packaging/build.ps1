[CmdletBinding()]
param(
    [ValidateSet('All', 'Bundle', 'Package')]
    [string]$Stage = 'All',
    [string]$Python,
    [string]$Thumbprint = $env:INVOICE_SIGNER_THUMBPRINT,
    [string]$SignTool,
    [string]$Iscc,
    [string]$TimestampServer = 'http://timestamp.digicert.com'
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$build = Join-Path $root 'build'
$appDir = Join-Path $build 'app\InvoiceAudit'
$appExe = Join-Path $appDir 'InvoiceAudit.exe'
$compilerOut = Join-Path $build 'installer'
$delivery = Join-Path $root 'dist'
if (-not $Python) { $Python = Join-Path $root '.venv\Scripts\python.exe' }

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program returned exit code $LASTEXITCODE" }
}

function Assert-Signed([string]$Path) {
    Invoke-Checked $SignTool @('verify', '/pa', '/all', '/tw', $Path)
    $signature = Get-AuthenticodeSignature -LiteralPath $Path
    if ($signature.Status -ne 'Valid' -or $signature.SignatureType -ne 'Authenticode' -or
        $signature.SignerCertificate.Thumbprint -ne $Thumbprint -or
        -not $signature.TimeStamperCertificate) {
        throw "The release certificate or timestamp did not verify on $Path"
    }
}

function Sign-ReleaseFile([string]$Path) {
    $signature = Get-AuthenticodeSignature -LiteralPath $Path
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Thumbprint -ne $Thumbprint -or
        -not $signature.TimeStamperCertificate) {
        Invoke-Checked $SignTool @('sign', '/sha1', $Thumbprint, '/fd', 'SHA256',
            '/tr', $TimestampServer, '/td', 'SHA256', $Path)
    }
    Assert-Signed $Path
}

Push-Location $root
try {
    $version = (& $Python -c 'from version import VERSION; print(VERSION)')
    if ($LASTEXITCODE -ne 0 -or $version -notmatch '^\d+\.\d+\.\d+$') {
        throw 'version.py must contain a stable three-part VERSION.'
    }
    if ($Stage -ne 'Package') {
        New-Item -ItemType Directory -Force $build | Out-Null
        Invoke-Checked $Python @('-c', "import sys, app, win32crypt, onnxruntime, rapidocr_onnxruntime, playwright.sync_api; assert sys.maxsize > 2**32; assert 'DmlExecutionProvider' in onnxruntime.get_available_providers(), 'Install the DirectML runtime before bundling'")
        $versionTuple = ($version -replace '\.', ', ') + ', 0'
        $versionFile = Join-Path $build 'windows-version.txt'
        @"
VSVersionInfo(
  ffi=FixedFileInfo(filevers=($versionTuple), prodvers=($versionTuple),
    mask=0x3f, flags=0, OS=0x40004, fileType=1, subtype=0, date=(0, 0)),
  kids=[StringFileInfo([StringTable('040904b0', [
    StringStruct('FileDescription', 'Invoice Audit'),
    StringStruct('FileVersion', '$version'),
    StringStruct('OriginalFilename', 'InvoiceAudit.exe'),
    StringStruct('ProductName', 'Invoice Audit'),
    StringStruct('ProductVersion', '$version')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])])
"@ | Set-Content -LiteralPath $versionFile -Encoding ASCII
        $ortPath = (& $Python -c 'import pathlib, onnxruntime; print(pathlib.Path(onnxruntime.__file__).parent)')
        $arguments = @('-m', 'PyInstaller', '--noconfirm', '--windowed', '--onedir', '--noupx',
            '--name', 'InvoiceAudit', '--version-file', $versionFile,
            '--specpath', $build, '--workpath', (Join-Path $build 'pyinstaller'),
            '--distpath', (Join-Path $build 'app'), '--collect-data', 'rapidocr_onnxruntime',
            '--add-data', ((Join-Path $root 'assets\statistics-template.xlsx') + ';assets'),
            '--add-data', ((Join-Path $ortPath 'LICENSE') + ';onnxruntime'),
            '--add-data', ((Join-Path $ortPath 'ThirdPartyNotices.txt') + ';onnxruntime'),
            '--collect-binaries', 'onnxruntime', (Join-Path $root 'app.py'))
        Invoke-Checked $Python $arguments
    }
    $runtimeDir = Join-Path $appDir '_internal'
    foreach ($file in @('assets\statistics-template.xlsx', 'playwright\driver\node.exe', 'playwright\driver\package\cli.js',
            'onnxruntime\capi\DirectML.dll', 'onnxruntime\capi\onnxruntime.dll', 'onnxruntime\capi\onnxruntime_providers_shared.dll',
            'tkinterdnd2\tkdnd\win-x64\pkgIndex.tcl', 'tkinterdnd2\tkdnd\win-x64\libtkdnd2.10.3.dll',
            'win32\win32crypt.pyd')) {
        if (-not (Test-Path -LiteralPath (Join-Path $runtimeDir $file) -PathType Leaf)) {
            throw "Missing bundled runtime file: $file"
        }
    }
    $models = Join-Path $runtimeDir 'rapidocr_onnxruntime\models'
    foreach ($model in @('*_det_*.onnx', '*_rec_*.onnx', '*_cls_*.onnx')) {
        if (-not (Get-ChildItem -LiteralPath $models -Filter $model -File)) {
            throw "Missing OCR model: $model"
        }
    }
    if ((Get-Item -LiteralPath $appExe).VersionInfo.ProductVersion -ne $version) {
        throw 'Application bundle version differs from version.py.'
    }
    if ($Stage -eq 'Bundle') { return }

    $Thumbprint = ($Thumbprint -replace '\s', '').ToUpperInvariant()
    if ($Thumbprint -notmatch '^[A-F0-9]{40}$') {
        throw 'Supply a CurrentUser\My signing certificate via -Thumbprint or INVOICE_SIGNER_THUMBPRINT.'
    }
    $cert = Get-Item -LiteralPath "Cert:\CurrentUser\My\$Thumbprint"
    if (-not $cert.HasPrivateKey) { throw 'The selected signing certificate has no private key.' }
    if (-not $SignTool) {
        $kit = Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10\bin'
        $kitVersion = Get-ChildItem -LiteralPath $kit -Directory |
            Where-Object { $_.Name -match '^\d+\.\d+\.\d+\.\d+$' -and
                (Test-Path -LiteralPath (Join-Path $_.FullName 'x64\signtool.exe')) } |
            Sort-Object { [version]$_.Name } -Descending | Select-Object -First 1
        if (-not $kitVersion) { throw 'Windows SDK SignTool not found. Supply -SignTool.' }
        $SignTool = Join-Path $kitVersion.FullName 'x64\signtool.exe'
    }
    if (-not $Iscc) {
        $candidate = Get-Command ISCC.exe -ErrorAction SilentlyContinue
        if ($candidate) { $Iscc = $candidate.Source }
        foreach ($base in @(${env:ProgramFiles(x86)}, (Join-Path $env:LOCALAPPDATA 'Programs'))) {
            $candidate = Join-Path $base 'Inno Setup 6\ISCC.exe'
            if (-not $Iscc -and (Test-Path -LiteralPath $candidate -PathType Leaf)) { $Iscc = $candidate }
        }
        if (-not $Iscc) { throw 'Inno Setup 6 not found. Supply -Iscc.' }
    }
    Sign-ReleaseFile $appExe
    New-Item -ItemType Directory -Force $compilerOut | Out-Null
    $compilerSigner = '/Srelease=$q{0}$q sign /sha1 {1} /fd SHA256 /tr $q{2}$q /td SHA256 $f' -f
        $SignTool, $Thumbprint, $TimestampServer
    Invoke-Checked $Iscc @('/Q', $compilerSigner, "/DAppVersion=$version", "/DBundleDirectory=$appDir",
        "/DOutputDirectory=$compilerOut", (Join-Path $PSScriptRoot 'installer.iss'))
    $installer = Join-Path $compilerOut 'InvoiceSetup.exe'
    Assert-Signed $installer
    New-Item -ItemType Directory -Force $delivery | Out-Null
    $final = Join-Path $delivery 'InvoiceSetup.exe'
    $pending = Join-Path $delivery ("InvoiceSetup-{0}.tmp" -f [guid]::NewGuid())
    try {
        Copy-Item -LiteralPath $installer -Destination $pending
        if (Test-Path -LiteralPath $final) {
            [IO.File]::Replace($pending, $final, [System.Management.Automation.Language.NullString]::Value)
        } else {
            [IO.File]::Move($pending, $final)
        }
    } finally {
        if (Test-Path -LiteralPath $pending) { Remove-Item -LiteralPath $pending }
    }
    Get-FileHash -LiteralPath $final -Algorithm SHA256
} finally {
    Pop-Location
}
