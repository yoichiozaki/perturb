using System.Collections.Frozen;
using System.Collections.ObjectModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.RegularExpressions;

namespace Perturb;

public sealed record Observation(int Trial, string Arm, IReadOnlyDictionary<string, int> Metrics,
    IReadOnlyList<TraceEvent> Events)
{
    /// <summary>The facts the host reported in the arm (ADR 0026).</summary>
    public IReadOnlyList<Fact> Facts { get; init; } = [];
}

/// <summary>Return true to pass, false for a violation, null for insufficient evidence.</summary>
public delegate ValueTask<bool?> Evaluator(Observation observation, CancellationToken cancellationToken);

public sealed partial class Runner
{
    /// <summary>Bounds what one arm adds to a record, so the largest record stays readable.</summary>
    internal const int MaxMetrics = 256;

    private static readonly FrozenSet<string> SecretWords = new[]
    {
        "key", "token", "secret", "password", "passwd", "pwd", "credential", "credentials", "sas", "signature",
        "cookie", "authorization", "bearer", "connectionstring",
    }.ToFrozenSet(StringComparer.Ordinal);
    private static readonly string[] SecretEndings = ["apikey", "accesskey", "accountkey", "token", "secret", "password"];

    private readonly ScenarioRegistry registry;
    private readonly FrozenDictionary<string, FaultHandler> handlers;
    private readonly FrozenDictionary<string, Evaluator> evaluators;
    private readonly Func<bool>? stop;

    /// <param name="registry">Targets and their operations.</param>
    /// <param name="faults">Handlers for custom fault kinds, keyed by kind.</param>
    /// <param name="evaluators">
    /// Host evaluators keyed by the names that the definition's <c>{"kind": "evaluator", "name": ...}</c> checks use.
    /// Every evaluator check needs one, and every registered evaluator needs a check.
    /// </param>
    /// <param name="stop">A kill switch checked before each operation.</param>
    public Runner(ScenarioRegistry registry, IReadOnlyDictionary<string, FaultHandler>? faults = null,
        IReadOnlyDictionary<string, Evaluator>? evaluators = null, Func<bool>? stop = null)
    {
        ArgumentNullException.ThrowIfNull(registry);
        this.registry = registry;
        this.stop = stop;
        handlers = faults?.ToFrozenDictionary(StringComparer.Ordinal) ?? FrozenDictionary<string, FaultHandler>.Empty;
        foreach (var name in handlers.Keys)
            if (Experiment.IsBuiltIn(Experiment.ValidateLabel(name)))
                throw new ArgumentException($"Cannot override the built-in fault '{name}'.", nameof(faults));
        this.evaluators = evaluators?.ToFrozenDictionary(StringComparer.Ordinal) ?? FrozenDictionary<string, Evaluator>.Empty;
        foreach (var name in this.evaluators.Keys) Experiment.ValidateLabel(name);
    }

    public Experiment Parse(string json)
    {
        var experiment = Experiment.Parse(json, handlers.Keys.ToHashSet(StringComparer.Ordinal));
        Validate(experiment);
        return experiment;
    }

    public void Validate(Experiment experiment) => Resolve(experiment, execute: false);

    internal void ValidateExecution(Experiment experiment) => Resolve(experiment);

