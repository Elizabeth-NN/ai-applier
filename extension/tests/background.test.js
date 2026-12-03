const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const backgroundScript = fs.readFileSync(
  path.join(__dirname, "..", "background.js"),
  "utf8"
);

function createHarness({
  activeTab = {
    id: 12,
    url: "https://boards.greenhouse.io/example/jobs/123",
  },
  fetchImpl = async () => ({
    ok: true,
    status: 200,
    json: async () => ({
      execution_id: 42,
      ats_platform: "greenhouse",
      target_url: "https://boards.greenhouse.io/example/jobs/123",
    }),
  }),
  sendMessageImpl = async () => ({
    success: true,
    message: "Application prepared.",
    candidateAnswersFilled: 1,
  }),
} = {}) {
  const listeners = [];
  const fetchCalls = [];
  const contentMessages = [];

  const context = {
    URL,
    fetch: async (...args) => {
      fetchCalls.push(args);
      return fetchImpl(...args);
    },
    chrome: {
      runtime: {
        onMessage: {
          addListener(listener) {
            listeners.push(listener);
          },
        },
      },
      tabs: {
        async query() {
          return activeTab ? [activeTab] : [];
        },
        async sendMessage(tabId, message) {
          contentMessages.push({ tabId, message });
          return sendMessageImpl(tabId, message);
        },
      },
    },
  };

  vm.createContext(context);
  vm.runInContext(backgroundScript, context);

  async function invoke(message = {
    type: "PREPARE_APPLICATION",
    token: "t".repeat(40),
  }) {
    assert.equal(listeners.length, 1);

    return new Promise((resolve) => {
      const keepChannelOpen = listeners[0](
        message,
        {},
        resolve
      );

      if (keepChannelOpen !== true) {
        resolve(undefined);
      }
    });
  }

  return {
    invoke,
    fetchCalls,
    contentMessages,
  };
}

test("rejects unsupported domains before contacting the backend", async () => {
  const harness = createHarness({
    activeTab: {
      id: 12,
      url: "https://example.com/jobs/123",
    },
  });

  const result = await harness.invoke();

  assert.equal(result.success, false);
  assert.match(result.error, /supported Greenhouse/i);
  assert.equal(result.tokenConsumed, false);
  assert.equal(harness.fetchCalls.length, 0);
  assert.equal(harness.contentMessages.length, 0);
});

test("rejects non-HTTPS Greenhouse pages before contacting the backend", async () => {
  const harness = createHarness({
    activeTab: {
      id: 12,
      url: "http://boards.greenhouse.io/example/jobs/123",
    },
  });

  const result = await harness.invoke();

  assert.equal(result.success, false);
  assert.equal(result.tokenConsumed, false);
  assert.equal(harness.fetchCalls.length, 0);
});

test("rejects malformed or short handoff tokens", async () => {
  const harness = createHarness();

  const result = await harness.invoke({
    type: "PREPARE_APPLICATION",
    token: "too-short",
  });

  assert.equal(result.success, false);
  assert.match(result.error, /valid handoff token/i);
  assert.equal(result.tokenConsumed, false);
  assert.equal(harness.fetchCalls.length, 0);
});

test("reports backend rejection for a token associated with another job", async () => {
  const harness = createHarness({
    fetchImpl: async () => ({
      ok: false,
      status: 409,
    }),
  });

  const result = await harness.invoke();

  assert.equal(result.success, false);
  assert.match(result.error, /different Greenhouse job/i);
  assert.equal(result.tokenConsumed, false);
  assert.equal(harness.contentMessages.length, 0);

  const [url, options] = harness.fetchCalls[0];
  assert.match(url, /\/api\/extension-handoffs\/redeem$/);
  assert.equal(options.method, "POST");

  const body = JSON.parse(options.body);
  assert.equal(body.token, "t".repeat(40));
  assert.equal(
    body.active_url,
    "https://boards.greenhouse.io/example/jobs/123"
  );
});

test("successfully redeems a token and prepares the matching application", async () => {
  const harness = createHarness();

  const result = await harness.invoke();

  assert.equal(result.success, true);
  assert.equal(result.tokenConsumed, true);
  assert.equal(result.message, "Application prepared.");
  assert.equal(harness.contentMessages.length, 1);
  assert.equal(harness.contentMessages[0].tabId, 12);
  assert.equal(
    harness.contentMessages[0].message.type,
    "FILL_APPLICATION"
  );
  assert.equal(
    harness.contentMessages[0].message.application.execution_id,
    42
  );
});

test("does not fill when the redeemed response targets a different job", async () => {
  const harness = createHarness({
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        execution_id: 42,
        ats_platform: "greenhouse",
        target_url: "https://boards.greenhouse.io/another/jobs/456",
      }),
    }),
  });

  const result = await harness.invoke();

  assert.equal(result.success, false);
  assert.match(result.error, /does not match this job page/i);
  assert.equal(result.tokenConsumed, true);
  assert.equal(harness.contentMessages.length, 0);
});

test("reports a failed content-script response after consuming the token", async () => {
  const harness = createHarness({
    sendMessageImpl: async () => ({
      success: false,
      message: "No supported fields were found.",
    }),
  });

  const result = await harness.invoke();

  assert.equal(result.success, false);
  assert.equal(result.tokenConsumed, true);
  assert.equal(result.message, "No supported fields were found.");
});

test("reports an invalid content-script response after consuming the token", async () => {
  const harness = createHarness({
    sendMessageImpl: async () => undefined,
  });

  const result = await harness.invoke();

  assert.equal(result.success, false);
  assert.match(result.error, /invalid response/i);
  assert.equal(result.tokenConsumed, true);
});

test("reports an expired or already-used token without consuming it again", async () => {
  const harness = createHarness({
    fetchImpl: async () => ({
      ok: false,
      status: 401,
    }),
  });

  const result = await harness.invoke();

  assert.equal(result.success, false);
  assert.match(result.error, /invalid, expired, or already used/i);
  assert.equal(result.tokenConsumed, false);
  assert.equal(harness.contentMessages.length, 0);
});
