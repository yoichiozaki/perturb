"""Check layer boundaries and source-level public declarations against a reviewed baseline."""

import ast
import json
import re
import subprocess
import sys
import tomllib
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
    "scripted": set(),
}


def _extract_members(
    tree: ast.Module,
    prefix: str,
    *,
    names: set[str] | None = None,
    include_constants: bool = False,
) -> dict[str, str | list[str]]:
    api: dict[str, str | list[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            if (names is not None and node.name not in names) or node.name.startswith(
                "_"
            ):
                continue
            key = f"{prefix}{node.name}"
            if not prefix:
                api[key] = [
                    ast.unparse(n) for n in node.body if isinstance(n, ast.AnnAssign)
                ]
            for method in node.body:
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                    not method.name.startswith("_")
                    or method.name == "__call__"
                    or (prefix.startswith("adapters.") and method.name == "__init__")
                ):
                    method.body = [ast.Pass()]
                    api[f"{key}.{method.name}"] = ast.unparse(method).split(":\n")[0]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if (names is not None and node.name not in names) or node.name.startswith(
                "_"
            ):
                continue
            node.body = [ast.Pass()]
            api[f"{prefix}{node.name}"] = ast.unparse(node).split(":\n")[0]
        elif include_constants and isinstance(node, ast.AnnAssign):
            if (
                isinstance(node.target, ast.Name)
                and not node.target.id.startswith("_")
                and node.target.id.isupper()
            ):
                api[f"{prefix}{node.target.id}"] = ast.unparse(node.annotation)
        elif include_constants and isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and not target.id.startswith("_")
                    and target.id.isupper()
                ):
                    api[f"{prefix}{target.id}"] = "constant"
    return api


def py_contract():
    # Only the flat core and its flat adapters package exist; any deeper subpackage needs a rule here.
    for p in PY.rglob("*.py"):
        rel = p.relative_to(PY).parent
        assert rel in {Path("."), Path("adapters")}, f"Declare layer rules for {rel}"
    graph = TopologicalSorter()
    api: dict[str, object] = {}
    for path in sorted(PY.glob("*.py")):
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
        # The core: the model, the obligations decided over its facts, and the engine.
        if path.stem in {"engine", "model", "obligations"}:
            assert deps <= {"model", "obligations"}, path
        assert not any(d.startswith("adapters") for d in deps), path
        graph.add(path.stem, *deps)
        api.update(_extract_members(tree, "", names=set(perturb.__all__)))
        if path.stem == "reporting":
            api.update(_extract_members(tree, "reporting.", include_constants=True))
        elif path.stem == "scenarios":
            api.update(_extract_members(tree, "scenarios.", names={"builtin"}))
    tuple(graph.static_order())
    api["exports"] = sorted(perturb.__all__)
    api.update(py_adapters())
    return api


def _core_privates() -> set[str]:
    """The private members of the core's classes: methods and ``self._name`` attributes."""
    names: set[str] = set()
    for stem in sorted(CORE | {"evidence", "obligations"}):
        tree = ast.parse((PY / f"{stem}.py").read_text(encoding="utf-8"))
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            for node in ast.walk(cls):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    names.add(node.name)
                elif (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "self"
                ):
                    names.add(node.attr)
    return {n for n in names if n.startswith("_") and not n.startswith("__")}


