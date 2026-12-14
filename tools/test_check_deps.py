"""tools/check_deps.sh 判据回归测试（2026-12-14 判据修正配套）。

背景：`check_deps.sh` 旧判据是「Latest 列 ≠ Current 列」，它会把握不到的真实
漂移（SDK/父包钉死的包）也算成「可升级」，导致阈值 7 与假阳性数 7 恰好相等、
零缓冲——pub.dev 一发补丁版就翻红。判据已改为「Resolvable 列 ≠ Current 列」
（当前依赖图里真能解析到的更高版本）。

本测试**不依赖真实 dart / 真实网络**：用桩 `dart` 喂入构造好的 `dart pub
outdated` 文本，直接断言脚本计数与退出码。这样既能锁死「SDK 钉死的包不计入」
（正向），又能锁死「真能升的包必须计入」（反向，防止改过头把真漂移也放过）。

放在 `tools/` 的原因：`tools/pyproject.toml` 的 `[tool.cq]` 用 pytest 对
`tools/*.py` 跑质量门禁，pytest 默认在 `tools/` 下收集 `test_*.py`；把依赖域
门禁的测试与被测脚本放同一目录，归属最自然。
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
CHECK_DEPS = TOOLS_DIR / "check_deps.sh"

# ── 构造的 `dart pub outdated` 输出样本 ─────────────────────────────────────
# 列序：Package Name / Current / Upgradable / Resolvable / Latest

# 正向：material_color_utilities / test_api 被 Flutter SDK 精确钉死，
# Current == Resolvable（都 0.13.0 / 0.7.14），只有 Latest 更高——应用层到不了。
PINNED_SAMPLE = """\
Showing outdated packages.
[*] indicates versions that are not the latest available.

Package Name              Current   Upgradable  Resolvable  Latest

transitive dependencies:
material_color_utilities  *0.13.0   *0.13.0     *0.13.0     0.13.1
test_api                  *0.7.14   *0.7.14     *0.7.14     0.7.16
"""

# 反向：http 真能升级（Resolvable 1.8.0 > Current 1.7.0），必须计入。
UPGRADABLE_SAMPLE = """\
Showing outdated packages.
[*] indicates versions that are not the latest available.

Package Name              Current   Upgradable  Resolvable  Latest

direct dependencies:
http                      *1.7.0    1.8.0       1.8.0       1.8.0
"""

# 混合：同一份输出里既有 SDK 钉死包、又有真可升级包——只有后者应计入。
MIXED_SAMPLE = """\
Showing outdated packages.
[*] indicates versions that are not the latest available.

Package Name              Current   Upgradable  Resolvable  Latest

direct dependencies:
http                      *1.7.0    1.8.0       1.8.0       1.8.0

transitive dependencies:
material_color_utilities  *0.13.0   *0.13.0     *0.13.0     0.13.1
qr                        *3.0.3    *3.0.3      *3.0.3      4.0.1
"""

_MIN_PUBSPEC = """\
name: fixture_app
environment:
  sdk: ">=3.0.0 <4.0.0"
dependencies:
  http: ^1.7.0
dev_dependencies:
  flutter_test:
    sdk: flutter
flutter:
  uses-material-design: true
"""

_MIN_LOCK = """\
packages:
  http:
    dependency: "direct main"
    description:
      name: http
      url: "https://pub.dev"
    source: hosted
    version: "1.7.0"
sdks:
  dart: ">=3.14.0 <4.0.0"
