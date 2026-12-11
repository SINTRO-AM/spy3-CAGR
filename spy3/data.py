"""Price data for SPY3: loading, frozen history and risk-off data sources.

Prices are Yahoo Finance closes adjusted for dividends and splits (auto_adjust=True), so
dividends enter exactly once. The cached history in data/prices.csv is frozen; updates only
append completed trading days.

Risk-off leg before SHY's launch (30 July 2002), in order of priority:
  1. Treasury proxy of comparable maturity (1–3 years): Bloomberg US Treasury 1-3 Year Index
     (data/lt01truu.csv) or a constant-maturity total return from FRED yields DGS1/DGS2/DGS3
     (data/fred_yields.csv)
  2. Bloomberg US Treasury Total Return Index, all maturities (data/luattruu.csv)
  3. 13-week US T-bills (^IRX): daily return (1 + y/100)^(1/252) - 1
  4. 0%
"""
from __future__ import annotations

import os
import re

import warnings
from pathlib import Path

import numpy as np
import pandas as pd

CACHE = Path(__file__).resolve().parent.parent / "data" / "prices.csv"
# Standardpfade; alternativ per Umgebungsvariable überschreiben
TREASURY_FILE = Path(os.environ.get("SPY3_TREASURY_FILE", CACHE.parent / "luattruu.csv"))
SHORT_TREASURY_FILE = Path(os.environ.get("SPY3_SHORT_TREASURY_FILE",
                                          CACHE.parent / "lt01truu.csv"))
FRED_FILE = CACHE.parent / "fred_yields.csv"
# Im Repo mitgelieferte T-Bill-Renditen für die Zeit vor SHY (FRED DTB3, gemeinfrei)
TBILL_REFERENCE = Path(__file__).resolve().parent / "reference" / "tbill_dtb3.csv"
FRED_SERIES = {"DGS1": 1.0, "DGS2": 2.0, "DGS3": 3.0}      # Constant-Maturity-Renditen, Jahre
TBILL = "^IRX"
COLUMNS = ["risk_on", "risk_off", "tbill_yield"]


RETRY_WAIT = (2, 4, 8)          # Sekunden zwischen Einzelversuchen; Summe < Heroku-Bootlimit


def _download(tickers: list[str], start: str | None = None, end: str | None = None,
              period: str | None = None, retry_wait=RETRY_WAIT) -> pd.DataFrame:
    """Schlusskurse (adjustiert) von Yahoo. Liefert Yahoo für einen Ticker nichts
    (typisch: HTTP 429 beim Neuaufbau nach einem Server-Neustart), wird dieser Ticker
    einzeln erneut abgefragt – sonst fehlte z. B. SHY und das Risk-Off-Bein wäre falsch."""
    import time

    import yfinance as yf  # erst hier importieren -> Tests laufen ohne Netz

    kw = dict(auto_adjust=True, progress=False)

    def fetch(tk):
        try:
            got = (yf.download(tk, period=period, **kw) if period
                   else yf.download(tk, start=start, end=end, **kw))
        except Exception as exc:                          # Netz, Yahoo-Störung
            warnings.warn(f"Yahoo-Abruf {tk} fehlgeschlagen: {exc}", stacklevel=3)
            return pd.DataFrame()
        if got is None or got.empty or "Close" not in got:
            return pd.DataFrame()
        close = got["Close"]
        if isinstance(close, pd.Series):
            close = close.to_frame(tk if isinstance(tk, str) else tk[0])
        close.index = pd.to_datetime(close.index).tz_localize(None)
        return close

    raw = fetch(tickers)
    for tk in tickers:
        if tk in raw and raw[tk].notna().sum() >= 5:
            continue
        for wait in retry_wait:
            time.sleep(wait)
            one = fetch(tk)
            if tk in one and one[tk].notna().sum() >= 5:
                raw = one[[tk]] if raw.empty else raw.drop(columns=tk, errors="ignore").join(
                    one[[tk]], how="outer")
                break
        else:
            warnings.warn(f"Yahoo liefert keine Kurse für {tk}.", stacklevel=2)
    return raw


def _fred_series(sid: str, start: str = "1999-01-01") -> pd.Series:
    """Eine Tagesreihe von FRED (gemeinfrei); leer, wenn nicht ladbar."""
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={start}"
    try:
        df = pd.read_csv(url, index_col=0, parse_dates=True, na_values=".")
    except Exception as exc:                              # kein Netz o. ä.
        warnings.warn(f"FRED {sid} nicht geladen: {exc}", stacklevel=2)
        return pd.Series(dtype=float)
    return pd.to_numeric(df.iloc[:, 0], errors="coerce").dropna()