def _reaches_in(tree: ast.AST, privates: set[str]) -> list[str]:
    """Accesses to a core object's private members. An adapter drives a session through
    ``perturb.Port``; it may use private names only on itself."""
    return [
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in privates
        and not (isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"})
    ]


def py_adapters():
    api: dict[str, object] = {}
    found = {p.stem for p in (PY / "adapters").glob("*.py")} - {"__init__"}
    assert found == ADAPTERS.keys(), f"Declare adapter dependencies for {found}"
    privates = _core_privates()
    # The rule must see the reach-ins it exists to refuse.
    for probe in ("session._fail(error)", "self._session._dispatch(name)"):
        assert _reaches_in(ast.parse(probe), privates), probe
    assert not _reaches_in(ast.parse("self._dispatch(name)"), privates)
    for name, vendors in sorted(ADAPTERS.items()):
        path = PY / "adapters" / f"{name}.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        reached = _reaches_in(tree, privates)
        assert not reached, f"{path} reaches into the core: {reached}"
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                # Two dots reach the core; one dot would reach a sibling adapter.
                assert node.level == 2 and (
                    node.module in CORE
                    or (name == "transport" and node.module == "evidence")
                ), (path, node.module)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = (
                    [node.module]
                    if isinstance(node, ast.ImportFrom)
                    else [n.name for n in node.names]
                )
                for n in names:
                    root = n.split(".")[0]
                    assert root in sys.stdlib_module_names | vendors, (path, n)
        api.update(_extract_members(tree, f"adapters.{name}.", include_constants=True))
    return api


CORE = {"engine", "harness", "model", "reporting"}


# Published .NET adapter packages and the only vendor packages each may use.
PUBLISHED_ADAPTERS = {"Perturb.Extensions.AI": {"Microsoft.Extensions.AI"}}
PUBLISHED = {CS / "Perturb.csproj"} | {
    ROOT / "dotnet" / name / f"{name}.csproj" for name in PUBLISHED_ADAPTERS
}


def dotnet_layers():
    """The core namespace never names its in-assembly adapters; adapters use only the BCL and the core,
    and sibling adapters do not reference each other's public types."""
    adapter_groups = {
        "FaultHttpHandler.cs": "http",
        "ModelResponses.cs": "http",
        "ModelWiring.cs": "http",
        "ScriptedModel.cs": "scripted",
        "McpTools.cs": "mcp",
        "McpWireHandler.cs": "mcp",
        "A2AWireHandler.cs": "a2a",
    }
    adapter_files = [
        p
        for p in (CS / "Adapters").rglob("*.cs")
        if not ({"bin", "obj"} & set(p.relative_to(CS).parts))
    ]
    assert {p.name for p in adapter_files} == adapter_groups.keys(), (
        f"Declare adapter group for {[p.name for p in adapter_files]}"
    )
    adapter_types: dict[str, set[str]] = {}
    for p in adapter_files:
        text = p.read_text(encoding="utf-8")
        group = adapter_groups[p.name]
        adapter_types.setdefault(group, set()).update(
            re.findall(
                r"\b(?:public|internal)\s+(?:sealed\s+|static\s+|partial\s+)*(?:class|record|struct|interface|enum)\s+(\w+)",
                text,
            )
        )
    all_adapter_types = set().union(*adapter_types.values()) if adapter_types else set()
    for path in CS.rglob("*.cs"):
        if {"bin", "obj"} & set(path.relative_to(CS).parts):
            continue
        text = path.read_text(encoding="utf-8")
        code = re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)
        usings = re.findall(r"^using\s+(?:static\s+)?([\w.]+)\s*;", code, re.MULTILINE)
        if path.parent.name == "Adapters":
            assert all(
                (u == "Perturb" or u.split(".")[0] == "System") for u in usings
            ), (path, usings)
            # An adapter checks the registered operations when it is built and then drives
            # the trial through a Port, as an adapter outside the assembly must.
            reached = re.findall(r"\b[Tt]rial\.(?!Operations\b)\w+", code)
            assert not reached, f"{path} uses the trial instead of a Port: {reached}"
            others = all_adapter_types - adapter_types[adapter_groups[path.name]]
            for other in others:
                assert not re.search(rf"\b{re.escape(other)}\b", code), (
                    f"{path} references sibling adapter {other}"
                )
        else:
            assert "Perturb.Adapters" not in code, path
            for adapter_type in all_adapter_types:
                assert not re.search(rf"\b{re.escape(adapter_type)}\b", code), (
                    f"Core file {path} references adapter {adapter_type}"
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
            # A published adapter builds on the public Port, as a third-party adapter does.
            visible = {n.attrib["Include"] for n in project.iter("InternalsVisibleTo")}
            assert not visible & PUBLISHED_ADAPTERS.keys(), (path, visible)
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


RULE = re.compile(r"\bR-[A-Z]+-\d+\b")

TS = ROOT / "typescript"
# What each module of the TypeScript core may import from the others (ADR 0038):
# the model nothing, the engine the model, exploration the engine, the reader
# and the report writer exploration too; each semantic
# profile the core, and semantics the profiles, which it registers in the
# model's registry; index re-exports.
TS_PROFILE = {"model", "engine", "obligations"}
TS_LAYERS = {
    "model": set(),
    "obligations": {"model"},
    "engine": {"model", "obligations"},
    "sim": {"model", "engine", "obligations"},
    "exploration": {"model", "engine", "obligations"},
    "reader": {"model", "engine", "obligations", "exploration"},
    "semantic_refund": TS_PROFILE,
    "semantic_policy": TS_PROFILE,
    "semantic_authority": TS_PROFILE,
    "semantic_proposal": {"model", "obligations"},
    "semantics": TS_PROFILE
    | {"semantic_refund", "semantic_policy", "semantic_authority", "semantic_proposal"},
    "targets": {"model", "engine", "obligations", "semantics"},
    "report": {"model", "engine", "obligations", "exploration"},
    # The perturb.dev/v2 envelope: a semantic case compiled onto the native
    # scheduler, its record and the search over a catalog, as Python's
    # semantics.py and semantic_search.py sit above its engine and reader.
    "envelope": {"model", "engine", "obligations", "reader", "report", "semantics"},
    # The adapters for fetch, for MCP over HTTP and for A2A, subpaths of the
    # package, as Python's transports are modules of perturb.adapters: each
    # drives the engine through its port, and none imports another. fetch also
    # reports the facts of the proposal swap, as Python's transport reports
    # them through perturb.evidence.
    "fetch": {"model", "engine", "obligations"},
    "mcp": {"model", "engine"},
    "a2a": {"model", "engine"},
    "cli": {
        "model",
        "engine",
        "envelope",
        "obligations",
        "exploration",
        "reader",
        "report",
        "targets",
    },
    "index": {
        "model",
        "engine",
        "envelope",
        "obligations",
        "exploration",
        "reader",
        "report",
        "targets",
        "semantics",
        "sim",
    },
}
# The only packages the TypeScript engine has, all to build and test it: the
# OpenAI SDK, the official MCP SDK and the A2A JavaScript SDK only for the
# adapter tests to drive the fetch, MCP and A2A adapters, as the Python and .NET
# adapter tests drive theirs; no source imports them.
TS_TOOLS = {
    "typescript",
    "@types/node",
    "openai",
    "@modelcontextprotocol/sdk",
    "@a2a-js/sdk",
}
# The package's entry points beside its root, each a module of typescript/src.
TS_SUBPATHS = ("fetch", "mcp", "a2a")
TS_IMPORT = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(\s*|^\s*import\s+)["']([^"']+)["']""", re.MULTILINE
)


def ts_imports(source: str) -> list[str]:
    """The module specifiers a TypeScript source imports or re-exports."""
    code = re.sub(r"//[^\n]*|/\*.*?\*/", "", source, flags=re.S)
    names = TS_IMPORT.findall(code)
    if re.search(r"\brequire\s*\(", code):
        names.append("require()")
    return names


def ts_problems(manifest: dict, lock: dict, sources: dict[str, str]) -> list[str]:
    """What breaks the TypeScript engine's rules: no runtime dependency, exactly
    the pinned compiler and Node types, a lock whose packages all come with an
    integrity hash from the npm registry and none with an install script, and
    imports only of Node's built-in modules and the modules each layer may use."""
    problems = []
    for field in (
        "dependencies",
        "peerDependencies",
        "optionalDependencies",
        "bundledDependencies",
        "bundleDependencies",
    ):
        if manifest.get(field):
            problems.append(f"package.json declares {field}")
    tools = manifest.get("devDependencies") or {}
    if set(tools) != TS_TOOLS or not all(
        re.fullmatch(r"\d+\.\d+\.\d+", str(v)) for v in tools.values()
    ):
        problems.append(f"package.json must pin exactly {sorted(TS_TOOLS)}: {tools}")
    if manifest.get("private") is not True:
        problems.append("package.json must stay private until a release publishes it")
    entries = {".": "index", **{f"./{stem}": stem for stem in TS_SUBPATHS}}
    exports = manifest.get("exports") or {}
    if set(exports) != set(entries) or any(
        exports[entry]
        != {"types": f"./dist/src/{stem}.d.ts", "default": f"./dist/src/{stem}.js"}
        for entry, stem in entries.items()
    ):
        problems.append(
            f"package.json must export exactly {sorted(entries)}: {exports}"
        )
    hooks = {"preinstall", "install", "postinstall", "prepare", "prepublish"}
    if hooks & set(manifest.get("scripts") or {}):
        problems.append("package.json runs an install script")
    packages = lock.get("packages") or {}
    root = packages.get("") or {}
    if (
        lock.get("lockfileVersion", 0) < 3
        or (root.get("devDependencies") or {}) != tools
    ):
        problems.append("package-lock.json does not lock package.json's tools")
    for name, entry in packages.items():
        if not name:
            continue
        if not str(entry.get("resolved", "")).startswith(
            "https://registry.npmjs.org/"
        ) or not str(entry.get("integrity", "")).startswith("sha512-"):
            problems.append(f"{name} is not locked to the registry by integrity")
        if entry.get("hasInstallScript"):
            problems.append(f"{name} runs an install script")
        if not entry.get("dev"):
            problems.append(f"{name} is a runtime dependency")
    if set(sources) != set(TS_LAYERS):
        problems.append(
            f"Declare layer rules for {sorted(set(sources) ^ set(TS_LAYERS))}"
        )
    if re.search(r"\bexport\s*\*", sources.get("index", "")):
        problems.append("typescript/src/index.ts must name each export for api.json")
    # Before Node.js 24 every AsyncLocalStorage ever created slows each later async
    # step, so a storage per session or per run grows a long sweep quadratically.
    storages = [
        (stem, line)
        for stem, source in sources.items()
        for line in source.splitlines()
        if "new AsyncLocalStorage" in line
    ]
    if len(storages) > 1 or any(
        not re.match(r"const \w+ = new AsyncLocalStorage\b", line)
        for _, line in storages
    ):
        problems.append(f"Create one AsyncLocalStorage at module level: {storages}")
    for stem, source in sorted(sources.items()):
        for spec in ts_imports(source):
            if spec.startswith("node:"):
                continue
            local = re.fullmatch(r"\./(\w+)\.js", spec)
            if local is None or local.group(1) not in TS_LAYERS.get(stem, set()):
                problems.append(f"typescript/src/{stem}.ts imports {spec}")
    return problems


def ts_exports(index: str) -> list[str]:
    """The names typescript/src/index.ts exports, types included."""
    names = []
    for block in re.findall(r"export\s*\{([^}]*)\}", index):
        for item in block.split(","):
            item = item.strip()
            if item:
                names.append(item.removeprefix("type ").split(" as ")[-1].strip())
    return sorted(names)


TS_DECLARATION = re.compile(
    r"export\s+(?:declare\s+)?(?:abstract\s+)?"
    r"(?:class|function|const|let|type|interface|enum)\s+(\w+)"
)


def ts_declarations(text: str) -> dict[str, list[str]]:
    """The exported top-level declarations of a compiled .d.ts file, by name, with
    comments removed and whitespace collapsed. A statement starts on a line with
    no indent that does not close a bracket."""
    code = re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.S)
    statements: list[list[str]] = []
    for line in code.splitlines():
        if not line.strip():
            continue
        if line[0] not in " \t})]" or not statements:
            statements.append([])
        statements[-1].append(line)
    found: dict[str, list[str]] = {}
    for lines in statements:
        text = " ".join(" ".join(lines).split())
        # A private member's name shows in a declaration file, but no caller sees it.
        text = re.sub(
            r"\bprivate (?:static )?(?:readonly )?(?:[gs]et )?\w+(?:\(\))?; ", "", text
        )
        match = TS_DECLARATION.match(text)
        if match:
            found.setdefault(match.group(1), []).append(text)
    return found


