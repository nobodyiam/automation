import test from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import worker, { delayFor, deliver, pointerFor } from "./index.mjs";

const delivery = "be9a96e9-aab2-4ea8-b107-8eada8e52db9";
const sha = "a".repeat(40);
const env = {
  REPOSITORIES: {
    1: { source: "team/project", fork: "author/project" },
    2: { source: "team/java", fork: "author/java" },
  },
  INSTALLATION_ID: "2",
  CONTROLLER: "author/automation", CONTROLLER_BRANCH: "main", CONTRIBUTOR: "author",
  BOT_LOGIN: "steward[bot]", WEBHOOK_SECRET: "unit-test",
};
const base = { installation: { id: 2 }, repository: { id: 1, full_name: env.REPOSITORIES[1].source } };
const pr = { number: 7, user: { login: "author" }, head: { repo: { full_name: env.REPOSITORIES[1].fork }, sha } };
const sender = { login: "reviewer", id: 3, node_id: "U_reviewer" };
const comment = { ...base, action: "created", pull_request: pr, sender,
  comment: { id: 42, body: "review content", user: sender } };
const inline = "pull_request_review_comment";

function post(type, payload, signatureBody = payload) {
  return new Request("https://example.test/github", { method: "POST", body: JSON.stringify(payload),
    headers: { "X-GitHub-Event": type, "X-GitHub-Delivery": delivery,
      "X-Hub-Signature-256": "sha256=" + createHmac("sha256", env.WEBHOOK_SECRET)
        .update(JSON.stringify(signatureBody)).digest("hex") } });
}

test("validates exact bytes before accepting any event and waits for durable receipt", async () => {
  const queued = [];
  const bindings = { ...env, EVENTS: { send: async value => queued.push(value) } };
  assert.equal((await worker.fetch(post(inline, comment, {}), bindings)).status, 401);
  assert.equal((await worker.fetch(post("ping", {}), bindings)).status, 204);
  assert.equal(queued.length, 0);
  assert.equal((await worker.fetch(post(inline, comment), bindings)).status, 202);
  assert.deepEqual(queued, [{ repositoryId: 1, pointer: { event: inline, delivery, number: 7, id: 42, sender: 3,
    sender_node: "U_reviewer" }, observe: true }]);
  await assert.rejects(worker.fetch(post(inline, comment), { ...env, EVENTS: { send: async () => { throw Error(); } } }));
});

test("accepts only configured installation, repository, eligible PR and supported reviews", () => {
  for (const change of [{ installation: { id: 9 } }, { repository: { id: 9 } }, { action: "deleted" },
    { pull_request: { ...pr, head: { repo: { full_name: "unexpected/fork" }, sha } } },
    { sender: { ...sender, login: env.BOT_LOGIN }, comment: { id: 42, user: { login: env.BOT_LOGIN } } }]) {
    assert.equal(pointerFor(inline, delivery, { ...comment, ...change }, env), null);
  }
  const issue = { number: 7, user: pr.user, pull_request: {} };
  assert.equal(pointerFor("issue_comment", delivery, { ...comment, pull_request: undefined, issue }, env).id, 42);
  assert.equal(pointerFor("issue_comment", delivery, { ...comment, issue: { ...issue, pull_request: null } }, env), null);
  assert.equal(pointerFor("pull_request_review", delivery, { ...comment, review: { id: 8 }, action: "dismissed" }, env).id, 8);
  assert.equal(pointerFor(inline, delivery, { ...comment, action: "edited" }, env).sender, 3);
});

test("routes draft-to-ready, terminal CI attempts, external checks and statuses separately", () => {
  const pick = (event, data) => pointerFor(event, delivery, { ...base, ...data }, env);
  assert.equal(pick("pull_request", { action: "ready_for_review", pull_request: pr }).sha, sha);
  const run = { id: 42, path: ".github/workflows/build.yml", event: "pull_request", run_attempt: 2 };
  assert.equal(pick("workflow_run", { action: "completed", workflow_run: run }).run_attempt, 2);
  assert.equal(pick("workflow_run", { action: "completed", workflow_run: { ...run, path: ".github/workflows/pr-event-signal.yml@main" } }), null);
  const check = { id: 42, app: { slug: "external" } };
  assert.equal(pick("check_run", { action: "completed", check_run: check }).id, 42);
  assert.equal(pick("check_run", { action: "completed", check_run: { ...check, app: { slug: "github-actions" } } }), null);
  assert.equal(pick("status", { state: "pending", id: 4, sha }), null);
  assert.equal(pick("status", { state: "success", id: 4, sha }).sha, sha);
});

