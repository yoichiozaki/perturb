"""Run real oracle tests on isolated mutations, never editing the checkout."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]


def check():
    cases = [
        ("engine.py", "if result.committed:", "if not result.committed:"),
        ("engine.py", "metrics[c.metric] <= c.limit", "metrics[c.metric] < c.limit"),
        ("scenarios.py", "key = order if fixed else", "key = order if True else"),
        (
            "semantic_policy.py",
            "f.subject, f.role, f.value, f.unit",
            "f.subject, rule.predicate, f.value, f.unit",
        ),
        (
            "semantic_authority.py",
            "if _scope(item) != scope:",
            "if _scope(item)[3:] != scope[3:]:",
        ),
        ("reporting.py", "or event.call not in eligible", "or False"),
        (
            "engine.py",
            "and (not self.at_commit or self.hits[idx] < f.limit)",
            "and True",
        ),
        ("engine.py", "if value in calls:", "if True:"),
        ("engine.py", "if value in unknown:", "if False:"),
        (
            "reporting.py",
            'losses[event.call]) if event.kind == "commit" else None',
            "losses[event.call]) if True else None",
        ),
        # A fault that changed nothing must not pass, and only the runtime and
        # the adapter decide whether it did.
        ("engine.py", "elif n not in applied:", "elif False:"),
        (
            "engine.py",
            'self._exposed(index, "applied" if applied else "ineffective")',
            'self._exposed(index, "applied")',
        ),
        (
            "engine.py",
            'if any(e.kind != "note" for e in self._events[start:]):',
            "if True:",
        ),
        ("reporting.py", 'and event.exposure != "applied"', "and False"),
        (
            "reporting.py",
            'ended = row.issues in (("aborted",), ("deadline",), ("infrastructure",))',
            "ended = True",
        ),
        # Two effects never act in one later phase of one call; built-in kinds
        # end the call, and invocations are comparable only when counted alike.
        ("model.py", "self._phases(declared)", "None"),
        (
            "model.py",
            'if shared == "admit" or a.kind in BUILT_INS:',
            'if shared == "admit":',
        ),
        ("model.py", "and a.after == b.after", ""),
        # An adapter outside the core reaches exploration only through its port.
        (
            "engine.py",
            'name, agent, action, "call", offers=self._offers(offers)',
            'name, agent, action, "call", offers=frozenset()',
        ),
        # explore.json credits each exposure to the rule that had it.
        (
            "exploration.py",
            "counts[e.rule - 1][e.exposure] += 1",
            "counts[0][e.exposure] += 1",
        ),
        # A search reports the eligible sets it left unrun, and a reader checks
        # every frontier's calls against evidence, the control's included.
        (
            "exploration.py",
            "len(candidates) + search.superset + budget + stopped",
            "len(candidates) + search.superset + stopped",
        ),
        ("exploration.py", "pending = {frozenset(proposal)}", "pending = set()"),
        ("reporting.py", "if not extends(n):", "if n == 0 or not extends(n):"),
        ("reporting.py", "if known != call.capability:", "if False:"),
        # A record states which calls were in a gather, and a reader rebuilds
        # every frontier from all of its arms: the definition's controls and an
        # extended candidate's later trials, with their gathers and commits.
        ("engine.py", "gather=facts.concurrent", "gather=False"),
        ("reporting.py", 'if event.get("gather", True) is not True:', "if False:"),
        ("reporting.py", "rows = controls", "rows = controls[:1]"),
        (
            "reporting.py",
            "arms = (*candidates[n - 1].evidence, *later.get(n, ()))",
            "arms = candidates[n - 1].evidence",
        ),
        ("reporting.py", "_Facts(e.gather, ", "_Facts(False, "),
        (
            "reporting.py",
            'raise ValueError("A candidate\'s exposures must be the ones its arms show")',
            "pass",
        ),
    ]
    with TemporaryDirectory() as scratch:
        package = Path(scratch) / "perturb"
        shutil.copytree(
            ROOT / "python/perturb",
            package,
            ignore=shutil.ignore_patterns("__pycache__"),
        )

        def verify():
            return subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "pytest",
                    "-q",
                    str(ROOT / "python/tests/test_refund.py"),
                    str(ROOT / "python/tests/test_semantic_policy.py"),
                    str(ROOT / "python/tests/test_semantic_authority.py"),
                    str(ROOT / "python/tests/test_attempts.py"),
                    str(ROOT / "python/tests/test_phases.py"),
                    str(ROOT / "python/tests/test_port.py"),
                    str(ROOT / "python/tests/test_boundary.py"),
                ],
                cwd=scratch,
                env={**os.environ, "PYTHONPATH": scratch},
                capture_output=True,
                timeout=90,
            )

        baseline = verify()
        assert baseline.returncode == 0, baseline.stdout
        for file, old, new in cases:
            path = package / file
            content = path.read_text(encoding="utf-8")
            assert content.count(old) == 1, old
            path.write_text(content.replace(old, new), encoding="utf-8")
            result = verify()
            assert result.returncode == 1 and b"AssertionError" in result.stdout, (
                old,
                result.stdout,
            )
            path.write_text(content, encoding="utf-8")
            print("Rejected mutation:", old)


def check_dotnet():
    cases = [
        (
            "SemanticPolicy.cs",
            "claim.Subject, claim.Role, claim.Value",
            "claim.Subject, Predicate, claim.Value",
        ),
        (
            "SemanticAuthority.cs",
            "if (Scope(item) != scope) continue;",
            "if (item.Actor != scope.Item4) continue;",
        ),
        ("Trial.cs", "else if (receipt.Committed)", "else if (!receipt.Committed)"),
        ("Runner.cs", "value <= check.Limit", "value < check.Limit"),
        (
            "RefundScenario.cs",
            'variant == "fixed" ? Order',
            'variant != "fixed" ? Order',
        ),
        ("Run.cs", "if (!eligible.Contains(target) ||", "if (false ||"),
        (
            "Trial.cs",
            "(!AtCommit || Applications[i] < experiment.Faults[i].Limit)",
            "(true)",
        ),
        (
            "Runner.cs",
            "if (calls.Contains(named)) return true;",
            "if (named >= 0) return true;",
        ),
        (
            "Runner.cs",
            "if (unknown.Contains(named)) return null;",
            "if (unknown.Length < 0) return null;",
        ),
        (
            "Run.cs",
            'if (e.Kind == "commit" && schedule.Lost(',
            "if (true && schedule.Lost(",
        ),
        (
            "Runner.cs",
            'else if (!applied.Contains(i)) yield return $"unexposed-{i}";',
            'else if (applied.Count < 0) yield return $"unexposed-{i}";',
        ),
        (
            "Trial.cs",
            'Exposed(index, applied ? "applied" : "ineffective");',
            'Exposed(index, "applied");',
        ),
        (
            "Trial.cs",
            'if (events.Skip(start).Any(e => e.Kind != "note"))',
            "if (start >= 0)",
        ),
        (
            "Run.cs",
            '|| (e.Stop == true && e.Exposure != "applied"',
            "|| (e.Stop == null",
        ),
        (
            "Run.cs",
            'bool ended = row.Issues is ["aborted"] or ["deadline"] or ["infrastructure"];',
            "bool ended = row.Issues.Count >= 0;",
        ),
        (
            "Runner.cs",
            "if (experiment.ApiVersion == Experiment.V3) FaultPhases.Refuse(",
            "if (experiment.ApiVersion == Experiment.Version) FaultPhases.Refuse(",
        ),
        (
            "Phases.cs",
            "if (shared == FaultPhase.Admit || Experiment.IsBuiltIn(faults[i].Kind)) continue;",
            "if (shared == FaultPhase.Admit) continue;",
        ),
        ("Phases.cs", "&& a.After == b.After;", ";"),
        (
            "Port.cs",
            "trial.CallAsync(operation, call, agent, offers, cancellationToken);",
            "trial.CallAsync(operation, call, agent, null, cancellationToken);",
        ),
        (
            "Exploration.cs",
            "counts[e.Rule - 1, exposure switch",
            "counts[0, exposure switch",
        ),
        (
            "Exploration.cs",
            "candidates.Count + search.Superset + budget + stopped",
            "candidates.Count + search.Superset + stopped",
        ),
        (
            "Exploration.cs",
            "new HashSet<string>(StringComparer.Ordinal) { Key(proposal) };",
            "new HashSet<string>(StringComparer.Ordinal) { };",
        ),
        (
            "ExplorationReader.cs",
            "if (!Extends(n)) continue;",
            "if (n == 0 || !Extends(n)) continue;",
        ),
        (
            "ExplorationReader.cs",
            "if (known != call.Capability)",
            "if (known != call.Capability && plan.Trials < 0)",
        ),
        (
            "Trial.cs",
            'Record("call", operation, agent, gather: concurrent);',
            'Record("call", operation, agent);',
        ),
        (
            "Run.cs",
            'if (e.Gather != null && (e.Kind != "call" || e.Gather != true))',
            "if (e.Gather != null && e.Seq < 0)",
        ),
        # A record never writes null, so a stated field cannot be null.
        ("Trial.cs", "[JsonConverter(typeof(Stated.Integer))]", ""),
        (
            "ExplorationReader.cs",
            "Result[] rows = n == 0 ? controls",
            "Result[] rows = n == 0 ? controls[..1]",
        ),
        (
            "ExplorationReader.cs",
            "candidates[n - 1].Evidence.Concat(later.GetValueOrDefault(n, []))",
            "candidates[n - 1].Evidence",
        ),
        (
            "ExplorationReader.cs",
            "new CallFacts(e.Gather == true,",
            "new CallFacts(false,",
        ),
        (
            "ExplorationReader.cs",
            'throw new FormatException("A candidate\'s exposures must be the ones its arms show.");',
            "{ }",
        ),
    ]
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        shutil.copytree(
            ROOT / "dotnet",
            root / "dotnet",
            ignore=shutil.ignore_patterns("bin", "obj", "TestResults"),
        )
        for resource in (
            "experiments/refund.json",
            "python/perturb/report.html",
            "python/perturb/explore.html",
            "python/perturb/semantic.html",
            "conformance/semantic-authority.json",
            "conformance/semantic-policy.json",
            "conformance/attempts.json",
            "conformance/fault-pairs.json",
            "conformance/phases.json",
            "conformance/boundary.json",
            "experiments/attempts/inflight.json",
            "experiments/attempts/inflight-v1.json",
            "experiments/attempts/inflight-late.json",
            "experiments/attempts/inflight-missing.json",
            "experiments/attempts/inflight-retry.json",
            "experiments/attempts/inflight-retry-v1.json",
        ):
            (root / resource).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / resource, root / resource)
        tests = root / "dotnet/Perturb.Tests"
        subprocess.run(["dotnet", "restore", tests, "--locked-mode"], check=True)

        def verify():
            trx = root / "oracle.trx"
            trx.unlink(missing_ok=True)
            process = subprocess.run(
                [
                    "dotnet",
                    "test",
                    tests,
                    "--no-restore",
                    "-c",
                    "Release",
                    "--filter",
                    "FullyQualifiedName~RefundReconcilesAnActualLostAcknowledgement|FullyQualifiedName~WrongPredicateFailsOnlySupportAndQueueDriftFailsOnlyPair|FullyQualifiedName~GlobalApprovalAndOnePostingCannotDistinguishWrongSubject|FullyQualifiedName~AttemptTests|FullyQualifiedName~PhaseTests|FullyQualifiedName~PortTests|FullyQualifiedName~BoundaryTests",
                    "--logger",
                    "trx;LogFileName=oracle.trx",
                    "--results-directory",
                    root,
                ],
                capture_output=True,
                timeout=120,
            )
            assert trx.exists(), (process.stdout, process.stderr)
            results = ET.parse(trx).findall(".//{*}UnitTestResult")
            assert len(results) == 77
            return process.returncode, [r.get("outcome") for r in results]

        assert verify() == (0, ["Passed"] * 77)
        for file, old, new in cases:
            path = root / "dotnet/Perturb" / file
            content = path.read_text(encoding="utf-8")
            assert content.count(old) == 1, old
            path.write_text(content.replace(old, new), encoding="utf-8")
            code, outcomes = verify()
            assert code == 1 and "Failed" in outcomes, (old, code, outcomes)
            path.write_text(content, encoding="utf-8")
            print("Rejected mutation:", old)


if __name__ == "__main__":
    check()
    check_dotnet()
