/** The parallel tool calls of an agent on LangGraph run as a gather; see grouped.ts. */

import { reorders } from "./grouped.js";
import { langGraph } from "./stock.js";

reorders("LangGraph", langGraph);
