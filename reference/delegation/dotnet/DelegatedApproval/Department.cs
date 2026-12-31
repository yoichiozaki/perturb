using A2A;
using A2A.AspNetCore;
using Microsoft.AspNetCore.Builder;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging.Abstractions;

namespace DelegatedApproval;

/// <summary>
/// The purchasing department's services in one ASP.NET Core application: the approvals agent's A2A endpoint and the
/// ledger's MCP endpoint, without sessions.
/// </summary>
public static class Department
{
    /// <summary>The path of the ledger's MCP endpoint.</summary>
    public const string LedgerPath = "/mcp";

    /// <summary>
    /// Builds the application from <paramref name="builder"/>: the approvals agent at <paramref name="agentPath"/>,
    /// reaching the ledger through <paramref name="connect"/>, and the ledger at <see cref="LedgerPath"/>.
    /// </summary>
    public static WebApplication Build(WebApplicationBuilder builder, Ledger ledger, Connect connect, string agentPath)
    {
        builder.Services.AddMcpServer().WithHttpTransport(o => o.Stateless = true).WithTools(ledger.Tools());
        builder.Services.AddSingleton(_ => new A2AServer(new Approvals(connect), new InMemoryTaskStore(),
            new ChannelEventNotifier(), NullLogger<A2AServer>.Instance, new A2AServerOptions()));
        var app = builder.Build();
        app.MapA2A(app.Services.GetRequiredService<A2AServer>(), agentPath);
        app.MapMcp(LedgerPath);
        return app;
    }
}
