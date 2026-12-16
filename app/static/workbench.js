// 掃描工作台與退回核對: post the page's forms with HTMX and swap only what changed.
// Without this script every form still posts and reloads the page.
// A form marked data-swap="status" (a used count) updates only the status, so other inputs keep what
// is being typed. data-wait (送出) holds back while requests are still going, and while a count or a
// quantity on screen is not the saved one.
(function () {
  "use strict";
  var bench = document.getElementById("workbench");
  if (!bench || !window.htmx) return;

  var queue = Promise.resolve(); // one request at a time, in the order the gun fired
  var audio = null;
  var pending = 0;
  var refused = false; // a request was turned down since 送出 was last pressed

  function scanBox() {
    return bench.querySelector("#scan-form input[name=raw]");
  }

  function beep(ok) {
    var Context = window.AudioContext || window.webkitAudioContext;
    if (!Context) return;
    audio = audio || new Context();
    var tones = ok ? [[880, 0]] : [[220, 0], [180, 0.2]];
    tones.forEach(function (tone) {
      var osc = audio.createOscillator();
      var gain = audio.createGain();
      osc.frequency.value = tone[0];
      gain.gain.value = 0.15;
      osc.connect(gain).connect(audio.destination);
      osc.start(audio.currentTime + tone[1]);
      osc.stop(audio.currentTime + tone[1] + 0.12);
    });
  }

  function warn(text) {
    var p = document.createElement("p");
    p.className = "error";
    p.textContent = text;
    document.getElementById("side-status").prepend(p);
    beep(false);
  }

  function fail() {
    refused = true;
    warn("沒有存到，請檢查網路後再試一次");
  }

  function send(url, values, statusOnly, saved) {
    var options = statusOnly
      ? { swap: "none settle:0ms", values: values } // the status arrives out of band
      : { target: "#lists", select: "#lists", swap: "outerHTML settle:0ms", values: values };
    pending += 1;
    bench.classList.add("busy");
    queue = queue
      .then(function () {
        return htmx.ajax("POST", url, options).then(function () {
          if (document.getElementById("side-status").getAttribute("data-result") === "error") refused = true;
          if (saved) saved();
        });
      })
      .catch(fail)
      .then(function () {
        pending -= 1;
        if (!pending) bench.classList.remove("busy");
      });
  }

  function unsaved() {
    return Array.prototype.filter.call(bench.querySelectorAll('form[data-swap="status"] input'), function (input) {
      return input.value !== input.defaultValue;
    });
  }

  function editedQuantities() {
    return Array.prototype.filter.call(bench.querySelectorAll("input[name=qty]"), function (input) {
      return input.value !== input.defaultValue;
    });
  }

  function holdBack(inputs, text) {
    inputs.forEach(function (input) {
      input.classList.add("unsaved");
    });
    warn(text);
  }

  bench.addEventListener("change", function (event) {
    var form = event.target.closest('form[data-swap="status"]');
    if (form && event.target.value !== event.target.defaultValue) form.requestSubmit();
  });

  bench.addEventListener("submit", function (event) {
    var form = event.target;
    if (form.hasAttribute("data-wait")) {
      var counts = unsaved();
      var quantities = editedQuantities();
      if (!pending && !counts.length && !quantities.length) return;
      event.preventDefault();
      if (quantities.length) return holdBack(quantities, "還沒送出：紅框的數量改了還沒存，請按「改數量」");
      refused = false;
      counts.forEach(function (input) {
        input.form.requestSubmit();
      });
      queue.then(function () {
        var left = unsaved();
        if (left.length) return holdBack(left, "還沒送出：紅框的件數沒有存成功，請改正");
        // The status column may have been swapped meanwhile, so take the form that is on the page now.
        if (!refused) bench.querySelector("form[data-wait]").submit();
      });
      return;
    }
    if (event.defaultPrevented || form.method !== "post" || form.enctype === "multipart/form-data" || form.hasAttribute("data-full")) return;
    event.preventDefault();
    var values = Object.fromEntries(new FormData(form));
    if (form.id === "scan-form") {
      // Free the box for the next label at once; this label travels with its own values.
      form.elements.raw.value = "";
      if (form.elements.source_tray) form.elements.source_tray.value = "";
      form.elements.raw.focus();
    }
    var statusOnly = form.dataset.swap === "status";
    send(form.getAttribute("action"), values, statusOnly, function () {
      if (!statusOnly) return;
      // A refused count stays in its box, marked: what shows is never silently different from what is saved.
      var refused = document.getElementById("side-status").getAttribute("data-result") === "error";
      if (!refused) form.elements.used.defaultValue = values.used;
      form.elements.used.classList.toggle("unsaved", refused);
    });
  });

  document.body.addEventListener("htmx:beforeSwap", function (event) {
    var xhr = event.detail.xhr;
    if (event.detail.serverResponse.indexOf('id="lists"') === -1) {
      // Signed out, or the document is gone: show whatever the server answered with as a page.
      event.detail.shouldSwap = false;
      window.location.assign(xhr.status >= 500 ? window.location.href : xhr.responseURL);
      return;
    }
    if (xhr.status === 400 || xhr.status === 409) {
      event.detail.shouldSwap = true; // a refusal is a page too: show why
      event.detail.isError = false;
    }
  });

  var handled = null; // the last request dealt with: one swap settles several elements

  document.body.addEventListener("htmx:afterSettle", function (event) {
    if (event.detail.xhr === handled) return;
    handled = event.detail.xhr;
    var status = document.getElementById("side-status");
    var result = status.getAttribute("data-result");
    var form = document.getElementById("scan-form");
    if (result === "error" && form && form.elements.source_tray && status.dataset.sourceTray) {
      form.elements.source_tray.value = status.dataset.sourceTray;
    }
    if (result) beep(result === "ok");
    var box = scanBox();
    if (box && (!document.activeElement || document.activeElement === document.body)) box.focus();
    bench.dataset.swaps = String(Number(bench.dataset.swaps || 0) + 1);
  });
})();
