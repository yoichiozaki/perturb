/** The parallel tool calls of an agent on the Vercel AI SDK run as a gather; see grouped.ts. */

import { reorders } from "./grouped.js";
import { aiSdk } from "./stock.js";

reorders("the Vercel AI SDK", aiSdk);
