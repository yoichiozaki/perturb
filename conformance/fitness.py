"""Check layer boundaries and source-level public declarations against a reviewed baseline."""

import ast
import json
import re
import subprocess
import sys
from graphlib import TopologicalSorter
from pathlib import Path
from xml.etree import ElementTree as ET

import perturb

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / "python/perturb"
CS = ROOT / "dotnet/Perturb"
BASELINE = ROOT / "conformance/api.json"
# Each optional adapter may import only the standard library, the core and its vendor.
ADAPTERS = {
    "a2a": set(),
    "agent_framework": {"agent_framework"},
    "mcp": set(),
    "tools": set(),
    "transport": set(),
    "pytest_plugin": {"pytest"},
}


def py_contract():
    # Only the flat core and its adapters package exist; a new subpackage needs a rule here.
    nested = {p.relative_to(PY).parts[0] for p in PY.rglob("*.py") if p.parent != PY}
    assert nested <= {"adapters"}, f"Declare layer rules for {nested - {'adapters'}}"
    graph = TopologicalSorter()
    api = {}
    for path in PY.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        deps = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                assert node.level == 1 and node.module, path
                deps.add(node.module)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = (
                    [node.module]
                    if isinstance(node, ast.ImportFrom)
                    else [n.name for n in node.names]
                )
                assert all(n.split(".")[0] in sys.stdlib_module_names for n in names), (
                    path,
                    names,
                )
        if path.stem in {"engine", "model"}:
            assert deps <= {"model"}, path
        assert not any(d.startswith("adapters") for d in deps), path
        graph.add(path.stem, *deps)
        for node in tree.body:
            if getattr(node, "name", None) not in perturb.__all__:
                continue
            if isinstance(node, ast.ClassDef):
                api[node.name] = [
                    ast.unparse(n) for n in node.body if isinstance(n, ast.AnnAssign)
                ]
                for method in node.body:
                    if isinstance(
                        method, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ) and not method.name.startswith("_"):
                        method.body = [ast.Pass()]
                        api[f"{node.name}.{method.name}"] = ast.unparse(method).split(
                            ":\n"
                        )[0]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                node.body = [ast.Pass()]
                api[node.name] = ast.unparse(node).split(":\n")[0]
    tuple(graph.static_order())
    api["exports"] = sorted(perturb.__all__)
    api.update(py_adapters())
    return api


def py_adapters():
    api = {}
    found = {p.stem for p in (PY / "adapters").glob("*.py")} - {"__init__"}
    assert found == ADAPTERS.keys(), f"Declare adapter dependencies for {found}"
    for name, vendors in ADAPTERS.items():
        path = PY / "adapters" / f"{name}.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                # Two dots reach the core; one dot would reach a sibling adapter.
                assert node.level == 2 and node.module in CORE, (path, node.module)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = (
                    [node.module]
                    if isinstance(node, ast.ImportFrom)
                    else [n.name for n in node.names]
                )
                for n in names:
                    root = n.split(".")[0]
                    assert root in sys.stdlib_module_names | vendors, (path, n)
        for node in tree.body:
            if isinstance(
                node, (ast.ClassDef, ast.FunctionDef)
            ) and not node.name.startswith("_"):
                if isinstance(node, ast.ClassDef):
                    methods = [
                        m
                        for m in node.body
                        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and (not m.name.startswith("_") or m.name == "__init__")
                    ]
                    for m in methods:
                        m.body = [ast.Pass()]
                        api[f"adapters.{name}.{node.name}.{m.name}"] = ast.unparse(
                            m
                        ).split(":\n")[0]
                else:
                    node.body = [ast.Pass()]
                    api[f"adapters.{name}.{node.name}"] = ast.unparse(node).split(
                        ":\n"
                    )[0]
    return api


CORE = {"engine", "model", "reporting"}


# Published .NET adapter packages and the only vendor packages each may use.
PUBLISHED_ADAPTERS = {"Perturb.Extensions.AI": {"Microsoft.Extensions.AI"}}
PUBLISHED = {CS / "Perturb.csproj"} | {
    ROOT / "dotnet" / name / f"{name}.csproj" for name in PUBLISHED_ADAPTERS
}


def dotnet_layers():
    """The core namespace never names its in-assembly adapters; adapters use only the BCL and the core."""
    for path in CS.rglob("*.cs"):
        if {"bin", "obj"} & set(path.relative_to(CS).parts):
            continue
        text = path.read_text(encoding="utf-8")
        usings = re.findall(r"^using\s+(?:static\s+)?([\w.]+)\s*;", text, re.MULTILINE)
        if path.parent.name == "Adapters":
            assert all(u.split(".")[0] in {"System", "Perturb"} for u in usings), (
                path,
                usings,
            )
        else:
            assert "Perturb.Adapters" not in text and "FaultHttpHandler" not in text, (
                path
            )


def dotnet_contract():
    dotnet_layers()
    graph = TopologicalSorter()
    for path in (ROOT / "dotnet").glob("*/*.csproj"):
        project = ET.parse(path)
        refs = [
            Path(n.attrib["Include"].replace("\\", "/")).stem
            for n in project.iter("ProjectReference")
        ]
        graph.add(path.stem, *refs)
        packages = {n.attrib["Include"] for n in project.iter("PackageReference")}
        if path.stem == "Perturb":
            assert not refs and not packages
        if path.stem in PUBLISHED_ADAPTERS:
            # An adapter package depends on the core and its own vendor, never another adapter.
            assert refs == ["Perturb"], path
            assert packages == PUBLISHED_ADAPTERS[path.stem], path
    tuple(graph.static_order())
    subprocess.run(
        ["dotnet", "build", ROOT / "dotnet/Api", "-c", "Release", "-v:q"], check=True
    )
    return (
        subprocess.check_output(
            ["dotnet", ROOT / "dotnet/Api/bin/Release/net10.0/Api.dll"]
        )
        .decode()
        .splitlines()
    )


def main():
    for adapter in (ROOT / "integrations").iterdir():
        if not adapter.is_dir():
            continue
        for path in adapter.glob("*.csproj"):
            for ref in ET.parse(path).iter("ProjectReference"):
                assert (
                    path.parent / ref.attrib["Include"].replace("\\", "/")
                ).resolve() in PUBLISHED, (path, ref.attrib["Include"])
        for path in adapter.glob("*.py"):
            for stmt in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(stmt, ast.ImportFrom):
                    assert not stmt.level and not (stmt.module or "").startswith(
                        "integrations"
                    )
                if isinstance(stmt, ast.Import):
                    assert not any(
                        n.name.startswith("integrations") for n in stmt.names
                    )
    state = {"python": py_contract(), "dotnet": dotnet_contract()}
    if sys.argv[1:] == ["--snapshot"]:
        BASELINE.write_text(
            json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    assert json.loads(BASELINE.read_bytes()) == state, (
        "API surface changed. Review compatibility before updating api.json."
    )
    print("Layer, import graph and public declaration gates passed")


if __name__ == "__main__":
    main()