def coverage_problems(px: pd.DataFrame) -> list[str]:
    """Spalten, die für die Rechnung unvollständig sind (leer = alles in Ordnung).

    SHY notiert ab 30.07.2002; ab dann muss es lückenlos Kurse geben. Für ^IRX
    reicht eine weitgehend vollständige Reihe (einzelne Feiertagslücken werden
    fortgeschrieben)."""
    out = []
    if px.empty or px.get("risk_on", pd.Series(dtype=float)).notna().sum() < 20:
        return ["risk_on"]
    days = px.index[px["risk_on"].notna()]
    shy_days = days[days >= "2002-08-01"]
    if len(shy_days) and px.get("risk_off", pd.Series(dtype=float)).reindex(shy_days).notna().mean() < 0.99:
        out.append("risk_off")
    if px.get("tbill_yield", pd.Series(dtype=float)).reindex(days).notna().mean() < 0.95:
        out.append("tbill_yield")
    return out


def _completed_sessions(px: pd.DataFrame, now: pd.Timestamp | None = None) -> pd.DataFrame:
    """Entfernt den laufenden Handelstag: Solange die US-Börse nicht geschlossen ist
    (17:00 Uhr New York, danach sind die Schlusskurse bei Yahoo final), ist der letzte
    Kurs ein Intraday-Kurs und würde bei jedem Neuladen einen anderen Wert liefern."""
    if px.empty:
        return px
    now = now if now is not None else pd.Timestamp.now(tz="America/New_York")
    if now.tzinfo is not None:
        now = now.tz_convert("America/New_York").tz_localize(None)
    if px.index[-1].normalize() == now.normalize() and now.hour < 17:
        return px.iloc[:-1]
    return px


def _append_new_sessions(cached: pd.DataFrame, fresh: pd.DataFrame) -> pd.DataFrame:
    """Hängt nur Tage NACH dem letzten Cache-Datum an; die Historie bleibt unverändert.

    Preise werden verkettet: Die neuen Kurse werden am letzten gemeinsamen Tag auf das
    Niveau des Caches skaliert. Nachträgliche Dividenden-Umskalierungen von Yahoo
    verändern die gespeicherte Historie damit nie. Ein neuer Tag wird nur übernommen,
    wenn SPY und SHY beide einen Kurs haben; bei der ersten Lücke wird abgebrochen.
    """
    last = cached.index.max()
    out = cached.copy()
    new_rows = {}
    for col in ("risk_on", "risk_off"):
        f = fresh[col].dropna()
        anchor = f.index[f.index <= last]
        if not len(anchor):
            return cached
        a = anchor.max()
        base = cached[col].loc[:a].dropna()
        if base.empty:
            return cached
        new_rows[col] = f.loc[f.index > last] * (base.iloc[-1] / f.loc[a])
    idx = new_rows["risk_on"].index.union(new_rows["risk_off"].index)
    add = pd.DataFrame(new_rows).reindex(idx)
    complete = add.notna().all(axis=1)
    if not complete.all():                                  # bis zur ersten Lücke
        first_gap = complete.idxmin() if (~complete).any() else None
        add = add.loc[add.index < first_gap] if first_gap is not None else add
    if add.empty:
        return cached
    tb = fresh.get("tbill_yield")
    add["tbill_yield"] = tb.reindex(add.index) if tb is not None else float("nan")
    return pd.concat([out, add[COLUMNS]]).sort_index()


def _write_atomic(px: pd.DataFrame, cache: Path) -> None:
    """Schreibt erst in eine Temporärdatei und benennt dann um – ein paralleler
    Server-Prozess liest nie eine halb geschriebene Datei."""
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_suffix(".tmp")
    px[COLUMNS].to_csv(tmp)
    os.replace(tmp, cache)


