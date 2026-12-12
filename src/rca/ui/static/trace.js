// The live step trace: Server-Sent Events from /incidents/{id}/events, one <li> per step.
// Text goes in with textContent (never innerHTML), so nothing from a log line can run.
(function () {
  const list = document.getElementById("trace");
  const status = document.getElementById("trace-status");
  if (!list) return;
  const incident = list.dataset.incident;
  let lastSeq = 0;
  let source = null;

  function describe(ev) {
    switch (ev.type) {
      case "started": return "investigation started (" + ev.model + ")";
      case "text": return ev.text;
      case "tool_call": return ev.tool + " " + JSON.stringify(ev.input);
      case "evidence": return ev.evidence_id + " ← " + ev.tool + (ev.is_error ? " (error)" : "") + ", " + ev.chars + " chars";
      case "report": return "writing the report";
      case "budget_exceeded": return "budget reached: " + ev.budget;
      case "finished": return "finished: " + ev.status + (ev.stop_reason ? " (" + ev.stop_reason + ")" : "") +
        (ev.error ? ": " + ev.error : "") + (ev.cost_usd !== undefined ? " · $" + ev.cost_usd.toFixed(4) : "");
      default: return JSON.stringify(ev);
    }
  }

  function add(ev) {
    if (ev.seq <= lastSeq) return;
    lastSeq = ev.seq;
    const li = document.createElement("li");
    li.className = "step " + ev.type;
    const time = document.createElement("span");
    time.className = "muted";
    time.textContent = (ev.time || "").slice(11, 19) + " ";
    const kind = document.createElement("b");
    kind.textContent = ev.type + " ";
    const body = document.createElement("span");
    body.textContent = describe(ev);
    li.append(time, kind, body);
    list.appendChild(li);
    li.scrollIntoView({block: "nearest"});
    if (["started", "evidence", "report", "finished"].includes(ev.type) && window.htmx) {
      htmx.trigger("#run", "refresh");
    }
  }

  function connect() {
    if (source) source.close();
    source = new EventSource("/incidents/" + incident + "/events?after=" + lastSeq);
    source.onopen = () => { status.textContent = "live"; };
    source.onerror = () => { status.textContent = "live trace unavailable (retrying)"; };
    ["started", "text", "tool_call", "evidence", "report", "budget_exceeded", "finished"].forEach((type) => {
      source.addEventListener(type, (e) => {
        add(JSON.parse(e.data));
        if (type === "finished") {
          source.close();
          status.textContent = "finished";
        }
      });
    });
  }

  connect();
  // A new run (the Investigate button) starts a new stream from where this one stopped.
  document.body.addEventListener("htmx:afterRequest", (e) => {
    if (e.detail.pathInfo && /\/investigate$/.test(e.detail.pathInfo.requestPath)) connect();
  });
})();
