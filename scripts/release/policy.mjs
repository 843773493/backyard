import { agentCapabilities } from "./agent-capabilities.mjs";
import { parseArgs } from "node:util";
import { repositoryContext, withPoolLock } from "../launch/worktree/repository.mjs";
import { assertReleaseSource, migrationComparison, recordAcceptedRelease, releaseBaselines } from "./source-policy.mjs";

export async function main(args = process.argv.slice(2), cwd = process.cwd()) {
  const { values, positionals } = parseArgs({ args, allowPositionals: true, options: {
    target: { type: "string" }, "component-source": { type: "string" }, "agent-capability-evidence": { type: "string" },
    evidence: { type: "string" }, "accepted-by-user": { type: "boolean" },
  } });
  const [command, ref, candidate] = positionals;
  const context = repositoryContext(cwd);
  if (command === "agent-capabilities" && positionals.length <= 2) {
    return agentCapabilities(context, { candidate: ref, target: values.target, component: values["component-source"],
      evidence: values["agent-capability-evidence"] });
  }
  if (command === "list" && positionals.length === 1) return releaseBaselines(context).slice(0, 2);
  if (command === "compare" && positionals.length <= 3) {
    return candidate === undefined
      ? migrationComparison(context, { candidate: ref })
      : migrationComparison(context, { source: ref, candidate });
  }
  if (command === "check" && positionals.length === 1) return assertReleaseSource(context.checkout);
  if (command === "record" && positionals.length === 2) return withPoolLock(context, () => recordAcceptedRelease(context, ref, values.evidence, values["accepted-by-user"]));
  throw new Error("用法: policy.mjs list | agent-capabilities [candidate-ref] --target <platform> [--component-source <dir>] [--agent-capability-evidence <file>] | compare [candidate-ref] | compare <source-ref> <candidate-ref> | check | record <published-ref> --accepted-by-user --evidence=<完整验收及发布记录>");
}
if (import.meta.main) {
  try {
    const report = await main();
    console.log(JSON.stringify(report, null, 2));
    if (report.passed === false) process.exitCode = 1;
  }
  catch (error) { console.error(error.stack); process.exitCode = 1; }
}
