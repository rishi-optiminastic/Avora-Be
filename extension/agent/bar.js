// The "Avora is working" bar.
//
// Injected into the agent's tabs while a run is live. It exists so the
// employee is never in any doubt that something is acting in their browser,
// and so stopping it is always one click away from wherever they are looking.
//
// Deliberately not dismissable. A bar you can hide is a bar that is hidden
// the one time it mattered.

(function () {
  if (window.__avoraAgentBar) return;
  window.__avoraAgentBar = true;

  const bar = document.createElement("div");
  bar.setAttribute("role", "status");
  bar.style.cssText = [
    "position:fixed", "top:0", "left:0", "right:0", "z-index:2147483647",
    "display:flex", "align-items:center", "gap:10px",
    "padding:8px 14px", "background:#1a1530", "color:#fff",
    "font:500 13px/1.4 system-ui,sans-serif",
    "box-shadow:0 1px 8px rgba(0,0,0,.25)",
  ].join(";");

  const dot = document.createElement("span");
  dot.style.cssText =
    "width:8px;height:8px;border-radius:50%;background:#ffd84d;flex:none";

  const label = document.createElement("span");
  label.textContent = "Avora is working in this tab";
  label.style.flex = "1";

  const stop = document.createElement("button");
  stop.textContent = "Stop";
  stop.style.cssText = [
    "border:0", "border-radius:6px", "padding:5px 12px",
    "background:#fff", "color:#1a1530",
    "font:600 12px system-ui,sans-serif", "cursor:pointer",
  ].join(";");

  // Stop is local and immediate. It tells the extension to refuse everything
  // from now on and closes the group - it does NOT ask the server first,
  // because a stop that depends on the thing you are stopping is not a stop.
  stop.addEventListener("click", () => {
    chrome.runtime.sendMessage({ type: "avora-stop" });
    label.textContent = "Stopped.";
    stop.remove();
  });

  bar.append(dot, label, stop);
  document.documentElement.append(bar);

  // Push the page down so the bar never covers what it is acting on.
  document.documentElement.style.scrollPaddingTop = "40px";
  if (getComputedStyle(document.body).paddingTop === "0px") {
    document.body.style.paddingTop = "40px";
  }
})();