    private ScenarioRegistry.Target Resolve(Experiment experiment, bool execute = true)
    {
        ArgumentNullException.ThrowIfNull(experiment);
        for (int i = 0; i < experiment.Faults.Count; i++)
        {
            var fault = experiment.Faults[i];
            if (!Experiment.IsBuiltIn(fault.Kind) && !handlers.ContainsKey(fault.Kind))
                throw new FormatException($"Fault {i + 1}: register a handler for the custom kind '{fault.Kind}' with the Runner.");
            if (fault.Kind is not ("outage" or "late") && fault.Ms >= experiment.DeadlineMs)
                throw new FormatException($"Fault {i + 1}: the delay must be shorter than deadline_ms.");
        }
        var named = new HashSet<string>(StringComparer.Ordinal);
        for (int i = 0; i < experiment.Checks.Count; i++)
        {
            if (experiment.Checks[i] is not { Kind: "evaluator", Name: { } name }) continue;
            named.Add(name);
            if (!evaluators.ContainsKey(name))
                throw new FormatException(
                    $"Check {i + 1} uses evaluator '{name}'; register it with the Runner (the CLIs cannot run evaluators).");
        }
        if (evaluators.Keys.Order(StringComparer.Ordinal).FirstOrDefault(k => !named.Contains(k)) is { } unused)
            throw new FormatException(
                $"Evaluator '{unused}' is registered but no check uses it; add {{\"kind\": \"evaluator\", \"name\": \"{unused}\"}} to the checks.");
        var target = registry.Resolve(experiment);
        if (experiment.ApiVersion == Experiment.V3
            && (target.Operations.Count > Registered.MaxOperations || handlers.Count > Registered.MaxKinds))
            throw new FormatException($"Register at most {Registered.MaxOperations} operations and " +
                $"{Registered.MaxKinds} custom kinds, the most a record lists.");
        for (int i = 0; i < experiment.Checks.Count; i++)
            if (experiment.Checks[i] is { Kind: "committed" or "reconciled", Operation: { } operation } writing
                && !(target.Operations.TryGetValue(operation, out var kind) && kind == OperationKind.Write))
                throw new FormatException($"Check {i + 1}: {writing.Kind} names '{operation}', which must be a registered write.");
            else if (experiment.Checks[i] is { Kind: "calls", Operation: { } called }
                && !target.Operations.ContainsKey(called))
                throw new FormatException($"Check {i + 1}: calls names '{called}'; register that operation before running.");
        if (experiment.ApiVersion == Experiment.V3) FaultPhases.Refuse(experiment, handlers);
        if (execute && experiment.Script is { } script)
        {
            if (target.Recorded is not { } factory)
                throw new FormatException($"Target '{experiment.Target}' cannot replay a recorded script; " +
                    "use RegisterRecorded with a host that supports offline replay.");
            target = target with { Create = variant => factory(variant, script) };
        }
        return target;
    }

    /// <param name="manifest">
    /// Host provenance such as a model or prompt fingerprint. At most 32 entries; keys are labels outside the reserved
    /// "perturb." namespace and values are 1 to 128 printable ASCII characters. Keys and values that look like
    /// credentials are refused; record <see cref="Experiment.Fingerprint"/> of a value instead.
    /// </param>
    public Task<Run> RunAsync(Experiment experiment, string variant = "fixed", CancellationToken cancellationToken = default,
        IReadOnlyDictionary<string, string>? manifest = null) =>
        RunCoreAsync(experiment, variant, manifest, null, cancellationToken);

    // RunAsync; with facts, also adds the facts of each row's calls, and with controls, runs only the control arms, as
    // an exploration's baseline does (#54). A search passes its own latched stop for the runner's.
    private async Task<Run> RunCoreAsync(Experiment experiment, string variant,
        IReadOnlyDictionary<string, string>? manifest, List<IReadOnlyDictionary<int, CallFacts>>? facts,
        CancellationToken cancellationToken, bool controls = false, Func<bool>? halted = null)
    {
        Experiment.ValidateLabel(variant);
        var target = Resolve(experiment);
        if (target.BuiltIn && variant is not ("broken" or "fixed"))
            throw new ArgumentException("Select broken or fixed for a built-in scenario.", nameof(variant));
        var provenance = Provenance(manifest);
        var registered = experiment.ApiVersion == Experiment.V3 ? Registered.Of(target.Operations, handlers) : null;
        List<Result> results = [];
        for (int i = 1; i <= experiment.Trials; i++)
        {
            foreach (string arm in controls ? ["control"] : new[] { "control", "treatment" })
            {
                cancellationToken.ThrowIfCancellationRequested();
                using var cancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
                var trial = new Trial(experiment, target, i, arm, handlers, halted ?? stop, cancellationToken, cancellation);
                // A treatment follows the passing control of its trial.
                var control = arm == "treatment" ? results[^1].Facts : null;
                var result = await ExecuteAsync(trial, experiment, () => target.Create(variant), control, cancellationToken)
                    .ConfigureAwait(false);
                cancellationToken.ThrowIfCancellationRequested();
                results.Add(result);
                facts?.Add(trial.Facts);
                if (result.Outcome is "Infrastructure Error" or "Aborted") return Finish();
                if (result.Outcome != "Passed") break;
            }
        }
        return Finish();

        Run Finish() => new(experiment.ApiVersion, experiment.Name, experiment.Target, variant, results.AsReadOnly(),
            experiment.Definition(redact: true))
        {
            Manifest = provenance,
            Registered = registered,
        };
    }

