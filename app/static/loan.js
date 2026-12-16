// 借出工作台: post the page's forms with HTMX and swap only the lists and the status column.
// Without this script every form still posts and reloads the page.
(function () {
  "use strict";
  var bench = document.getElementById("workbench");
  if (!bench || !window.htmx) return;

  var queue = Promise.resolve(); // one request at a time, in the order the gun fired
  var audio = null;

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

  function fail() {
    var status = document.getElementById("side-status");
    var p = document.createElement("p");
    p.className = "error";
    p.textContent = "沒有送出，請檢查網路後重掃一次";
    status.prepend(p);
    beep(false);
  }

  function send(url, values) {
    bench.classList.add("busy");
    queue = queue
      .then(function () {
        return htmx.ajax("POST", url, { target: "#lists", select: "#lists", swap: "outerHTML settle:0ms", values: values });
      })
      .catch(fail)
      .then(function () {
        bench.classList.remove("busy");
      });
  }

  bench.addEventListener("submit", function (event) {
    var form = event.target;
    if (event.defaultPrevented || form.method !== "post" || form.enctype === "multipart/form-data" || form.hasAttribute("data-full")) return;
    event.preventDefault();
    var values = Object.fromEntries(new FormData(form));
    if (form.id === "scan-form") {
      // Free the box for the next label at once; this label travels with its own values.
      form.elements.raw.value = "";
      if (form.elements.source_tray) form.elements.source_tray.value = "";
      form.elements.raw.focus();
    }
    send(form.getAttribute("action"), values);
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
