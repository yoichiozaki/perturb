"""Test the three packaged CLIs and the native NuGet and npm APIs in disposable,
feed-isolated consumers."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from xml.sax.saxutils import quoteattr

from perturb.model import SDK_VERSION

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
# The same release as SDK_VERSION, in SemVer's form (2.0.0-rc.1 for 2.0.0rc1).
NUGET_VERSION = ET.parse(ROOT / "dotnet/Directory.Build.props").findtext(
    "PropertyGroup/Version"
)
NPM = shutil.which("npm") or "npm"
RUNTIMES = ("python", "dotnet", "typescript")
# What the npm package holds: its manifest, readme and license, and the build of src.
PACKED = ("package/package.json", "package/README.md", "package/LICENSE")
SHIPPED = (
    "cli.js",
    "index.js",
    "index.d.ts",
    "report.html",
    "explore.html",
    "changes.html",
    "refund.json",
    "scaffold/plain.mts.tmpl",
    "scaffold/openai.mts.tmpl",
    "scaffold/openai-agents.mts.tmpl",
    "scaffold/ai-sdk.mts.tmpl",
    "scaffold/langgraph.mts.tmpl",
    "scaffold/perturb-host.mts.tmpl",
)
# The toy agents each command line writes from its package alone, or on an SDK
# this consumer has; conformance/adapters.py runs Python's other frameworks.
AGENTS = {
    "python": ("plain",),
    "dotnet": ("plain", "extensions-ai"),
    "typescript": ("plain", "openai", "openai-agents", "ai-sdk", "langgraph"),
}
# Link the SDKs that the TypeScript toy agents need into the consumer, which has
# no registry to install them from: argv is the installed folder and the consumer's.
LINK = """
const { mkdirSync, symlinkSync } = require("node:fs");
const { dirname, join } = require("node:path");
const [installed, consumer] = process.argv.slice(1);
const langchain = ["core", "langgraph", "openai"].map((name) => "@langchain/" + name);
for (const name of ["openai", "@openai/agents", "ai", "@ai-sdk/openai", ...langchain]) {
  const link = join(consumer, name);
  mkdirSync(dirname(link), { recursive: true });
  symlinkSync(join(installed, name), link, "junction");
}
"""
CONSUMER = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net10.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
  </PropertyGroup>
  <ItemGroup>
    <PackageReference Include="Perturb.Extensions.AI" Version="[{version}]" />
  </ItemGroup>
</Project>
"""
# A packaged adapter outside the repository: a replaced read reaches the caller.
ADAPTER = """using Microsoft.Extensions.AI;
using Perturb;
using Perturb.Extensions.AI;

var registry = new ScenarioRegistry();
registry.Register("lookup", new Dictionary<string, OperationKind> { ["search"] = OperationKind.Read },
    _ => new Lookup());
var plan = Experiment.Create("adapter", "lookup", "A replaced read reaches the caller.",
    [new Fault("search", "replace", Value: "empty")], [new Check("min", "found", 1)]);
var run = await new Runner(registry).RunAsync(plan);
foreach (var row in run.Results) Console.WriteLine($"{row.Arm},{row.Outcome},{row.Metrics["found"]}");

sealed class Lookup : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken ct)
    {
        var search = AIFunctionFactory.Create((string query) => "policy-7", "search", "Search.");
        var tool = trial.Instrument([search])[0];
        var result = await tool.InvokeAsync(new AIFunctionArguments { ["query"] = "x" }, ct);
        // AIFunctionFactory returns a JsonElement; ToString gives the string value.
        return new Dictionary<string, int> { ["found"] = result?.ToString() == "policy-7" ? 1 : 0 };
    }

    public ValueTask DisposeAsync() => default;
}
"""


