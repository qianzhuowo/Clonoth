import os
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
#  模块级隔离：在任何被测模块导入前执行，保证结果不受开发者本机环境影响。
# ---------------------------------------------------------------------------

_ENV_PREFIXES = (
    "CLONOTH_", "ONEBOT_", "OPENAI_", "ANTHROPIC_", "DEEPSEEK_", "GEMINI_",
    "XAI_", "EXA_", "TINYFISH_", "NOVELAI_", "MIMO_",
)
_ENV_NAMES = {"REMOTE_EXEC_HOST", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}
# 测试控制变量由开发者在命令行显式设置，不属于泄漏，需要保留。
_KEEP_ENV = {"CLONOTH_TEST_NETWORK", "CLONOTH_TEST_FORBIDDEN_PORTS"}

for _name in list(os.environ):
    _upper = _name.upper()
    if _upper in _KEEP_ENV:
        continue
    if _upper in _ENV_NAMES or _upper.startswith(_ENV_PREFIXES):
        del os.environ[_name]
os.environ["CLONOTH_TEST"] = "1"
os.environ["PYTHONUTF8"] = "1"
os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"

# 子进程经 PYTHONPATH 导入 sitecustomize，与本进程共用 clonoth_netguard 这一份守卫。
_NETGUARD_DIR = str(Path(__file__).resolve().parent / "support" / "netguard")
sys.path.insert(0, _NETGUARD_DIR)
os.environ["PYTHONPATH"] = os.pathsep.join(
    p for p in (_NETGUARD_DIR, os.environ.get("PYTHONPATH", "")) if p
)

import clonoth_netguard  # noqa: E402

clonoth_netguard.install()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "allow_network: 需要外网或禁止端口；仅在 CLONOTH_TEST_NETWORK=1 时运行",
    )


@pytest.fixture(autouse=True)
def _network_guard(request, monkeypatch):
    if request.node.get_closest_marker("allow_network") is None:
        yield
        return
    if os.environ.get("CLONOTH_TEST_NETWORK") != "1":
        pytest.skip("allow_network: 设置 CLONOTH_TEST_NETWORK=1 才运行")
    # 钩子不可卸载，只能关开关；环境变量让该测试启动的子进程也放行。
    monkeypatch.setenv(clonoth_netguard.GUARD_ENV, "0")
    clonoth_netguard.set_enabled(False)
    try:
        yield
    finally:
        clonoth_netguard.set_enabled(True)


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    """cwd 移出仓库，防止 load_dotenv()/find_dotenv 读到仓库 .env 或在仓库里落文件。"""
    monkeypatch.chdir(tmp_path)


class _MemoryFile:
    """In-memory stand-in for one file path (only what engine.compact's breaker uses).

    The breaker persists by writing a temp file and replacing the target. On Windows,
    a rename onto a file that another process holds open without FILE_SHARE_DELETE
    fails with WinError 5, and scanners/indexers briefly open freshly renamed files
    under the check output directory. Linux production renames atomically regardless
    of readers, so the tests keep this shared state off the real filesystem instead
    of adding Windows-only runtime handling.
    """

    def __init__(self, files: dict[str, str], name: str) -> None:
        self._files, self.name = files, name

    @property
    def parent(self) -> "_MemoryFile":
        return self

    def mkdir(self, parents: bool = False, exist_ok: bool = False) -> None:
        pass

    def with_name(self, name: str) -> "_MemoryFile":
        return _MemoryFile(self._files, name)

    def read_text(self, encoding: str | None = None) -> str:
        try:
            return self._files[self.name]
        except KeyError:
            raise FileNotFoundError(self.name) from None

    def write_text(self, text: str, encoding: str | None = None) -> int:
        self._files[self.name] = text
        return len(text)

    def replace(self, target: "_MemoryFile") -> "_MemoryFile":
        target._files[target.name] = self._files.pop(self.name)
        return target


@pytest.fixture(autouse=True)
def _isolated_compact_breaker(monkeypatch):
    """Per-test compact circuit-breaker state, outside the repo's data/ dir and the disk."""
    import engine.compact as compact

    monkeypatch.setattr(compact, "_BREAKER_PATH", _MemoryFile({}, "compact_breaker.json"))