def ts_surface(names: list[str]) -> dict[str, list[str]]:
    """What a caller of the package sees of each exported name: its compiled
    declarations, without the members marked @internal."""
    built = TS / "dist" / "src"
    declared: dict[str, list[str]] = {}
    for stem in (
        "model",
        "obligations",
        "engine",
        "sim",
        "exploration",
        "reader",
        "report",
        "targets",
        "envelope",
    ):
        path = built / f"{stem}.d.ts"
        assert path.is_file(), f"Build the TypeScript engine first: {path} is missing"
        for name, texts in ts_declarations(path.read_text(encoding="utf-8")).items():
            declared.setdefault(name, []).extend(texts)
    missing = sorted(set(names) - set(declared))
    assert not missing, f"index.ts exports undeclared names: {missing}"
    surface = {name: declared[name] for name in names}
    # Each subpath's exports, under its name, as Python's show under their module.
    for stem in TS_SUBPATHS:
        path = built / f"{stem}.d.ts"
        assert path.is_file(), f"Build the TypeScript engine first: {path} is missing"
        for name, texts in ts_declarations(path.read_text(encoding="utf-8")).items():
            surface[f"{stem}.{name}"] = texts
    assert not any(
        "@internal" in t or "latched(" in t for d in surface.values() for t in d
    )
    return surface