    internal static ReadOnlyDictionary<string, string> Provenance(IReadOnlyDictionary<string, string>? manifest)
    {
        manifest ??= FrozenDictionary<string, string>.Empty;
        if (manifest.Count > 32) throw new ArgumentException("A manifest has at most 32 entries.", nameof(manifest));
        var entries = new Dictionary<string, string>(StringComparer.Ordinal)
        {
            ["perturb.sdk"] = "dotnet",
            ["perturb.version"] = Experiment.SdkVersion,
            ["perturb.runtime"] = RuntimeInformation.FrameworkDescription,
            ["perturb.os"] = OperatingSystem.IsWindows() ? "windows" : OperatingSystem.IsLinux() ? "linux"
                : OperatingSystem.IsMacOS() ? "macos" : OperatingSystem.IsFreeBSD() ? "freebsd"
                : RuntimeInformation.OSDescription.Split(' ')[0].ToLowerInvariant() is { Length: > 0 } os ? os : "unknown"
        };
        foreach (var (key, value) in manifest)
        {
            try { Experiment.ValidateLabel(key); }
            catch (FormatException) { throw new ArgumentException($"Manifest key '{key}' must be a label.", nameof(manifest)); }
            if (key.StartsWith("perturb.", StringComparison.Ordinal))
                throw new ArgumentException("The perturb. manifest namespace is reserved.", nameof(manifest));
            if (value is null || !ManifestValue().IsMatch(value))
                throw new ArgumentException($"Manifest value for '{key}' must be 1 to 128 printable ASCII characters.", nameof(manifest));
            if (LooksSecret(key, value))
                throw new ArgumentException($"Manifest entry '{key}' looks like a credential; records keep manifest values " +
                    "verbatim, so leave it out or record Experiment.Fingerprint(value).", nameof(manifest));
            entries.Add(key, value);
        }
        return new(entries);
    }

    private static bool LooksSecret(string key, string value) =>
        key.Split('.', '_', '-').Select(part => part.ToLowerInvariant())
            .Any(part => SecretWords.Contains(part) || SecretEndings.Any(end => part.EndsWith(end, StringComparison.Ordinal)))
        || SecretValue().IsMatch(value)
        || (HexKeys.Any(word => key.Contains(word, StringComparison.OrdinalIgnoreCase)) && HexValue().IsMatch(value));

    // 32 bare hex digits are an Azure or service key under such keys, and a digest or an identifier elsewhere.
    private static readonly string[] HexKeys = ["endpoint", "deployment", "resource", "account", "api", "service"];

    [GeneratedRegex(@"\A[ -~]{1,128}\z")]
    internal static partial Regex ManifestValue();

    [GeneratedRegex(@"sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.|AKIA[0-9A-Z]{16}|xox[abprs]-|-----BEGIN|(?i:accountkey=|sharedaccesssignature|sig=|password=|pwd=|bearer )|ASIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|hf_[A-Za-z0-9]{30,}|[rs]k_(?:live|test)_[0-9A-Za-z]{10,}|glpat-[0-9A-Za-z_-]{20,}|npm_[A-Za-z0-9]{36}|[A-Za-z0-9+/]{86}==|[A-Za-z][A-Za-z0-9+.-]*://[^/?#@ :]*:[^/?#@ ]+@")]
    private static partial Regex SecretValue();