def vendor_feeds():
    """The machine's enabled NuGet sources, such as nuget.org or an approved mirror."""
    listing = subprocess.run(
        ["dotnet", "nuget", "list", "source", "--format", "short"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    feeds = [line[2:].strip() for line in listing.splitlines() if line.startswith("E ")]
    assert feeds, "Enable a NuGet source for vendor packages"
    return feeds


def isolated_config():
    """Perturb packages resolve only from dist; vendor packages only from the machine's
    own sources. Source mapping stops a package on another feed from shadowing Perturb."""
    feeds = [f for f in vendor_feeds() if Path(f).resolve() != DIST.resolve()]
    sources = "".join(
        f"<add key={quoteattr(f'vendor{n}')} value={quoteattr(feed)} />"
        for n, feed in enumerate(feeds)
    )
    mapping = "".join(
        f"<packageSource key={quoteattr(f'vendor{n}')}>"
        '<package pattern="*" /></packageSource>'
        for n in range(len(feeds))
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n<configuration><packageSources>'
        f'<clear /><add key="dist" value={quoteattr(str(DIST))} />{sources}'
        "</packageSources><disabledPackageSources><clear /></disabledPackageSources>"
        "<packageSourceMapping>"
        '<packageSource key="dist"><package pattern="Perturb" />'
        '<package pattern="Perturb.*" /></packageSource>'
        f"{mapping}</packageSourceMapping></configuration>\n"
    )


def packed_typescript():
    """The one npm tarball in dist, checked to hold the build of src and nothing else."""
    tarballs = sorted(DIST.glob("perturb-agents-*.tgz"))
    assert len(tarballs) == 1, tarballs
    with tarfile.open(tarballs[0]) as archive:
        names = archive.getnames()
        license_text = archive.extractfile("package/LICENSE").read()
    assert license_text == (ROOT / "LICENSE").read_bytes(), "typescript/LICENSE drifted"
    assert set(PACKED) <= set(names), names
    assert all(n in PACKED or n.startswith("package/dist/src/") for n in names), [
        n for n in names if n not in PACKED and not n.startswith("package/dist/src/")
    ]
    assert {f"package/dist/src/{f}" for f in SHIPPED} <= set(names), names
    return tarballs[0]


def scaffolds(runtime, cli, scripts, root, check):
    """``perturb init --agent`` from the installed command line, then the host it
    writes: the plain toy agent's lines, which every language must print alike, in
    .NET the Microsoft.Extensions.AI one against the packaged adapter, and in
    TypeScript those on the OpenAI SDK, the OpenAI Agents SDK, the Vercel AI SDK
    and LangGraph. The main variant is accepted and gated; the broken one fails the
    gate with its new findings, the first of which reproduces (ADR 0057). On the
    model seam the broken agent also refunds twice when its model asks for the
    refund twice in one answer, which the main one's idempotent refund absorbs."""
    if runtime == "typescript":
        sdks = ROOT / "typescript/node_modules"
        assert sdks.is_dir(), "Run npm ci --prefix typescript --ignore-scripts first"
        check("node", "-e", LINK, sdks, root / "node_modules")
    printed = []
    for agent in AGENTS[runtime]:
        folder = root / f"host-{agent}"
        folder.mkdir()
        check(cli, "init", "--agent", agent, cwd=folder)
        if runtime == "python":
            host = [scripts / "python", "perturb_host.py"]
        elif runtime == "typescript":
            host = ["node", "perturb-host.mts"]
        else:
            (folder / "nuget.config").write_text(isolated_config(), encoding="utf-8")
            check("dotnet", "build", "-o", "out", cwd=folder)
            host = ["dotnet", str(folder / "out" / "PerturbHost.dll")]
        steps = [
            (["capabilities"], 0),
            (["explore"], 0),
            (["accept", "--baseline", "baseline"], 0),
            (["gate", "--baseline", "baseline"], 0),
            (
                ["gate", "--baseline", "baseline", "--variant", "broken", "--out", "b"],
                1,
            ),
            (["reproduce", "b/search/refund/finding-1.json", "--variant", "broken"], 1),
        ]
        outputs = [
            check(*host, *args, code=code, cwd=folder).replace(b"\r\n", b"\n")
            for args, code in steps
        ]
        if agent == "plain":
            printed += outputs
        new = ["response_loss on issue_refund #1"]
        if agent != "plain":
            new.insert(0, "repeated_call on model #2")
        for index, finding in enumerate(new, 1):
            gated = f"  new finding-{index}: {finding} by refunds".encode()
            assert gated in outputs[4], outputs[4]
        junit = (folder / "b/changes/refund/changes.xml").read_text(encoding="utf-8")
        counts = f'tests="{len(new) + 1}" failures="{len(new)}"'
        assert counts in junit, junit
        print(runtime, agent, "scaffold: main accepted and gated, broken gated out")
    return printed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runtime",
        action="append",
        choices=RUNTIMES,
        help="test only this runtime's package and skip the cross-runtime samples "
        "(repeatable; default: all three and the samples)",
    )
    runtimes = parser.parse_args().runtime or list(RUNTIMES)
    with TemporaryDirectory() as scratch:
        home = Path(scratch)
        env = {
            **os.environ,
            "NUGET_PACKAGES": str(home / "packages"),
            "PYTHONNOUSERSITE": "1",
            # An empty cache and a registry that does not answer: the package
            # must install from its tarball alone.
            "npm_config_cache": str(home / "npm-cache"),
            "npm_config_registry": "http://127.0.0.1:9/",
            "npm_config_update_notifier": "false",
        }
        env.pop("PYTHONPATH", None)

        def check(*args, code=0, cwd=home):
            process = subprocess.run(
                args, cwd=cwd, env=env, capture_output=True, timeout=150
            )
            if process.returncode != code:
                raise RuntimeError(args, process.stdout, process.stderr)
            return process.stdout

        hosted: dict[str, list[bytes]] = {}
        for runtime in RUNTIMES:
            if runtime not in runtimes:
                continue
            start = time.monotonic()
            root = home / runtime
            root.mkdir()
            if runtime == "python":
                check(sys.executable, "-m", "venv", root / "env")
                scripts = root / "env" / ("Scripts" if os.name == "nt" else "bin")
                check(
                    scripts / "python",
                    "-m",
                    "pip",
                    "install",
                    "--no-index",
                    DIST / f"perturb_agents-{SDK_VERSION}-py3-none-any.whl",
                )
                check(
                    scripts / "python",
                    "-c",
                    "from perturb import Experiment, run; import perturb; print(perturb.__file__)",
                )
                # Optional adapters are extras, and pytest discovers the plugin by entry point.
                check(
                    scripts / "python",
                    "-c",
                    "import importlib.metadata as m; "
                    "r = m.requires('perturb-agents'); "
                    "assert any('agent-framework' in x and 'extra' in x for x in r), r; "
                    "assert any(e.name == 'perturb' for e in m.entry_points(group='pytest11'))",
                )
                # No synthetic marker of a prompt, an argument, a reply, an
                # exception or a hypothesis reaches what the installed package
                # writes or prints (#68); without pytest here, the test ids are
                # checked by the adapters' environment and the unit tests.
                printed = check(scripts / "python", ROOT / "conformance/markers.py")
                assert b"markers: no marker" in printed, printed
            elif runtime == "dotnet":
                scripts = root / "tools"
                check(
                    "dotnet",
                    "tool",
                    "install",
                    "Perturb.Cli",
                    "--version",
                    NUGET_VERSION,
                    "--tool-path",
                    scripts,
                    "--source",
                    DIST,
                )
            else:
                (root / "package.json").write_text(
                    '{"name": "consumer", "private": true, "type": "module"}\n',
                    encoding="utf-8",
                )
                check(
                    NPM,
                    "install",
                    "--offline",
                    "--ignore-scripts",
                    "--no-audit",
                    "--no-fund",
                    packed_typescript(),
                    cwd=root,
                )
                # Each entry point resolves from the consumer, with its types.
                check(
                    "node",
                    "--input-type=module",
                    "-e",
                    "for (const entry of ['', '/fetch', '/mcp', '/a2a', '/tools', "
                    "'/scripted', '/host']) "
                    "await import('perturb-agents' + entry); "
                    "const p = await import('perturb-agents'); "
                    "if (typeof p.run !== 'function' || typeof p.pool !== 'function') "
                    "process.exit(1);",
                    cwd=root,
                )
                assert (
                    root / "node_modules/perturb-agents/dist/src/index.d.ts"
                ).is_file()
                # The README's examples as a user saves and runs them (Node.js 22.18
                # or later strips the types), printing what the README shows.
                readme = (ROOT / "typescript/README.md").read_text(encoding="utf-8")
                for example, begins in (
                    ("first-agent.ts", "broken failed\n"),
                    ("attach-agent.ts", "Perturb found 1 finding in refunds (broken)"),
                ):
                    (root / example).write_bytes(
                        (ROOT / "typescript/examples" / example).read_bytes()
                    )
                    printed = check("node", example, cwd=root).decode()
                    printed = printed.replace("\r\n", "\n").rstrip("\n")
                    assert printed.startswith(begins), printed
                    assert f"```text\n{printed}\n```\n" in readme, (
                        "typescript/README.md shows other output",
                        printed,
                    )
                scripts = root / "node_modules" / ".bin"
            names = {"typescript": "perturb.cmd"} if os.name == "nt" else {}
            cli = scripts / names.get(
                runtime, "perturb.exe" if os.name == "nt" else "perturb"
            )
            check(cli, "init", cwd=root)
            check(cli, "validate", "experiments", cwd=root)
            for variant in ("broken", "fixed"):
                check(
                    cli,
                    "run",
                    "experiments/refund.json",
                    "--variant",
                    variant,
                    "--out",
                    variant,
                    code=int(variant == "broken"),
                    cwd=root,
                )
                rows = json.loads((root / variant / "run.json").read_bytes())["results"]
                assert len(rows) == 6 and all(
                    r["metrics"]["refunds"] == (2 if variant == "broken" else 1)
                    for r in rows[1::2]
                )
            check(
                cli,
                "compare",
                "broken/run.json",
                "fixed/run.json",
                "--out",
                "comparison",
                cwd=root,
            )
            assert (root / "comparison/report.html").stat().st_size > 10000
            # The exploration report's template ships in the package too.
            check(
                cli,
                "explore",
                "experiments/refund.json",
                "--variant",
                "broken",
                "--depth",
                "1",
                "--out",
                "explored",
                code=1,
                cwd=root,
            )
            page = (root / "explored/explore.html").read_bytes()
            assert len(page) > 10000 and b"__PERTURB_DATA__" not in page
            # Pools of records, with a before pool, in every runtime.
            check(
                cli,
                "pool",
                "broken/run.json",
                "--before",
                "fixed/run.json",
                "--out",
                "pooled",
                code=1,
                cwd=root,
            )
            pooled = json.loads((root / "pooled/pool.json").read_bytes())
            change = json.loads((root / "pooled/comparison.json").read_bytes())
            assert (pooled["verdict"], change["verdict"]) == ("violation", "regressed")
            # A semantic profile, and a perturb.dev/v2 search of 1.x, which has the
            # finding too.
            check(
                cli,
                "run",
                ROOT / "experiments/profiles/pair-preserve.json",
                "--variant",
                "broken",
                "--out",
                "drift",
                code=1,
                cwd=root,
            )
            assert b"route-drift" in (root / "drift/report.html").read_bytes()
            lines = check(
                cli,
                "verify-search",
                ROOT / "conformance/corpus/v2/searches/pairs-broken.json",
                code=1,
                cwd=root,
            )
            assert b"route-drift" in lines
            elapsed = time.monotonic() - start
            print(runtime, "clean install to comparison (s)", round(elapsed, 2))
            assert elapsed < 300
            hosted[runtime] = scaffolds(runtime, cli, scripts, root, check)
        if len(hosted) > 1:
            # One toy agent and one host in every language print the same lines.
            plain, *others = hosted.values()
            assert all(lines == plain for lines in others), hosted
            print("Scaffolded host parity passed")
        if set(runtimes) != set(RUNTIMES):
            return
        sample = home / "inventory"
        shutil.copytree(
            ROOT / "samples/dotnet", sample, ignore=shutil.ignore_patterns("bin", "obj")
        )
        check(
            "dotnet",
            "restore",
            "--source",
            DIST,
            f"-p:PerturbVersion={NUGET_VERSION}",
            cwd=sample,
        )
        native = check(
            "dotnet",
            "run",
            "--no-restore",
            f"-p:PerturbVersion={NUGET_VERSION}",
            cwd=sample,
        )
        installed = (
            home
            / "python"
            / "env"
            / ("Scripts" if os.name == "nt" else "bin")
            / "python"
        )
        py = check(installed, ROOT / "samples/extensions.py")
        assert (
            native.splitlines()
            == py.splitlines()
            == [b"1,control,Passed,1", b"1,treatment,Passed,0"]
        ), (native, py)
        print("Inventory extension parity passed")
        # The README's own-agent example in both languages, against the packages.
        first = check(installed, ROOT / "samples/first_agent.py").splitlines()
        assert first[0] == b"broken failed" and first[-1] == b"fixed passed", first
        assert len(first) == 7 and all(b"observed 2" in line for line in first[1:6])
        code = (ROOT / "samples/first_agent.py").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        assert code.split('"""', 2)[2].strip() in readme, "README example drifted"
        sample = home / "first-agent"
        shutil.copytree(
            ROOT / "samples/first-agent",
            sample,
            ignore=shutil.ignore_patterns("bin", "obj"),
        )
        check(
            "dotnet",
            "restore",
            "--source",
            DIST,
            f"-p:PerturbVersion={NUGET_VERSION}",
            cwd=sample,
        )
        native = check(
            "dotnet",
            "run",
            "--no-restore",
            f"-p:PerturbVersion={NUGET_VERSION}",
            cwd=sample,
        ).splitlines()
        assert native == first, (native, first)
        print("First-agent sample parity passed")
        adapter = home / "adapter"
        adapter.mkdir()
        (adapter / "Adapter.csproj").write_text(
            CONSUMER.format(version=NUGET_VERSION), encoding="utf-8"
        )
        (adapter / "Program.cs").write_text(ADAPTER, encoding="utf-8")
        (adapter / "nuget.config").write_text(isolated_config(), encoding="utf-8")
        check("dotnet", "restore", cwd=adapter)
        output = check("dotnet", "run", "--no-restore", cwd=adapter)
        assert output.splitlines() == [b"control,Passed,1", b"treatment,Failed,0"], (
            output
        )
        print("Packaged Perturb.Extensions.AI adapter passed")


if __name__ == "__main__":
    main()