def typescript_contract():
    manifest = json.loads((TS / "package.json").read_bytes())
    lock = json.loads((TS / "package-lock.json").read_bytes())
    for path in TS.joinpath("src").rglob("*"):
        assert path.parent == TS / "src", f"Declare layer rules for {path}"
    sources = {
        p.stem: p.read_text(encoding="utf-8") for p in sorted((TS / "src").glob("*.ts"))
    }
    problems = ts_problems(manifest, lock, sources)
    assert not problems, problems
    # Negative controls: the rules see what they exist to refuse.
    assert ts_problems({**manifest, "dependencies": {"x": "1.0.0"}}, lock, sources)
    assert ts_problems(manifest, lock, {**sources, "model": 'import "./engine.js";'})
    assert ts_problems(manifest, lock, {**sources, "engine": 'import x from "lodash";'})
    assert ts_problems(manifest, lock, {**sources, "reader": "const x = require('y');"})
    hooked = {**lock, "packages": {**lock["packages"], "x": {"hasInstallScript": True}}}
    assert ts_problems(manifest, hooked, sources)
    assert ts_problems(
        manifest, lock, {**sources, "index": 'export * from "./model.js";'}
    )
    assert ts_problems(
        {**manifest, "exports": {**manifest["exports"], "./engine": {}}}, lock, sources
    )
    assert ts_problems(
        manifest, lock, {**sources, "fetch": 'import OpenAI from "openai";'}
    )
    # The proposal swap reports facts; it does not judge them.
    assert ts_problems(manifest, lock, {**sources, "fetch": 'import "./semantics.js";'})
    # The adapters do not depend on each other, nor on the SDK their tests drive.
    assert ts_problems(manifest, lock, {**sources, "mcp": 'import "./fetch.js";'})
    assert ts_problems(
        manifest,
        lock,
        {
            **sources,
            "mcp": 'import { Client } from "@modelcontextprotocol/sdk/client";',
        },
    )
    assert ts_problems(manifest, lock, {**sources, "a2a": 'import "./mcp.js";'})
    assert ts_problems(
        manifest, lock, {**sources, "a2a": 'import { Client } from "@a2a-js/sdk";'}
    )
    tools = dict(manifest["devDependencies"])
    del tools["@a2a-js/sdk"]
    assert ts_problems({**manifest, "devDependencies": tools}, lock, sources)
    assert ts_problems(
        {**manifest, "exports": {".": manifest["exports"]["."]}}, lock, sources
    )
    per_session = sources["engine"].replace(
        "export class Session {",
        "export class Session {\n  private readonly scope = new AsyncLocalStorage();",
    )
    assert per_session != sources["engine"]
    assert ts_problems(manifest, lock, {**sources, "engine": per_session})
    return ts_surface(ts_exports(sources["index"]))