def load_prices(
    start: str = "2000-01-01",
    end: str | None = None,
    risk_on: str = "SPY",
    risk_off: str = "SHY",
    refresh: bool = False,
    cache: Path = CACHE,
    rebuild: bool = False,
) -> pd.DataFrame:
    """DataFrame mit risk_on / risk_off (Total-Return-Preise) und tbill_yield (%).

    refresh=True  aktualisiert inkrementell: nur abgeschlossene Handelstage nach dem
                  letzten Cache-Datum werden angehängt, die Historie bleibt eingefroren.
    rebuild=True  lädt die gesamte Historie neu (nur bewusst verwenden).
    Ohne Cache wird einmalig die gesamte Historie geladen.
    """
    px = None
    if cache.exists() and not rebuild:
        px = pd.read_csv(cache, index_col=0, parse_dates=True)
        if "tbill_yield" not in px or px["risk_on"].notna().sum() == 0:
            px = None                        # alter oder leerer Cache -> neu laden
    if px is None:
        raw = _download([risk_on, risk_off, TBILL], start=start, end=end)
        px = raw.rename(columns={risk_on: "risk_on", risk_off: "risk_off", TBILL: "tbill_yield"})
        for col in COLUMNS:
            if col not in px:
                px[col] = float("nan")
        px = _completed_sessions(px)
        if "tbill_yield" in coverage_problems(px):
            # ^IRX fehlt: dieselbe Größe (3-Monats-T-Bill) von FRED nachtragen
            dtb3 = _fred_series("DTB3", start=start)
            if len(dtb3):
                px["tbill_yield"] = px["tbill_yield"].fillna(
                    dtb3.reindex(dtb3.index.union(px.index)).ffill().reindex(px.index))
        problems = coverage_problems(px)
        if "risk_on" in problems:
            # nie einen leeren oder unvollständigen Download als Cache speichern
            raise RuntimeError("Price download from Yahoo Finance returned no usable data; "
                               "the cache was not written. Check the network and retry.")
        if "risk_off" in problems:
            # SHY fehlt trotz Wiederholung: Constant-Maturity-Proxy 1-3 J. von FRED laden,
            # damit das Risk-Off-Bein nicht auf T-Bills (oder 0 %) zurückfällt
            load_fred_yields(refresh=True)
        if problems:
            warnings.warn(f"Kursdaten unvollständig ({', '.join(problems)}); Cache nicht "
                          "geschrieben, beim nächsten Start neuer Versuch.", stacklevel=2)
        else:
            _write_atomic(px, cache)
    elif refresh:
        try:
            raw = _download([risk_on, risk_off, TBILL], period="1mo")
            fresh = _completed_sessions(raw.rename(columns={
                risk_on: "risk_on", risk_off: "risk_off", TBILL: "tbill_yield"}))
            updated = _append_new_sessions(px, fresh)
            if len(updated) > len(px):
                _write_atomic(updated, cache)
                px = updated
        except Exception as exc:              # kein Netz, Yahoo-Störung: Cache bleibt gültig
            warnings.warn(f"Kurs-Update fehlgeschlagen, Cache bleibt: {exc}", stacklevel=2)
    px = px.loc[start:end] if end else px.loc[start:]
    if "tbill_yield" not in px:
        px = px.assign(tbill_yield=float("nan"))
    return px[COLUMNS].dropna(subset=["risk_on"])


def _read_text_any(path: Path) -> str:
    """Liest Textdateien unabhängig von der Kodierung (UTF-8, UTF-16, Windows-1252)."""
    raw = Path(path).read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    if b"\x00" in raw[:200]:                        # UTF-16 ohne BOM
        try:
            return raw.decode("utf-16-le")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


_DATE_PATTERNS = [
    (re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})"), "dmy"),      # 29.12.1989
    (re.compile(r"^(\d{4})-(\d{2})-(\d{2})"), "ymd"),              # 1989-12-29
    (re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})"), "dmy"),          # 29/12/1989
]


def _split(line: str) -> list[str]:
    """Zerlegt eine Zeile; Anführungszeichen schützen Dezimalkommas."""
    import csv
    for sep in ("\t", ";", ","):
        if sep not in line:
            continue
        parts = next(csv.reader([line], delimiter=sep, quotechar='"'))
        parts = [p.strip().strip("'") for p in parts]
        if len(parts) >= 2 and parts[0] and parts[1]:
            return parts
    return [line.strip()]


