# 0044 - Budget embedded semantic runs consistently

**Accepted.** A v2 semantic search checks its original bytes against the search
byte and structural budgets before decoding. Each embedded run is checked
against the run budgets after compact JSON serialization with ASCII escapes,
as Python's `json.dumps` with compact separators and `ensure_ascii=True`.
Standalone runs retain their raw-byte budgets.

The C# reader previously counted whitespace in an embedded run, unlike the
Python and TypeScript readers. This decision removes that discrepancy without
changing record meaning or allowing a search to bypass its outer bounds.
