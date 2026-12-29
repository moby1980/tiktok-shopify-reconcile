(function () {
  // Suggerimento area UE / extra-UE nella scheda fornitore
  const EU = "AT BE BG CY CZ DE DK EE ES FI FR GR HR HU IE LT LU LV MT NL PL PT RO SE SI SK".split(" ");
  const paese = document.getElementById("paese");
  const hint = document.getElementById("area-hint");
  if (paese && hint) {
    const upd = () => {
      const p = paese.value.trim().toUpperCase();
      if (p.length !== 2) { hint.textContent = ""; return; }
      if (p === "IT") hint.textContent = "Attenzione: questa sezione è per fornitori esteri.";
      else if (EU.includes(p)) hint.textContent = "UE → servizi TD17, merce spedita dall'UE TD18.";
      else if (p === "SM" || p === "VA") hint.textContent = "San Marino/Vaticano → servizi TD17, merce TD19.";
      else hint.textContent = "Extra-UE → servizi TD17; merce importata: bolletta doganale.";
    };
    paese.addEventListener("input", upd); upd();
  }

  // Righe fattura: aggiunta/rimozione e natura -> aliquota 0
  const tbody = document.querySelector("#righe tbody");
  const supplier = document.getElementById("supplier");
  function bindRow(tr) {
    const nat = tr.querySelector(".natura"), aliq = tr.querySelector(".aliq");
    const sync = () => { if (nat.value) { aliq.value = "0"; aliq.readOnly = true; } else { aliq.readOnly = false; if (aliq.value === "0") aliq.value = defaultAliq(); } };
    nat.addEventListener("change", sync); sync();
    tr.querySelector(".del").addEventListener("click", () => {
      if (tbody.rows.length > 1) tr.remove(); else tr.querySelectorAll("input").forEach(i => i.value = "");
    });
  }
  function defaultAliq() {
    const o = supplier && supplier.selectedOptions[0];
    const a = o ? o.dataset.aliquota : "22.00";
    return a && a !== "0" ? a : "22.00";
  }
  if (tbody) {
    [...tbody.rows].forEach(bindRow);
    document.getElementById("add-riga").addEventListener("click", () => {
      const tr = tbody.rows[0].cloneNode(true);
      tr.querySelectorAll("input").forEach(i => { i.value = ""; i.readOnly = false; });
      tr.querySelector("[name=r_qta]").value = "1";
      const o = supplier.selectedOptions[0];
      tr.querySelector(".natura").value = o ? o.dataset.natura : "";
      tr.querySelector(".aliq").value = defaultAliq();
      tbody.appendChild(tr); bindRow(tr);
    });
    // Tipo di acquisto: nature ammesse e avviso per la merce importata
    const tipo = document.getElementById("tipo");
    const nuova = !document.querySelector("input[name=id]");
    let tipoScelto = !nuova;
    const syncTipo = () => {
      const o = tipo.selectedOptions[0], ammesse = o.dataset.nature;
      const dogana = tipo.value !== "" && ammesse === undefined;
      document.getElementById("avviso-dogana").hidden = !dogana;
      document.getElementById("salva").disabled = dogana;
      tbody.querySelectorAll(".natura option").forEach(n => {
        n.disabled = ammesse !== undefined && n.value !== "" && !ammesse.split(" ").includes(n.value);
      });
    };
    const proponiTipo = () => {
      if (tipoScelto) return;
      tipo.value = supplier.selectedOptions[0].dataset.tipo || "";
      syncTipo();
    };
    tipo.addEventListener("change", () => { tipoScelto = true; syncTipo(); });
    supplier.addEventListener("change", proponiTipo);
    syncTipo();

    // Nuova fattura: applica il trattamento IVA predefinito del fornitore
    supplier.addEventListener("change", () => {
      const o = supplier.selectedOptions[0];
      [...tbody.rows].forEach(tr => {
        tr.querySelector(".natura").value = o.dataset.natura || "";
        tr.querySelector(".aliq").value = o.dataset.natura ? "0" : defaultAliq();
        tr.querySelector(".natura").dispatchEvent(new Event("change"));
      });
    });
    const imp = document.querySelector("input[name=imp]");
    const nf = document.getElementById("nuovo-fornitore");
    const toggleNf = () => {
      if (!nf) return;
      const on = supplier.value === "nuovo";
      nf.style.display = on ? "" : "none";
      nf.querySelector("[name=nf_denominazione]").required = on;
      nf.querySelector("[name=nf_paese]").required = on;
    };
    supplier.addEventListener("change", toggleNf); toggleNf();
    // Nuova fattura manuale: proponi il trattamento IVA del fornitore. Se importata, i valori
    // arrivano già dal server (anagrafica o suggerimento della lettura) e non vanno sovrascritti.
    if (!document.querySelector("input[name=id]") && !imp) supplier.dispatchEvent(new Event("change"));
  }

  // Cambio BCE
  const btn = document.getElementById("btn-cambio");
  if (btn) {
    btn.addEventListener("click", async () => {
      const f = document.getElementById("fattura-form");
      const valuta = document.getElementById("valuta").value.trim().toUpperCase();
      const data = f.data_operazione.value || f.data.value;
      const msg = document.getElementById("cambio-msg");
      if (!data) { msg.textContent = "Indicare prima la data."; return; }
      msg.textContent = "Recupero in corso…";
      try {
        const r = await fetch(`/td17/api/cambio?valuta=${encodeURIComponent(valuta)}&data=${data}`);
        const j = await r.json();
        if (!r.ok) throw new Error(j.errore || "errore");
        document.getElementById("cambio").value = j.cambio;
        document.getElementById("cambio_data").value = j.data;
        msg.textContent = `Cambio BCE ${valuta} del ${j.data}: ${j.cambio} per 1 EUR.`;
      } catch (e) { msg.textContent = "Cambio non disponibile: " + e.message + " — inserirlo a mano."; }
    });
  }
})();
