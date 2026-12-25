# Persistent local OCR worker: reads image paths (one per line) from stdin,
# writes one compact JSON line per image to stdout using Windows.Media.Ocr.
# Only local files are read; no network access.
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}

$lang = $null
foreach ($name in @('zh-CN', 'zh-Hans-CN', 'zh-Hans')) {
    try {
        $candidate = [Windows.Globalization.Language]::new($name)
        if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($candidate)) {
            $lang = $candidate
            break
        }
    } catch { }
}
if ($null -eq $lang) {
    $lang = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | Select-Object -First 1
}
if ($null -eq $lang) {
    [Console]::Out.WriteLine('{"error":"no OCR language available"}')
    [Console]::Out.Flush()
    exit 2
}
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
if ($null -eq $engine) {
    [Console]::Out.WriteLine('{"error":"cannot create OCR engine"}')
    [Console]::Out.Flush()
    exit 2
}

while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    $path = $line.Trim()
    if ($path -eq '' -or $path -eq '__QUIT__') { break }
    try {
        $full = (Resolve-Path -LiteralPath $path).Path
        $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($full)) ([Windows.Storage.StorageFile])
        $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        try {
            $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
            $lines = @()
            foreach ($textLine in $result.Lines) {
                $minX = 1e9; $minY = 1e9; $maxX = 0; $maxY = 0
                $words = @()
                foreach ($w in $textLine.Words) {
                    $r = $w.BoundingRect
                    if ($r.X -lt $minX) { $minX = $r.X }
                    if ($r.Y -lt $minY) { $minY = $r.Y }
                    if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
                    if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
                    $words += @{ t = $w.Text; x = [int]$r.X; y = [int]$r.Y; w = [int]$r.Width; h = [int]$r.Height }
                }
                $lines += @{
                    text = $textLine.Text
                    x = [int]$minX; y = [int]$minY
                    w = [int]($maxX - $minX); h = [int]($maxY - $minY)
                    words = $words
                }
            }
            $out = @{ width = $decoder.PixelWidth; height = $decoder.PixelHeight; lang = $lang.LanguageTag; lines = $lines }
            [Console]::Out.WriteLine(($out | ConvertTo-Json -Depth 6 -Compress))
        } finally {
            $stream.Dispose()
        }
    } catch {
        $err = @{ error = $_.Exception.Message }
        [Console]::Out.WriteLine(($err | ConvertTo-Json -Compress))
    }
    [Console]::Out.Flush()
}
