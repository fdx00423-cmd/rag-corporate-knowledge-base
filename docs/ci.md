# 最小 CI 质量门禁

云效和 GitHub Actions 使用 Python 3.12 与 Node 22，安装公开依赖后统一执行 `python scripts/ci.py --strict`。入口依次运行后端、评估、运维脚本的 unittest 单测、后端 pytest 函数测试、前端 Node 测试、类型检查和构建。命令失败或严格模式下 Python 用例数低于下限时立即退出。前端测试数见 Node 的测试摘要。

## 计数口径

以下是在 `main b36992c` 上用现有 Windows 虚拟环境重新测得的 `unittest discover` 原始结果。命令从仓库根目录开始执行。

```powershell
Push-Location backend
..\.venv\Scripts\python.exe -B -m unittest discover -s tests
Pop-Location
.venv\Scripts\python.exe -B -m unittest discover -s eval\tests
.venv\Scripts\python.exe -B -m unittest discover -s scripts -p 'test_*.py'
```

- 后端在 `backend/` 为 **703 项**，90.557 秒，严格下限 **700**。
- 评估在仓库根目录为 **45 项**，0.098 秒，严格下限 **45**。
- 运维脚本在仓库根目录为 **28 项**，0.795 秒，严格下限 **25**，包含 8 项上线探针测试。
- 现在前端在 `frontend/` 执行 `npm ci`、`npm test` 和 `npm run build`，构建脚本先执行 `vue-tsc --noEmit`，再执行 `vite build`。

unittest 计数取自 `Ran … tests`。另外使用 `python -m pytest -q -p no:unittest -p no:cacheprovider tests` 扫描后端函数测试，避免重复执行 TestCase。严格模式至少通过 13 项，覆盖文档摘要启动检查、上传去重、批量重试等场景。[CI 依赖](../backend/requirements-ci.txt) 包含 pytest。

评估按冻结原文的字节计算 SHA-256。用 Windows Git 准备 Linux 验证源码包时，执行 `git -c core.autocrlf=false archive` 以保留原文的 LF 字节。若 Windows 新签出的原文哈希不符，可用 `git clone -c core.autocrlf=false` 建立新工作区。冻结原文、题集及标注保留原值。

## 本地运行

从仓库根目录执行，可将下例的 `python` 换成 `.venv\Scripts\python.exe`。

入口会将 stdout/stderr 配置为 UTF-8；Windows 本地运行无需额外传入编码参数。

```sh
python -m pip install -r backend/requirements-ci.txt
python scripts/ci.py --strict
python scripts/ci.py --strict --local
python scripts/ci.py --strict --skip-frontend
```

`--local` 复用已有的 `frontend/node_modules`，缺失时自动执行 `npm ci`。锁文件变化后可去掉该选项重新安装依赖。`--skip-frontend` 仅执行四套 Python 测试。

Python 单测子进程使用临时数据目录，禁用本地 `.env` 读取，并清除继承的应用服务配置。后端有一项 Qdrant 启动失败测试会连接本机临时的未监听端口，用于验证失败路径。

以下现有入口属于 **integration**，按需手动运行，位于本次单测发现范围之外。

- `eval/run.py` 需要隔离的应用实例、评估 SQLite 数据库、Qdrant 和模型配置，用于实际问答评估。
- `eval/check_perf_mysql.py` 需要 Docker 与临时 MySQL 8.4 容器，用于迁移、快照与回滚验证。
- `scripts/vector_health.py` 需要目标 Qdrant 及对应 SQL 数据库，用于运行实例的向量一致性检查。

## 本地验证记录

Linux 容器使用 Python 3.12.16、Node 22.23.5 和 `--network none`。提前安装 Python 依赖并预热 npm 缓存后，完整 `--strict` 运行中，后端 703 项（100.307 秒）、评估 45 项（0.805 秒）、运维脚本 28 项（1.037 秒）全部通过，`npm ci`（6.947 秒）和前端类型检查及构建（7.505 秒）均退出 0。另一次 `--strict --skip-frontend` 运行通过同样的三套单测。耗时为入口脚本记录的各步骤墙钟时间。

## 门禁有效性验证

2026-12-04 在 `ci/minimal-pipeline@0508b6b` 上使用现有 Windows 虚拟环境（Python 3.14.7）执行以下两条负向验证。它们是**可重复的手工验证，不进入常规 CI**；从仓库根目录执行。日志写入仓库外的临时目录，以下列出复现命令及实际输出摘录。每条验证结束后，`git status --porcelain=v1` 均无输出，工作区恢复干净。

