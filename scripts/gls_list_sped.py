"""Interroga ListSped* su GLS MU162 (debug visibilità Web Labeling)."""
from __future__ import annotations

import re

from tiktok_shopify_reconcile.gls_labelservice import (
    GlsLabelServiceConfig,
    _extract_result_xml,
    _soap_call_params,
    gls_labelservice_config_from_env,
)
from tiktok_shopify_reconcile.shopify_api import load_env_file

TRACK = "660450686"


def _call(cfg: GlsLabelServiceConfig, method: str, params: dict[str, str]) -> str:
    soap = _soap_call_params(cfg, method=method, params=params)
    tag = f"{method}Result"
    try:
        return _extract_result_xml(soap, tag)
    except RuntimeError:
        return soap[:2000]


def main() -> None:
    load_env_file()
    cfg = gls_labelservice_config_from_env()
    base = {
        "SedeGls": cfg.sede,
        "CodiceClienteGls": cfg.codice_cliente,
        "PasswordClienteGls": cfg.password,
    }
    print("cliente", cfg.codice_cliente, "sede", cfg.sede, "contratto", cfg.codice_contratto)

    print("\n=== ListSped ===")
    r = _call(cfg, "ListSped", base)
    print("len", len(r), "has track", TRACK in r)
    if TRACK in r:
        i = r.find(TRACK)
        print(r[max(0, i - 200) : i + 200])

    for stato in ("A", "C", "0", "1", "APERTO", "CHIUSO", "IN ATTESA DI CHIUSURA"):
        print(f"\n=== ListSpedByStato Stato={stato!r} ===")
        r = _call(cfg, "ListSpedByStato", {**base, "Stato": stato})
        print("len", len(r), "has track", TRACK in r)
        if len(r) < 1500:
            print(r)
        elif TRACK in r:
            i = r.find(TRACK)
            print(r[max(0, i - 300) : i + 300])

    print("\n=== ListSpedPeriod 2026-06-01 .. 2026-06-05 ===")
    r = _call(
        cfg,
        "ListSpedPeriod",
        {**base, "DataInizio": "2026-06-01", "DataFine": "2026-06-05"},
    )
    print("len", len(r), "has track", TRACK in r)
    nums = re.findall(r"\d{9,12}", r)
    print("sample nums", nums[:15])


if __name__ == "__main__":
    main()
