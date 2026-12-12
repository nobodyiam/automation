// GitHub App ingress. Only identifiers enter the queue or reach Actions.
const uuid = /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/;
const sha = /^[\da-f]{40}$/;
const feedbackActions = {
  pull_request_review: ["submitted", "edited", "dismissed"],
  pull_request_review_comment: ["created", "edited"],
  issue_comment: ["created", "edited"],
};
const relayPaths = new Set([".github/workflows/pr-event-signal.yml", ".github/workflows/pr-event-forward.yml"]);
const codexBot = "chatgpt-codex-connector[bot]";

function codexCodeReview(body) {
  if (typeof body !== "string") return null;
  const match = body.match(/<!-- codex-review-state:v1 (.*?) -->/);
  if (!match) return null;
  try {
    const review = JSON.parse(match[1])?.code_review;
    return review && typeof review === "object" ? review : null;
  } catch {
    return null;
  }
}

export function codexReviewCompleted(action, payload) {
  const item = payload.comment;
  if (item?.user?.login !== codexBot || payload.sender?.login !== codexBot) return false;
  const after = codexCodeReview(item.body);
  if (!after || !sha.test(after.commit_sha ?? "") || after.status !== "completed") return false;
  if (action === "created") return true;
  if (action !== "edited") return false;
  const previousBody = payload.changes?.body?.from;
  if (typeof previousBody !== "string") return false;
  const before = codexCodeReview(previousBody);
  return !before || before.commit_sha !== after.commit_sha || before.status !== "completed";
}

async function validSignature(secret, signature, body) {
  if (!secret || !/^sha256=[\da-f]{64}$/.test(signature ?? "")) return false;
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" }, false, ["verify"]);
  const bytes = Uint8Array.from(signature.slice(7).match(/../g), pair => parseInt(pair, 16));
  return crypto.subtle.verify("HMAC", key, bytes, body);
}

function positive(value) {
  return Number.isSafeInteger(value) && value > 0;
}

export function pointerFor(event, delivery, payload, env) {
  const project = env.REPOSITORIES[payload.repository?.id];
  if (String(payload.installation?.id) !== env.INSTALLATION_ID || !positive(payload.repository?.id) ||
      !project || payload.repository.full_name !== project.source) return null;
  const { action, pull_request: pr, issue, sender } = payload;
  const contributor = pr?.user?.login && pr.user.login !== env.CONTRIBUTOR;
  if (pr && (contributor ? pr.draft || !pr.head?.repo?.full_name :
      pr.head?.repo?.full_name !== project.fork)) return null;
  const common = { event, delivery };
  if (Object.hasOwn(feedbackActions, event)) {
    if (!feedbackActions[event].includes(action)) return null;
    if (event === "issue_comment" && !issue?.pull_request) return null;
    const item = event === "pull_request_review" ? payload.review : payload.comment;
    const number = pr?.number ?? issue?.number;
    if (!positive(number) || !positive(item?.id) || !positive(sender?.id) || !sender.node_id) return null;
    if (sender.login === env.BOT_LOGIN && item.user?.login === env.BOT_LOGIN) return null;
    const extra = event === "issue_comment" && codexReviewCompleted(action, payload) ? { review_completed: true } : {};
    return { ...common, number, id: item.id, sender: sender.id, sender_node: sender.node_id, ...extra };
  }
  const reviewHead = contributor && (["opened", "reopened", "synchronize"].includes(action) ||
    (action === "edited" && payload.changes?.base));
  const resolved = contributor && event === "pull_request_review_thread" && action === "resolved";
  if ((event === "pull_request" && (action === "ready_for_review" || reviewHead) || resolved) &&
      positive(pr?.number) && sha.test(pr.head?.sha)) {
    return { ...common, number: pr.number, sha: pr.head.sha };
  }
  const run = payload.workflow_run;
  if (event === "workflow_run" && action === "completed" && positive(run?.id) && positive(run.run_attempt) &&
      !relayPaths.has(run.path?.split("@")[0]) && ["pull_request", "pull_request_target", "issue_comment"].includes(run.event)) {
    return { ...common, id: run.id, run_attempt: run.run_attempt };
  }
  if (event === "check_run" && action === "completed" && positive(payload.check_run?.id) &&
      payload.check_run.app?.slug !== "github-actions") return { ...common, id: payload.check_run.id };
  if (event === "status" && ["success", "failure", "error"].includes(payload.state) &&
      positive(payload.id) && sha.test(payload.sha)) return { ...common, id: payload.id, sha: payload.sha };
  return null;
}

