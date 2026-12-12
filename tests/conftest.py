"""pytest 夹具：每个测试一个临时世界（代码仓 + 协调仓 + 两个 worker 克隆）。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HIVE = ROOT / "hive.py"
FAKE = ROOT / "fake_agent.py"

# 夹具统一走 no_window 出口（T-0206）：Windows 上本夹具被 pytest-xdist 多进程
# 并发调用，每次 spawn 一个 console 程序（git / hive.py）。若父进程没有控制台
# （无终端 CI / 后台 agent），CreateProcess 会为每个子进程新建一个控制台，高频
# 并发下会撞 conhost 分配竞争，表现为 git 子进程 0 CPU 永久挂起（本机实测可复现：
# 4 线程 × 8 轮 init/clone/push，不带 flag 时整组挂死，带 flag 时 32/32 通过）。
# 加上 CREATE_NO_WINDOW 后子进程不再分配控制台，输出仍走管道，对断言零影响；
# 非 Windows 返回 {}，POSIX（门禁机 0.88）行为不变。
from hive_compat import no_window_kwargs  # noqa: E402


def _tmp_home() -> Path:
    """每个测试进程一份独立的临时 home（用于租约留底等本机状态）。"""
    base = Path(tempfile.gettempdir()) / f"hive-test-home-{os.getpid()}"
    base.mkdir(parents=True, exist_ok=True)
    return base

def _utf8_env(env=None):
    """子进程统一 UTF-8：Windows 上 stdout 默认 cp936，中文断言会看到乱码。"""
    base = {**os.environ, **(env or {})}
    base.setdefault("PYTHONIOENCODING", "utf-8")
    base.setdefault("PYTHONUTF8", "1")
    return base


def module_timeout(seconds: float) -> list:
    """给单个测试模块挂 wall-clock 上限（T-0710）。

    Linux 沙箱里曾有「一个文件跑满 280s 被外层 runner 杀掉」的记录，杀掉时既没有
    失败报告也没有通过结论，等于白跑。挂上 pytest-timeout 后，同样的卡死会变成
    一条 ``Failed: Timeout >Ns`` 的确定失败，并指出卡在哪个用例。

    pytest-timeout 是可选依赖：没装就返回空列表（不注册 marker、不改变原有行为），
    绝不因为缺插件就静默跳过用例。
    """
    try:
        import pytest_timeout  # noqa: F401  (只在探测插件是否可用)
    except Exception:
        return []
    return [pytest.mark.timeout(seconds)]


def sh(cmd, cwd=None, check=True, env=None):
    # encoding 钉死 utf-8：hive.py 全程按 utf-8 写子进程输出（T-0143），而
    # `text=True` 默认用 locale 编码（Windows 上是 cp936）。看板/统计里只要有中文，
    # 测试侧的读取线程就会 UnicodeDecodeError → stdout=None → json.loads(None) 炸掉，
    # 看起来像"业务逻辑坏了"，实际只是测试夹具没对齐编码。
    p = subprocess.run([str(c) for c in cmd], cwd=str(cwd) if cwd else None,
                       text=True, capture_output=True, env=_utf8_env(env),
                       encoding="utf-8", errors="replace", **no_window_kwargs())
    if check and p.returncode != 0:
        raise AssertionError(f"命令失败({p.returncode}): {cmd}\n{p.stdout}\n{p.stderr}")
    return p


def _tune_bare(path):
    """测试用裸仓：关掉自动 gc，避免 push 后的后台 gc 和 clone/fetch 打架。"""
    for k, v in (("gc.auto", "0"), ("receive.autogc", "false"),
                 ("maintenance.auto", "false"), ("gc.autoDetach", "false")):
        sh(["git", "--git-dir", path, "config", k, v], check=False)


def _tune_worktree(path):
    sh(["git", "-C", path, "config", "gc.auto", "0"], check=False)


# --------------------------------------------------------------------------- #
# 世界模板（T-0670）：把「建仓」的固定成本从每个用例一次压成整个会话一次
# --------------------------------------------------------------------------- #
# 一个用例建一个世界 = 2×`git init --bare` + 2×建种子仓/推送 + 1×`hive init`
# + `git clone` + 10 次 `git config`，全是起子进程的固定开销（本机实测
# 33~45s/用例，与用例本身干的事无关）。世界之间唯一的差别只有「根目录在哪」，
# 所以：会话开局建一份模板，每个用例只做一次目录拷贝 + 把 .git 配置里写死的
# 绝对路径改写成本用例的根目录。
#   HIVE_TEST_WORLD_TEMPLATE=0  关闭模板（排查「拷贝 vs 重建」差异时用）
_TEMPLATE_ROOT: Path | None = None
_TEMPLATE_DISABLED = os.environ.get("HIVE_TEST_WORLD_TEMPLATE", "").lower() in (
    "0", "off", "false", "no")


def _path_forms(p: str) -> tuple[str, str, str]:
    """同一路径的三种落盘写法：原样 / git config 的双反斜杠转义 / 正斜杠。"""
    return (p, p.replace("\\", "\\\\"), p.replace("\\", "/"))


def _rewrite_git_paths(root: Path, old: Path, new: Path) -> None:
    """拷贝出来的仓库里，remote url / reflog 记的是模板的绝对路径，改成新根。"""
    olds, news = _path_forms(str(old)), _path_forms(str(new))
    if olds == news:
        return
    for f in root.rglob("*"):
        if not f.is_file():
            continue
        parts = f.parts
        # 只有 .git/config（remote url）和 .git/logs/*（reflog 里的 clone 源）
        # 会写绝对路径；其余对象/索引都是相对或二进制，别去解码。
        if ".git" not in parts or not (f.name == "config" or "logs" in parts):
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            continue
        patched = text
        for o, n in zip(olds, news):
            patched = patched.replace(o, n)
        if patched != text:
            f.write_text(patched, encoding="utf-8", errors="surrogateescape")


def _materialize_world(template: Path, root: Path) -> None:
    shutil.copytree(template, root, dirs_exist_ok=True, symlinks=True)
    _rewrite_git_paths(root, template, root)


class World:
    def __init__(self, root: Path, template: Path | None = None):
        self.root = root
        self.git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
            "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
        }
        self.code_origin = root / "light.git"
        self.hive_origin = root / "hive.git"
        self.hive1 = root / "hive-a1"
        self.hive2 = root / "hive-a2"
        self._clones: dict[str, Path] = {}
        tpl = template if template is not None else _TEMPLATE_ROOT
        if tpl is not None and Path(tpl) != Path(root):
            _materialize_world(Path(tpl), Path(root))
        else:
            self._init_code()
            self._init_hive()

    # -- 仓库 ------------------------------------------------------------- #
    def _init_code(self):
        sh(["git", "init", "--bare", "-b", "main", self.code_origin])
        _tune_bare(self.code_origin)
        seed = self.root / "light-seed"
        sh(["git", "init", "-b", "main", seed])
        (seed / "README.md").write_text("# light\n", encoding="utf-8")
        (seed / "src").mkdir()
        (seed / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")
        sh(["git", "add", "-A"], cwd=seed)
        sh(["git", "commit", "-m", "init"], cwd=seed, env=self.git_env)
        sh(["git", "remote", "add", "origin", self.code_origin], cwd=seed)
        sh(["git", "push", "-u", "origin", "main"], cwd=seed)

    def _init_hive(self):
        sh(["git", "init", "--bare", "-b", "main", self.hive_origin])
        _tune_bare(self.hive_origin)
        self.hive("init", "--remote", self.hive_origin, dir=self.hive1)
        _tune_worktree(self.hive1)
        sh(["git", "clone", "-q", self.hive_origin, self.hive2])
        _tune_worktree(self.hive2)

    def code_clone(self, name: str) -> Path:
        if name not in self._clones:
            dst = self.root / f"light-{name}"
            sh(["git", "clone", "-q", self.code_origin, dst])
            _tune_worktree(dst)
            self._clones[name] = dst
        return self._clones[name]

    # -- hive 命令 --------------------------------------------------------- #
    def hive(self, *args, dir: Path | None = None, check=True, env=None):
        return sh([sys.executable, HIVE, "--dir", dir or self.hive1, *args],
                  check=check, env=env)

    def hive_json(self, *args, dir: Path | None = None):
        return json.loads(self.hive(*args, "--json", dir=dir).stdout)

    def add_agent(self, name: str, mode="exec", caps=(), repos=None,
                  command="", launch="", worktrees="", host=""):
        repos = repos or {"light": self.code_clone(name)}
        args = ["agent", "add", "--name", name, "--mode", mode]
        if host:
            args += ["--host", host]
        if caps:
            args += ["--capabilities", *caps]
        if command:
            args += ["--command", command]
        if launch:
            args += ["--launch", launch]
        if worktrees:
            args += ["--worktrees", worktrees]
        for repo, path in repos.items():
            args += ["--repo", f"{repo}={path}"]
        self.hive(*args)

    def add_task(self, tid: str, title="任务", repo="light", paths=None,
                 needs=None, depends=None, verify=None, base="main", body="测试任务",
                 allow_unknown=False):
        args = ["task", "new", "--id", tid, "--title", title, "--repo", repo,
                "--base", base, "--body", body]
        if paths:
            args += ["--paths", *paths]
        if needs:
            args += ["--needs", *needs]
        if allow_unknown:
            args += ["--allow-unknown-needs"]
        if depends:
            args += ["--depends", *depends]
        for v in verify or []:
            args += ["--verify", v]
        self.hive(*args)

    def sync(self):
        """把 hive1 的工作区同步到 origin/main。

        卡片/agent 都存在工作区文件里，光 fetch 不更新；别的 clone 推了东西之后
        不 reset 就读到旧卡。
        """
        sh(["git", "-C", str(self.hive1), "fetch", "--prune", "origin"], check=False,
           env=self.git_env)
        sh(["git", "-C", str(self.hive1), "reset", "--hard", "-q", "origin/main"],
           check=False, env=self.git_env)

    def card(self, tid: str) -> dict:
        from hive import parse_card  # noqa: WPS433  (测试进程里动态导入)
        data, body = parse_card(self.hive1 / "tasks" / f"{tid}.md")
        data["_body"] = body
        return data

    # -- worker ------------------------------------------------------------ #
    def run_worker(self, agent: str, hive_dir: Path | None = None,
                   state: str | None = None, env=None):
        return sh([sys.executable, HIVE, "--dir", hive_dir or self.hive1,
                   "work", "--agent", agent, "--once",
                   "--state-dir", state or self.root / f"state-{agent}"],
                  check=False, env={**os.environ, "FAKE_SLEEP": "0", **(env or {})})

    def code_refs(self, pattern: str = "refs/heads/task/*") -> set[str]:
        """代码仓（light.git）里的分支。task/verify 分支推的是代码仓，不是协调仓。"""
        out = sh(["git", "--git-dir", self.code_origin, "for-each-ref",
                  "--format=%(refname)", pattern]).stdout
        return {r.rsplit("/", 1)[-1] for r in out.split()}

    def result_refs(self, tid: str) -> list[str]:
        return [r for r in self.refs("refs/heads/res/*") if r.endswith(f"/{tid}")]

    def refs(self, pattern: str) -> list[str]:
        out = sh(["git", "--git-dir", self.hive_origin, "for-each-ref",
                  "--format=%(refname)", pattern]).stdout
        return out.split()


@pytest.fixture(autouse=True)
def _isolate_live_hive_config(monkeypatch, tmp_path):
    """测试不读开发机 ~/.hive 的运行时配置（否则本机跑 store 会把测试带偏）。"""
    monkeypatch.setenv("HIVE_CLAIM_BACKEND", "git")
    monkeypatch.delenv("HIVE_STORE_PATH", raising=False)
    # 本机租约留底也隔离：worker 测试会写 ~/.hive/leases/<tid>.json，
    # 不隔离就会把测试卡（T-9xxx）留在开发机的真实租约目录里。
    monkeypatch.setenv("HIVE_LEASE_DIR", str(_tmp_home() / "leases"))
    # 本机代码仓解析也会读 ~/.hive 并扫描工作区；测试必须钉死在临时目录，
    # 否则开发机上的 /workspace、~/dswork 会把断言带偏，甚至写入真实记忆。
    monkeypatch.setenv("HIVE_REPO_BINDINGS", str(tmp_path / "repo-bindings.json"))
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HIVE_WORKSPACE", str(ws))
    monkeypatch.setenv("HIVE_NO_PROMPT", "1")


@pytest.fixture(scope="session")
def _world_template(tmp_path_factory):
    """会话级世界模板：一个用例都不占用它，用例只拿它的拷贝。

    模板本身也用隔离过的 HIVE_* 环境建，避免把开发机 ~/.hive 的 bindings /
    租约目录写进模板（否则每个用例的拷贝都带着开发机路径）。
    """
    global _TEMPLATE_ROOT
    if _TEMPLATE_DISABLED or _TEMPLATE_ROOT is not None:
        return _TEMPLATE_ROOT
    root = tmp_path_factory.mktemp("world-template")
    keys = ("HIVE_CLAIM_BACKEND", "HIVE_STORE_PATH", "HIVE_LEASE_DIR",
            "HIVE_REPO_BINDINGS", "HIVE_WORKSPACE", "HIVE_NO_PROMPT")
    saved = {k: os.environ.get(k) for k in keys}
    os.environ.update({
        "HIVE_CLAIM_BACKEND": "git",
        "HIVE_LEASE_DIR": str(root / "_leases"),
        "HIVE_REPO_BINDINGS": str(root / "_repo-bindings.json"),
        "HIVE_WORKSPACE": str(root / "_workspace"),
        "HIVE_NO_PROMPT": "1",
    })
    os.environ.pop("HIVE_STORE_PATH", None)
    try:
        World(root)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    _TEMPLATE_ROOT = root
    return root


@pytest.fixture()
def world(tmp_path, _world_template) -> World:
    return World(tmp_path)


@pytest.fixture()
def fake_cmd() -> str:
    return f"{sys.executable} {FAKE}"