def _parse_line(line: str):
    """Gibt (Datum, Wert, ist_prozent) zurück oder None für Nicht-Datenzeilen.

    Wert ist der erste numerische Eintrag nach dem Datum: ein Kurs (PX_LAST) oder,
    wenn kein Kurs vorhanden ist, eine Log-Rendite in Prozent (z. B. "-1,51%").
    """
    parts = _split(line)
    if len(parts) < 2:
        return None
    d = parts[0].strip()
    for pat, order in _DATE_PATTERNS:
        m = pat.match(d)
        if m:
            a, b, c = m.groups()
            y, mo, dd = (int(c), int(b), int(a)) if order == "dmy" else (int(a), int(b), int(c))
            break
    else:
        return None
    for val in parts[1:]:
        val = val.strip()
        if not val:
            continue
        is_pct = val.endswith("%")
        val = val.rstrip("%").strip()
        if "," in val and "." in val:          # 1.084,43 -> 1084.43
            val = val.replace(".", "").replace(",", ".")
        elif "," in val:                        # 467,8 -> 467.8
            val = val.replace(",", ".")
        try:
            return pd.Timestamp(y, mo, dd), float(val), is_pct
        except ValueError:
            continue
    return None


def _rows_to_index(rows: dict) -> pd.Series:
    """Baut aus (Datum -> (Wert, ist_prozent)) eine Kursreihe.

    Liegen Kurse vor, werden sie direkt verwendet. Liegen nur Log-Renditen vor,
    wird ein Index aus exp(kumulierte Log-Renditen) mit Start 100 gebildet – für
    die Tagesrenditen im Backtest ist das gleichwertig.
    """
    if not rows:
        return pd.Series(dtype=float, name="LUATTRUU")
    s = pd.Series({k: v[0] for k, v in rows.items()}).sort_index()
    pct_share = sum(v[1] for v in rows.values()) / len(rows)
    if pct_share > 0.5:                              # Log-Renditen in %
        idx = 100 * np.exp((s / 100).cumsum()).rename("LUATTRUU")
        idx.attrs["mode"] = "returns"
        return idx
    s = s.rename("LUATTRUU")
    s.attrs["mode"] = "prices"
    return s


def load_treasury_index(path: Path = TREASURY_FILE) -> pd.Series:
    """Bloomberg US Treasury Total Return Index aus dem Export.

    Akzeptiert den Rohexport (Tab, Semikolon oder Komma getrennt; Datum als
    dd.mm.yyyy, yyyy-mm-dd oder dd/mm/yyyy; Dezimalkomma oder -punkt; UTF-8,
    UTF-16 oder Windows-1252) sowie .xlsx/.xls. Enthält die Datei Kurse (PX_LAST),
    werden diese verwendet; enthält sie nur Datum und Log-Rendite in Prozent,
    wird daraus eine gleichwertige Kursreihe gebildet. Fehlt die Datei, kommt
    eine leere Reihe zurück.
    """
    path = Path(path)
    if not path.exists():
        return pd.Series(dtype=float, name="LUATTRUU")
    rows = {}
    if path.suffix.lower() in (".xlsx", ".xls"):
        df = pd.read_excel(path, header=None)
        for _, row in df.iterrows():
            vals = [v for v in row.tolist() if pd.notna(v)]
            if len(vals) < 2:
                continue
            d = vals[0]
            if isinstance(d, pd.Timestamp):
                v = vals[1]
                if isinstance(v, str):
                    parsed = _parse_line(f"{d:%d.%m.%Y}\t{v}")
                    if parsed:
                        rows[parsed[0]] = (parsed[1], parsed[2])
                else:
                    rows[d.normalize()] = (float(v), False)
            else:
                parsed = _parse_line("\t".join(str(v) for v in vals))
                if parsed:
                    rows[parsed[0]] = (parsed[1], parsed[2])
    else:
        for line in _read_text_any(path).splitlines():
            parsed = _parse_line(line.strip())
            if parsed:
                rows[parsed[0]] = (parsed[1], parsed[2])
    return _rows_to_index(rows)


def load_tbill_reference(path: Path = TBILL_REFERENCE) -> pd.Series:
    """3-Monats-T-Bill-Rendite in % p.a. (FRED DTB3), 11/1999–12/2002, liegt im Repo.

    Fallback für fehlende ^IRX-Daten: Lehnt Yahoo beim Neuaufbau des Kurs-Caches
    (z. B. nach einem Server-Neustart) die T-Bill-Abfrage ab, hätte das Risk-Off-Bein
    vor 07/2002 sonst 0 % Rendite und alle Kennzahlen ab 2000 wären zu niedrig.
    """
    if not Path(path).exists():
        return pd.Series(dtype=float)
    s = pd.read_csv(path, index_col=0, parse_dates=True).iloc[:, 0]
    return pd.to_numeric(s, errors="coerce").dropna()