export function delayFor(event, payload, env) {
  const pr = payload.pull_request;
  const contributor = pr?.user?.login && pr.user.login !== env.CONTRIBUTOR;
  if (event !== "pull_request" || !contributor) return 0;
  const configured = Number(env.CONTRIBUTOR_REVIEW_DELAY_SECONDS ?? 60);
  return Number.isInteger(configured) && configured > 0 ? Math.min(configured, 900) : 0;
}

export async function deliver(message, env, send = fetch) {
  // Messages queued before multi-repository routing could only come from apolloconfig/apollo.
  const { pointer, observe, repositoryId = 53127403 } = message;
  const project = env.REPOSITORIES[repositoryId];
  if (!positive(repositoryId) || !project) throw new Error("Unknown queued repository");
  const response = await send(`https://api.github.com/repos/${env.CONTROLLER}/actions/workflows/pr-steward.yml/dispatches`, {
    method: "POST", redirect: "manual",
    headers: { Authorization: `Bearer ${env.DISPATCH_TOKEN}`, Accept: "application/vnd.github+json",
      "Content-Type": "application/json", "User-Agent": "apollo-pr-steward-webhook" },
    body: JSON.stringify({ ref: env.CONTROLLER_BRANCH, inputs: {
      source_repository: project.source, webhook_event: JSON.stringify(pointer),
      observe_only: String(observe || env.OBSERVE_ONLY !== "false"),
    } }),
  });
  if (!response.ok) throw new Error(`GitHub dispatch returned ${response.status}`);
}

export default {
  async fetch(request, env) {
    if (new URL(request.url).pathname !== "/github") return new Response(null, { status: 404 });
    if (request.method !== "POST") return new Response(null, { status: 405, headers: { Allow: "POST" } });
    const body = await request.arrayBuffer();
    if (!await validSignature(env.WEBHOOK_SECRET, request.headers.get("X-Hub-Signature-256"), body)) {
      return new Response(null, { status: 401 });
    }
    const event = request.headers.get("X-GitHub-Event");
    const delivery = request.headers.get("X-GitHub-Delivery");
    if (!uuid.test(delivery ?? "")) return new Response(null, { status: 400 });
    if (event === "ping") return new Response(null, { status: 204 });
    let payload;
    try { payload = JSON.parse(new TextDecoder().decode(body)); }
    catch { return new Response(null, { status: 400 }); }
    if (!payload || typeof payload !== "object") return new Response(null, { status: 400 });
    const pointer = pointerFor(event, delivery, payload, env);
    if (!pointer) return new Response(null, { status: 204 });
    const message = { repositoryId: payload.repository.id, pointer, observe: env.OBSERVE_ONLY !== "false" };
    const delaySeconds = delayFor(event, payload, env);
    if (delaySeconds > 0) await env.EVENTS.send(message, { delaySeconds });
    else await env.EVENTS.send(message);
    return new Response(null, { status: 202 });
  },
  async queue(batch, env) {
    for (const message of batch.messages) {
      const { event, delivery } = message.body.pointer;
      try {
        await deliver(message.body, env);
        console.log("Dispatched", event, delivery);
        message.ack();
      } catch (error) {
        console.error("Dispatch failed", event, delivery, error.message);
        message.retry({ delaySeconds: Math.min(900, 15 * 2 ** message.attempts) });
      }
    }
  },
};
