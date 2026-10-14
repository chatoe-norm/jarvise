import { DatabaseSync } from "node:sqlite";

const db = new DatabaseSync("/home/node/.n8n/database.sqlite", { readOnly: true });
const tables = db.prepare("SELECT name FROM sqlite_master WHERE type='table'").all().map((row) => row.name);
const entity = tables.includes("workflow_entity");
if (!entity) {
  console.log(JSON.stringify({ tables }));
  process.exit(0);
}
const cols = db.prepare("PRAGMA table_info(workflow_entity)").all().map((col) => col.name);
const row = db.prepare("SELECT * FROM workflow_entity WHERE id=?").get("jrvsNewsIngest0719");
if (!row) {
  console.log(JSON.stringify({ found: false, cols }));
  process.exit(0);
}
let nodesRaw = row.nodes;
if (!nodesRaw && tables.includes("workflow_history")) {
  const published = db
    .prepare("SELECT nodes FROM workflow_history WHERE versionId=?")
    .get(row.activeVersionId);
  nodesRaw = published?.nodes;
}
const nodes = JSON.parse(nodesRaw);
const http = nodes.find((node) => node.name === "POST OpenClaw ingest hook");
const cron = nodes.find((node) => node.type === "n8n-nodes-base.scheduleTrigger");
const body = JSON.parse(http.parameters.jsonBody);
const header = http.parameters.headerParameters.parameters.find((item) => item.name === "Authorization");
const value = String(header?.value ?? "");
console.log(
  JSON.stringify({
    active: row.active,
    deliver: body.deliver,
    agentId: body.agentId,
    cron: cron?.parameters?.rule?.interval?.[0]?.expression ?? null,
    authReady: value.startsWith("Bearer ") && value.length > 20 && !value.includes("OPENCLAW_HOOK_TOKEN"),
    url: http.parameters.url,
  }),
);
