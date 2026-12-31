"""Aggiorna i prezzi nel sito dai dati MIMIT (Osservaprezzi carburanti).

Dal 31/12/2026:
1. chiede i prezzi in vigore, impianto per impianto, al servizio Osservaprezzi
   (tempo reale), una richiesta alla volta e con una pausa: il servizio blocca
   chi ne fa troppe insieme;
2. per gli impianti senza risposta usa il CSV giornaliero prezzo_alle_8.csv,
   ma solo se il sito è rimasto indietro (il CSV arriva a circa le 8 di ieri);
3. chi manca in entrambe le fonti conserva i prezzi che ha già sul sito.
Non sostituisce mai un prezzo con uno comunicato prima.
Riscrive le righe `const PREZZI_DATA=...;` e `const PREZZI=...;` di index.html.
Se nessuna fonte risponde non tocca nulla; esce con errore solo se il sito è indietro."""
import csv, datetime as dt, json, pathlib, re, sys, time, urllib.request
from zoneinfo import ZoneInfo

ROMA = ZoneInfo("Europe/Rome")
CSV_URL = "https://www.mimit.gov.it/images/exportCSV/prezzo_alle_8.csv"
API_URL = "https://carburanti.mise.gov.it/ospzApi/registry/servicearea/{}"
UA = {"User-Agent": "Mozilla/5.0 (tpetrol-sito; aggiornamento prezzi)", "Accept": "*/*"}
PAUSA = 2          # secondi tra una richiesta e l'altra
GIRI = 3           # giri sugli impianti che non hanno risposto
MAX_ERRORI = 6     # errori di fila dopo i quali il giro si ferma
TEMPO_API = 720    # secondi al massimo per il tempo reale
QUOTA = 0.6        # quota minima di impianti per dire «dati di oggi»
PAGINA = pathlib.Path(__file__).resolve().parent.parent / "index.html"


def get(url, timeout):
    req = urllib.request.Request(url, headers=UA)
    return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")


def prezzo(v):
    """Prezzo valido, oppure None: scarta i valori impossibili."""
    try:
        v = float(str(v).replace(",", "."))
    except ValueError:
        return None
    return v if 0.2 < v < 6 else None


def quando(s):
    try:
        return dt.datetime.strptime(s.strip(), "%d/%m/%Y %H:%M:%S")
    except ValueError:
        return dt.datetime.min


def ultimo(righe):
    return max((quando(r[3]) for r in righe), default=dt.datetime.min)


def leggi_api(testo):
    righe = []
    for f in (json.loads(testo) or {}).get("fuels") or []:
        v = prezzo(f.get("price"))
        try:
            t = dt.datetime.fromisoformat((f.get("insertDate") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if v is None:
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        righe.append([f.get("name", ""), v, 1 if f.get("isSelf") else 0,
                      t.astimezone(ROMA).strftime("%d/%m/%Y %H:%M:%S")])
    return righe


def from_api(ids, get=get, sleep=time.sleep):
    P, manca, fine = {}, list(ids), time.monotonic() + TEMPO_API
    for giro in range(GIRI):
        if giro:
            sleep(45)
        di_fila = 0
        for i in list(manca):
            if time.monotonic() > fine:
                print("tempo reale: tempo finito")
                return P
            try:
                righe = leggi_api(get(API_URL.format(i), 20))
                di_fila = 0
                manca.remove(i)
                if righe:
                    P[i] = righe
            except Exception as e:
                di_fila += 1
                print(f"API {i}: {type(e).__name__} {str(e)[:80]}")
                if di_fila >= MAX_ERRORI:
                    print("troppi errori di fila: pausa")
                    break
            sleep(PAUSA)
        if not manca:
            break
    return P


def leggi_csv(raw, ids):
    lines = raw.splitlines()
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", lines[0] if lines else "")
    if not m or len(lines) < 3:
        return None
    sep = "|" if "|" in lines[1] else ";"
    P = {}
    for r in csv.reader(lines[2:], delimiter=sep):
        if len(r) < 5 or r[0] not in ids:
            continue
        v = prezzo(r[2])
        if v is not None:
            P.setdefault(r[0], []).append([r[1], v, 1 if r[3].strip() == "1" else 0, r[4]])
    return dt.date(int(m[1]), int(m[2]), int(m[3])), P


def from_csv(ids):
    for attempt in range(3):
        try:
            return leggi_csv(get(CSV_URL, 180), ids)
        except Exception as e:
            print(f"CSV tentativo {attempt + 1}: {e}")
            time.sleep(20)
    return None


def unisci(sul_sito, *fonti):
    """Per ogni impianto tiene la fonte con la comunicazione più recente (a pari data vale l'ultima)."""
    P = dict(sul_sito)
    for F in fonti:
        for i, righe in F.items():
            if ultimo(righe) >= ultimo(P.get(i, [])):
                P[i] = righe
    return dict(sorted(P.items()))


def main():
    html = PAGINA.read_text(encoding="utf-8")
    ids = sorted(set(re.findall(r'"[A-Z0-9]+", "(\d{4,6})"\]', html)))
    if len(ids) < 20:
        sys.exit(f"id impianti non trovati ({len(ids)})")
    m_data = re.search(r'const PREZZI_DATA="(\d{2}/\d{2}/\d{4})";', html)
    m_prezzi = re.search(r"const PREZZI=(\{.*?\});", html, flags=re.S)
    if not m_data or not m_prezzi:
        sys.exit("righe dei prezzi non trovate in index.html")
    data = dt.datetime.strptime(m_data[1], "%d/%m/%Y").date()
    sul_sito = {i: r for i, r in json.loads(m_prezzi[1]).items() if i in ids}
    oggi = dt.datetime.now(ROMA).date()
    ieri = oggi - dt.timedelta(days=1)

    vivi = from_api(ids)
    print(f"tempo reale: {len(vivi)}/{len(ids)} impianti")
    dal_csv = {}
    if len(vivi) >= len(ids) * QUOTA:
        data = max(data, oggi)
    elif data < ieri:
        res = from_csv(ids)
        if res and len(res[1]) >= len(ids) * QUOTA:
            dal_csv = res[1]
            data = max(data, res[0])
            print(f"CSV del {res[0]:%d/%m/%Y}: {len(dal_csv)} impianti")

    P = unisci(sul_sito, dal_csv, vivi)
    if len(P) < len(ids) * QUOTA:
        sys.exit(f"troppi impianti senza prezzo ({len(P)}/{len(ids)}): sito non modificato")
    righe_data = f'const PREZZI_DATA="{data:%d/%m/%Y}";'
    righe_prezzi = "const PREZZI=" + json.dumps(P, separators=(",", ":"), ensure_ascii=False) + ";"
    new = html.replace(m_data[0], righe_data, 1).replace(m_prezzi[0], righe_prezzi, 1)
    cambiati = [i for i in P if P[i] != sul_sito.get(i)]
    if new != html:
        PAGINA.write_text(new, encoding="utf-8")
        print(f"prezzi al {data:%d/%m/%Y}: {len(cambiati)} impianti cambiati")
    else:
        print("nessuna variazione")
    if data < ieri:
        sys.exit(f"il Ministero non risponde e il sito è fermo al {data:%d/%m/%Y}")


if __name__ == "__main__":
    main()