    [GeneratedRegex(@"(?<![0-9A-Fa-f])[0-9A-Fa-f]{32}(?![0-9A-Fa-f])")]
    private static partial Regex HexValue();

    private async Task<Result> ExecuteAsync(Trial trial, Experiment experiment, Func<IScenario> create,
        IReadOnlyList<Fact>? control, CancellationToken token)
    {
        Result result;
        try
        {
            trial.EnsureActive();
            // The deadline starts before the scenario and covers joining its children and disposing it.
            long started = Stopwatch.GetTimestamp();
            var budget = TimeSpan.FromMilliseconds(experiment.DeadlineMs);
            var deadline = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            using var cancelReg = token.Register(static s => ((TaskCompletionSource)s!).TrySetResult(), deadline);
            int timedOut = 0;
            using var clock = new Timer(s =>
            {
                Volatile.Write(ref timedOut, 1);
                ((Trial)s!).CancelFromDeadline();
                deadline.TrySetResult();
            }, trial, experiment.DeadlineMs, Timeout.Infinite);
            var arm = ArmAsync(create, trial);
            var first = await Task.WhenAny(arm, deadline.Task).ConfigureAwait(false);
            clock.Change(Timeout.Infinite, Timeout.Infinite);
            bool stoppedFirst = arm.IsFaulted && arm.Exception?.InnerException is ExperimentStoppedException;
            bool overrun = Volatile.Read(ref timedOut) != 0 || Stopwatch.GetElapsedTime(started) >= budget;
            if (first != arm || (overrun && !stoppedFirst))
            {
                // The deadline or the caller's cancellation: cancel the arm, wait a short grace period, abandon it.
                await trial.ExpireAsync(arm).ConfigureAwait(false);
                token.ThrowIfCancellationRequested();
                result = Error("Aborted", "deadline");
            }
            else
            {
                var measurements = await arm.ConfigureAwait(false);
                if (measurements.Count > MaxMetrics)
                    throw Authored.By(new InvalidOperationException($"A scenario returns at most {MaxMetrics} metrics."));
                var metrics = new Dictionary<string, int>(StringComparer.Ordinal);
                foreach (var (key, value) in measurements)
                {
                    string name;
                    try { name = Experiment.ValidateLabel(key); }
                    catch (Exception error) when (error is FormatException or ArgumentNullException) { throw Authored.By(error); }
                    if (value is < 0 or > 1_000_000)
                        throw Authored.By(new InvalidOperationException($"Metric '{name}' must be an integer from 0 to 1000000."));
                    metrics.Add(name, value);
                }
                var observation = new Observation(trial.Number, trial.Arm, new ReadOnlyDictionary<string, int>(metrics), trial.Events)
                {
                    Facts = trial.Observed
                };
                result = await EvaluateAsync(experiment, observation, control, token).ConfigureAwait(false);
                result = result with { Error = result.Error ?? trial.Cause };
            }
        }
        // Only the caller's cancellation cancels the run; any other cancellation is an ordinary error of the arm.
        catch (OperationCanceledException) when (token.IsCancellationRequested) { throw; }
        catch (ExperimentStoppedException) { result = Error("Aborted", "aborted"); }
        catch (Exception error) when (trial.Escaped(error)) { result = Error("Failed", "unhandled") with { Error = error }; }
        catch (Exception error)
        {
            result = trial.Stopped ? Error("Aborted", "aborted")
                : trial.DeadlineExpired ? Error("Aborted", "deadline")
                : Error("Infrastructure Error", "infrastructure") with { Error = error };
        }
        // A latched defect wins even if the scenario swallowed it; an abort wins over both.
        if (trial.Failure is { } failure && result.Outcome != "Aborted")
            result = Error("Infrastructure Error", "infrastructure") with { Error = failure };
        else if (trial.Capped && trial.Failure is null && result.Issues is ["aborted"]
            && Exhausted(experiment, trial.Events) is { Count: > 0 } broken)
            // The cap stopped an agent that had already called too often: the loop is the agent's failure, and the run
            // goes on (#77).
            result = new(trial.Number, trial.Arm, "Failed", [.. broken, "exhausted"],
                FrozenDictionary<string, int>.Empty, trial.Events);
        return result with { Declared = experiment.Facts.Count != 0 || experiment.Profile is not null };

        Result Error(string outcome, string issue) =>
            new(trial.Number, trial.Arm, outcome, [issue], FrozenDictionary<string, int>.Empty, trial.Events);
    }

