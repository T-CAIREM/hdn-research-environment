// Run with: node --test environment/tests/test_environment_poll.cjs
//
// The environments panel's poller, as it ships: while anything on the page is
// in progress -- a workflow, or a workbench reporting progress of its own
// ("Starting") -- each workflow is polled and the cards are refreshed on the
// interval, except on a tick where a workflow has just finished and refreshed
// them itself. Nothing in progress: no timer at all. Only the browser boundary
// (document, timers, jQuery) is stubbed.
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { resolve } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const source = readFileSync(
  resolve(__dirname, "..", "templates/environment/_environment_tabs.html"),
  "utf8"
).match(/<script>([\s\S]*?)<\/script>/)[1];

const settle = () => new Promise((resolve) => setImmediate(resolve));

// `state` is what the partial would render: one span per in-progress workflow,
// one per workbench in progress, and the poll interval. Re-running the script
// stands for the card swap, which re-renders this partial and re-runs it.
// `state.finishing` names the workflows whose next poll answers "finished",
// and `state.failing` those whose poll fails outright.
function openPage(state) {
  const log = { polled: [], refreshed: [] };
  const timers = new Map();
  let nextTimerId = 1;

  const pollSettings = {
    dataset: {},
    querySelectorAll(selector) {
      if (selector === ".in-progress-execution") {
        return state.executions.map((execution) => ({ dataset: { execution } }));
      }
      if (selector === ".in-progress-workbench") {
        return new Array(state.workbenches).fill({});
      }
      throw new Error(`unexpected selector: ${selector}`);
    },
  };

  const context = {
    console,
    window: {},
    isModalOpen: false,
    cardToRefresh: "",
    document: {
      getElementById(id) {
        assert.equal(id, "environment-status-poll");
        return pollSettings;
      },
    },
    setInterval(callback, intervalMs) {
      const id = nextTimerId++;
      timers.set(id, { callback, intervalMs });
      return id;
    },
    clearInterval(id) {
      timers.delete(id);
    },
    // Stands for the shipping pollExecutionStatus: it answers whether the
    // workflow has finished and, when it has, refreshes the cards itself. The
    // server drops a finished workflow from the refreshed cards, so the stub
    // drops it from the rendered markers too.
    pollExecutionStatus(execution) {
      log.polled.push(execution);
      if ((state.failing || []).includes(execution)) {
        return Promise.reject(new Error("poll failed"));
      }
      const finished = (state.finishing || []).includes(execution);
      return Promise.resolve().then(() => {
        if (finished) {
          state.executions = state.executions.filter((name) => name !== execution);
          state.finishing = state.finishing.filter((name) => name !== execution);
          context.refreshCards(execution);
        }
        return finished;
      });
    },
    refreshCards(execution) {
      log.refreshed.push(execution);
      render();
    },
  };
  context.$ = () => ({ on() {} });

  function render() {
    pollSettings.dataset.intervalMs = String(state.intervalMs ?? 30000);
    runInNewContext(source, context);
  }

  render();
  return {
    log,
    context,
    render,
    intervals: () => Array.from(timers.values()).map((timer) => timer.intervalMs),
    async tick() {
      for (const timer of Array.from(timers.values())) timer.callback();
      await settle();
    },
  };
}

test("a workbench starting through a workflow: polled, then the cards refresh", async () => {
  const page = openPage({ executions: ["execution-1"], workbenches: 1 });

  // The cards were just rendered, so the first round only asks about the
  // workflow -- and there is one timer, not one per kind of marker.
  assert.deepEqual(page.log.polled, ["execution-1"]);
  assert.deepEqual(page.log.refreshed, []);
  assert.deepEqual(page.intervals(), [30000]);

  // The tick polls the workflow, then refreshes the cards because it has not
  // finished; the refreshed cards re-arm the poller, whose first round asks
  // about the still-unfinished workflow again.
  await page.tick();
  assert.deepEqual(page.log.polled, ["execution-1", "execution-1", "execution-1"]);
  assert.deepEqual(page.log.refreshed, [undefined]);
  assert.deepEqual(page.intervals(), [30000]);
});

