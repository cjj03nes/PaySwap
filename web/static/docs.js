"use strict";
function inline(s) {
  return esc(s).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" rel="noreferrer">$1</a>');
}
function md(text) {
  const lines = text.split("\n"); let out = [], i = 0;
  while (i < lines.length) {
    const l = lines[i];
    if (l.startsWith("```")) { const buf = []; i++; while (i < lines.length && !lines[i].startsWith("```")) buf.push(lines[i++]); i++; out.push("<pre><code>" + esc(buf.join("\n")) + "</code></pre>"); continue; }
    const h = l.match(/^(#{1,4})\s+(.*)/); if (h) { out.push("<h" + h[1].length + ">" + inline(h[2]) + "</h" + h[1].length + ">"); i++; continue; }
    if (l.trim().startsWith("|")) { const rows = []; while (i < lines.length && lines[i].trim().startsWith("|")) rows.push(lines[i++]);
      const cells = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      let html = "<table><thead><tr>" + cells(rows[0]).map((c) => "<th>" + inline(c) + "</th>").join("") + "</tr></thead><tbody>";
      for (const r of rows.slice(2)) html += "<tr>" + cells(r).map((c) => "<td>" + inline(c) + "</td>").join("") + "</tr>";
      out.push(html + "</tbody></table>"); continue; }
    if (/^\s*([-*]|\d+\.)\s+/.test(l)) { const items = []; while (i < lines.length && /^\s*([-*]|\d+\.)\s+/.test(lines[i])) items.push(lines[i++].replace(/^\s*([-*]|\d+\.)\s+/, ""));
      out.push("<ul class='list'>" + items.map((x) => "<li>" + inline(x) + "</li>").join("") + "</ul>"); continue; }
    if (!l.trim()) { i++; continue; }
    const para = []; while (i < lines.length && lines[i].trim() && !/^(#|```|\s*\||\s*[-*]\s)/.test(lines[i])) para.push(lines[i++]);
    if (!para.length) { para.push(lines[i++]); }
    out.push("<p>" + inline(para.join(" ")) + "</p>");
  }
  return out.join("\n");
}
async function loadDoc(name) {
  const el = document.getElementById("doc");
  try { const d = await api("/api/docs/" + name); el.innerHTML = '<p class="muted small">' + esc(d.file) + "</p>" + md(d.markdown); }
  catch (e) { el.innerHTML = '<p class="err-t">Could not load docs: ' + esc(friendly(e).title) + "</p>"; }
}
async function loadEndpoints() {
  const el = document.getElementById("endpoints");
  try { const d = await api("/api/endpoints");
    el.innerHTML = "<table><thead><tr><th>Method</th><th>Path</th><th>Scope</th></tr></thead><tbody>" + d.endpoints.map((e) => "<tr><td><code>" + esc(e.method) + "</code></td><td><code>" + esc(e.path) + "</code></td><td>" + esc(e.scope) + "</td></tr>").join("") + "</tbody></table><p class='small muted'>Run it: <code>" + esc(d.how_to_run) + "</code></p>";
  } catch (e) { el.textContent = "Could not load endpoints: " + e.message; }
}
async function loadZpl() {
  const el = document.getElementById("api-zpl-sum");
  if (!el) return;
  try { const z = await api("/api/zeropoint-luck"); const pct = (v) => (v === null || v === undefined) ? "n/a" : v + "%";
    const st = (z.security_state || [])[0];
    el.className = "kv small";
    el.innerHTML = "<div>API endpoints</div><div>" + esc(pct(z.summary.interface.average)) + " average · " + esc(z.summary.interface.count) + " scored</div>" +
      (st ? "<div>API security state</div><div>" + esc(pct(st.zeropointLuck)) + " (" + esc(st.passed) + "/" + esc(st.checked) + " checks)</div>" : "") +
      "<div>overall</div><div>" + esc(pct(z.summary.overall.average)) + " · " + esc(z.summary.overall.count) + " items</div><div>mode</div><div>" + esc(z.mode) + " (blocks: " + esc(String(z.blocks)) + ")</div>";
  } catch (e) { /* not logged in: the card keeps its hint */ }
}
document.querySelectorAll("[data-doc]").forEach((b) => b.addEventListener("click", () => loadDoc(b.dataset.doc)));
loadDoc("integration"); loadEndpoints(); loadZpl();
