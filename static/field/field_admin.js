/* Field Reports admin: the gear dropdowns' "Add new..." box, and photo
   uploads sent one file per request with progress. */
(function () {
  "use strict";

  document.querySelectorAll(".field-gear").forEach(function (box) {
    var sel = box.querySelector("select");
    var input = box.querySelector(".field-gear-new");
    if (!sel || !input) return;
    function sync() {
      var adding = sel.value === "__new__";
      input.hidden = !adding;
      input.required = adding;
      if (adding) input.focus();
      else input.value = "";
    }
    input.hidden = sel.value !== "__new__";
    sel.addEventListener("change", sync);
  });

  var form = document.getElementById("field-photo-form");
  var fileInput = document.getElementById("field-photo-input");
  var status = document.getElementById("field-photo-status");
  if (!form || !fileInput || !window.fetch || !window.FormData) return;

  form.addEventListener("submit", function (ev) {
    var files = Array.prototype.slice.call(fileInput.files || []);
    if (!files.length) return;
    ev.preventDefault();
    var token = form.querySelector("input[name=csrf_token]");
    var button = form.querySelector("button[type=submit]");
    button.disabled = true;
    var done = 0, failed = [];
    function next(i) {
      if (i >= files.length) {
        status.textContent = done + " of " + files.length + " uploaded" +
          (failed.length ? ". Not saved: " + failed.join("; ") : ". Reloading…");
        if (!failed.length) window.location.href = window.location.pathname + "#photos";
        else { button.disabled = false; if (done) setTimeout(function () { window.location.reload(); }, 4000); }
        return;
      }
      status.textContent = "Uploading " + (i + 1) + " of " + files.length + " (" + files[i].name + ")…";
      var fd = new FormData();
      fd.append("photos", files[i], files[i].name);
      if (token) fd.append("csrf_token", token.value);
      fetch(form.action, { method: "POST", body: fd, credentials: "same-origin",
                           headers: { "Accept": "application/json" } })
        .then(function (r) {
          return r.json().catch(function () { return { ok: false, errors: ["HTTP " + r.status] }; });
        })
        .then(function (j) {
          if (j && j.saved) done += j.saved;
          if (!j || !j.saved) failed.push(files[i].name + ((j && j.errors && j.errors.length) ? " (" + j.errors[0] + ")" : ""));
        })
        .catch(function () { failed.push(files[i].name + " (network)"); })
        .then(function () { next(i + 1); });
    }
    next(0);
  });
})();
