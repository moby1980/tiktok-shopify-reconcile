"""Cambio di riferimento BCE (Banca Centrale Europea).

Convenzione BCE: unità di valuta estera per 1 EUR. Si prende l'ultimo cambio
pubblicato alla data richiesta o, se festivo, nei giorni precedenti (max 10).
"""
import csv
import datetime as dt
import io
import urllib.request

ECB_URL = ("https://data-api.ecb.europa.eu/service/data/EXR/D.{cur}.EUR.SP00.A"
           "?startPeriod={start}&endPeriod={end}&format=csvdata")


def cambio_bce(valuta: str, data: dt.date, timeout: int = 10) -> tuple[str, str]:
    """Ritorna (cambio, data_cambio) come stringhe. Solleva ValueError se non trovato."""
    valuta = valuta.strip().upper()
    if valuta == "EUR":
        return "1", data.isoformat()
    if len(valuta) != 3 or not valuta.isalpha():
        raise ValueError("Codice valuta non valido.")
    url = ECB_URL.format(cur=valuta, start=(data - dt.timedelta(days=10)).isoformat(),
                         end=data.isoformat())
    req = urllib.request.Request(url, headers={"User-Agent": "td17-generator"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8")
    rows = [r for r in csv.DictReader(io.StringIO(text)) if r.get("OBS_VALUE")]
    if not rows:
        raise ValueError(f"Nessun cambio BCE per {valuta} fino al {data.isoformat()}.")
    last = max(rows, key=lambda r: r["TIME_PERIOD"])
    return last["OBS_VALUE"], last["TIME_PERIOD"]
