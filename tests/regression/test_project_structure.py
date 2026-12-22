"""目录重构回归。核对入口和跨模块引用，避免测试只在开发机当前目录下通过。"""
import ast
from graphlib import TopologicalSorter
from importlib.util import resolve_name
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
from unittest import TestCase
from unittest.mock import patch

from riskapp import paths
from riskapp.agent import catalog, skill_loader
from riskapp.market import coverage, snapshots
from riskapp.reports import archive
from tools.support.assets import static_file


def _imports(name, node):
    if isinstance(node, ast.ImportFrom):
        package = name.rpartition(".")[0]
        target = resolve_name("." * node.level + (node.module or ""), package)
        yield target
        for alias in node.names:
            yield target + "." + alias.name
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield alias.name


class ProjectStructure(TestCase):
    def test_entry_points_import_from_clean_interpreter(self):
        """在空的工作目录启动独立解释器，检查生产入口没有依赖测试替身或相对目录。"""
        with TemporaryDirectory() as cwd:
            script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from riskapp import app, paths
from riskapp.integrations.mcp import services, gateway
from riskapp.runtime.launcher import manager, stack
import run, run_stack
assert app.app.version == sys.argv[2]
assert app.STATIC == paths.STATIC and app.EXAMPLE.is_file()
assert paths.ROOT == run_stack.ROOT == Path(sys.argv[1])
assert all(Path(m.__file__).is_relative_to(paths.ROOT) for m in
           (app, services, gateway, manager, stack, run, run_stack))
assert not any(n.startswith(("tests.", "tools.")) for n in sys.modules)
"""
            version = tomllib.loads((paths.ROOT / "pyproject.toml").read_text("utf8"))["project"]["version"]
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", "-c", script, str(paths.ROOT), version],
                cwd=cwd, capture_output=True, timeout=60, encoding="utf8",
                env=dict(os.environ, RISKAPP_DATA_DIR=cwd),
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_startup_dependencies_are_acyclic(self):
        files = {".".join(p.relative_to(paths.ROOT).with_suffix("").parts): p
                 for p in paths.PACKAGE.rglob("*.py") if p.name != "__init__.py"}
        dependencies = {}
        for name, file in files.items():
            tree = ast.parse(file.read_text("utf-8-sig"))
            targets = {item for node in tree.body for item in _imports(name, node)}
            dependencies[name] = targets.intersection(files)
            self.assertFalse(any(t.split(".")[0] in ("tests", "tools") for t in targets), name)
        self.assertEqual(set(TopologicalSorter(dependencies).static_order()), set(files))

    def test_operational_scripts_do_not_import_test_suites(self):
        for file in (paths.ROOT / "tools").rglob("*.py"):
            tree = ast.parse(file.read_text("utf-8-sig"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    self.assertNotEqual((node.module or "").split(".")[0], "tests", file)
                elif isinstance(node, ast.Import):
                    self.assertFalse(any(a.name.split(".")[0] == "tests" for a in node.names), file)

    def test_runtime_override_follows_each_request(self):
        with TemporaryDirectory() as folder:
            for label in ["样本一", "样本二"]:
                root = Path(folder) / label
                with patch.dict(os.environ, RISKAPP_DATA_DIR=str(root)):
                    self.assertEqual(paths.data_dir(), root)
                    self.assertEqual(snapshots._storage(), root / "market")
                    self.assertEqual(coverage.study_dir(), root / "study_v5")
                    self.assertEqual(archive.report_directory("same").parent, root / "reports")
                    self.assertEqual(paths.CONFIG, paths.ROOT / "config")
                    self.assertFalse(root.exists())

    def test_skill_scopes_and_public_catalog(self):
        expected = {(scope, name) for scope, names in [
            ("analysis", skill_loader.NAMES), ("qa", skill_loader.QA_NAMES)
        ] for name in names}
        self.assertEqual(len(expected), 9)
        self.assertFalse(set(skill_loader.NAMES) & set(skill_loader.QA_NAMES))
        actual = catalog.public_skills()
        self.assertFalse(actual["warnings"])
        self.assertCountEqual(((row["scope"], row["id"]) for row in actual["items"]), expected)
        self.assertEqual(set(paths.SKILLS.rglob("SKILL.md")),
                         {skill_loader.skill_path(name) for _, name in expected})
        for scope, name in expected:
            self.assertEqual(skill_loader.skill_path(name), paths.SKILLS / scope / name / "SKILL.md")
        with self.assertRaises(ValueError):
            skill_loader.skill_path("../surface")

    def test_all_frontend_resources_are_versioned_and_resolve(self):
        version = tomllib.loads((paths.ROOT / "pyproject.toml").read_text("utf8"))["project"]["version"]
        page = (paths.STATIC / "index.html").read_text("utf8")
        urls = re.findall(r'(?:href|src)="(/static/[^"]+)"', page)
        assets = set()
        for url in urls:
            name, _, params = url.partition("?")
            self.assertEqual(params, "v=" + version, url)
            assets.add(static_file(paths.STATIC, name))
        self.assertEqual(len(assets), len(urls))
        self.assertEqual(assets, {p for p in paths.STATIC.rglob("*") if p.suffix in (".js", ".css")})
        for unsafe in ("/static/../app.py", "/static/%2e%2e/app.py", "/../app.py"):
            with self.assertRaises(ValueError):
                static_file(paths.STATIC, unsafe)
