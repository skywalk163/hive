# -*- coding: utf-8 -*-
"""T-1793 一键部署包骨架静态测试（不依赖 docker 真跑）。"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ONECLICK = ROOT / "deploy" / "oneclick"
SERVICES = ("light", "hive", "beacon", "lightmem")
FILES = [
    ONECLICK / "docker-compose.yml",
    ONECLICK / ".env.example",
    ONECLICK / "install.sh",
    ONECLICK / "smoke.sh",
    ONECLICK / "README.md",
    ROOT / "docs" / "一键部署包.md",
    ROOT / "tests" / "test_oneclick_package.py",
]


def validate_compose_text(text: str):
    """校验 compose 文本：四服务齐全 + 每个服务含 healthcheck；返回问题列表（空=通过）。"""
    errors = []
    if not isinstance(text, str) or not text.strip():
        return ["compose 文本为空"]
    if "services:" not in text:
        errors.append("缺少 services:")
    for svc in SERVICES:
        if not re.search(r"^  %s:\s*$" % re.escape(svc), text, re.M):
            errors.append(f"缺少服务: {svc}")
    # 每个服务块内必须含 healthcheck:（按服务块切分）
    blocks = re.split(r"^  (?=[A-Za-z0-9_-]+:\s*$)", text, flags=re.M)
    by_name = {}
    for b in blocks[1:]:
        name = b.split(":", 1)[0].strip()
        by_name[name] = b
    for svc in SERVICES:
        if svc in by_name and not re.search(r"^\s+healthcheck:\s*$", by_name[svc], re.M):
            errors.append(f"服务 {svc} 缺少 healthcheck")
    return errors


def validate_script_text(text: str, required_tokens):
    """校验 shell 脚本文本：必须含 set -e 与关键命令、禁止 CR；返回问题列表（空=通过）。"""
    errors = []
    if not isinstance(text, str) or not text.strip():
        return ["脚本为空"]
    if "\r" in text:
        errors.append("脚本含 CR（必须 LF 行尾）")
    if not re.search(r"^\s*set\s+-e", text, re.M):
        errors.append("缺少 set -e")
    for tok in required_tokens:
        if tok not in text:
            errors.append(f"缺少关键命令: {tok}")
    return errors


def test_all_seven_files_exist_nonempty():
    assert len(FILES) == 7
    for p in FILES:
        assert p.is_file(), f"缺失文件: {p}"
        assert p.stat().st_size > 0, f"文件为空: {p}"


def test_compose_has_services_and_healthchecks():
    text = (ONECLICK / "docker-compose.yml").read_text(encoding="utf-8")
    assert validate_compose_text(text) == []
    for svc in SERVICES:
        assert re.search(r"^  %s:\s*$" % svc, text, re.M)
    assert text.count("healthcheck:") >= 4
    assert "build:" in text and "context:" in text and "dockerfile:" in text
    assert "${LIGHT_DIR" in text and "${HIVE_DIR" in text and "${BEACON_DIR" in text and "${LIGHTMEM_DIR" in text


def test_env_example_variables():
    text = (ONECLICK / ".env.example").read_text(encoding="utf-8")
    for key in ("LIGHT_DIR", "HIVE_DIR", "BEACON_DIR", "LIGHTMEM_DIR",
                "LIGHT_PORT", "HIVE_PORT", "BEACON_PORT", "LIGHTMEM_PORT", "DATA_ROOT"):
        assert re.search(r"^%s=" % key, text, re.M), key
    assert "ADMIN_PASSWORD=请改我" in text


def test_install_sh_static():
    text = (ONECLICK / "install.sh").read_text(encoding="utf-8")
    assert "\r" not in text
    errs = validate_script_text(text, [
        "docker compose", ".env.example", "up -d --build", "docker inspect", "smoke.sh",
    ])
    assert errs == [], errs
    assert text.startswith("#!/bin/sh")


def test_smoke_sh_static():
    text = (ONECLICK / "smoke.sh").read_text(encoding="utf-8")
    assert "\r" not in text
    errs = validate_script_text(text, [
        "docker compose", "light --version", "PASS", "FAIL", "curl",
    ])
    assert errs == [], errs
    for svc in SERVICES:
        assert svc in text
    assert "exit 1" in text


def test_scripts_have_no_crlf_bytes():
    for name in ("install.sh", "smoke.sh"):
        data = (ONECLICK / name).read_bytes()
        assert b"\r" not in data, f"{name} 含 CR"


def test_negative_fixtures_judged_red():
    # 缺一个服务的夹具文本必须判红
    compose = (ONECLICK / "docker-compose.yml").read_text(encoding="utf-8")
    missing_service = compose.replace("  beacon:\n", "  beacon_removed:\n")
    errs = validate_compose_text(missing_service)
    assert any("beacon" in e for e in errs), errs
    # 缺 healthcheck 的夹具文本必须判红
    missing_hc = compose.replace("healthcheck:", "xhealthcheck:")
    errs2 = validate_compose_text(missing_hc)
    assert any("healthcheck" in e for e in errs2), errs2
    # 含 \r 的脚本夹具必须判红
    script = (ONECLICK / "install.sh").read_text(encoding="utf-8")
    errs3 = validate_script_text(script.replace("\n", "\r\n"), ["docker compose"])
    assert any("CR" in e for e in errs3), errs3
    # 缺 set -e 的夹具必须判红
    errs4 = validate_script_text(script.replace("set -e", "echo no-set"), ["docker compose"])
    assert any("set -e" in e for e in errs4), errs4


def test_shell_syntax_check_if_available():
    shell = shutil.which("sh") or shutil.which("bash")
    if not shell:
        pytest.skip("环境无 sh/bash，跳过 shell 语法检查（Windows 默认无 sh 时按约定 skip）")
    for name in ("install.sh", "smoke.sh"):
        p = subprocess.run([shell, "-n", str(ONECLICK / name)], capture_output=True, text=True)
        assert p.returncode == 0, f"{name} 语法错误: {p.stderr}"


def test_readme_and_doc_honest_boundary():
    readme = (ONECLICK / "README.md").read_text(encoding="utf-8")
    doc = (ROOT / "docs" / "一键部署包.md").read_text(encoding="utf-8")
    for text in (readme, doc):
        assert "未经真机容器实测" in text
        assert "30 分钟" in text
    assert "真机 30 分钟实测为待执行" in readme or "真机 30 分钟实测为待执行" in doc
    assert "Docker Engine" in readme and "Docker Compose" in readme
    assert "一键安装包方案" in doc and "Inno Setup" in doc
