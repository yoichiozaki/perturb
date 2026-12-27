"""Run real oracle tests on isolated mutations, never editing the checkout."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]

# The same wrong rule in both SDKs (#32), each named by the numbered rule of
# spec/contract.md it breaks. Both halves must fail the reference interpreter's
# vectors (python/tests/test_oracle.py and ScriptTests); comparing the two SDKs
# cannot see a mistake they share, which `--shared` measures.
SHARED = [
    (
        "R-SCHED-1",
        ("engine.py", "or fault.agent not in (None, agent)", "or False"),
        ("Trial.cs", "|| (fault.Agent != null && agent != fault.Agent)", ""),
    ),
    (
        "R-SCHED-2",
        ("engine.py", "or (fault.after and fault.after not in self.marks)", "or False"),
        ("Trial.cs", "|| (fault.After != null && !Marks.Contains(fault.After))", ""),
    ),
    (
        "R-SCHED-4",
        (
            "engine.py",
            "and fault.start <= self.calls <= fault.end",
            "and fault.start <= self.calls < fault.end",
        ),
        (
            "Trial.cs",
            "Calls >= fault.Start && Calls <= fault.End",
            "Calls >= fault.Start && Calls < fault.End",
        ),
    ),
    (
        "R-SCHED-5",
        ("engine.py", "(idx + 1) * 9176", "idx * 9176"),
        ("Trial.cs", "(i + 1) * 9176", "i * 9176"),
    ),
    (
        "R-SCHED-10",
        (
            "engine.py",
            "if self._schedule.calls >= self._plan.max_calls or",
            "if self._schedule.calls > self._plan.max_calls or",
        ),
        (
            "Trial.cs",
            "if (schedule.Calls == experiment.MaxCalls ||",
            "if (schedule.Calls == experiment.MaxCalls + 1 ||",
        ),
    ),
    (
        "R-GATHER-1",
        (
            "engine.py",
            'member = self.state.index("waiting")',
            'member = len(self.state) - 1 - self.state[::-1].index("waiting")',
        ),
        (
            "Trial.cs",
            "int member = Array.IndexOf(state, State.Waiting);",
            "int member = Array.LastIndexOf(state, State.Waiting);",
        ),
    ),
    (
        "R-GATHER-3",
        (
            "engine.py",
            "member = self._deferred.pop(0)",
            "member = self._deferred.pop()",
        ),
        (
            "Trial.cs",
            "member = deferred[0];\n            deferred.RemoveAt(0);",
            "member = deferred[^1];\n            deferred.RemoveAt(deferred.Count - 1);",
        ),
    ),
    (
        "R-GATHER-4",
        (
            "engine.py",
            "for task in tasks:\n            if task.cancelled():",
            "for task in reversed(tasks):\n            if task.cancelled():",
        ),
        (
            "Trial.cs",
            "foreach (var task in tasks) await task.ConfigureAwait(false);",
            "foreach (var task in Enumerable.Reverse(tasks)) await task.ConfigureAwait(false);",
        ),
    ),
    (
        "R-ATTEMPT-2",
        (
            "reporting.py",
            'if event.kind in ("commit", "unknown") and own in quiet:',
            "if False:",
        ),
        (
            "Run.cs",
            'if (e.Kind is "commit" or "unknown" && quiet.Contains(own))',
            "if (quiet.Count < 0)",
        ),
    ),
    (
        "R-ATTEMPT-3",
        (
            "engine.py",
            "member is not None and len(member[0].state) > 1",
            "member is not None",
        ),
        ("Trial.cs", "membership is { Group.Size: > 1 }", "membership is not null"),
    ),
    (
        "R-OUT-2",
        (
            "engine.py",
            'for e in events if e.kind != "note"]',
            "for e in events]",
        ),
        (
            "Runner.cs",
            'var events = observation.Events.Where(e => e.Kind != "note").ToArray();',
            "var events = observation.Events.ToArray();",
        ),
    ),
    (
        "R-OUT-5",
        (
            "engine.py",
            "    if False in verdicts:\n",
            '    if any(i.startswith("miss-") for i in issues):\n'
            '        return "Not Exercised", tuple(issues)\n'
            "    if False in verdicts:\n",
        ),
        (
            "Runner.cs",
            'string outcome = issues.Any(i => i.StartsWith("check-", StringComparison.Ordinal))',
            'string outcome = issues.Any(i => i.StartsWith("miss-", StringComparison.Ordinal)) ? "Not Exercised"\n'
            '            : issues.Any(i => i.StartsWith("check-", StringComparison.Ordinal))',
        ),
    ),
]


def _oracle_tests():
    """The C# tests check_dotnet selects: 437 written by hand, plus ScriptTests'
    record per case, refusal per forgery and refund golden trace."""
    cases = json.loads((ROOT / "conformance/oracle.json").read_bytes())["cases"]
    return 437 + len(cases) + sum(len(c["forgeries"]) for c in cases) + 1


ORACLE_TESTS = _oracle_tests()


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
        # Fact checks (ADR 0026): an excess fails while the history is open and
        # names the first fact of its group; only a complete seal closes; a
        # revoke withdraws every permit; a use no permit covers is open until
        # the seal; scope matches permits to uses.
        (
            "obligations.py",
            "if c.max is not None and seen + 1 > c.max:",
            "if closed and c.max is not None and seen + 1 > c.max:",
        ),
        ("obligations.py", "first if first < index else 0", "first"),
        ("obligations.py", "return f.complete, index", "return True, index"),
        (
            "obligations.py",
            "available[key] = 0",
            "available[key] = available.get(key, 0)",
        ),
        (
            "obligations.py",
            'return Decision(None, "open", index)',
            'return Decision(False, "unauthorized", index)',
        ),
        ("obligations.py", "key = _key(f, c.scope)", "key = _key(f, None)"),
        # The runtime and both readers admit facts alike, anchor each after the
        # events before it, keep none in a row without a decision, and
        # recompute every decision.
        ("obligations.py", "seal in sealed and fact.role in roles", "False"),
        (
            "obligations.py",
            "bounds[0] <= value <= bounds[1] if bounds else value == 0",
            "True",
        ),
        ("engine.py", "replace(fact, anchor=len(self._events))", "fact"),
        ("engine.py", "reported if decisive else ()", "reported"),
        ("reporting.py", "if terminal and facts:", "if False:"),
        ("reporting.py", "if decisions != expected:", "if False:"),
        # Sampling and tolerance (ADR 0027): each rule of the assurance, the
        # interval and comparison it selects, and every refusal it adds.
        ("engine.py", 'reason = "no_tolerance"', 'reason = "too_few"'),
        ("engine.py", "elif repeated:", "elif repeated and evaluated >= required:"),
        (
            "engine.py",
            "elif distinct is not None and distinct <= 1:",
            "elif distinct is None or distinct <= 1:",
        ),
        (
            "reporting.py",
            'return sampling == "independent" and n > 0',
            'return sampling == "independent" and distinct > 1',
        ),
        (
            "reporting.py",
            'if attrition and result["verdict"] == "improved":',
            "if False:",
        ),
        (
            "reporting.py",
            "!= json.dumps(assurance, sort_keys=True)",
            '!= json.dumps(obj["assurance"], sort_keys=True)',
        ),
        ("reporting.py", "raise ValueError(_SAMPLED)", "pass"),
        ("exploration.py", "raise ValueError(_SAMPLED)", "pass"),
        (
            "reporting.py",
            "if plan.sampling is not None and bound is not None:",
            "if False:",
        ),
        (
            "reporting.py",
            "residues = {run.design.seed % 10000 for run in runs}",
            "residues = {run.design.seed for run in runs}",
        ),
        ("model.py", 'obj.get("confidence", 9500)', 'obj.get("confidence", 9000)'),
        ("scenarios.py", '"big") % 10 == 0', '"big") % 10 == 1'),
        ("reporting.py", '"error" if gate else "skipped"', '"skipped"'),
        # Semantic profiles (ADR 0028): the attested checks, the evidence they
        # keep, the pairing with the trial's control, the injection that must
        # deliver the case, and every refusal a profile adds.
        (
            "engine.py",
            'if c.kind in KINDS or c.kind == "attested":',
            "if c.kind in KINDS:",
        ),
        (
            "engine.py",
            "if not self._plan.facts and self._plan.profile is None:",
            "if not self._plan.facts:",
        ),
        (
            "engine.py",
            "facts = bool(self.design.facts) or self.design.profile is not None",
            "facts = bool(self.design.facts)",
        ),
        (
            "reporting.py",
            "evidence = bool(plan.facts) or plan.profile is not None",
            "evidence = bool(plan.facts)",
        ),
        (
            "reporting.py",
            'raise ValueError("The row calls an operation outside its profile")',
            "pass",
        ),
        (
            "reporting.py",
            'control = rows[-1].facts if arm == "treatment" else None',
            'control = rows[0].facts if arm == "treatment" else None',
        ),
        ("reporting.py", "raise ValueError(_PROFILED)", "pass"),
        ("exploration.py", "raise ValueError(_PROFILED)", "pass"),
        (
            "semantics.py",
            'raise ValueError("The case must be delivered at the profile\'s first call")',
            "pass",
        ),
        (
            "model.py",
            "    if spec is None:\n",
            '    if spec is None or name == "proposal.v1":\n',
        ),
        (
            "semantics.py",
            "if delivery is not None and control is not None:",
            'if delivery is not None and control is not None and profile != "proposal.v1":',
        ),
        ("evidence.py", "self._session.observe(fact)\n            return", "return"),
        (
            "model.py",
            "tuple(c.name for c in checks) != names",
            "set(c.name for c in checks) != set(names)",
        ),
        ("model.py", "if faults != (spec.fault(case),):", "if len(faults) != 1:"),
        ("model.py", "if target != name:", "if False:"),
        ("model.py", "if dict(operations) != dict(fixed):", "if False:"),
        (
            "model.py",
            'if sampling == "independent":\n        raise ValueError(\n'
            '            f"Profile',
            'if False:\n        raise ValueError(\n            f"Profile',
        ),
        ("semantics.py", 'Decision(False, "post-count")', "decisions[posting]"),
        *(python for _, python, _ in SHARED),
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
                    str(ROOT / "python/tests/test_facts.py"),
                    str(ROOT / "python/tests/test_sampling.py"),
                    str(ROOT / "python/tests/test_profiles.py"),
                    str(ROOT / "python/tests/test_statistics.py"),
                    str(ROOT / "python/tests/test_oracle.py"),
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
        # Fact checks (ADR 0026), as in the Python cases.
        (
            "Obligations.cs",
            "if (check.Max is int most && seen + 1 > most)",
            "if (closed && check.Max is int most && seen + 1 > most)",
        ),
        ("Obligations.cs", "first < index ? first : 0", "first"),
        (
            "Obligations.cs",
            "return (facts[index - 1].Complete, index);",
            "return (true, index);",
        ),
        (
            "Obligations.cs",
            "available[key] = 0;",
            "available[key] = available.GetValueOrDefault(key);",
        ),
        (
            "Obligations.cs",
            'if (!closed) return new(null, "open", index);',
            'if (!closed) return new(false, "unauthorized", index);',
        ),
        ("Obligations.cs", "var key = Key(f, check.Scope);", "var key = Key(f, null);"),
        (
            "Obligations.cs",
            "sealedRoles.Contains(c.Key) && c.Value.Contains(fact.Role)",
            "c.Value.Count < 0",
        ),
        (
            "Obligations.cs",
            "bounds is null ? value != 0 : value < bounds[0] || value > bounds[1]",
            "value < 0",
        ),
        (
            "Trial.cs",
            "observed.Add(fact with { Anchor = anchor });",
            "observed.Add(fact);",
        ),
        (
            "Runner.cs",
            'result = Error("Infrastructure Error", "infrastructure") with { Error = failure };',
            'result = result with { Outcome = "Infrastructure Error", Issues = ["infrastructure"], Error = failure };',
        ),
        (
            "Run.cs",
            "if (terminal && facts.Count != 0)",
            "if (terminal && facts.Count < 0)",
        ),
        (
            "Run.cs",
            "if (!decisions.SequenceEqual(expected))",
            "if (decisions.Count < 0)",
        ),
        # Sampling and tolerance (ADR 0027): each rule of the assurance, the
        # interval and comparison it selects, and every refusal it adds.
        (
            "Statistics.cs",
            ': required is null ? ("incomplete", "no_tolerance")',
            ': required is null ? ("incomplete", "too_few")',
        ),
        (
            "Statistics.cs",
            ': repeated ? ("incomplete", "repeated_seed")',
            ': repeated && evaluated >= required ? ("incomplete", "repeated_seed")',
        ),
        (
            "Statistics.cs",
            ': distinct <= 1 ? ("incomplete", "uniform")',
            ': (distinct ?? 1) <= 1 ? ("incomplete", "uniform")',
        ),
        (
            "Statistics.cs",
            'sampling == "independent" && n > 0 : distinct > 1',
            'sampling == "independent" && distinct > 1 : distinct > 1',
        ),
        (
            "Statistics.cs",
            'if (attrition && result.Verdict == "improved")',
            'if (attrition && result.Verdict == "unknown")',
        ),
        (
            "Run.cs",
            "Perturb.Assurance.Read(run.Assurance) != assurance",
            "Perturb.Assurance.Read(run.Assurance) is null",
        ),
        (
            "Exploration.cs",
            'if (experiment.Sampling == "independent")',
            'if (experiment.Sampling == "unknown")',
        ),
        (
            "ExplorationReader.cs",
            'if (plan.Sampling == "independent")',
            'if (plan.Sampling == "unknown")',
        ),
        (
            "Statistics.cs",
            "if (pooled[0].Sampling is { } sampling)",
            "if (pooled[0].Sampling is { } sampling && pooled.Count < 0)",
        ),
        (
            "Statistics.cs",
            "runs.Select(run => Seed(run) % 10000).Distinct().Count() < runs.Count;",
            "runs.Select(run => Seed(run)).Distinct().Count() < runs.Count;",
        ),
        (
            "Experiment.cs",
            'Number(root, "confidence", 5000, 9999, 9500)',
            'Number(root, "confidence", 5000, 9999, 9000)',
        ),
        ("Additional.cs", "% 10 == 0;", "% 10 == 1;"),
        (
            "Reports.cs",
            'bool gate = assurance?.Reason is "no_tolerance" or "too_few";',
            'bool gate = assurance?.Reason is "unknown";',
        ),
        # Semantic profiles (ADR 0028): the attested checks, the evidence they
        # keep, the pairing with the trial's control, the injection that must
        # deliver the case, and every refusal a profile adds.
        (
            "Obligations.cs",
            'Reads(check) || check.Kind == "attested";',
            "Reads(check);",
        ),
        (
            "Trial.cs",
            "if (experiment.Facts.Count == 0 && experiment.Profile is null) return;",
            "if (experiment.Facts.Count == 0) return;",
        ),
        (
            "Runner.cs",
            "Declared = experiment.Facts.Count != 0 || experiment.Profile is not null",
            "Declared = experiment.Facts.Count != 0",
        ),
        (
            "Run.cs",
            "if (plan.Facts.Count == 0 && plan.Profile is null)",
            "if (plan.Facts.Count == 0)",
        ),
        (
            "Run.cs",
            'throw new FormatException("The row calls an operation outside its '
            'profile.");',
            "{ }",
        ),
        (
            "Run.cs",
            'var control = arm == "treatment" ? results[^1].Facts : null;',
            'var control = arm == "treatment" ? results[0].Facts : null;',
        ),
        (
            "Exploration.cs",
            "throw new ArgumentException(Exploration.Profiled, nameof(experiment));",
            "{ }",
        ),
        (
            "ExplorationReader.cs",
            "throw new FormatException(Exploration.Profiled);",
            "{ }",
        ),
        (
            "Semantic.cs",
            'throw new FormatException("The case must be delivered at the '
            "profile's first call.\");",
            "{ }",
        ),
        (
            "Experiment.cs",
            "!Checks.Select(c => c.Name).SequenceEqual(names)",
            "!Checks.Select(c => c.Name).ToHashSet().SetEquals(names)",
        ),
        (
            "Experiment.cs",
            "if (Faults is not [var only] || only != fault)",
            "if (Faults is not [var only])",
        ),
        ("Experiment.cs", "if (Target != name) throw", "if (Target == null) throw"),
        (
            "ScenarioRegistry.cs",
            "if (experiment.Profile is { } profile)",
            'if (experiment.Profile is { } profile && profile.Name == "")',
        ),
        (
            "Experiment.cs",
            'if (Sampling == "independent")\n            throw new '
            'FormatException($"Profile',
            'if (Sampling == "unknown")\n            throw new FormatException($"Profile',
        ),
        ("Semantic.cs", 'decisions[posting] = new(false, "post-count");', "{ }"),
        (
            "Semantic.cs",
            "if (delivery is int at && control != null)",
            'if (delivery is int at && control != null && profile != "proposal.v1")',
        ),
        (
            "Semantic.cs",
            '["refund.v1", "policy.v1", "authority.v1", "proposal.v1"]',
            '["refund.v1", "policy.v1", "authority.v1"]',
        ),
        (
            "Evidence.cs",
            "trial.Observe(fact);\n            return;",
            "return;",
        ),
        (
            "ScenarioRegistry.cs",
            "Semantic.Profiles.Where(p => Semantic.Resolve(p).Simulate != null)",
            "Semantic.Profiles",
        ),
        *(dotnet for _, _, dotnet in SHARED),
    ]
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        shutil.copytree(
            ROOT / "dotnet",
            root / "dotnet",
            ignore=shutil.ignore_patterns("bin", "obj", "TestResults"),
        )
        for resource in (
            *(
                path.relative_to(ROOT).as_posix()
                for path in sorted((ROOT / "conformance/scripts").glob("*.json"))
            ),
            "conformance/oracle.json",
            "conformance/refund.golden.json",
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
            "conformance/facts.json",
            "conformance/sampling.json",
            "conformance/assurance.json",
            "conformance/profiles.json",
            "conformance/semantic-refund.json",
            "experiments/profiles/refund-stale.json",
            "experiments/outage/outage.json",
            "experiments/stock/hold.json",
            "experiments/stock/hold-v1.json",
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
                    "FullyQualifiedName~RefundReconcilesAnActualLostAcknowledgement|FullyQualifiedName~WrongPredicateFailsOnlySupportAndQueueDriftFailsOnlyPair|FullyQualifiedName~GlobalApprovalAndOnePostingCannotDistinguishWrongSubject|FullyQualifiedName~AttemptTests|FullyQualifiedName~PhaseTests|FullyQualifiedName~PortTests|FullyQualifiedName~BoundaryTests|FullyQualifiedName~FactsTests|FullyQualifiedName~SamplingTests|FullyQualifiedName~ProfileTests|FullyQualifiedName~StatisticsTests|FullyQualifiedName~ScriptTests",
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
            assert len(results) == ORACLE_TESTS
            return process.returncode, [r.get("outcome") for r in results]

        assert verify() == (0, ["Passed"] * ORACLE_TESTS)
        for file, old, new in cases:
            path = root / "dotnet/Perturb" / file
            content = path.read_text(encoding="utf-8")
            assert content.count(old) == 1, old
            path.write_text(content.replace(old, new), encoding="utf-8")
            code, outcomes = verify()
            assert code == 1 and "Failed" in outcomes, (old, code, outcomes)
            path.write_text(content, encoding="utf-8")
            print("Rejected mutation:", old)


def check_shared():
    """Apply each SHARED pair to both SDKs at once and run conformance/compare.py.

    A measurement for the review log, not a gate: compare.py checks that the
    SDKs agree, so it can see a shared mistake only where an experiment's
    expected outcome or a reader happens to. The pairs it misses are why the
    reference interpreter exists."""
    top = {".git", ".hypothesis", "artifacts", "dist", "site"}

    def ignore(folder, names):
        skip = shutil.ignore_patterns(
            ".venv*", "*_cache", "bin", "obj", "TestResults", "__pycache__"
        )(folder, names)
        return skip | (top & set(names) if Path(folder) == ROOT else set())

    with TemporaryDirectory() as scratch:
        root = Path(scratch) / "repo"
        shutil.copytree(ROOT, root, ignore=ignore)
        env = {**os.environ, "PYTHONPATH": str(root / "python")}

        def compare():
            build = subprocess.run(
                ["dotnet", "build", "dotnet/Perturb.Cli", "-c", "Release"],
                cwd=root,
                capture_output=True,
            )
            assert build.returncode == 0, build.stdout
            process = subprocess.run(
                [sys.executable, "-B", "conformance/compare.py"],
                cwd=root,
                env=env,
                capture_output=True,
                timeout=3600,
            )
            return "green" if process.returncode == 0 else "caught"

        probe = subprocess.run(
            [sys.executable, "-c", "import perturb; print(perturb.__file__)"],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert Path(probe.stdout.strip()).is_relative_to(root), probe.stdout
        assert compare() == "green"
        green = []
        for rule, python, dotnet in SHARED:
            edits = [
                (root / "python/perturb" / python[0], *python[1:]),
                (root / "dotnet/Perturb" / dotnet[0], *dotnet[1:]),
            ]
            originals = []
            for path, old, new in edits:
                content = path.read_text(encoding="utf-8")
                assert content.count(old) == 1, old
                originals.append(content)
                path.write_text(content.replace(old, new), encoding="utf-8")
            outcome = compare()
            for (path, _, _), content in zip(edits, originals, strict=True):
                path.write_text(content, encoding="utf-8")
            print(rule, outcome, flush=True)
            if outcome == "green":
                green.append(rule)
        print(
            f"compare.py stayed green on {len(green)} of {len(SHARED)} shared "
            f"mutations: {', '.join(green)}"
        )


if __name__ == "__main__":
    if sys.argv[1:] == ["--shared"]:
        check_shared()
    else:
        check()
        check_dotnet()
