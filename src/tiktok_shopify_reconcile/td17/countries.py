"""Paesi: classificazione UE / extra-UE per i fornitori esteri."""

# Stati membri UE (codici ISO 3166-1 alpha-2, come richiesto da IdPaese).
# Nota: la Grecia usa "GR" (ISO) anche se il prefisso VIES è "EL".
EU = {
    "AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES", "FI", "FR", "GR",
    "HR", "HU", "IE", "LT", "LU", "LV", "MT", "NL", "PL", "PT", "RO", "SE",
    "SI", "SK",
}

# San Marino e Città del Vaticano: per il TD17 la guida AdE (pag. 12) li tratta
# come l'extra-UE ai fini della data documento (data di effettuazione).
SPECIALI = {"SM", "VA"}

NOMI = {
    "AT": "Austria", "BE": "Belgio", "BG": "Bulgaria", "CY": "Cipro",
    "CZ": "Rep. Ceca", "DE": "Germania", "DK": "Danimarca", "EE": "Estonia",
    "ES": "Spagna", "FI": "Finlandia", "FR": "Francia", "GR": "Grecia",
    "HR": "Croazia", "HU": "Ungheria", "IE": "Irlanda", "LT": "Lituania",
    "LU": "Lussemburgo", "LV": "Lettonia", "MT": "Malta", "NL": "Paesi Bassi",
    "PL": "Polonia", "PT": "Portogallo", "RO": "Romania", "SE": "Svezia",
    "SI": "Slovenia", "SK": "Slovacchia",
    "SM": "San Marino", "VA": "Città del Vaticano",
    "US": "Stati Uniti", "GB": "Regno Unito", "CH": "Svizzera", "NO": "Norvegia",
    "CA": "Canada", "AU": "Australia", "SG": "Singapore", "IL": "Israele",
    "JP": "Giappone", "CN": "Cina", "HK": "Hong Kong", "IN": "India",
    "AE": "Emirati Arabi Uniti", "IS": "Islanda", "LI": "Liechtenstein",
    "NZ": "Nuova Zelanda", "KR": "Corea del Sud", "TW": "Taiwan",
    "BR": "Brasile", "MX": "Messico", "TR": "Turchia", "UA": "Ucraina",
    "RS": "Serbia", "AL": "Albania",
}


def area(paese: str) -> str:
    """Ritorna 'UE', 'SM-VA' oppure 'EXTRA-UE'."""
    p = (paese or "").strip().upper()
    if p in EU:
        return "UE"
    if p in SPECIALI:
        return "SM-VA"
    return "EXTRA-UE"


def nome(paese: str) -> str:
    p = (paese or "").upper()
    return NOMI.get(p, p)


def elenco_ordinato():
    return sorted(NOMI.items(), key=lambda kv: kv[1])