    // The scenario, the joining of its managed work and its disposal, as one task under the deadline.
    // A synchronous exception becomes a faulted task, like an exception raised by a coroutine.
    private static async Task<IReadOnlyDictionary<string, int>> ArmAsync(Func<IScenario> create, Trial trial)
    {
        var scenario = create();
        try
        {
            IReadOnlyDictionary<string, int> measurements;
            try
            {
                measurements = await scenario.ExecuteAsync(trial, trial.Cancellation).ConfigureAwait(false);
            }
            catch (Exception error)
            {
                // Join the managed work, but keep the scenario's own exception: a join error in its place would hide
                // the cause. An abort still wins.
                try { await trial.CompleteAsync(trial.Escaped(error)).ConfigureAwait(false); }
                catch (InvalidOperationException join) { error.Data["Perturb"] = join.Message; }
                throw;
            }
            await trial.CompleteAsync().ConfigureAwait(false);
            return measurements;
        }
        finally
        {
            await scenario.DisposeAsync().ConfigureAwait(false);
        }
    }

    internal static void Observe(Task task) =>
        _ = task.ContinueWith(static t => _ = t.Exception, CancellationToken.None,
            TaskContinuationOptions.OnlyOnFaulted | TaskContinuationOptions.ExecuteSynchronously, TaskScheduler.Default);

    private async Task<Result> EvaluateAsync(Experiment experiment, Observation observation, IReadOnlyList<Fact>? control,
        CancellationToken token)
    {
        List<string> issues = [];
        var decided = Obligations.Decide(experiment, observation.Facts, observation.Arm == "treatment" ? control : null,
            observation.Events);
        int order = 0;
        for (int i = 0; i < experiment.Checks.Count; i++)
        {
            var check = experiment.Checks[i];
            bool? passed;
            if (check.Kind == "evaluator")
            {
                token.ThrowIfCancellationRequested();
                passed = await evaluators[check.Name!](observation, token).ConfigureAwait(false);
            }
            else if (Obligations.Decided(check)) passed = decided[order++].Passed;
            else passed = Evaluate(check, observation);
            if (!passed.HasValue) issues.Add($"missing-{i + 1}");
            else if (!passed.Value) issues.Add($"check-{i + 1}");
        }
        if (observation.Arm == "treatment") issues.AddRange(RuleIssues(experiment, observation.Events));
        if (experiment.Script?.Diverged(observation.Arm, observation.Events) == true) issues.Add("diverged");
        string outcome = issues.Any(i => i.StartsWith("check-", StringComparison.Ordinal)) ? "Failed"
            : issues.Any(i => i == "diverged" || i.StartsWith("missing-", StringComparison.Ordinal)) ? "Inconclusive"
            : issues.Count > 0 ? "Not Exercised" : "Passed";
        return new(observation.Trial, observation.Arm, outcome, issues.AsReadOnly(), observation.Metrics, observation.Events)
        {
            Facts = observation.Facts,
            Decisions = decided
        };
    }

    /// <summary>
    /// A rule that never fired is missed. In <see cref="Experiment.V3"/> a rule that fired but never applied (it changed
    /// nothing, or nobody reported what it did) is unexposed: neither can show what the agent does under the fault. v1
    /// records carry no exposure.
    /// </summary>
    internal static IEnumerable<string> RuleIssues(Experiment experiment, IReadOnlyList<TraceEvent> events)
    {
        var injected = events.Where(e => e.Kind == "inject").Select(e => e.Rule).ToHashSet();
        var applied = events.Where(e => e.Kind == "inject" && e.Exposure is null or "applied").Select(e => e.Rule).ToHashSet();
        for (int i = 1; i <= experiment.Faults.Count; i++)
        {
            if (!injected.Contains(i)) yield return $"miss-{i}";
            else if (!applied.Contains(i)) yield return $"unexposed-{i}";
        }
    }

