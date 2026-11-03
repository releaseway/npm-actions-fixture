import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { parse } from "yaml";

test("benchmark uses explicit candidates, job OIDC, one runner and retained partial evidence", () => {
  const workflow = parse(readFileSync(new URL("../.github/workflows/benchmark.yml", import.meta.url), "utf8"));
  assert.deepEqual(workflow.permissions, { contents: "read", "id-token": "write" });
  assert.equal(workflow.on.workflow_dispatch.inputs["action-ref"].required, true);
  assert.equal(workflow.on.workflow_dispatch.inputs["action-ref"].default, undefined);
  assert.equal(workflow.jobs.benchmark["runs-on"], "ubuntu-24.04");
  assert.equal(workflow.jobs.benchmark.strategy, undefined, "paired trials must share a runner and run sequentially");
  const steps = workflow.jobs.benchmark.steps;
  assert.ok(steps.some(step => step.run === "python3 scripts/benchmark.py run"));
  assert.equal(steps.find(step => step.uses?.startsWith("actions/upload-artifact@")).if, "always()");
  for (const step of steps.filter(step => step.uses)) assert.match(step.uses, /@[0-9a-f]{40}$/);
});