def prepare_returns(px: pd.DataFrame, treasury: pd.Series | None = None,
                    proxy: pd.Series | None = None,
                    tbill_reference: pd.Series | None = None) -> pd.DataFrame:
    """Tagesrenditen. Risk-Off: SHY, davor SHY-Proxy (1–3 J.), dann Treasury-Index
    (alle Laufzeiten), dann T-Bill, sonst 0 %.

    Spalte `risk_off_source`: 'SHY', 'SHY-Proxy', 'LUATTRUU', 'T-Bill' oder 'none'.
    """
    r = px[["risk_on", "risk_off"]].pct_change()
    y = px.get("tbill_yield", pd.Series(float("nan"), index=px.index)).ffill()
    # Lücken in ^IRX (bis hin zur ganz fehlenden Reihe) aus der Referenzdatei füllen,
    # nur innerhalb ihres Zeitraums – nie über ihr Ende hinaus fortschreiben
    if tbill_reference is None:
        tbill_reference = load_tbill_reference()
    if len(tbill_reference):
        ref = tbill_reference.reindex(tbill_reference.index.union(px.index)).ffill()
        ref[ref.index > tbill_reference.index.max()] = float("nan")
        y = y.fillna(ref.reindex(px.index))
    tbill_ret = (1 + y.shift(1) / 100) ** (1 / 252) - 1
    if treasury is None:
        treasury = load_treasury_index()
    if len(treasury):
        tr_px = treasury.reindex(treasury.index.union(px.index)).ffill()
        tr_px[tr_px.index > treasury.index.max()] = float("nan")   # nicht über das Ende hinaus
        tr_ret = tr_px.reindex(px.index).pct_change()
    else:
        tr_ret = pd.Series(float("nan"), index=px.index)
    if proxy is None:
        proxy = load_short_treasury_returns()
    if len(proxy):
        # Renditen auf die SPY-Handelstage bringen: fehlende Tage über das Vermögen
        base = proxy.index.min() - pd.Timedelta(days=1)
        w = pd.concat([pd.Series([1.0], index=[base]), (1 + proxy).cumprod()])
        w = w.reindex(w.index.union(px.index)).ffill()
        w[w.index > proxy.index.max()] = float("nan")
        w[w.index < base] = float("nan")
        px_ret = w.reindex(px.index).pct_change()
    else:
        px_ret = pd.Series(float("nan"), index=px.index)
    src = pd.Series("SHY", index=px.index)
    miss = r["risk_off"].isna()
    src[miss & px_ret.notna()] = "SHY-Proxy"
    src[miss & px_ret.isna() & tr_ret.notna()] = "LUATTRUU"
    src[miss & px_ret.isna() & tr_ret.isna() & tbill_ret.notna()] = "T-Bill"
    src[miss & px_ret.isna() & tr_ret.isna() & tbill_ret.isna()] = "none"
    r["risk_off"] = (r["risk_off"].fillna(px_ret).fillna(tr_ret).fillna(tbill_ret)
                     .fillna(0.0))
    r["treasury"] = tr_ret
    r["shy_proxy"] = px_ret
    r["tbill"] = tbill_ret.fillna(0.0)
    r["risk_off_source"] = src
    r = r.iloc[1:]
    if (r["risk_off_source"] == "none").any():
        warnings.warn("Weder SHY-Proxy, Treasury-Index noch T-Bill-Daten für die Zeit vor SHY: "
                      "Risk-Off-Rendite dort 0 %.", stacklevel=2)
    return r



# Weitere Indizes und Anlageklassen für die Korrelationsmatrix
ASSETS = {
    "Nasdaq 100": "QQQ", "Russell 2000": "IWM", "MSCI EAFE": "EFA",
    "Emerging Markets": "EEM", "US Aggregate Bonds": "AGG", "Long Treasuries": "TLT",
    "Gold": "GLD", "Commodities": "DBC", "REITs": "VNQ", "Investment Grade": "LQD",
    "High Yield": "HYG", "US Treasuries (GOVT)": "GOVT",
}
ASSET_CACHE = CACHE.parent / "assets.csv"


