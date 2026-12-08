// Download requests page: follows each request that is being checked and
// copied for review, and reloads the page when one of them changes state, so
// the page (which reads the requests from the workbench API) shows it.
(function () {
  "use strict";
  document.addEventListener("DOMContentLoaded", () => {
    let reloading = false;
    document.querySelectorAll("[data-export-status-url]").forEach((row) => {
      window.followExportRequest(row.getAttribute("data-export-status-url"), {
        onStop: (why) => {
          if ((why === "done" || why === "gone") && !reloading) {
            reloading = true;
            window.location.reload();
          }
        },
      });
    });
  });
})();