"""


def _make_repo(tmp_path: Path, outdated_text: str) -> tuple[Path, dict]:
    """在 tmp 下造一个最小仓库 + 桩 dart，返回 (脚本路径, 运行环境)。"""
    tools = tmp_path / "tools"
    tools.mkdir()
    script = tools / "check_deps.sh"
    script.write_text(CHECK_DEPS.read_text(encoding="utf-8"), encoding="utf-8")

    (tmp_path / "pubspec.yaml").write_text(_MIN_PUBSPEC, encoding="utf-8")
    (tmp_path / "pubspec.lock").write_text(_MIN_LOCK, encoding="utf-8")

    fixture = tmp_path / "outdated.txt"
    fixture.write_text(outdated_text, encoding="utf-8")

    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_dart = bindir / "dart"
    fake_dart.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "pub" ] && [ "$2" = "outdated" ]; then\n'
        '  cat "$FIXTURE_OUTDATED"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_dart.chmod(fake_dart.stat().st_mode | stat.S_IEXEC)

    env = dict(os.environ)
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    env["FIXTURE_OUTDATED"] = str(fixture)
    return script, env


def _run(script: Path, env: dict, threshold: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(script), "--threshold", str(threshold)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def _count(stdout: str) -> int:
    m = re.search(r"可升级依赖数:\s*(\d+)", stdout)
    assert m, f"未能从输出解析可升级数:\n{stdout}"
    return int(m.group(1))


# ── 正向：SDK 钉死的包不计入 ────────────────────────────────────────────────
def test_sdk_pinned_packages_are_not_counted(tmp_path: Path) -> None:
    script, env = _make_repo(tmp_path, PINNED_SAMPLE)
    proc = _run(script, env, threshold=7)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _count(proc.stdout) == 0, (
        "material_color_utilities / test_api 的 Current == Resolvable，"
        "只有 Latest 更高——属 SDK 钉死的假阳性，必须不计入。\n" + proc.stdout
    )
    # 可升级清单（形如 `name old→new`）里不能出现这两个包的升级箭头。
    # 注意：[2/4] 段会原样打印 dart 的表格（含包名），故只能断言「升级条目」缺席。
    assert "material_color_utilities 0.13.0→" not in proc.stdout
    assert "test_api 0.7.14→" not in proc.stdout


# ── 反向：真可升级的包必须计入（防止判据改过头放过真漂移）────────────────────
def test_genuinely_upgradable_package_is_counted(tmp_path: Path) -> None:
    script, env = _make_repo(tmp_path, UPGRADABLE_SAMPLE)
    # 阈值 0：只要计到 1 个就应当判红（exit 1）。
    proc = _run(script, env, threshold=0)
    assert _count(proc.stdout) == 1, proc.stdout
    assert "http" in proc.stdout and "1.7.0→1.8.0" in proc.stdout
    assert proc.returncode == 1, (
        "http 的 Resolvable(1.8.0) > Current(1.7.0)，是真漂移，必须计入并判红。\n"
        + proc.stdout
    )


# ── 混合：钉死的排除、真的计入，互不串味 ────────────────────────────────────
def test_mixed_counts_only_reachable_upgrades(tmp_path: Path) -> None:
    script, env = _make_repo(tmp_path, MIXED_SAMPLE)
    proc = _run(script, env, threshold=7)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _count(proc.stdout) == 1, proc.stdout  # 只 http 计入
    assert "http 1.7.0→1.8.0" in proc.stdout
    # 钉死包（mcu/qr）的升级箭头不应出现在可升级清单里
    assert "material_color_utilities 0.13.0→" not in proc.stdout
    assert "qr 3.0.3→" not in proc.stdout  # Resolvable == Current，不计入


# ── 阈值边界：等于阈值仍放行（<= 语义不能被改坏）────────────────────────────
def test_count_equal_to_threshold_passes(tmp_path: Path) -> None:
    script, env = _make_repo(tmp_path, UPGRADABLE_SAMPLE)
    proc = _run(script, env, threshold=1)
    assert _count(proc.stdout) == 1
    assert proc.returncode == 0, proc.stdout


# ── 无法核查：dart 桩缺失时必须 exit 2，不能判通过 ──────────────────────────
def test_missing_dart_is_fail_closed(tmp_path: Path) -> None:
    script, env = _make_repo(tmp_path, UPGRADABLE_SAMPLE)
    # 去掉桩 dart 所在目录，使 command -v dart 失败
    env = dict(env)
    env["PATH"] = "/usr/bin:/bin"
    proc = _run(script, env, threshold=7)
    assert proc.returncode == 2, proc.stdout