def load_assets(start: str = "2000-01-01", refresh: bool = False,
                cache: Path = ASSET_CACHE, download: bool = True) -> pd.DataFrame:
    """Tagesrenditen weiterer Anlageklassen. Ohne Netz und ohne Cache: leerer Frame.

    download=False liest nur den lokalen Cache (schnell, ohne Netz)."""
    px = None
    if cache.exists() and not refresh:
        px = pd.read_csv(cache, index_col=0, parse_dates=True)
        if px.dropna(how="all").empty:
            px = None                                  # leerer Cache aus einem Fehlversuch
    if px is None and not download:
        return pd.DataFrame()
    if px is None:
        try:
            import yfinance as yf

            raw = yf.download(list(ASSETS.values()), start=start, auto_adjust=True,
                              progress=False)["Close"]
        except Exception as exc:                       # kein Netz, Ticker weg, Rate-Limit
            warnings.warn(f"Anlageklassen nicht geladen: {exc}", stacklevel=2)
            return pd.DataFrame()
        px = raw.rename(columns={v: k for k, v in ASSETS.items()})
        px.index = pd.to_datetime(px.index).tz_localize(None)
        px = px.dropna(axis=1, how="all")
        if px.empty or len(px) < 20:
            warnings.warn("Anlageklassen: keine Daten erhalten, Cache nicht geschrieben.",
                          stacklevel=2)
            return pd.DataFrame()
        cache.parent.mkdir(parents=True, exist_ok=True)
        px.to_csv(cache)
    return px.pct_change().iloc[1:]


# ---------- SHY-Proxy: 1–3-jährige Treasuries vor dem ETF-Start ------------------
def load_fred_yields(refresh: bool = False, cache: Path = FRED_FILE,
                     start: str = "1999-01-01") -> pd.DataFrame:
    """Tägliche Constant-Maturity-Renditen (in %) von FRED; leer, wenn nicht ladbar."""
    if cache.exists() and not refresh:
        return pd.read_csv(cache, index_col=0, parse_dates=True)
    frames = []
    for sid in FRED_SERIES:
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"
        try:
            df = pd.read_csv(url, index_col=0, parse_dates=True, na_values=".")
        except Exception as exc:                        # kein Netz o. ä.
            warnings.warn(f"FRED {sid} nicht geladen: {exc}", stacklevel=2)
            return pd.DataFrame()
        df.columns = [sid]
        frames.append(df)
    out = pd.concat(frames, axis=1).loc[start:]
    cache.parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(cache)
    return out


def cmt_total_return(yields_pct: pd.Series, maturity: float) -> pd.Series:
    """Tägliche Gesamtrendite einer Par-Anleihe mit konstanter Restlaufzeit.

    Am Vortag zu Rendite y0 (Kupon = y0, halbjährlich) zu pari gekauft, heute zur
    Rendite y1 bewertet, plus ein Tag Kuponabgrenzung. Standardverfahren für
    Anleihenrenditen aus Zinsreihen (Constant-Maturity-Total-Return).
    """
    y = yields_pct.ffill() / 100
    y0, y1 = y.shift(1), y
    n = 2 * maturity                                     # Anzahl Halbjahreskupons
    disc = (1 + y1 / 2) ** (-n)
    annuity = (1 - disc) / (y1 / 2)
    price = (y0 / 2) * annuity + disc                    # Kurs heute, Nominal 1
    return (price - 1 + y0 / 252).rename(f"CMT{maturity:g}y")


def short_treasury_proxy(yields: pd.DataFrame | None = None) -> pd.Series:
    """SHY-Proxy als gleichgewichteter Korb aus 1-, 2- und 3-jährigen Par-Anleihen."""
    if yields is None or yields.empty:
        return pd.Series(dtype=float)
    cols = [c for c in FRED_SERIES if c in yields]
    if not cols:
        return pd.Series(dtype=float)
    rets = pd.concat([cmt_total_return(yields[c], FRED_SERIES[c]) for c in cols], axis=1)
    out = rets.mean(axis=1).dropna().rename("SHY-Proxy")
    out.attrs["source"] = "CMT 1-3y (FRED)"
    return out


def load_short_treasury_returns() -> pd.Series:
    """Tägliche einfache Renditen des SHY-Proxys: Bloomberg 1-3y-Index, sonst FRED-CMT."""
    idx = load_treasury_index(SHORT_TREASURY_FILE)
    if len(idx):
        r = idx.pct_change().dropna().rename("SHY-Proxy")
        r.attrs["source"] = "LT01TRUU"
        return r
    y = load_fred_yields() if FRED_FILE.exists() else pd.DataFrame()
    return short_treasury_proxy(y)
