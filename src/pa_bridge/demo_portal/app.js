// Front-end of the demo portal. Minified-looking on purpose: real portals ship
// bundles, and the signature below is the part a reverse engineer has to find.
(function () {
  var C = window.__PF__;
  function h(b) { return Array.from(new Uint8Array(b)).map(function (x) { return x.toString(16).padStart(2, "0"); }).join(""); }
  async function s(p, t) {
    var d = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(C.k + "|" + p + "|" + t));
    return h(d).slice(0, 16);
  }
  async function tk() {
    var r = await fetch(C.api + "/session/token", { method: "POST", credentials: "same-origin" });
    if (!r.ok) throw new Error("token " + r.status);
    return (await r.json()).token;
  }
  var T = null;
  async function pg(n, tries) {
    var p = C.api + "/dichiarazioni?page=" + n, ts = String(Date.now());
    var r = await fetch(p, { credentials: "same-origin", headers: { "X-PF-Token": T, "X-PF-Ts": ts, "X-PF-Sig": await s(p, ts) } });
    if ((r.status === 503 || r.status === 429) && tries < 5) {
      await new Promise(function (ok) { setTimeout(ok, 300 * (tries + 1)); });
      return pg(n, tries + 1);
    }
    if (r.status === 401 && tries < 2) {
      var e = await r.clone().json().catch(function () { return {}; });
      if (e.error === "token") { T = await tk(); return pg(n, tries + 1); }
      if (e.error === "no_session") throw new Error("Sessione scaduta");
    }
    if (!r.ok) throw new Error("page " + n + ": " + r.status);
    return r.json();
  }
  var F = C.v === "v3"
    ? ["anno", "modello", "tipo", "redditoComplessivo", "imposta_netta", "data_presentazione", "protocollo"]
    : ["anno", "modello", "tipo", "reddito_complessivo", "imposta_netta", "data_presentazione", "protocollo"];
  async function go() {
    var st = document.getElementById("status"), tb = document.querySelector("#dichiarazioni tbody");
    try {
      T = await tk();
      var n = 1, total = 0;
      while (n) {
        var j = await pg(n, 0);
        total = j.total;
        j.items.forEach(function (it) {
          var tr = document.createElement("tr");
          tr.setAttribute("data-row", "");
          F.forEach(function (f) {
            var td = document.createElement("td");
            td.setAttribute("data-field", f);
            var v = it[f];
            td.textContent = v === null ? "\u2014" : typeof v === "number" && f !== "anno" ? v.toLocaleString("it-IT", { minimumFractionDigits: 2 }) : v;
            tr.appendChild(td);
          });
          tb.appendChild(tr);
        });
        n = j.next;
      }
      st.textContent = total + " dichiarazioni";
      st.setAttribute("data-total", String(total));
      st.setAttribute("data-state", "done");
    } catch (e) {
      st.textContent = "Errore: " + e.message;
      st.setAttribute("data-state", "error");
    }
  }
  go();
})();
