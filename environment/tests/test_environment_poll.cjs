// Run with: node --test environment/tests/test_environment_poll.cjs
//
// The environments panel's poller, as it ships: a workflow poller while a
// workflow is in progress, otherwise a card refresh while a workbench reports
// progress on its own ("Starting"), and no timer at all once nothing is in
// progress. Only the browser boundary (document, timers, jQuery) is stubbed.
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { resolve } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const source = readFileSync(
  resolve(__dirname, "..", "templates/environment/_environment_tabs.html"),
  "utf8"
).match(/<script>([\s\S]*?)<\/script>/)[1];

// `state` is what the partial would render: one span per in-progress workflow,
// one per workbench in progress, and the poll interval. Re-running the script
// stands for the card swap, which re-renders this partial and re-runs it.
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
    pollExecutionStatus(execution) {
      log.polled.push(execution);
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
    tick() {
      for (const timer of Array.from(timers.values())) timer.callback();
    },
  };
}

test("a workbench starting through a workflow: the workflow is polled, once", () => {
  const page = openPage({ executions: ["execution-1"], workbenches: 1 });

  // Polled immediately, then on the interval -- and only one timer, so the
  // workbench's own status adds no second loop.
  assert.deepEqual(page.log.polled, ["execution-1"]);
  assert.deepEqual(page.intervals(), [30000]);

  page.tick();
  assert.deepEqual(page.log.polled, ["execution-1", "execution-1"]);
  assert.deepEqual(page.log.refreshed, []);
  assert.deepEqual(page.intervals(), [30000]);
});

test("a workbench starting with no workflow: the cards refresh on the interval", () => {
  const state = { executions: [], workbenches: 1 };
  const page = openPage(state);

  assert.deepEqual(page.log.polled, []);
  assert.deepEqual(page.intervals(), [30000]);

  page.tick();
  assert.deepEqual(page.log.refreshed, [undefined]);
  assert.deepEqual(page.log.polled, []);

  // Still starting after the swap: one timer, no pile-up over many refreshes.
  for (let i = 0; i < 4; i++) page.tick();
  assert.equal(page.log.refreshed.length, 5);
  assert.deepEqual(page.intervals(), [30000]);
});

test("the workflow finishes while the workbench is still starting", () => {
  const state = { executions: ["execution-1"], workbenches: 1 };
  const page = openPage(state);

  // What pollExecutionStatus does on a finished workflow: refresh the cards.
  // The refreshed partial no longer carries the workflow, only the workbench.
  state.executions = [];
  page.context.refreshCards("execution-1");

  assert.deepEqual(page.intervals(), [30000]);
  page.tick();
  assert.deepEqual(page.log.refreshed, ["execution-1", undefined]);
  assert.deepEqual(page.log.polled, ["execution-1"]);
});

test("the workbench becomes running: polling stops", () => {
  const state = { executions: [], workbenches: 1 };
  const page = openPage(state);

  state.workbenches = 0;
  page.tick();

  assert.deepEqual(page.log.refreshed, [undefined]);
  assert.deepEqual(page.intervals(), []);

  page.tick();
  assert.equal(page.log.refreshed.length, 1);
});

test("nothing in progress: no timer at all", () => {
  const page = openPage({ executions: [], workbenches: 0 });

  assert.deepEqual(page.intervals(), []);
  assert.deepEqual(page.log.polled, []);
  assert.deepEqual(page.log.refreshed, []);
});

test("two workbenches starting: one refresh loop, until the last one settles", () => {
  const state = { executions: [], workbenches: 2 };
  const page = openPage(state);

  assert.deepEqual(page.intervals(), [30000]);
  page.tick();
  assert.equal(page.log.refreshed.length, 1);

  state.workbenches = 1;
  page.tick();
  assert.equal(page.log.refreshed.length, 2);
  assert.deepEqual(page.intervals(), [30000]);

  state.workbenches = 0;
  page.tick();
  assert.equal(page.log.refreshed.length, 3);
  assert.deepEqual(page.intervals(), []);
});

test("an open dialog defers the refresh instead of swapping the cards", () => {
  const page = openPage({ executions: [], workbenches: 1 });

  page.context.isModalOpen = true;
  page.tick();
  assert.deepEqual(page.log.refreshed, []);

  page.context.isModalOpen = false;
  page.tick();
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