test("a workflow that finishes refreshes the cards once, with its outcome", async () => {
  const state = { executions: ["execution-1"], workbenches: 1, finishing: ["execution-1"] };
  const page = openPage(state);
  await settle();

  // The immediate poll finds it finished and refreshes the cards with its
  // outcome; the refreshed cards no longer carry that workflow.
  assert.deepEqual(page.log.refreshed, ["execution-1"]);
  assert.deepEqual(state.executions, []);

  // The workbench is still starting, so the status refresh carries on.
  await page.tick();
  assert.deepEqual(page.log.refreshed, ["execution-1", undefined]);
  assert.deepEqual(page.intervals(), [30000]);
});

test("no refresh on the tick a workflow finishes: it refreshes the cards itself", async () => {
  const state = { executions: ["execution-1"], workbenches: 1 };
  const page = openPage(state);

  state.finishing = ["execution-1"];
  await page.tick();
  // Exactly one refresh for that tick, carrying the finished workflow.
  assert.deepEqual(page.log.refreshed, ["execution-1"]);
});

test("a workbench starting with no workflow: the cards refresh on the interval", async () => {
  const page = openPage({ executions: [], workbenches: 1 });

  assert.deepEqual(page.log.polled, []);
  assert.deepEqual(page.intervals(), [30000]);

  await page.tick();
  assert.deepEqual(page.log.refreshed, [undefined]);

  // Still starting after the swap: one timer, no pile-up over many refreshes.
  for (let i = 0; i < 4; i++) await page.tick();
  assert.equal(page.log.refreshed.length, 5);
  assert.deepEqual(page.intervals(), [30000]);
});

test("a workflow that never finishes cannot stop the cards from refreshing", async () => {
  // The page carries a workflow marker whose status never becomes final.
  const state = { executions: ["never-finishes"], workbenches: 1 };
  const page = openPage(state);

  await page.tick();
  assert.deepEqual(page.log.refreshed, [undefined]);

  // Even once no workbench is in progress, the page keeps refreshing while it
  // believes a workflow is in flight, so a card that changes is picked up.
  state.workbenches = 0;
  await page.tick();
  assert.deepEqual(page.log.refreshed, [undefined, undefined]);
  assert.deepEqual(page.intervals(), [30000]);
});

test("a failed poll does not stop the refresh", async () => {
  const page = openPage({
    executions: ["execution-1"],
    workbenches: 1,
    failing: ["execution-1"],
  });

  await page.tick();
  assert.deepEqual(page.log.refreshed, [undefined]);
});

test("the workbench becomes running: polling stops", async () => {
  const state = { executions: [], workbenches: 1 };
  const page = openPage(state);

  state.workbenches = 0;
  await page.tick();

  assert.deepEqual(page.log.refreshed, [undefined]);
  assert.deepEqual(page.intervals(), []);

  await page.tick();
  assert.equal(page.log.refreshed.length, 1);
});

test("nothing in progress: no timer at all", async () => {
  const page = openPage({ executions: [], workbenches: 0 });

  assert.deepEqual(page.intervals(), []);
  assert.deepEqual(page.log.polled, []);
  assert.deepEqual(page.log.refreshed, []);
});

test("two workbenches starting: one refresh loop, until the last one settles", async () => {
  const state = { executions: [], workbenches: 2 };
  const page = openPage(state);

  assert.deepEqual(page.intervals(), [30000]);
  await page.tick();
  assert.equal(page.log.refreshed.length, 1);

  state.workbenches = 1;
  await page.tick();
  assert.equal(page.log.refreshed.length, 2);
  assert.deepEqual(page.intervals(), [30000]);

  state.workbenches = 0;
  await page.tick();
  assert.equal(page.log.refreshed.length, 3);
  assert.deepEqual(page.intervals(), []);
});

test("an open dialog defers the refresh instead of swapping the cards", async () => {
  const page = openPage({ executions: [], workbenches: 1 });

  page.context.isModalOpen = true;
  await page.tick();
  assert.deepEqual(page.log.refreshed, []);

  page.context.isModalOpen = false;
  await page.tick();
  assert.deepEqual(page.log.refreshed, [undefined]);
});

test("the configured interval is used, and a missing one falls back", () => {
  assert.deepEqual(
    openPage({ executions: [], workbenches: 1, intervalMs: 5000 }).intervals(),
    [5000]
  );
  assert.deepEqual(
    openPage({ executions: ["execution-1"], workbenches: 0, intervalMs: 5000 }).intervals(),
    [5000]
  );
  assert.deepEqual(
    openPage({ executions: [], workbenches: 1, intervalMs: "" }).intervals(),
    [30000]
  );
});
