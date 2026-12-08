// Follows a model export request while it is being checked and copied for
// review: asks the portal for its state now and then, waiting longer each
// time (10 seconds, growing to a minute), and stops when the request is no
// longer being checked, when the portal says it is gone, after repeated
// failures, or after half an hour. Each ask is a short request; nothing is
// held open. The download requests page shows the same state after a reload.
(function (global) {
  "use strict";

  const FIRST_DELAY_MS = 10000;
  const MAX_DELAY_MS = 60000;
  const GROWTH = 1.5;
  const GIVE_UP_MS = 30 * 60 * 1000;
  const MAX_FAILURES = 5;

  function nextDelay(delay) {
    return Math.min(MAX_DELAY_MS, Math.round(delay * GROWTH));
  }

  // statusUrl: a path on this site, as the portal gave it.
  // handlers.onUpdate(data): each state read; handlers.onStop(why, data):
  // why is "done", "gone", "failed", "gave_up" or "stopped".
  function followExportRequest(statusUrl, handlers) {
    if (
      typeof statusUrl !== "string" ||
      !statusUrl.startsWith("/") ||
      statusUrl.startsWith("//")
    ) {
      return null;
    }
    const started = Date.now();
    let delay = FIRST_DELAY_MS;
    let failures = 0;
    let stopped = false;
    let timer = null;

    function stop(why, data) {
      if (stopped) {
        return;
      }
      stopped = true;
      if (timer) {
        clearTimeout(timer);
      }
      if (handlers.onStop) {
        handlers.onStop(why, data || {});
      }
    }

    function failed(data) {
      failures += 1;
      if (failures >= MAX_FAILURES) {
        stop("failed", data);
        return;
      }
      schedule();
    }

    function schedule() {
      if (stopped) {
        return;
      }
      if (Date.now() - started + delay > GIVE_UP_MS) {
        stop("gave_up");
        return;
      }
      timer = setTimeout(ask, delay);
      delay = nextDelay(delay);
    }

    function ask() {
      fetch(statusUrl, {
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      })
        .then((response) =>
          response
            .json()
            .catch(() => ({}))
            .then((data) => ({ status: response.status, data: data || {} }))
        )
        .then(({ status, data }) => {
          if (stopped) {
            return;
          }
          if (status === 200 && typeof data.state === "string") {
            failures = 0;
            if (handlers.onUpdate) {
              handlers.onUpdate(data);
            }
            if (data.done === true) {
              stop("done", data);
              return;
            }
            schedule();
          } else if (data.done === true) {
            stop("gone", data);
          } else {
            failed(data);
          }
        })
        .catch(() => failed());
    }

    schedule();
    return { stop: () => stop("stopped") };
  }

  global.followExportRequest = followExportRequest;
})(window);
