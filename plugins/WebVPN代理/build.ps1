param(
    [switch]$SkipTests,
    [switch]$SmokeTest
)

$ErrorActionPreference = "Stop"

$PluginDir = $PSScriptRoot
$RepoRoot = Split-Path -Parent (Split-Path -Parent $PluginDir)
$CoreDir = Join-Path $PluginDir "go_core"
$BinDir = Join-Path $PluginDir "bin"
$OutExe = Join-Path $BinDir "webvpn_proxy.exe"

if (-not (Get-Command go -ErrorAction SilentlyContinue)) {
    Write-Error "未检测到 Go 环境，请先安装 Go 1.26+ 并确保 go 在 PATH 中。"
}

# 检测当前 Go 工具链是否可用；若本地 GOROOT 存在异常则自动切换到 Go 1.27.4 工具链
function Ensure-WorkingGoToolchain {
    if ($env:GOTOOLCHAIN) {
        return
    }
    Push-Location $CoreDir
    $oldPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $probe = & go build ./internal/config 2>&1
        if ($LASTEXITCODE -ne 0 -and ($probe -join "`n") -match "internal/abi") {
            Write-Host "[提示] 检测到当前默认 Go 标准库异常，自动使用 GOTOOLCHAIN=go1.27.4..." -ForegroundColor Yellow
            $env:GOTOOLCHAIN = "go1.27.4"
        }
    }
    finally {
        $ErrorActionPreference = $oldPref
        Pop-Location
    }
}

Ensure-WorkingGoToolchain

Write-Host "=== WebVPN 全局代理插件构建脚本 ===" -ForegroundColor Cyan
Write-Host "插件目录: $PluginDir"
Write-Host "Go 工具链: $(go version)"

