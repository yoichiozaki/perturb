using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>A third-party adapter needs nothing but the public port (#34). This assembly sees no core internals.</summary>
public sealed class PortTests
{
    private sealed class Lambda(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);
    }

    // The injections of the call in flight, which the handler appends to.
    private static readonly AsyncLocal<List<FaultContext>?> Flight = new();

    private static readonly FaultHandler Garble = FaultPhases.Phased(FaultPhase.Response, (context, _) =>
    {
        if (Flight.Value is not { } flight) return ValueTask.FromResult(FaultEffect.Fail);
        flight.Add(context);
        return ValueTask.FromResult(FaultEffect.Continue);
    });

    /// <summary>An adapter for a text source, written as a third party would write it.</summary>
    private sealed class Garbler(Trial trial, IReadOnlySet<string>? offers)
    {
        private readonly Port port = new(trial);

        public async Task<string> LookupAsync(Func<CancellationToken, Task<string>> source,
            CancellationToken cancellationToken)
        {
            var flight = new List<FaultContext>();
            Flight.Value = flight;
            string text;
            try
            {
                text = await port.CallAsync("lookup", source, offers: offers, cancellationToken: cancellationToken);
            }
            finally
            {
                Flight.Value = null;
            }
            foreach (var context in flight)
            {
                var garbled = new string(text.Reverse().ToArray());
                port.Expose(context.Attempt, context.Rule, garbled != text);
                text = garbled;
            }
            return text;
        }
    }

    private static readonly IReadOnlySet<string> Offered = new HashSet<string>(StringComparer.Ordinal) { "garble" };

    private static (Runner Runner, Experiment Plan) Build(string kind, int trials,
        Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body)
    {
        var registry = new ScenarioRegistry();
        registry.Register("port", new Dictionary<string, OperationKind> { ["lookup"] = OperationKind.Call },
            _ => new Lambda(body));
        var runner = new Runner(registry, new Dictionary<string, FaultHandler> { ["garble"] = Garble });
        var definition = new JsonObject
        {
            ["apiVersion"] = Experiment.V3,
            ["name"] = "port",
            ["target"] = "port",
            ["hypothesis"] = "The agent notices a garbled answer.",
            ["trials"] = trials,
            ["seed"] = 0,
            ["faults"] = new JsonArray(new JsonObject { ["operation"] = "lookup", ["kind"] = kind }),
            ["checks"] = new JsonArray(new JsonObject { ["kind"] = "max", ["metric"] = "garbled", ["limit"] = 0 }),
        };
        return (runner, runner.Parse(definition.ToJsonString()));
    }

    private static Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> Scenario(string answer,
        IReadOnlySet<string>? offers) => async (t, ct) =>
    {
        var text = await new Garbler(t, offers).LookupAsync(_ => Task.FromResult(answer), ct);
        return new Dictionary<string, int> { ["garbled"] = text == answer ? 0 : 1 };
    };

    [Theory]
    [InlineData("refund 42", "applied", "Failed")]
    // Negative control: a palindrome is unchanged, so the fault was not exercised.
    [InlineData("level", "ineffective", "Not Exercised")]
    public async Task APortAdapterReportsWhatItsEffectDid(string answer, string exposure, string outcome)
    {
        var (runner, plan) = Build("garble", 1, Scenario(answer, Offered));
        var treated = (await runner.RunAsync(plan, "custom")).Results[1];
        Assert.Equal(exposure, Assert.Single(treated.Events, e => e.Kind == "inject").Exposure);
        Assert.Equal(outcome, treated.Outcome);
    }

    [Fact]
    public async Task ExplorationTriesWhatAPortAdapterOffers()
    {
        async Task<Dictionary<string, string>> KindsAsync(IReadOnlySet<string>? offers)
        {
            var (runner, plan) = Build("fail", 2, Scenario("refund 42", offers));
            var found = await runner.ExploreAsync(plan, "custom", depth: 1);
            return found.Candidates.ToDictionary(c => c.Faults[0].Kind, c => c.Verdict);
        }

        Assert.Equal("violation", (await KindsAsync(Offered)).GetValueOrDefault("garble"));
        // Negative control: a kind the adapter does not offer is not tried there.
        Assert.DoesNotContain("garble", (await KindsAsync(null)).Keys);
    }

    [Theory]
    [InlineData(true, "Infrastructure Error")]
    [InlineData(false, "Passed")]
    public async Task ADefectReportedThroughThePortEndsTheArm(bool report, string outcome)
    {
        var (runner, plan) = Build("fail", 1, async (t, ct) =>
        {
            var port = new Port(t);
            await port.CallAsync("lookup", _ =>
            {
                try
                {
                    throw new FormatException("unparseable reply");
                }
                catch (FormatException error)
                {
                    // A framework that swallows the error cannot hide a reported defect.
                    if (report) port.Defect(error);
                }
                return Task.FromResult("refund 42");
            }, cancellationToken: ct);
            return new Dictionary<string, int> { ["garbled"] = 0 };
        });
        var run = await runner.RunAsync(plan, "custom");
        Assert.Equal(outcome, Assert.Single(run.Results, r => r.Arm == "control").Outcome);
    }

    [Fact]
    public void APortNeedsATrial() => Assert.Throws<ArgumentNullException>(() => new Port(null!));
}
