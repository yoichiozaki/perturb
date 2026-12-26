"""Test both packaged CLIs and the native NuGet API in disposable, feed-isolated consumers."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.sax.saxutils import quoteattr

from perturb.model import SDK_VERSION

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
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


def main():
    with TemporaryDirectory() as scratch:
        home = Path(scratch)
        env = {
            **os.environ,
            "NUGET_PACKAGES": str(home / "packages"),
            "PYTHONNOUSERSITE": "1",
        }
        env.pop("PYTHONPATH", None)

        def check(*args, code=0, cwd=home):
            process = subprocess.run(
                args, cwd=cwd, env=env, capture_output=True, timeout=150
            )
            if process.returncode != code:
                raise RuntimeError(args, process.stdout, process.stderr)
            return process.stdout

        for runtime in ("python", "dotnet"):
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
            else:
                scripts = root / "tools"
                check(
                    "dotnet",
                    "tool",
                    "install",
                    "Perturb.Cli",
                    "--version",
                    SDK_VERSION,
                    "--tool-path",
                    scripts,
                    "--source",
                    DIST,
                )
            cli = scripts / ("perturb.exe" if os.name == "nt" else "perturb")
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
            check(
                cli,
                "semantic",
                "explore",
                ROOT / "experiments/semantic/pairs.json",
                "--variant",
                "broken",
                "--out",
                "drift",
                code=1,
                cwd=root,
            )
            check(
                cli, "semantic", "verify-search", "drift/explore.json", code=1, cwd=root
            )
            assert b"route-drift" in (root / "drift/report.html").read_bytes()
            elapsed = time.monotonic() - start
            print(runtime, "clean install to comparison (s)", round(elapsed, 2))
            assert elapsed < 300
        sample = home / "inventory"
        shutil.copytree(
            ROOT / "samples/dotnet", sample, ignore=shutil.ignore_patterns("bin", "obj")
        )
        check(
            "dotnet",
            "restore",
            "--source",
            DIST,
            f"-p:PerturbVersion={SDK_VERSION}",
            cwd=sample,
        )
        native = check(
            "dotnet",
            "run",
            "--no-restore",
            f"-p:PerturbVersion={SDK_VERSION}",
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
            f"-p:PerturbVersion={SDK_VERSION}",
            cwd=sample,
        )
        native = check(
            "dotnet",
            "run",
            "--no-restore",
            f"-p:PerturbVersion={SDK_VERSION}",
            cwd=sample,
        ).splitlines()
        assert native == first, (native, first)
        print("First-agent sample parity passed")
        adapter = home / "adapter"
        adapter.mkdir()
        (adapter / "Adapter.csproj").write_text(
            CONSUMER.format(version=SDK_VERSION), encoding="utf-8"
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