def numbered_rules(contract: str, oracle: list[str], cases: list[dict]) -> list[str]:
    """Every numbered rule of the contract is the oracle's, and the generated
    vectors (conformance/oracle.json) accept and reject each one (#32)."""
    defined = re.findall(r"^- \*\*(R-[A-Z]+-\d+)\.\*\*", contract, re.MULTILINE)
    problems = [
        f"{r} is defined twice" for r in sorted(set(defined)) if defined.count(r) > 1
    ]
    problems += [
        f"{r} is cited but not defined"
        for r in sorted(set(RULE.findall(contract)) - set(defined))
    ]
    if sorted(defined) != sorted(oracle):
        problems.append(
            f"The contract numbers {sorted(defined)}; the oracle implements {sorted(oracle)}"
        )
    for rule in defined:
        for side in ("accepts", "rejects"):
            if not any(rule in case[side] for case in cases):
                problems.append(f"{rule} has no {side[:-1]}ing vector")
    for case in cases:
        for rule in [*case["accepts"], *case["rejects"], *case["forgeries"]]:
            if rule not in defined:
                problems.append(
                    f"{case['name']} cites {rule}, which the contract does not define"
                )
    return problems


def foreign_imports(source: str) -> list[str]:
    """Modules outside the standard library that the reference interpreter or
    its generator imports; an SDK among them would make the reference agree
    with the SDK by construction (#32)."""
    names = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names.append(node.module or "")
    allowed = {*sys.stdlib_module_names, "__future__", "oracle"}
    return [name for name in names if name.split(".")[0] not in allowed]