### 失败用例拦截

临时注入 `backend/tests/test_zz_ci_negative.py`，令 `test_always_fails` 执行 `assertEqual(1, 2)`。用 `finally` 确保验证后删除该文件。

```powershell
$evidenceDir = Join-Path $env:TEMP ('ci-gate-evidence-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
New-Item -ItemType Directory -Path $evidenceDir | Out-Null
$negativePath = Join-Path (Get-Location).Path 'backend/tests/test_zz_ci_negative.py'
if (Test-Path -LiteralPath $negativePath) { throw 'Negative test already exists; refusing to overwrite' }
$negativeCode = @"
import unittest


class TestCINegative(unittest.TestCase):
    def test_always_fails(self):
        self.assertEqual(1, 2)
"@
try {
    [IO.File]::WriteAllText($negativePath, $negativeCode + "`n", [Text.UTF8Encoding]::new($false))
    & .venv/Scripts/python.exe -B scripts/ci.py --strict --skip-frontend > (Join-Path $evidenceDir 'negative-test.log') 2>&1
    $negativeExit = $LASTEXITCODE
    Write-Output "negative_exit=$negativeExit"
} finally {
    Remove-Item -LiteralPath $negativePath
}
Select-String -LiteralPath (Join-Path $evidenceDir 'negative-test.log') -Pattern '^FAIL:', '^AssertionError:', '^Ran ', '^FAILED ', '^\[backend\] exit=' | ForEach-Object { $_.Line }
git status --porcelain=v1
```

实际输出摘录（最后的状态检查无输出）：

```text
negative_exit=1
FAIL: test_always_fails (test_zz_ci_negative.TestCINegative.test_always_fails)
AssertionError: 1 != 2
Ran 704 tests in 102.585s
FAILED (failures=1)
[backend] exit=1 elapsed=107.742s tests=704
```

### 用例计数下限拦截

复用上面的 `$evidenceDir`，仅在当前 Python 进程中将 `MINIMUMS['backend']` 临时抬到 `9999` 后调用同一个 CI 入口；进程结束即恢复，不修改 `scripts/ci.py` 或仓库默认值。

```powershell
& .venv/Scripts/python.exe -B -c 'import scripts.ci as ci; ci.MINIMUMS["backend"] = 9999; raise SystemExit(ci.main())' --strict --skip-frontend > (Join-Path $evidenceDir 'negative-count.log') 2>&1
$countExit = $LASTEXITCODE
Write-Output "count_exit=$countExit"
Select-String -LiteralPath (Join-Path $evidenceDir 'negative-count.log') -Pattern '^Ran ', '^OK$', '^\[backend\] exit=', 'count gate failed:' | ForEach-Object { $_.Line }
git status --porcelain=v1
git diff --exit-code -- scripts/ci.py
```

实际输出摘录（最后两条检查均无输出，`git diff` 退出 0）：

```text
count_exit=1
Ran 703 tests in 103.216s
OK
[backend] exit=0 elapsed=107.653s tests=703
[backend] count gate failed: 703 < 9999
```

本条中单测子进程退出 0，但严格计数门禁仍使 CI 主进程退出 1；两条验证均在后端步骤失败后立即停止。

## 托管流水线

Gitee 使用独立的 [云效 Flow CI 配置](../deploy/ci-flow.yml)。在云效新建 YAML 流水线并导入该配置，按公开 Git 源设置 Gitee 推送 Webhook。源不设分支过滤，接收各分支推送。Flow 容器缓存 pip 下载目录与 npm 缓存。现有 [生产发布流水线](../deploy/flow.yml) 保留原触发和部署流程。[云效源与触发文档](https://help.aliyun.com/zh/yunxiao/user-guide/pipeline-sources) · [云效缓存文档](https://help.aliyun.com/zh/yunxiao/user-guide/cache)

[GitHub Actions 配置](../.github/ci.yml) 暂未启用。将其移至 `.github/workflows/ci.yml` 并提交后，每次推送都会触发检查。缓存键分别跟踪 Python 依赖清单及 npm lockfile。两份 CI 均无需配置应用密钥或启动外部服务，只访问公开工具与依赖源。[Python 缓存说明](https://github.com/actions/setup-python#caching-packages-dependencies) · [Node 缓存说明](https://github.com/actions/setup-node#caching-global-packages-data)