# 1. Go 单元测试
Push-Location $CoreDir
try {
    if (-not $SkipTests) {
        Write-Host "`n[1/4] 运行 Go 单元测试..." -ForegroundColor Cyan
        & go test -count=1 ./...
        if ($LASTEXITCODE -ne 0) {
            throw "Go 单元测试失败 (exit code: $LASTEXITCODE)"
        }
    }
    else {
        Write-Host "`n[1/4] 已跳过 Go 单元测试 (-SkipTests)" -ForegroundColor Yellow
    }

    # 2. 编译 webvpn_proxy.exe
    Write-Host "`n[2/4] 编译代理内核 webvpn_proxy.exe..." -ForegroundColor Cyan
    New-Item -ItemType Directory -Force -Path $BinDir | Out-Null

    if (Test-Path $OutExe) {
        try {
            $fs = [System.IO.File]::Open($OutExe, [System.IO.FileMode]::Open, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
            $fs.Close()
        }
        catch {
            throw "目标文件 $OutExe 正在被占用（可能主程序或代理内核正在运行），请先退出后再编译。"
        }
    }

    $env:GOOS = "windows"
    $env:GOARCH = "amd64"
    $env:CGO_ENABLED = "0"
    & go build -buildvcs=false -ldflags="-H windowsgui" -o $OutExe ./cmd/stu-webvpn
    if ($LASTEXITCODE -ne 0) {
        throw "Go 编译失败 (exit code: $LASTEXITCODE)"
    }

    $SizeMB = [Math]::Round((Get-Item $OutExe).Length / 1MB, 2)
    Write-Host "编译成功: $OutExe ($SizeMB MB)" -ForegroundColor Green
}
finally {
    Pop-Location
}

# 3. Python 语法与插件发现检查
Write-Host "`n[3/4] 检查插件 Python 语法与加载..." -ForegroundColor Cyan
$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
if ($uvCmd) {
    Push-Location $RepoRoot
    try {
        & uv run python -m compileall $PluginDir -q -x '__pycache__|go_core'
        if ($LASTEXITCODE -ne 0) {
            throw "Python 语法检查失败"
        }
        & uv run python -c "from src.plugin_manager import discover_plugins; recs = discover_plugins('./plugins'); hit = [r for r in recs if r['id'] == 'WebVPN代理']; assert hit and hit[0]['cls'] is not None, hit; print('插件发现检查通过:', hit[0]['id'])"
        if ($LASTEXITCODE -ne 0) {
            throw "插件发现检查失败"
        }
    }
    finally {
        Pop-Location
    }
}
else {
    Write-Host "[跳过] 未检测到 uv，跳过 Python 语法与插件发现检查" -ForegroundColor Yellow
}

# 4. 可选：端到端冒烟测试（使用临时 28118/28119 端口）
if ($SmokeTest) {
    if (-not $uvCmd) {
        throw "运行 -SmokeTest 需要 uv 环境。"
    }
    Write-Host "`n[4/4] 运行端到端冒烟测试 (临时端口 28118/28119)..." -ForegroundColor Cyan
    Push-Location $RepoRoot
    try {
        $smokePy = @'
import os, sys, tempfile, time
sys.path.insert(0, os.getcwd())
from pathlib import Path
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication
from src.plugin_manager import discover_plugins
from src.config import CfgParse
from src.logging_config import logger

app = QApplication.instance() or QApplication([])
recs = discover_plugins('./plugins')
rec = next((r for r in recs if r['id'] == 'WebVPN代理'), None)
assert rec is not None and rec['cls'] is not None, f'发现插件失败: {rec}'

class FakeWebVPN(QObject):
    twfid_update = Signal(str)
    def __init__(self):
        super().__init__()
        self.name = 'u'
        self.password = 'p'
        self.key = 'JBSWY3DPEHPK3PXP'
        self.twfid = 'init_twfid_0001'
    def getState(self):
        return True
    def autoLogin(self):
        return True
    def login(self):
        self.twfid = 'relogin_twfid_9999'
        self.twfid_update.emit(self.twfid)
        return self.twfid

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    tmp_cfg = Path(tmp) / 'plugin_config.toml'
    tmp_cfg.write_text('[proxy]\nauto_start = false\nproxy_port = 28118\ncontrol_port = 28119\n', encoding='utf-8')
    rec['module'].PLUGIN_CFG = tmp_cfg

    class FakeAPI:
        wifi = None
        webvpn = FakeWebVPN()
        cfg = CfgParse
        VERSION = 'test'
        CFG_DIR = tmp
        MAIN_CFG = os.path.join(tmp, 'main.toml')
        LINKS_CFG = os.path.join(tmp, 'links.toml')
        logger = logger
        app = app
        parent = None

    plg = rec['cls']()
    assert plg.start(FakeAPI()) is True
    try:
        ok, msg = plg.start_daemon()
        assert ok, f'启动内核失败: {msg}'
        st = plg.fetch_status()
        assert st is not None and st['auth']['has_twfid'] is True

        r = plg._http.post(plg._ctrl_url('/login'), json={}, timeout=3.0)
        assert r.status_code == 200 and r.json().get('started') is True, r.text
        st2 = None
        for _ in range(20):
            app.processEvents()
            time.sleep(0.15)
            st2 = plg.fetch_status()
            if st2 and not st2['auth']['login_in_progress'] and st2['auth']['auto_login_ok'] >= 1:
                break
        assert st2 and st2['auth']['auto_login_ok'] >= 1
        assert st2['auth']['masked_twfid'] == 'relo****99'

        ok_m, msg_m = plg.set_mode('all')
        assert ok_m, msg_m
        ok_c, script, err_c = plg.download_clash_script()
        assert ok_c and 'STU-WebVPN' in script, err_c
        menu = plg.get_menu()
        assert len(menu) >= 5
        print('冒烟测试菜单项:', [m['function'] for m in menu])
    finally:
        plg.on_disable()
        time.sleep(0.2)

    assert plg.fetch_status() is None, '停止后控制端口仍存活'
    print('端到端冒烟测试全部通过！')
'@
        $tmpSmoke = Join-Path ([System.IO.Path]::GetTempPath()) ("webvpn_smoke_" + [guid]::NewGuid().ToString("N") + ".py")
        [System.IO.File]::WriteAllText($tmpSmoke, $smokePy, (New-Object System.Text.UTF8Encoding($false)))
        try {
            & uv run python $tmpSmoke
            if ($LASTEXITCODE -ne 0) {
                throw "端到端冒烟测试失败"
            }
        }
        finally {
            Remove-Item $tmpSmoke -Force -ErrorAction SilentlyContinue
        }
    }
    finally {
        Pop-Location
    }
}
else {
    Write-Host "`n[4/4] 完成！如需运行冒烟测试可加 -SmokeTest 参数，或直接启动主程序测试：" -ForegroundColor Green
    Write-Host "      uv run python main.py" -ForegroundColor Gray
}