    /// <summary>A declared check over one arm. Evaluator checks need host code and are not evaluated here.</summary>
    internal static bool? Evaluate(Check check, Observation observation)
    {
        // A goal judges the controls only: a treatment neither breaks nor misses it (ADR 0053).
        if (check.Arm == "control" && observation.Arm == "treatment") return true;
        var metrics = observation.Metrics;
        switch (check.Kind)
        {
            case "agrees" or "changed":
                if (!metrics.TryGetValue(check.Metric!, out int actual)
                    || !metrics.TryGetValue(check.Reference!, out int reference)) return null;
                if (check.Kind == "changed" && observation.Arm == "treatment")
                    return actual == reference ? null : true;
                return actual == reference;
            case "min" or "max":
                if (!metrics.TryGetValue(check.Metric!, out int value)) return null;
                return check.Kind == "max" ? value <= check.Limit : value >= check.Limit;
            case "calls":
                // Every call the arm recorded counts, also one that a fault or an outage ended; the call that the cap
                // refused was never recorded.
                return Made(check, observation.Events) <= check.Max;
            case "committed":
                // The metric names the attempt that changed state: a commit's call, or 0 when no call committed the
                // operation. A call whose effect is unknown leaves the answer open unless the metric names a commit.
                if (!metrics.TryGetValue(check.Metric!, out int named)) return null;
                var calls = observation.Events.Where(e => e.Kind == "commit" && e.Name == check.Operation)
                    .Select(e => e.Call).ToArray();
                var unknown = observation.Events.Where(e => e.Kind == "unknown" && e.Name == check.Operation)
                    .Select(e => e.Call).ToArray();
                if (calls.Contains(named)) return true;
                if (unknown.Contains(named)) return null;
                if (named != 0) return false;
                return calls.Length == 0 && unknown.Length != 0 ? null : calls.Length == 0;
            case "require":
                return observation.Events.Any(e => e.Kind == "mark" && e.Name == check.Event);
            case "before":
                bool ready = false;
                foreach (var e in observation.Events)
                {
                    if (e.Kind != "mark") continue;
                    if (e.Name == check.Event && !ready) return false;
                    if (e.Name == check.Prior) ready = true;
                    if (e.Name == check.Reset) ready = false;
                }
                return true;
            case "within":
                // Only within needs trace positions with diagnostics removed.
                var events = observation.Events.Where(e => e.Kind != "note").ToArray();
                int? next = null;
                for (int i = events.Length - 1; i >= 0; i--)
                {
                    var e = events[i];
                    if (e.Kind != "mark") continue;
                    if (e.Name == check.Event && (next == null || next - i > check.Steps)) return false;
                    if (e.Name == check.Then) next = i;
                }
                return true;
            default:
                throw new InvalidOperationException($"Check kind '{check.Kind}' needs host code.");
        }
    }

    /// <summary>The calls a <c>calls</c> check counts in <paramref name="events"/>.</summary>
    internal static int Made(Check check, IReadOnlyList<TraceEvent> events) =>
        events.Count(e => e.Kind == "call" && e.Name == check.Operation && (check.Agent is null || e.Agent == check.Agent));

    /// <summary>
    /// The <c>check-N</c> issues of the calls checks that <paramref name="events"/> break, in order: what an arm that
    /// the call cap stopped shows (#77).
    /// </summary>
    internal static IReadOnlyList<string> Exhausted(Experiment plan, IReadOnlyList<TraceEvent> events) =>
        [.. plan.Checks.Select((c, i) => (c, i)).Where(p => p.c.Kind == "calls" && Made(p.c, events) > p.c.Max)
            .Select(p => $"check-{p.i + 1}")];
}