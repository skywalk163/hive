# hive 一键干净安装（Windows PowerShell 5.1+ / PowerShell 7）—— T-1611
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\install-hive.ps1 `
#       -Target hive -Remote <url> -Branch main -Fresh
#
# 流程：安全校验目标目录（非空拒绝，不删任何已有文件）→ git clone
#       → hive.py --dir <target> init --fresh --force（默认）→ 打印下一步。
# 环境变量：HIVE_GIT 覆盖 git 可执行文件（测试用假 git）；HIVE_PYTHON 覆盖 python。
# 不写任何 token / 密钥。

[CmdletBinding()]
param(
    [Alias("d")]
    [string]$Target = "hive",
    [string]$Remote = "https://github.com/skywalk163/hive.git",
    [string]$Branch = "main",
    [switch]$Fresh,
    [switch]$NoFresh,
    [string]$Python = "",
    [string]$Git = ""
)

$ErrorActionPreference = "Stop"

function Fail([string]$msg) {
    Write-Error $msg
    exit 1
}

# 1) 目标目录安全校验：非空拒绝（绝不删除/覆盖已有目录）
if (Test-Path -LiteralPath $Target) {
    if (-not (Test-Path -LiteralPath $Target -PathType Container)) {
        Fail "目标路径已存在且不是目录: $Target"
    }
    $existing = Get-ChildItem -LiteralPath $Target -Force -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -ne $existing) {
        Fail "目标目录非空，拒绝覆盖: $Target（请换一个空目录或手动清理）"
    }
}

# 2) git clone
$gitCmd = $Git
if (-not $gitCmd) { $gitCmd = $env:HIVE_GIT }
if (-not $gitCmd) { $gitCmd = "git" }
if (-not (Get-Command $gitCmd -ErrorAction SilentlyContinue)) {
    Fail "找不到 git: $gitCmd（可用 -Git 或环境变量 HIVE_GIT 指定）"
}
Write-Host "[install] git clone --branch $Branch $Remote -> $Target"
& $gitCmd clone --branch $Branch $Remote $Target
if ($LASTEXITCODE -ne 0) {
    Fail "git clone 失败（远端不可达 / 分支不存在？）；请检查后重试"
}

# 3) python
$py = $Python
if (-not $py) { $py = $env:HIVE_PYTHON }
if (-not $py) {
    if (Get-Command python -ErrorAction SilentlyContinue) {
        $py = "python"
    } elseif (Get-Command python3 -ErrorAction SilentlyContinue) {
        $py = "python3"
    } else {
        Fail "找不到 python/python3（可用 -Python 或环境变量 HIVE_PYTHON 指定）"
    }
}

$hivePy = Join-Path $Target "hive.py"
if (-not (Test-Path -LiteralPath $hivePy)) {
    Fail "clone 结果缺少 hive.py: $hivePy（分支不对？）"
}

# 4) 干净初始化（默认 fresh，-Fresh 显式开，-NoFresh 关；--force 表示安装器确认清理 live 数据）
$doFresh = -not $NoFresh
if ($doFresh) {
    Write-Host "[install] 干净初始化: hive.py --dir $Target init --fresh --force"
    & $py $hivePy --dir $Target init --fresh --force
    if ($LASTEXITCODE -ne 0) {
        Fail "init --fresh 失败；可手动执行: $py $hivePy --dir $Target init --fresh --force"
    }
}

# 5) 下一步
Write-Host ""
Write-Host "安装完成: $Target"
Write-Host "下一步："
Write-Host "  cd $Target"
Write-Host "  $py hive.py --dir . workspace status   # 应为 kind=seed"
Write-Host "  $py hive.py --dir . doctor"
Write-Host "  $py hive.py --dir . status --json"
Write-Host "详见 docs/新用户安装.md（升级：python scripts/upgrade_from_seed.py <seed> --target . --apply）"
Write-Host "注意：不要把任何 token / 密钥写进仓库或本脚本。"
