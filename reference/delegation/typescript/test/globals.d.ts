// The MCP SDK's declarations name the DOM's HeadersInit, which the types of
// Node.js do not declare globally. It is what Headers is built from.
type HeadersInit = NonNullable<ConstructorParameters<typeof Headers>[0]>;