def check_numbered_rules():
    sys.path.insert(0, str(ROOT / "conformance"))
    from oracle import RULES

    for name in ("oracle.py", "generate.py"):
        source = (ROOT / "conformance" / name).read_text(encoding="utf-8")
        assert not foreign_imports(source), (name, foreign_imports(source))
    assert foreign_imports("import json\nfrom perturb.engine import _Schedule") == [
        "perturb.engine"
    ]
    contract = (ROOT / "spec/contract.md").read_text(encoding="utf-8")
    cases = json.loads((ROOT / "conformance/oracle.json").read_bytes())["cases"]
    problems = numbered_rules(contract, list(RULES), cases)
    assert not problems, problems
    # Negative control: the gate notices a rule whose rejecting vectors are gone.
    rule = next(iter(RULES))
    stripped = [{**c, "rejects": [r for r in c["rejects"] if r != rule]} for c in cases]
    assert numbered_rules(contract, list(RULES), stripped) == [
        f"{rule} has no rejecting vector"
    ]


NUMBERS = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen "
    "fourteen fifteen sixteen seventeen eighteen nineteen twenty"
).split()


def registered_targets() -> dict[str, set[str]]:
    """The built-in targets of each command line, read from its registry."""
    python: set[str] = set()
    tree = ast.parse((ROOT / "python/perturb/scenarios.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.AnnAssign)
            and getattr(node.target, "id", "") == "_TARGETS"
        ):
            assert isinstance(node.value, ast.Dict)
            python |= {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
        if isinstance(node, ast.For) and getattr(node.target, "id", "") == "_name":
            assert isinstance(node.iter, ast.Tuple)
            python |= {e.value for e in node.iter.elts if isinstance(e, ast.Constant)}
    cs = "".join(
        p.read_text(encoding="utf-8") for p in sorted((CS).glob("*.cs"))
    ).replace("\r\n", "\n")
    dotnet = set(re.findall(r'registry\.Register\("([^"]+)"', cs))
    profiles = re.search(r"string\[\] Profiles = \[([^\]]*)\]", cs)
    assert profiles
    for name in re.findall(r'"([^"]+)"', profiles.group(1)):
        start = cs.index(f'"{name}" => new(')
        # A profile whose Resolve case passes no simulation is no target.
        end = re.search(r'\n\s+(?:"[^"]+" =>|_ =>)', cs[start + 1 :])
        assert end
        case = cs[start : start + 1 + end.start()]
        if not case.rstrip().rstrip(",").endswith("null)"):
            dotnet.add(name)
    ts = (ROOT / "typescript/src/targets.ts").read_text(encoding="utf-8")
    block = re.search(r"const TARGETS = new Map<.*?\n\]\);", ts, re.S)
    profiled = re.search(r"const PROFILED = \[([^\]]*)\]", ts)
    assert block and profiled
    typescript = set(re.findall(r'\[\s*"([^"]+)",', block.group(0)))
    typescript |= set(re.findall(r'"([^"]+)"', profiled.group(1)))
    return {"python": python, "dotnet": dotnet, "typescript": typescript}


def documented_targets() -> dict[str, tuple[list[str], str | None]]:
    """Each list of built-in targets that a document states, with the number
    it states, if any."""
    security = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    stated = re.search(r"registry of (\w+) local targets \(([^)]*)\)", security)
    contract = (ROOT / "spec/contract.md").read_text(encoding="utf-8")
    sentence = re.search(r"run only the built-in targets, [^:]*:(.*?`)\.", contract)
    page = (ROOT / "python/perturb/explore.html").read_text(encoding="utf-8")
    script = re.search(r"const builtInTargets = new Set\(\[(.*?)\]\)", page, re.S)
    # A document that no longer states its list lists no target.
    return {
        "SECURITY.md": (
            re.findall(r"`([^`]+)`", stated.group(2)) if stated else [],
            stated.group(1) if stated else None,
        ),
        "spec/contract.md": (
            re.findall(r"`([^`]+)`", sentence.group(1)) if sentence else [],
            None,
        ),
        "python/perturb/explore.html": (
            re.findall(r'"([^"]+)"', script.group(1)) if script else [],
            None,
        ),
    }


def target_lists(
    registries: dict[str, set[str]], documents: dict[str, tuple[list[str], str | None]]
) -> list[str]:
    """The three command lines hold the same built-in targets, and every
    document that lists them lists exactly those (#66)."""
    (first, reference), *others = registries.items()
    problems = [
        f"The {name} registry differs from the {first} one: {sorted(targets ^ reference)}"
        for name, targets in others
        if targets != reference
    ]
    for document, (listed, count) in documents.items():
        if len(set(listed)) != len(listed):
            problems.append(f"{document} lists a target twice")
        if set(listed) != reference:
            problems.append(
                f"{document} differs from the registries: {sorted(set(listed) ^ reference)}"
            )
        if count is not None and count != NUMBERS[len(reference)]:
            problems.append(
                f"{document} says {count} targets; the registries hold {len(reference)}"
            )
    return problems


def check_target_lists():
    registries = registered_targets()
    documents = documented_targets()
    problems = target_lists(registries, documents)
    assert not problems, problems
    # Negative controls: a target missing from one registry or one document,
    # and a stated count that does not match, are each reported.
    python = registries["python"]
    gone = sorted(python)[0]
    assert target_lists({**registries, "dotnet": python - {gone}}, documents) == [
        f"The dotnet registry differs from the python one: {[gone]}"
    ]
    listed, count = documents["SECURITY.md"]
    assert target_lists(
        registries, {"SECURITY.md": ([t for t in listed if t != gone], count)}
    ) == [f"SECURITY.md differs from the registries: {[gone]}"]
    assert target_lists(registries, {"SECURITY.md": (listed, "fourteen")}) == [
        f"SECURITY.md says fourteen targets; the registries hold {len(python)}"
    ]


def declared_versions() -> dict[str, str | None]:
    """Each place that states the release (#67): the three SDK constants, the
    three package files and the newest released heading of the change log."""

    def found(path: str, pattern: str) -> str | None:
        match = re.search(pattern, (ROOT / path).read_text(encoding="utf-8"), re.M)
        return match.group(1) if match else None

    lock = json.loads((TS / "package-lock.json").read_bytes())
    return {
        "python/perturb/model.py": found(
            "python/perturb/model.py", r'^SDK_VERSION = "([^"]*)"$'
        ),
        "python/pyproject.toml": tomllib.loads(
            (ROOT / "python/pyproject.toml").read_text(encoding="utf-8")
        )["project"]["version"],
        "dotnet/Perturb/Experiment.cs": found(
            "dotnet/Perturb/Experiment.cs", r'SdkVersion = "([^"]*)";'
        ),
        "dotnet/Directory.Build.props": found(
            "dotnet/Directory.Build.props", r"<Version>([^<]*)</Version>"
        ),
        "typescript/src/model.ts": found(
            "typescript/src/model.ts", r'^export const SDK_VERSION = "([^"]*)";$'
        ),
        "typescript/package.json": json.loads((TS / "package.json").read_bytes())[
            "version"
        ],
        "typescript/package-lock.json": lock["version"],
        "typescript/package-lock.json packages": lock["packages"][""]["version"],
        "CHANGELOG.md": found("CHANGELOG.md", r"^## ([0-9][^ ]*) "),
    }


def versions(declared: dict[str, str | None]) -> list[str]:
    """Every runtime states one release, the newest heading of the change log;
    TypeScript marks it -preview until its package is supported (#67)."""
    release = declared.get("CHANGELOG.md")
    if release is None or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", release):
        return [f"CHANGELOG.md has no released heading: {release!r}"]
    return [
        f"{place} states {stated!r}, not {expected!r}"
        for place, stated in declared.items()
        if stated
        != (
            expected := release
            + ("-preview" if place.startswith("typescript/") else "")
        )
    ]


def check_versions():
    declared = declared_versions()
    problems = versions(declared)
    assert not problems, problems
    # Negative controls: one constant raised alone, TypeScript without its
    # suffix, and a change log without a released heading are each reported.
    release = declared["CHANGELOG.md"]
    assert versions({**declared, "dotnet/Perturb/Experiment.cs": "9.9.9"}) == [
        f"dotnet/Perturb/Experiment.cs states '9.9.9', not {release!r}"
    ]
    assert versions({**declared, "typescript/package.json": release}) == [
        f"typescript/package.json states {release!r}, not '{release}-preview'"
    ]
    assert versions({**declared, "CHANGELOG.md": None}) == [
        "CHANGELOG.md has no released heading: None"
    ]


def main():
    check_numbered_rules()
    check_target_lists()
    check_versions()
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
    state = {
        "python": py_contract(),
        "dotnet": dotnet_contract(),
        "typescript": typescript_contract(),
    }
    if sys.argv[1:] == ["--snapshot"]:
        BASELINE.write_text(
            json.dumps(state, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    assert json.loads(BASELINE.read_bytes()) == state, (
        "API surface changed. Review compatibility before updating api.json."
    )
    print(
        "Layer, import graph, public declaration, numbered rule, target list "
        "and version gates passed"
    )


if __name__ == "__main__":
    main()
