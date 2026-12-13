// Run with: node --test environment/tests/test_environment_poll.cjs
//
// The environments panel's poller, as it ships: while anything on the page is
// in progress -- a workflow, or a workbench reporting progress of its own
// ("Starting") -- each workflow is polled and the cards are refreshed on the
// interval, except on a tick where a workflow has just finished and refreshed
// them itself. Nothing in progress: no timer at all. Only the browser boundary
// (document, timers, jQuery) is stubbed.
//
// The second half runs the whole page -- its own scripts (card swap, refresh,
// dialog and visibility listeners, the action request) with the partial's
// poller -- over a small stand-in for the browser and the server.
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { resolve } = require("node:path");
const { test } = require("node:test");
const { createContext, runInContext, runInNewContext } = require("node:vm");

const partialTemplate = readFileSync(
  resolve(__dirname, "..", "templates/environment/_environment_tabs.html"),
  "utf8"
);
const source = partialTemplate.match(/<script>([\s\S]*?)<\/script>/)[1];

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
  // finished; the refreshed cards re-arm the poller without asking about the
  // workflow again -- the tick has just asked.
  await page.tick();
  assert.deepEqual(page.log.polled, ["execution-1", "execution-1"]);
  assert.deepEqual(page.log.refreshed, [undefined]);
  assert.deepEqual(page.intervals(), [30000]);

  await page.tick();
  assert.deepEqual(page.log.polled, ["execution-1", "execution-1", "execution-1"]);
  assert.deepEqual(page.log.refreshed, [undefined, undefined]);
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

// ---------------------------------------------------------------------------
// The whole page.