test("dispatches to the configured controller, preserves observation across cutover and checks the response", async () => {
  const pointer = pointerFor(inline, delivery, comment, env);
  const matches = [];
  const send = async (url, options) => {
    assert.equal(url, "https://api.github.com/repos/author/automation/actions/workflows/pr-steward.yml/dispatches");
    assert.equal(options.redirect, "manual");
    const { ref, inputs } = JSON.parse(options.body);
    assert.equal(ref, "main");
    assert.deepEqual(JSON.parse(inputs.webhook_event), pointer);
    matches.push(inputs.observe_only);
    return new Response(null, { status: 204 });
  };
  for (const [observe, flag] of [[true, "false"], [false, "true"], [false, "false"]]) {
    await deliver({ repositoryId: 1, pointer, observe }, { ...env, OBSERVE_ONLY: flag }, send);
  }
  assert.deepEqual(matches, ["true", "true", "false"]);
  for (const status of [302, 403]) {
    await assert.rejects(deliver({ repositoryId: 1, pointer, observe: true }, env, async () => new Response(null, { status })));
  }
});

test("delivers contributor lifecycle events for the exact head, including same-repo branches", async () => {
  for (const source of ["guest/fork", env.REPOSITORIES[1].source]) {
    const guest = { ...pr, draft: false, user: { login: "guest" }, head: { sha, repo: { full_name: source } } };
    const queued = [];
    const bindings = { ...env, EVENTS: { send: async message => queued.push(message.pointer) } };
    for (const action of ["opened", "reopened", "synchronize", "ready_for_review"]) {
      const response = await worker.fetch(post("pull_request", { ...base, action, pull_request: guest }), bindings);
      assert.equal(response.status, 202);
      assert.deepEqual(queued.at(-1), { event: "pull_request", delivery, number: 7, sha });
    }
    const pick = (event, payload) => pointerFor(event, delivery, { ...base, pull_request: guest, ...payload }, env);
    for (const action of ["closed", "edited", "converted_to_draft"]) assert.equal(pick("pull_request", { action }), null);
    assert.equal(pick("pull_request", { action: "edited", changes: { base: { ref: { from: "old" } } } }).sha, sha);
    assert.equal(pick("pull_request", { action: "opened", pull_request: { ...guest, draft: true } }), null);
    assert.equal(pick("pull_request", { action: "opened", pull_request: pr }), null);
    assert.equal(pick("pull_request_review_thread", { action: "resolved" }).sha, sha);
    const feedback = { ...comment, pull_request: guest };
    assert.equal(pick(inline, feedback).number, 7);
    assert.equal(pick(inline, { ...feedback, sender: { ...sender, login: env.BOT_LOGIN },
      comment: { id: 42, user: { login: env.BOT_LOGIN } } }), null);
  }
});

test("delays contributor pull_request events to let external reviewers register without delaying other events", async () => {
  const guest = { ...pr, draft: false, user: { login: "guest" }, head: { sha, repo: { full_name: "guest/fork" } } };
  const calls = [];
  const bindings = { ...env, EVENTS: { send: async (message, options) => calls.push([message, options]) } };
  assert.equal((await worker.fetch(post("pull_request", { ...base, action: "opened", pull_request: guest }), bindings)).status, 202);
  assert.deepEqual(calls.at(-1)[1], { delaySeconds: 60 });
  assert.equal((await worker.fetch(post("pull_request", { ...base, action: "ready_for_review", pull_request: pr }), bindings)).status, 202);
  assert.equal(calls.at(-1)[1], undefined);
  assert.equal((await worker.fetch(post(inline, { ...comment, pull_request: guest }), bindings)).status, 202);
  assert.equal(calls.at(-1)[1], undefined);
  assert.equal(delayFor("pull_request", { pull_request: guest }, { ...env, CONTRIBUTOR_REVIEW_DELAY_SECONDS: "90" }), 90);
  assert.equal(delayFor("pull_request", { pull_request: guest }, { ...env, CONTRIBUTOR_REVIEW_DELAY_SECONDS: "0" }), 0);
  assert.equal(delayFor("pull_request", { pull_request: guest }, { ...env, CONTRIBUTOR_REVIEW_DELAY_SECONDS: "5000" }), 900);
});

test("keeps both projects distinct through queue delivery and rejects mismatched names and forks", async () => {
  const queued = [];
  const bindings = { ...env, EVENTS: { send: async value => queued.push(value) } };
  const repository = { id: 2, full_name: env.REPOSITORIES[2].source };
  const second = { ...comment, repository,
    pull_request: { ...pr, head: { sha, repo: { full_name: env.REPOSITORIES[2].fork } } } };
  for (const payload of [comment, second]) {
    assert.equal((await worker.fetch(post(inline, payload), bindings)).status, 202);
  }
  assert.equal((await worker.fetch(post(inline, { ...comment, repository }), bindings)).status, 204);
  assert.equal((await worker.fetch(post(inline, { ...second, repository: { ...repository, id: 1 } }), bindings)).status, 204);
  const dispatched = [];
  const send = async (_, options) => {
    dispatched.push(JSON.parse(options.body).inputs.source_repository);
    return new Response(null, { status: 204 });
  };
  for (const message of queued.reverse()) await deliver(message, env, send);
  const legacy = { ...env, REPOSITORIES: { 53127403: { source: "apolloconfig/apollo" } } };
  await deliver({ pointer: queued[0].pointer, observe: true }, legacy, send);
  await assert.rejects(deliver({ ...queued[0], repositoryId: 42 }, env, send));
  assert.deepEqual(dispatched, ["team/java", "team/project", "apolloconfig/apollo"]);
});
