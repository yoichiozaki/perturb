using System.Reflection;
using System.Runtime.CompilerServices;
using Perturb;
using Perturb.Extensions.AI;

// Each published assembly may reference only the runtime, the core and its own vendor. The extension also names
// Microsoft.Extensions.Logging.Abstractions, a dependency of Microsoft.Extensions.AI itself, because it derives
// from FunctionInvokingChatClient, whose only constructor takes an ILoggerFactory (ADR 0037); its package
// references stay Microsoft.Extensions.AI alone.
var assemblies = new (Assembly Assembly, string[] Allowed)[]
{
    (typeof(Runner).Assembly, []),
    (typeof(PerturbTools).Assembly,
        ["Perturb", "Microsoft.Extensions.AI", "Microsoft.Extensions.AI.Abstractions",
            "Microsoft.Extensions.Logging.Abstractions"]),
};
var lines = new List<string>();
foreach (var (assembly, allowed) in assemblies)
{
    foreach (var dependency in assembly.GetReferencedAssemblies())
        if (dependency.Name is not "System" && !dependency.Name!.StartsWith("System.", StringComparison.Ordinal)
            && !allowed.Contains(dependency.Name))
            throw new InvalidOperationException($"Unexpected reference from {assembly.GetName().Name}: {dependency.Name}");
    Describe(assembly);
}
foreach (var line in lines.Order(StringComparer.Ordinal)) Console.WriteLine(line);

void Describe(Assembly assembly)
{
foreach (var type in assembly.GetExportedTypes())
{
    lines.Add($"{type}: {type.BaseType} {string.Join(",", type.GetInterfaces().Select(i => i.ToString()).Order(StringComparer.Ordinal))}");
    foreach (var member in type.GetMembers(BindingFlags.DeclaredOnly | BindingFlags.Public |
        BindingFlags.Instance | BindingFlags.Static))
    {
        if (member.IsDefined(typeof(CompilerGeneratedAttribute))) continue;
        var detail = member switch
        {
            MethodBase m => string.Join(",", m.GetParameters().Select(p =>
                p.HasDefaultValue ? $"{p.Name}={p.DefaultValue}" : p.Name)),
            PropertyInfo p => $"read:{p.GetMethod?.IsPublic} write:{p.SetMethod?.IsPublic}",
            FieldInfo f when f.IsLiteral => $"={f.GetRawConstantValue()}",
            _ => ""
        };
        lines.Add($"{type}.{member} {detail}".TrimEnd());
    }
}
}
