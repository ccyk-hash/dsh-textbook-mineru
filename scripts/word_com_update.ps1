<#
word_com_update.ps1 —— 沙箱安全 Word COM：更新域 / 目录并可选导出 PDF（Task 6.4）

设计要点：
  * 绝不复用可能被占用的 PDF 文件名：导出到 ASCII 临时目录的唯一名，再复制到目标。
  * 文档先复制到 ASCII 临时目录再打开，规避中文路径下 Word 的编码问题；成功后回写原 docx。
  * 超时看门狗（默认 30s）：
      - COM 工作放在独立 runspace（后台线程）执行，主线程只做 WaitOne 等待与窗口轮询；
      - 轮询 user32.dll EnumWindows 探测可见的 #32770 模态弹窗，命中即杀本次新拉起的 WINWORD
        并返回 COM_SANDBOX_BLOCKED；
      - 超过 TimeoutSec 仍未完成，同样强杀 WINWORD，返回 COM_TIMEOUT，绝不无限挂起。
  * stdout 仅输出一行 JSON：{"ok":bool,"code":"OK|COM_SANDBOX_BLOCKED|COM_TIMEOUT|COM_ERROR","pdf":"..."}

用法：
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts/word_com_update.ps1 -Docx a.docx
  powershell ... -File scripts/word_com_update.ps1 -Docx a.docx -PdfOut out/a.pdf -TimeoutSec 30
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Docx,
    [string]$PdfOut = '',
    [int]$TimeoutSec = 30
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

function Emit-Result {
    param([bool]$Ok, [string]$Code, [string]$Pdf = '', [string]$Detail = '')
    $o = [ordered]@{ ok = $Ok; code = $Code; pdf = $Pdf }
    if ($Detail) { $o.detail = $Detail }
    [Console]::Out.WriteLine(($o | ConvertTo-Json -Compress))
}

$docxPath = $null
try {
    $docxPath = (Resolve-Path -LiteralPath $Docx).Path
} catch {
    Emit-Result -Ok $false -Code 'COM_ERROR' -Detail ("DOCX_NOT_FOUND: " + $Docx)
    exit 3
}

# ---------------------------------------------------------------- ASCII 工作目录
$work = Join-Path ([IO.Path]::GetTempPath()) ('tbm_com_' + [Guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Path $work -Force | Out-Null
$workDocx = Join-Path $work 'doc.docx'
Copy-Item -LiteralPath $docxPath -Destination $workDocx -Force
$pdfTemp = if ($PdfOut) { Join-Path $work ('pdf_' + [DateTime]::Now.ToString('yyyyMMdd_HHmmss_fff') + '.pdf') } else { '' }

# 启动前已存在的 WINWORD：清理时只杀本次新拉起的进程
$prePids = @(Get-Process -Name WINWORD -ErrorAction SilentlyContinue | ForEach-Object { $_.Id })

function Stop-NewWord {
    Get-Process -Name WINWORD -ErrorAction SilentlyContinue | ForEach-Object {
        if ($prePids -notcontains $_.Id) {
            try { $_.Kill() } catch { }
        }
    }
}

# ---------------------------------------------------------------- COM 工作（独立 runspace）
$workerScript = @'
param($State, $WorkDocx, $PdfTemp)
$word = $null
try {
    $word = New-Object -ComObject Word.Application
    $word.Visible = $false
    $word.DisplayAlerts = 0
    $word.AutomationSecurity = 3          # msoAutomationSecurityForceDisable：禁宏
    $doc = $word.Documents.Open($WorkDocx, $false, $false, $false)
    try { $doc.Fields.Update() | Out-Null } catch { }
    try {
        foreach ($toc in $doc.TablesOfContents) { $toc.Update() | Out-Null }
    } catch { }
    $doc.Save()
    if ($PdfTemp) {
        $doc.ExportAsFixedFormat($PdfTemp, 17) | Out-Null   # 17 = wdExportFormatPDF
    }
    $doc.Close($false)
    $word.Quit()
    $State.Ok = $true
}
catch {
    $State.Detail = $_.Exception.Message
    $State.Ok = $false
}
finally {
    try { if ($word) { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($word) } } catch { }
}
'@

$win32 = @'
Add-Type -Namespace W32 -Name U -MemberDefinition @"
[DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr p);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
public delegate bool EnumProc(IntPtr h, IntPtr p);
"@
function Test-ModalPopup {
    $script:__found = $false
    $cb = [W32.U+EnumProc]{
        param($h, $p)
        if ([W32.U]::IsWindowVisible($h)) {
            $sb = New-Object System.Text.StringBuilder 256
            [void][W32.U]::GetClassName($h, $sb, 256)
            if ($sb.ToString() -eq '#32770') { $script:__found = $true }
        }
        return $true
    }
    [void][W32.U]::EnumWindows($cb, [IntPtr]::Zero)
    return $script:__found
}
'@
. ([scriptblock]::Create($win32))

$state = [hashtable]::Synchronized(@{ Ok = $false; Detail = '' })
$rs = [runspacefactory]::CreateRunspace()
$rs.Open()
$psWorker = [powershell]::Create()
$psWorker.Runspace = $rs
[void]$psWorker.AddScript($workerScript).AddArgument($state).AddArgument($workDocx).AddArgument($pdfTemp)
$workHandle = $psWorker.BeginInvoke()

$sw = [Diagnostics.Stopwatch]::StartNew()
$deadline = [TimeSpan]::FromSeconds([Math]::Max(1, $TimeoutSec))
$code = 'OK'
$finished = $false
while ($sw.Elapsed -lt $deadline) {
    if ($workHandle.AsyncWaitHandle.WaitOne(200)) { $finished = $true; break }
    if (Test-ModalPopup) {
        $code = 'COM_SANDBOX_BLOCKED'
        break
    }
}
if (-not $finished -and $code -eq 'OK') { $code = 'COM_TIMEOUT' }

if (-not $finished) {
    # 超时或弹窗：强杀本次新拉起的 WINWORD，立即返回，绝不无限挂起
    Stop-NewWord
    try { $psWorker.Dispose() } catch { }
    try { $rs.Close() } catch { }
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    Emit-Result -Ok $false -Code $code -Detail ("elapsed=" + [Math]::Round($sw.Elapsed.TotalSeconds, 1) + "s")
    exit 1
}

try { $psWorker.EndInvoke($workHandle) | Out-Null } catch { }
try { $psWorker.Dispose(); $rs.Close() } catch { }

if (-not $state.Ok) {
    Stop-NewWord
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    Emit-Result -Ok $false -Code 'COM_ERROR' -Detail $state.Detail
    exit 1
}

# ---------------------------------------------------------------- 回写 docx 与导出 PDF
$pdfFinal = ''
try {
    Copy-Item -LiteralPath $workDocx -Destination $docxPath -Force
    if ($pdfTemp) {
        if (-not (Test-Path -LiteralPath $pdfTemp)) { throw 'PDF_NOT_CREATED' }
        $dir = Split-Path -Parent $PdfOut
        if ($dir -and -not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
        Copy-Item -LiteralPath $pdfTemp -Destination $PdfOut -Force
        $pdfFinal = (Resolve-Path -LiteralPath $PdfOut).Path
    }
}
catch {
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    Emit-Result -Ok $false -Code 'COM_ERROR' -Detail $_.Exception.Message
    exit 1
}

Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
Emit-Result -Ok $true -Code 'OK' -Pdf $pdfFinal
exit 0