// The page's own scripts in page order, with the URL tags filled in.
const pageScripts = Array.from(
  readFileSync(
    resolve(__dirname, "..", "templates/environment/research_environments.html"),
    "utf8"
  ).matchAll(/<script>([\s\S]*?)<\/script>/g),
  ([, script]) => script.replace(/{% url ["'](\w+)["'] %}/g, "/$1")
);

// What the server answers for the partial: its own markup, with the markers
// for what is in progress and no list contents (the tabs are what matter).
function renderPartial(server) {
  const running = server.executions.filter((name) => !server.finished.has(name));
  return partialTemplate
    .replace(
      /{% for workflow in workflows %}[\s\S]*?{% endfor %}/,
      running
        .map((name) => `<span class="in-progress-execution" data-execution="${name}"></span>`)
        .join("")
    )
    .replace(
      /{% for workspace in workspaces_with_workbenches %}[\s\S]*?{% endfor %}{% endfor %}/,
      '<span class="in-progress-workbench"></span>'.repeat(server.workbenches)
    )
    .replace("{{ environment_poll_interval_ms|default:30000 }}", "30000")
    .replace(/{%[\s\S]*?%}|{#[\s\S]*?#}/g, "");
}

// `server.executions` are the workflows the server lists as running, unless
// they are in `server.finished`; `server.workbenches` counts the workbenches
// in progress. With `server.holdRefreshes`, the partial is only answered on
// `respond()`, so a test can act while a refresh is on its way.
function openFullPage(server) {
  server.finished = server.finished || new Set();
  const log = { polled: [], refreshes: [], swaps: [] };
  const timers = new Map();
  let nextTimerId = 1;
  const held = [];
  const dialogListeners = {};
  const documentListeners = {};
  let ownDialogListeners = [];
  const body = { id: "", inCards: false };
  const dom = { links: [], panes: [], poll: null, activeElement: body, dialog: null };

  function element(id, classes, attrs) {
    return {
      id,
      classes: new Set(classes.split(/\s+/)),
      attrs: attrs || {},
      inCards: true,
      focus() {
        dom.activeElement = this;
      },
    };
  }

  // What jQuery's .html() does with the partial: replace the markup, then run
  // its script.
  function load(html) {
    dom.links = Array.from(
      html.matchAll(
        /<a\s[^>]*?class="(nav-link[^"]*)"[^>]*?id="([^"]+)"[^>]*?href="([^"]+)"[^>]*?aria-selected="([^"]+)"/g
      ),
      ([, classes, id, href, selected]) =>
        element(id, classes, { href, "aria-selected": selected })
    );
    dom.panes = Array.from(
      html.matchAll(/<div\s+class="(tab-pane[^"]*)"\s+id="([^"]+)"/g),
      ([, classes, id]) => element(id, classes)
    );
    const executions = Array.from(
      html.matchAll(/class="in-progress-execution" data-execution="([^"]+)"/g),
      ([, name]) => name
    );
    const workbenches = (html.match(/class="in-progress-workbench"/g) || []).length;
    dom.poll = {
      dataset: { intervalMs: html.match(/data-interval-ms="([^"]*)"/)[1] },
      querySelectorAll(selector) {
        if (selector === ".in-progress-execution") {
          return executions.map((execution) => ({ dataset: { execution } }));
        }
        if (selector === ".in-progress-workbench") return new Array(workbenches).fill({});
        throw new Error(`unexpected selector: ${selector}`);
      },
    };
    for (const [, script] of html.matchAll(/<script>([\s\S]*?)<\/script>/g)) {
      runInContext(script, context);
    }
  }

  function swap(html) {
    log.swaps.push({ dialogOpen: Boolean(dom.dialog) });
    // The dialogs live inside the cards: a swap takes an open one with it,
    // and the person can no longer close it.
    if (dom.dialog) dom.dialog.replaced = true;
    if (dom.activeElement.inCards) dom.activeElement = body;
    load(html);
  }

  function wrap(elements) {
    const set = {
      length: elements.length,
      attr(name, value) {
        if (value === undefined) return elements[0] && elements[0].attrs[name];
        elements.forEach((e) => (e.attrs[name] = value));
        return set;
      },
      hasClass: (name) => elements.some((e) => e.classes.has(name)),
      addClass(names) {
        elements.forEach((e) => names.split(" ").forEach((n) => e.classes.add(n)));
        return set;
      },
      removeClass(names) {
        elements.forEach((e) => names.split(" ").forEach((n) => e.classes.delete(n)));
        return set;
      },
      filter: (keep) => wrap(elements.filter((e, i) => keep(i, e))),
      closest(selector) {
        assert.equal(selector, "#environment-tabs");
        return wrap(elements.filter((e) => e.inCards));
      },
    };
    return set;
  }

  const document = {
    hidden: false,
    get activeElement() {
      return dom.activeElement;
    },
    getElementById(id) {
      if (id === "environment-status-poll") return dom.poll;
      return dom.links.concat(dom.panes).find((e) => e.id === id) || null;
    },
    addEventListener(type, listener) {
      (documentListeners[type] = documentListeners[type] || []).push(listener);
    },
  };

  function $(target) {
    if (target === document) {
      return {
        on(event, selector, listener) {
          assert.equal(selector, ".modal");
          (dialogListeners[event] = dialogListeners[event] || []).push(listener);
        },
      };
    }
    if (typeof target === "object") return wrap([target]);
    const active = (elements) => elements.filter((e) => e.classes.has("active"));
    switch (target) {
      case "#environment-tabs":
        return {
          html: swap,
          find: (selector) => wrap(dom.panes.filter((e) => `#${e.id}` === selector)),
        };
      case "#environment-tabs .nav-link":
        return wrap(dom.links);
      case "#environment-tabs .nav-link.active":
        return wrap(active(dom.links));
      case "#environment-tabs .tab-pane.active":
        return wrap(active(dom.panes));
      case ".modal":
        return {
          one(event, listener) {
            assert.equal(event, "hidden.bs.modal");
            ownDialogListeners.push(listener);
          },
          modal(command) {
            assert.equal(command, "hide");
            closeDialog();
          },
        };
      case ".inside-modal-button":
        return { prop: () => {} };
    }
    throw new Error(`unexpected selector: ${target}`);
  }

  function fetch(url) {
    const { pathname, searchParams } = new URL(url, "https://portal.test");
    const execution = searchParams.get("execution_resource_name");
    if (pathname === "/research_environments_partial") {
      log.refreshes.push(execution);
      return new Promise((resolve) => {
        const respond = () =>
          resolve({ ok: true, text: () => Promise.resolve(renderPartial(server)) });
        if (server.holdRefreshes) held.push(respond);
        else respond();
      });
    }
    if (pathname === "/check_execution_status") {
      log.polled.push(execution);
      return Promise.resolve({
        json: () => Promise.resolve({ finished: server.finished.has(execution) }),
      });
    }
    if (pathname === "/action") {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    }
    throw new Error(`unexpected fetch: ${url}`);
  }

  // As Bootstrap closes a dialog: it is gone from the screen, then
  // hidden.bs.modal reaches the dialog's own listeners, then the document's.
  function closeDialog() {
    if (!dom.dialog || dom.dialog.replaced) return;
    dom.dialog = null;
    const own = ownDialogListeners;
    ownDialogListeners = [];
    own.forEach((listener) => listener());
    (dialogListeners["hidden.bs.modal"] || []).forEach((listener) => listener());
  }

  const context = createContext({
    console,
    URL,
    window: {},
    document,
    $,
    fetch,
    getCookie: () => "csrf-token",
    setInterval(callback, intervalMs) {
      const id = nextTimerId++;
      timers.set(id, { callback, intervalMs });
      return id;
    },
    clearInterval(id) {
      timers.delete(id);
    },
  });

  // The page as the browser runs it: the head script, the main view's script,
  // the partial (markup and script) and the script at the bottom.
  runInContext(pageScripts[0], context);
  runInContext(pageScripts[1], context);
  load(renderPartial(server));
  runInContext(pageScripts[2], context);

  return {
    log,
    server,
    context,
    dom,
    dialogListenerCount: (event) => (dialogListeners[event] || []).length,
    isModalOpen: () => runInContext("isModalOpen", context),
    intervals: () => Array.from(timers.values()).map((timer) => timer.intervalMs),
    async tick() {
      for (const timer of Array.from(timers.values())) timer.callback();
      await settle();
    },
    async respond() {
      assert.ok(held.length > 0, "no refresh on its way");
      held.shift()();
      await settle();
    },
    openDialog() {
      dom.dialog = { replaced: false };
      (dialogListeners["show.bs.modal"] || []).forEach((listener) => listener());
    },
    async closeDialog() {
      closeDialog();
      await settle();
    },
    // As a click on a tab does.
    selectTab(href) {
      for (const link of dom.links) {
        const on = link.attrs.href === href;
        link.classes[on ? "add" : "delete"]("active");
        link.attrs["aria-selected"] = String(on);
      }
      for (const pane of dom.panes) {
        const on = `#${pane.id}` === href;
        pane.classes[on ? "add" : "delete"]("active");
        pane.classes[on ? "add" : "delete"]("show");
      }
    },
    shownTab() {
      return {
        links: dom.links.filter((l) => l.classes.has("active")).map((l) => l.attrs.href),
        selected: dom.links
          .filter((l) => l.attrs["aria-selected"] === "true")
          .map((l) => l.attrs.href),
        panes: dom.panes
          .filter((p) => p.classes.has("active") && p.classes.has("show"))
          .map((p) => p.id),
        anyOtherPaneShown: dom.panes.some(
          (p) =>
            (p.classes.has("active") || p.classes.has("show")) &&
            !(p.classes.has("active") && p.classes.has("show"))
        ),
      };
    },
    async setBrowserTabHidden(hidden) {
      document.hidden = hidden;
      (documentListeners.visibilitychange || []).forEach((listener) => listener());
      await settle();
    },
  };
}

test("page: a dialog opened while the cards are loading stays open; they follow once it closes", async () => {
  const page = openFullPage({ executions: [], workbenches: 1, holdRefreshes: true });

  await page.tick();
  assert.deepEqual(page.log.refreshes, [null]);

  page.openDialog();
  await page.respond();
  // The cards that arrived are not swapped in under the open dialog.
  assert.deepEqual(page.log.swaps, []);

  await page.closeDialog();
  assert.equal(page.isModalOpen(), false);
  // Closing the dialog fetches the cards again rather than putting back the
  // ones held from before it was opened.
  assert.deepEqual(page.log.refreshes, [null, null]);
  await page.respond();
  assert.deepEqual(page.log.swaps, [{ dialogOpen: false }]);

  // Polling carries on.
  assert.deepEqual(page.intervals(), [30000]);
  await page.tick();
  assert.deepEqual(page.log.refreshes, [null, null, null]);
});

test("page: a workflow outcome held for a dialog waits for a second dialog too", async () => {
  const page = openFullPage({ executions: ["execution-1"], workbenches: 0 });
  // The first round's poll is on its way when the workflow finishes and a
  // dialog is opened: the outcome is held until the dialog closes.
  page.server.finished.add("execution-1");
  page.openDialog();
  await settle();
  assert.deepEqual(page.log.polled, ["execution-1"]);
  assert.deepEqual(page.log.refreshes, []);

  page.server.holdRefreshes = true;
  await page.closeDialog();
  assert.deepEqual(page.log.refreshes, ["execution-1"]);

  // Another dialog is opened before the cards with the outcome arrive.
  page.openDialog();
  await page.respond();
  assert.deepEqual(page.log.swaps, []);

  // Once it closes, the outcome is fetched and shown.
  await page.closeDialog();
  assert.deepEqual(page.log.refreshes, ["execution-1", "execution-1"]);
  await page.respond();
  assert.deepEqual(page.log.swaps, [{ dialogOpen: false }]);
  assert.equal(page.isModalOpen(), false);
});

test("page: the tab the person is on survives a refresh", async () => {
  for (const href of ["#bucket_sharing", "#billing_accounts", "#environments"]) {
    const page = openFullPage({ executions: [], workbenches: 1 });
    page.selectTab(href);

    await page.tick();
    await page.tick();

    assert.equal(page.log.swaps.length, 2);
    assert.deepEqual(page.shownTab(), {
      links: [href],
      selected: [href],
      panes: [href.slice(1)],
      anyOtherPaneShown: false,
    });
  }
});

test("page: the card swap after an action keeps the tab too", async () => {
  const page = openFullPage({ executions: [], workbenches: 0 });
  page.selectTab("#bucket_sharing");
  page.openDialog();

  // The page declares it with const, so it is reached by name.
  runInContext('sendRequest("{}", "DELETE", "/action", "delete_bucket")', page.context);
  await settle();

  assert.deepEqual(page.log.swaps, [{ dialogOpen: false }]);
  assert.deepEqual(page.shownTab().links, ["#bucket_sharing"]);
  assert.equal(page.isModalOpen(), false);
});

test("page: focus on a tab is put back after a refresh", async () => {
  const page = openFullPage({ executions: [], workbenches: 1 });
  page.selectTab("#billing_accounts");
  const link = page.dom.links.find((l) => l.id === "billing-accounts-tab");
  link.focus();

  await page.tick();

  assert.equal(page.log.swaps.length, 1);
  assert.notEqual(page.dom.activeElement, link);
  assert.equal(page.dom.activeElement.id, "billing-accounts-tab");
});

test("page: one refresh at a time", async () => {
  const page = openFullPage({ executions: [], workbenches: 1, holdRefreshes: true });

  await page.tick();
  // The partial is slow: the next round comes while it is still on its way.
  await page.tick();
  assert.deepEqual(page.log.refreshes, [null]);

  await page.respond();
  assert.equal(page.log.swaps.length, 1);
  // The refresh that landed covered the round that was skipped.
  assert.deepEqual(page.log.refreshes, [null]);
});

test("page: workflows finishing together refresh one at a time, keeping an outcome", async () => {
  const page = openFullPage({ executions: ["execution-1", "execution-2"], workbenches: 0 });
  await settle();

  page.server.holdRefreshes = true;
  page.server.finished.add("execution-1");
  page.server.finished.add("execution-2");
  await page.tick();
  assert.deepEqual(page.log.refreshes, ["execution-1"]);

  await page.respond();
  // The second outcome follows the first refresh rather than racing it.
  assert.deepEqual(page.log.refreshes, ["execution-1", "execution-2"]);
  await page.respond();
  assert.equal(page.log.swaps.length, 2);
  assert.deepEqual(page.intervals(), []);
});

test("page: a re-render does not poll the workflows the round has just polled", async () => {
  const page = openFullPage({ executions: ["execution-1"], workbenches: 0 });
  await settle();
  assert.deepEqual(page.log.polled, ["execution-1"]);

  await page.tick();
  await page.tick();
  // One poll per round, and none from the re-rendered cards.
  assert.deepEqual(page.log.polled, ["execution-1", "execution-1", "execution-1"]);
  assert.equal(page.log.swaps.length, 2);
});

test("page: re-rendering the cards does not bind the dialog listeners again", async () => {
  const page = openFullPage({ executions: [], workbenches: 1 });

  for (let i = 0; i < 3; i++) await page.tick();

  assert.equal(page.log.swaps.length, 3);
  assert.equal(page.dialogListenerCount("show.bs.modal"), 1);
  assert.equal(page.dialogListenerCount("hidden.bs.modal"), 1);
});

test("page: polling pauses in a hidden browser tab and catches up when it is shown", async () => {
  const page = openFullPage({ executions: ["execution-1"], workbenches: 1 });
  await settle();
  assert.deepEqual(page.log.polled, ["execution-1"]);

  await page.setBrowserTabHidden(true);
  for (let i = 0; i < 3; i++) await page.tick();
  assert.deepEqual(page.log.polled, ["execution-1"]);
  assert.deepEqual(page.log.refreshes, []);

  // Shown again: one round straight away, then the interval as before.
  await page.setBrowserTabHidden(false);
  assert.deepEqual(page.log.polled, ["execution-1", "execution-1"]);
  assert.deepEqual(page.log.refreshes, [null]);
  assert.deepEqual(page.intervals(), [30000]);
});

test("page: nothing in progress, the browser tab shown again does nothing", async () => {
  const page = openFullPage({ executions: [], workbenches: 0 });

  await page.setBrowserTabHidden(true);
  await page.setBrowserTabHidden(false);

  assert.deepEqual(page.log.polled, []);
  assert.deepEqual(page.log.refreshes, []);
});
