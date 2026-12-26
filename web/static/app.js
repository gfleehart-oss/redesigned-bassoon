// Read PDF is a button, not the form's submit. Enter still builds pallets or updates lines.
document.querySelectorAll("[data-read]").forEach(function (button) {
  button.addEventListener("click", function () {
    var form = button.closest("form");
    var action = button.getAttribute("data-pdf-action");
    if (!form || !action) return;
    form.action = action;
    startBusy(form, button, "Reading the PDF...", "");
    form.submit();
  });
});

// A dropped order PDF uses the Read PDF button, which fills the form and does not save it.
document.querySelectorAll("[data-drop]").forEach(function (zone) {
  var input = zone.querySelector("input[type=file]");
  var button = zone.querySelector("[data-read]");
  zone.addEventListener("dragover", function (event) {
    event.preventDefault();
    zone.classList.add("over");
  });
  zone.addEventListener("dragleave", function () {
    zone.classList.remove("over");
  });
  zone.addEventListener("drop", function (event) {
    event.preventDefault();
    zone.classList.remove("over");
    var files = event.dataTransfer && event.dataTransfer.files;
    if (!files || !files.length || !input || !button) return;
    input.files = files;
    button.click();
  });
});

// On a phone the navigation sits behind a Menu button.
document.querySelectorAll("[data-menu]").forEach(function (button) {
  document.body.classList.add("has-menu");
  button.addEventListener("click", function () {
    var open = document.body.classList.toggle("menu-open");
    button.setAttribute("aria-expanded", open ? "true" : "false");
  });
});

// A link or an error that points inside a closed section opens it.
function openTarget() {
  var target = location.hash && document.getElementById(location.hash.slice(1));
  if (!target) return;
  var parent = target.closest("details");
  if (parent) parent.open = true;
}
window.addEventListener("hashchange", openTarget);
if (document.querySelector(".flashes .error")) {
  openTarget();
  var hit = location.hash && document.getElementById(location.hash.slice(1));
  var inner = hit && hit.querySelector(":scope > details");
  if (inner) inner.open = true;
}

// While the server works: a moving bar, what is happening, and how long it has been.
// Also stops a second click from sending the same thing twice.
var busy = null;

function startBusy(form, button, message, note) {
  var box = document.createElement("div");
  box.className = "busy";
  box.setAttribute("role", "status");
  box.innerHTML = '<div class="busy-bar"><span></span></div>' +
    '<div class="busy-card"><strong></strong><p></p><small aria-hidden="true"></small></div>';
  box.querySelector("strong").textContent = message;
  box.querySelector("p").textContent = note;
  var clock = box.querySelector("small");
  var started = Date.now();
  function tick() {
    var seconds = Math.floor((Date.now() - started) / 1000);
    clock.textContent = seconds + (seconds === 1 ? " second" : " seconds");
    if (seconds >= 90) clock.textContent += ". Taking longer than usual. Reload the page to check before trying again.";
  }
  tick();
  // Quick saves finish before the card would appear, so it does not flash.
  var show = setTimeout(function () { document.body.appendChild(box); }, form.hasAttribute("data-busy") ? 0 : 500);
  busy = { box: box, show: show, timer: setInterval(tick, 1000), button: button };
  // Disabled after the form is sent, so a named button still sends its value.
  setTimeout(function () { if (busy && button) button.disabled = true; }, 0);
}

function stopBusy() {
  if (!busy) return;
  clearTimeout(busy.show);
  clearInterval(busy.timer);
  busy.box.remove();
  if (busy.button) busy.button.disabled = false;
  busy = null;
}

document.addEventListener("submit", function (event) {
  var form = event.target;
  if (event.defaultPrevented || (form.getAttribute("method") || "").toLowerCase() !== "post") return;
  if (busy) { event.preventDefault(); return; }
  startBusy(form, event.submitter, form.getAttribute("data-busy") || "Working...",
    form.getAttribute("data-busy-note") || "");
});

// Coming back with the Back button restores the old page; clear the card.
window.addEventListener("pageshow", function (event) {
  if (event.persisted) stopBusy();
});
