"""Kern der App: Signale prüfen, Positionsgröße berechnen, Stop-Loss erzwingen, ausführen oder vorschlagen."""
import copy
import bisect
import datetime as dt
import json
import math
import re
import os
import secrets
import threading
import time
import uuid

from brokers import BROKERS, MT5_PEAKS, BrokerError, Mt5Copier, Mt5Link, Mt5Terminals, mt5_closed_today, mt5_cons_cap, mt5_day_pnl, mt5_eff_conf, mt5_peak, mt5_rule_limits, mt5_rule_room
from db import DB
from discovery import CF_BIT, CF_CHOCH, CF_FACTORS, CF_KEYS, DC_DETECTORS, DC_ORIGIN, DC_OWN, DC_SESSIONS, DC_TPS, cf_compute, cf_keys, cf_mask, cf_reqs  # noqa: E501
from discovery import BS_PARTS, bias_compute, bs_sess
from discovery import dc_describe, dc_detect, dc_evaluate, dc_in_sb, dc_model, dc_name_of, dc_prepare, dc_simulate, dc_stats

# Tickgröße und $ pro Punkt
INSTR = {
    "NQ":  {"tick": 0.25, "pv": 20.0, "micro": "MNQ", "name": "E-mini Nasdaq-100"},
    "MNQ": {"tick": 0.25, "pv": 2.0,  "mini": "NQ",   "name": "Micro E-mini Nasdaq-100"},
    "ES":  {"tick": 0.25, "pv": 50.0, "micro": "MES", "name": "E-mini S&P 500"},
    "MES": {"tick": 0.25, "pv": 5.0,  "mini": "ES",   "name": "Micro E-mini S&P 500"},
}

# Handels-Sessions in New Yorker Zeit (Start, Ende)
TRADING_SESSIONS = {
    "asia":     ("Asien", "20:00", "00:00"),
    "london":   ("London", "02:00", "05:00"),
    "ny_am":    ("New York Vormittag (Open)", "09:30", "11:30"),
    "ny_lunch": ("New York Mittag", "11:30", "13:30"),
    "ny_pm":    ("New York Nachmittag", "13:30", "15:50"),
}


SESSION_NAMES = {k: v[0] for k, v in TRADING_SESSIONS.items()} | {"aus": "außerhalb der Sessions", "ganztags": "Ganztägig"}


def market_open(t):
    """CME-Futures: So 18:00 bis Fr 17:00 New York, täglich Pause 17–18 Uhr, dazu US-Feiertage und verkürzte Tage."""
    wd, hm = t.weekday(), t.strftime("%H:%M")
    if wd == 5 or (wd == 6 and hm < "18:00") or (wd == 4 and hm >= "17:00"):
        return False
    if "17:00" <= hm < "18:00":
        return False
    return holiday_closed(t) is None


def _easter(y):
    """Ostersonntag (gregorianisch)."""
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month = (h + l_ - 7 * m + 114) // 31
    return dt.date(y, month, (h + l_ - 7 * m + 114) % 31 + 1)


def _observed(d):
    """Fällt ein fester Feiertag aufs Wochenende: Samstag → Freitag davor, Sonntag → Montag danach."""
    return d - dt.timedelta(days=1) if d.weekday() == 5 else d + dt.timedelta(days=1) if d.weekday() == 6 else d


def us_market_days(y):
    """US-Feiertage und verkürzte Tage der CME-Aktienindex-Futures (vereinfacht):
    {Datum: (Name, Schluss „HH:MM“ New York oder None = ganzer Tag zu)}."""
    def nth(month, weekday, n):
        d = dt.date(y, month, 1)
        d += dt.timedelta(days=(weekday - d.weekday()) % 7)
        return d + dt.timedelta(weeks=n - 1)

    def last(month, weekday):
        d = dt.date(y, month + 1, 1) - dt.timedelta(days=1) if month < 12 else dt.date(y, 12, 31)
        return d - dt.timedelta(days=(d.weekday() - weekday) % 7)
    thanks = nth(11, 3, 4)
    out = {
        _observed(dt.date(y, 1, 1)): ("Neujahr", None),
        _easter(y) - dt.timedelta(days=2): ("Karfreitag", None),
        _observed(dt.date(y, 12, 25)): ("Weihnachten", None),
        nth(1, 0, 3): ("Martin Luther King Day", "13:00"),
        nth(2, 0, 3): ("Presidents Day", "13:00"),
        last(5, 0): ("Memorial Day", "13:00"),
        _observed(dt.date(y, 6, 19)): ("Juneteenth", "13:00"),
        _observed(dt.date(y, 7, 4)): ("Unabhängigkeitstag", "13:00"),
        nth(9, 0, 1): ("Labor Day", "13:00"),
        thanks: ("Thanksgiving", "13:00"),
        thanks + dt.timedelta(days=1): ("Tag nach Thanksgiving (Black Friday)", "13:15"),
    }
    for d, name in ((dt.date(y, 12, 24), "Heiligabend"), (dt.date(y, 7, 3), "Tag vor dem Unabhängigkeitstag")):
        if d.weekday() < 5 and d not in out:
            out[d] = (name, "13:15")
    return out


def holiday_closed(t):
    """Ist der Markt zur New-Yorker Zeit t wegen eines Feiertags zu? → (Name, Schluss) oder None.
    Ganzer Tag zu: vom Vorabend 18:00 bis 18:00 an dem Tag. Verkürzt: vom Schluss bis 18:00."""
    for d in (t.date(), t.date() + dt.timedelta(days=1)):
        info = us_market_days(d.year).get(d)
        if not info:
            continue
        name, close = info
        hm = t.strftime("%H:%M")
        if close is None and ((t.date() == d and hm < "18:00") or (t.date() < d and hm >= "18:00")):
            return info
        if close and t.date() == d and close <= hm < "18:00":
            return info
    return None


def ny_hm_to_de(day, hm):
    """New-Yorker Uhrzeit „HH:MM“ an einem Datum → deutsche Uhrzeit „HH:MM“."""
    import calendar
    naive = dt.datetime.combine(day, dt.time(*map(int, hm.split(":"))))
    guess = calendar.timegm(naive.timetuple()) + 5 * 3600            # New York ist UTC−5 oder −4
    off = (ny_time(guess) - dt.datetime.fromtimestamp(guess, dt.timezone.utc).replace(tzinfo=None)).total_seconds()
    return de_time(calendar.timegm(naive.timetuple()) - off).strftime("%H:%M")


def holiday_today(t):
    """Feiertag/verkürzter Tag am heutigen New-Yorker Datum → (Name, Schluss) oder None."""
    return us_market_days(t.year).get(t.date())


def session_of(t):
    """Benannte Session zu einer New-Yorker Uhrzeit (unabhängig von den Haken), sonst „aus“."""
    return next((k for k in TRADING_SESSIONS if in_session(k, t)), "aus")


def in_session(key, t):
    """Liegt die New-Yorker Zeit t in der Session? Abend-Sessions (Asien) gehören zum nächsten Handelstag."""
    _, start, end = TRADING_SESSIONS[key]
    hm, wd = t.strftime("%H:%M"), t.weekday()
    if start < end:
        return wd < 5 and start <= hm < end
    return (hm >= start and wd in (6, 0, 1, 2, 3)) or (hm < end and wd < 5)


DEFAULT_UPDATE_URL = "https://raw.githubusercontent.com/QuatratKopf/trading-Bot/main/version.json"

DEFAULT_CONFIG = {
    "auto_mode": False,
    "paused": False,
    "broker": "paper",
    "public_url": "",          # feste eigene Adresse (optional), sonst automatische Verbindung
    "hook_confirmed": "",
    "auto_update": False,      # neue Versionen selbst installieren (nur ohne offenen Trade)
    "manual_trade": False,     # „Trade von Hand“ im Cockpit (Einstellungen → standardmäßig aus)
    "strategies": {"fvg": "echt", "orderflow": "sim"},   # je Strategie: echt handeln, nur simulieren oder aus
    "stop_mult": 1.0,          # Stop weiter weg als im Signal (× Abstand); Ziel bleibt, Lots werden kleiner (gleiches $-Risiko)
    "update_url": DEFAULT_UPDATE_URL,   # Adresse der version.json für Updates      # zuletzt in TradingView eingetragene Webhook-Adresse
    "webhook_token": "",
    "follow_tv_exits": True,
    "early_exit": True,        # Smart-Ausstieg: offene Trades vorzeitig schließen, wenn sich Halten nicht mehr lohnt
    "stop_follow": True,       # Stop nachziehen (Break-even / Trailing / Smart-BE) bei echten Trades
    "suggestion_timeout_sec": 120,
    "sizing": {
        "mode": "risk_usd",          # fixed | risk_usd | risk_pct
        "fixed_qty": 1,
        "risk_usd": 300.0,
        "risk_pct": 0.5,
        "contract_type": "auto",     # auto | mini | micro
        "max_qty": 5,
    },
    "safe_stop": {
        "NQ": {"default": 40.0, "min": 5.0, "max": 80.0},
        "ES": {"default": 10.0, "min": 1.5, "max": 20.0},
        "default_rr": 2.0,
    },
    "risk": {
        "max_daily_loss": 1000.0,
        "max_trades_day": 5,
        "max_open": 1,
        "enforce_session": True,
        "session_start": "09:30",   # alt, nicht mehr genutzt
        "session_end": "15:50",     # alt, nicht mehr genutzt
        "sessions": {"asia": False, "london": False, "ny_am": True, "ny_lunch": False, "ny_pm": True},
        "all_day": False,          # ganztägig handeln (außer Marktpause)
        "flat_at_session_end": True,
        "daily_profit_stop": 0.0,  # Tagesziel in $: danach keine neuen Trades (0 = aus)
        "daily_stop_close": False, # beim Tages-Stopp offene Positionen schließen
    },
    "discord": {               # Benachrichtigungen über einen Discord-Webhook
        "enabled": False, "url": "", "trades": True, "errors": True, "silence": True, "silence_min": 30,
        "daystop": True, "daily": True, "weekly": True, "learn": True, "bias": True,
        # eigene Kanäle (leer = Haupt-Webhook „url“): Trades, Bias, Fehler
        "url_trades": "", "url_bias": "", "url_errors": "",
    },
    "news": {                  # News-Pause aus dem Wirtschaftskalender
        "enabled": True, "before_min": 10, "after_min": 10, "impact": "high", "usd_only": True, "close_before": True,
    },
    "exit_rules": {},          # Strategie -> übernommene Ausstiegs-Variante (Varianten-Labor)
    "session_scale": {},       # Session (oder Strategie|Session) -> {"f": Ziel-Faktor, "g": Stop-Faktor} (Session-Ziele)
    "rule_filters": [],        # übernommene Regeln aus dem Regel-Finder
    "challenge": {             # Fremdkapital / Prop-Firm-Challenge
        "enabled": False, "name": "", "phase": "Challenge", "start_balance": 50000.0, "start_day": "",
        "profit_target": 3000.0, "max_dd": 2000.0, "dd_type": "eod", "lock_at_start": True,
        "daily_loss": 1000.0, "consistency_pct": 0.0, "min_days": 0, "source": "alle",
        "guard": True, "guard_buffer": 250.0,
        "accounts": [],        # nur Bot-Trades dieser MT5-Konten zählen (leer = alle)
    },
    "paper": {"start_balance": 50000.0, "slippage_ticks": 1, "commission": 2.25, "commission_micro": 0.75},
    "topstep": {"username": "", "api_key": "", "account": "", "api_url": ""},   # TopstepX-API (Topstep-Konten)
    # MetaTrader 5: Konten melden sich über den EA FVG-Bridge. Je Konto: bot = Bot handelt hier, copy = empfängt Kopien, factor = Größe
    # Meine Konten: Fremdkapital-Konten mit echter Datenquelle (MT5-Konto, Topstep oder eigene Trades)
    "tracked": [],
    "local_no_pw": True,       # am eigenen Rechner (App-Fenster) ohne Passwort; von außen (Handy) immer mit Passwort
    "view_accounts": [],
    # Automatische Sicherungen: täglich, aufbewahrt 7 Tage + 4 Wochen + 6 Monate; optional Kopie in einen zweiten Ordner
    "backup": {"enabled": True, "extra_dir": "", "keep_daily": 7, "keep_weekly": 4, "keep_monthly": 6,
               "drive_url": ""},  # Google-Apps-Script-Link: jede Sicherung zusätzlich in Google Drive       # Konten-Filter für Cockpit, Kalender und Statistik (MT5-Logins, leer = alle)
    "mt5": {"dir": "", "sym_NQ": "US100.cash", "sym_ES": "US500.cash", "accounts": {},
            "terminals": [],   # MT5-Starter: je Konto {id, name, login, password, server, base, auto}
            "chart_fix": True, "chart_minutes": 5,   # Chart der Bridge auf Nasdaq-Symbol und Zeiteinheit halten
            "spread_buf": "nacht",                  # Spread-Puffer am Stop: aus | nacht (22–08 Uhr) | immer
            "copy": {"enabled": False, "master": ""}},
    "contracts": {"NQ": "", "MNQ": "", "ES": "", "MES": ""},
    "learning": {
        "enabled": True,
        "window": 30,          # letzte N Schatten-Trades je Strategie
        "min_trades": 12,      # vorher nur beobachten
        "pause_below_r": -0.10,
        "half_below_r": 0.10,
        "auto_adopt": True,    # Varianten-Labor + Regel-Finder: Ergebnisse selbst übernehmen und wieder verwerfen
    },
    "setup_rules": {},         # Strategie -> auto | an | aus
    # Bestätigungen: ein Trade braucht mehrere unabhängige Gründe (der Auslöser selbst zählt als einer)
    "confluence": {"enabled": True, "min": 3, "use": {k: True for k in CF_KEYS}},
    "learn_epoch": 0,          # Zeitpunkt des letzten Zurücksetzens des Lernstands
    # Bias: Tagesrichtung, zu Beginn jeder Session neu bestimmt. streng = nicht gegen den Bias handeln, hinweis = nur anzeigen
    "bias": {"mode": "streng"},
    "calendar_from": "",       # Kalender/Statistik zeigen Trades erst ab diesem Handelstag (JJJJ-MM-TT); leer = alle
    "calendar_from_ts": 0,     # … und erst Trades, die nach diesem Zeitpunkt geschlossen wurden (Kalender ganz leeren); 0 = aus
    "tunnel": {"ngrok_token": ""},      # mit Schlüssel: feste Adresse über ngrok
}

# Vorlagen für Fremdkapital-Firmen. Je Programm: Größen und Regeln in % der Kontogröße („pct“) oder in $ je Größe („usd“).
# Stand November 2026 laut Regel-Übersichten; vor dem Kauf auf der Seite der Firma prüfen.
_TS_USD = {50000: {"target": 3000, "dd": 2000, "daily": 1000}, 100000: {"target": 6000, "dd": 3000, "daily": 2000},
           150000: {"target": 9000, "dd": 4500, "daily": 3000}}
_IQ_USD = {50000: {"target": 3000, "dd": 2000, "daily": 1000}, 100000: {"target": 6000, "dd": 3000, "daily": 1500}}
_FTMO_SIZES = [10000, 25000, 50000, 100000, 200000]
PROP_PRESETS = {
    "ftmo": {
        "name": "FTMO", "checked": "November 2026", "site": "ftmo.com",
        "note": "Tageswechsel bei FTMO: Mitternacht Prager Zeit. Tagesverlust zählt offene Positionen mit.",
        "payout": {"kind": "calendar_days", "n": 14, "cap_pct": 100, "min": 0, "split": 80, "split_1s": 90,
                   "text": "Erste Auszahlung 14 Tage nach dem ersten Trade im FTMO-Konto, danach alle 14 Tage. Konto muss im Plus sein, "
                           "alle Positionen geschlossen. Anteil 80 % (2-Step) bzw. 90 % (1-Step)."},
        "info": {
            "markets": "CFDs (US100, US500, Forex, Gold …) und seit 2026 auch Futures",
            "platforms": "MT5, cTrader, DXtrade; Futures über Tradovate, NinjaTrader, TradingView",
            "bots": "Erlaubt (EAs und eigene Programme). Verboten: Hochfrequenz-Handel, Latenz-Tricks",
            "app": "Ja, über MetaTrader 5 (Einstellungen → MetaTrader 5 & Copytrading)", "app_ok": True,
            "extra": ["Höchstens 400.000 $ Kapital pro Person bzw. Strategie, über alle Konten zusammen",
                      "Copytrading zwischen eigenen Konten ok, solange die 400.000 $ nicht überschritten werden",
                      "US100.cash: etwa 1 $ pro Punkt und Lot, keine Kommission, Hebel 1:50",
                      "1-Step: ab Oktober 2026 Konsistenzregel 50 % statt „Best Day“-Regel"],
        },
        "programs": {
            "2s1": {"label": "2-Step · Phase 1 (Challenge)", "phase": "Challenge", "sizes": _FTMO_SIZES,
                    "pct": {"target": 10, "daily": 5, "dd": 10}, "dd_type": "static", "min_days": 4, "cons": 0},
            "2s2": {"label": "2-Step · Phase 2 (Verifizierung)", "phase": "Phase 2", "sizes": _FTMO_SIZES,
                    "pct": {"target": 5, "daily": 5, "dd": 10}, "dd_type": "static", "min_days": 4, "cons": 0},
            "2sf": {"label": "2-Step · FTMO-Konto (Funded)", "phase": "Funded", "sizes": _FTMO_SIZES,
                    "pct": {"target": 0, "daily": 5, "dd": 10}, "funded": True, "dd_type": "static", "min_days": 0, "cons": 0},
            "1s": {"label": "1-Step · Challenge", "phase": "Challenge", "sizes": _FTMO_SIZES,
                   "pct": {"target": 10, "daily": 3, "dd": 10}, "dd_type": "eod", "min_days": 0, "cons": 50},
            "1sf": {"label": "1-Step · FTMO-Konto (Funded)", "phase": "Funded", "sizes": _FTMO_SIZES,
                    "pct": {"target": 0, "daily": 3, "dd": 10}, "funded": True, "dd_type": "eod", "min_days": 0, "cons": 0},
        },
    },
    "topstep": {
        "name": "Topstep", "checked": "November 2026", "site": "topstep.com",
        "note": "Tageslimit und Mindesttage haben sich bei Topstep öfter geändert.",
        "payout": {"kind": "win_days", "n": 5, "win_min": 150, "cap_pct": 50, "cap_usd": {50000: 2000, 100000: 3000, 150000: 5000},
                   "min": 125, "split": 90,
                   "text": "Express Funded: 5 Gewinntage mit je mindestens 150 $ seit der letzten Auszahlung. Pro Auszahlung höchstens 50 % "
                           "des Gewinns, bei 50K/100K/150K höchstens 2.000/3.000/5.000 $, mindestens 125 $. Anteil 90 %."},
        "info": {
            "markets": "Futures (NQ, ES, MNQ, MES …)",
            "platforms": "TopstepX (eigene Plattform), dazu NinjaTrader und weitere",
            "bots": "Über die TopstepX-API erlaubt, aber nur im Trading Combine und Express Funded, nicht im Live-Konto",
            "app": "Nein, die Topstep-Anbindung wurde aus der App entfernt (du nutzt MetaTrader 5)", "app_ok": False,
            "extra": ["API kostet extra: etwa 29 $ im Monat (mit Rabattcode etwa 14,50 $)",
                      "Bot nur vom eigenen PC: gemieteter Server (VPS) und VPN sind verboten",
                      "Konsistenzregel 50 % im Trading Combine"],
        },
        "programs": {
            "tc": {"label": "Trading Combine", "phase": "Challenge", "sizes": [50000, 100000, 150000], "usd": _TS_USD,
                   "dd_type": "eod", "min_days": 2, "cons": 50},
            "xf": {"label": "Express Funded", "phase": "Funded", "sizes": [50000, 100000, 150000], "usd": _TS_USD,
                   "funded": True, "dd_type": "eod", "min_days": 0, "cons": 0},
        },
    },
    "iq": {
        "name": "IQ Capital", "checked": "November 2026", "site": "iqcapital.io",
        "note": "Die Angaben zu IQ Capital widersprechen sich in den Quellen teilweise. Bitte unbedingt auf iqcapital.io prüfen.",
        "payout": {"kind": "active_days", "n": 10, "cap_pct": 50, "cap_default": 1500, "min": 250, "split": 90,
                   "text": "Erste Auszahlung nach 10 aktiven Handelstagen im Funded-Konto, danach wieder nach 10 neuen Handelstagen. "
                           "Pro Auszahlung höchstens 50 % des Gewinns, anfangs höchstens 1.500 $ (steigt mit der Zahl der Auszahlungen), "
                           "mindestens 250 $. Konsistenz 30 %. Anteil laut Quellen 80–90 %."},
        "info": {
            "markets": "Futures sowie CFDs und Krypto",
            "platforms": "CFD/Krypto: MetaTrader 5 und Volumetrica. Futures: Tradovate, NinjaTrader, TradingView, Quantower, ATAS, Deepcharts",
            "bots": "Nur eigene Programme, deren Code du besitzt. Verboten: fremde Bots, Signale kopieren, Hochfrequenz-Handel, Hedging über mehrere Konten",
            "app": "CFD/Krypto-Konten (MT5): ja, über MetaTrader 5 (Einstellungen → MetaTrader 5 & Copytrading). "
                   "Futures: nein, die laufen über Tradovate, und Tradovate sperrt die API für Fremdkapital-Konten. "
                   "Die App kann die Futures-Challenge aber überwachen (eigene Trades eintragen oder per CSV einlesen).", "app_ok": True,
            "extra": ["Futures 50K: Prüfung etwa 245 $, Aktivierung etwa 129 $; Auszahlung höchstens 1.500 $ pro Mal",
                      "Konsistenzregel 30 % erst im Funded-Konto",
                      "Ein „weicher“ Verstoß gegen das Tageslimit ist erlaubt (Konto wird nicht sofort beendet)",
                      "CFD/Krypto: höchstens 1 % Risiko pro Trade in der Challenge, 0,5 % im Funded-Konto",
                      "CFD/Krypto auf MT5: 0,06 % Gebühr pro Seite; beim 200K-Konto laut einer Quelle nur 5 % statt 6 % Gesamtverlust",
                      "Beim Kauf die Plattform MetaTrader 5 wählen, wenn der Bot handeln soll"],
        },
        "programs": {
            "fd": {"label": "Futures · Challenge mit Tageslimit", "no_bot": True, "phase": "Challenge", "sizes": [50000, 100000], "usd": _IQ_USD,
                   "dd_type": "eod", "min_days": 0, "cons": 0},
            "fn": {"label": "Futures · Challenge ohne Tageslimit", "no_bot": True, "phase": "Challenge", "sizes": [50000, 100000], "usd": _IQ_USD,
                   "no_daily": True, "dd_type": "eod", "min_days": 0, "cons": 0},
            "ff": {"label": "Futures · Funded", "no_bot": True, "phase": "Funded", "sizes": [50000, 100000], "usd": _IQ_USD,
                   "funded": True, "dd_type": "eod", "min_days": 0, "cons": 30},
            "cfd": {"label": "CFD/Krypto · Challenge (MT5)", "phase": "Challenge", "sizes": [10000, 25000, 50000, 100000, 200000],
                    "pct": {"target": 8, "daily": 0, "dd": 6}, "dd_type": "eod", "min_days": 0, "cons": 0, "max_risk": 1.0},
            "cfdf": {"label": "CFD/Krypto · Funded (MT5)", "phase": "Funded", "sizes": [10000, 25000, 50000, 100000, 200000],
                     "pct": {"target": 0, "daily": 0, "dd": 6}, "funded": True, "dd_type": "eod", "min_days": 0, "cons": 30, "max_risk": 0.5},
        },
    },
}
PROP_RISK = {"vorsichtig": 0.25, "normal": 0.5, "offensiv": 1.0}

# $ pro Punkt für eigene Trades aus dem Broker-Import
POINT_VALUE = {"NQ": 20, "MNQ": 2, "ES": 50, "MES": 5, "YM": 5, "MYM": 0.5, "RTY": 50, "M2K": 5,
               "GC": 100, "MGC": 10, "CL": 1000, "MCL": 100, "SI": 5000, "SIL": 1000}
SECRET_FIELDS = ("password", "secret")
SECRET_PATHS = (("topstep", "api_key"), ("backup", "drive_url"), ("tunnel", "ngrok_token"), ("discord", "url"),
                ("discord", "url_trades"), ("discord", "url_bias"), ("discord", "url_errors"))
DISCORD_RE = r"^https://(discord\.com|discordapp\.com|ptb\.discord\.com|canary\.discord\.com)/api/webhooks/\d+/[\w-]+$"
DISCORD_CHANNEL = {"trades": "url_trades", "bias": "url_bias", "errors": "url_errors", "silence": "url_errors"}   # Art -> eigener Kanal
MASK = "••••••••"


def deep_merge(base, patch):
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# ───────────────────────── New-York-Zeit ohne Zusatzpakete ─────────────────────────
def _nth_sunday(year, month, n):
    d = dt.date(year, month, 1)
    d += dt.timedelta(days=(6 - d.weekday()) % 7)
    return d + dt.timedelta(weeks=n - 1)


def ny_time(ts=None):
    """US-Ostküste: Sommerzeit vom 2. Sonntag im März bis 1. Sonntag im November."""
    utc = dt.datetime.fromtimestamp(ts if ts is not None else time.time(), dt.timezone.utc).replace(tzinfo=None)
    y = utc.year
    dst_start = dt.datetime.combine(_nth_sunday(y, 3, 2), dt.time(7))   # 2:00 EST = 7:00 UTC
    dst_end = dt.datetime.combine(_nth_sunday(y, 11, 1), dt.time(6))    # 2:00 EDT = 6:00 UTC
    off = -4 if dst_start <= utc < dst_end else -5
    return utc + dt.timedelta(hours=off)


def trading_day(ts=None):
    """Handelstag wie an der CME und bei den Prop-Firmen: ab 18:00 New York (Mitternacht bei dir) zählt schon der nächste Tag.
    Ein Trade Sonntagabend/nachts gehört so zum Montag – wie im MT5-Kalender."""
    t = ny_time(ts)
    return t.date() + dt.timedelta(days=1) if t.hour >= 18 else t.date()


def de_time(ts=None):
    """Deutsche Zeit (MEZ/MESZ): Sommerzeit vom letzten Sonntag im März bis zum letzten Sonntag im Oktober, je 01:00 UTC."""
    utc = dt.datetime.fromtimestamp(ts if ts is not None else time.time(), dt.timezone.utc).replace(tzinfo=None)
    y = utc.year

    def last_sunday(month):
        d = dt.date(y, month, 31)
        return d - dt.timedelta(days=(d.weekday() + 1) % 7)
    start = dt.datetime.combine(last_sunday(3), dt.time(1))
    end = dt.datetime.combine(last_sunday(10), dt.time(1))
    return utc + dt.timedelta(hours=2 if start <= utc < end else 1)


def in_hours(now_hm, a, b):
    """Liegt die Uhrzeit „HH:MM“ im Fenster a–b (auch über Mitternacht, z. B. 22:00–06:00)?"""
    if not a or not b or a == b:
        return True
    return a <= now_hm < b if a < b else (now_hm >= a or now_hm < b)


def ny_date(ts=None):
    return ny_time(ts).date()


def family(root):
    return INSTR[root].get("mini", root)


def round_tick(price, tick):
    return round(round(price / tick) * tick, 4)


# ───────────────────────── Key Levels & Session-Muster (aus gesammelten Kerzen) ─────────────────────────
def _ny_dt(ms):
    return ny_time(ms / 1000)


def _win(bars, a, b):
    """Kerzen, deren Beginn in [a, b) liegt (NY-Zeit)."""
    return [x for x in bars if a <= x["ny"] < b]


def _range_hl(bs):
    return (max(x["h"] for x in bs), min(x["l"] for x in bs)) if bs else (None, None)


def _first_break(bs, hi, lo):
    """Welche Seite wird zuerst gebrochen? ('oben'|'unten'|None, Uhrzeit, beide Seiten?)"""
    first, when, up, dn = None, None, False, False
    for x in bs:
        u, d = hi is not None and x["h"] > hi, lo is not None and x["l"] < lo
        if (u or d) and first is None:
            first = "oben" if u and not d else "unten" if d and not u else ("oben" if x["c"] >= x["o"] else "unten")
            when = x["ny"].strftime("%H:%M")
        up, dn = up or u, dn or d
    return first, when, up and dn


def summarize_day(bars, day):
    """Alle Levels und Ereignisse eines New-Yorker Handelstags. bars: Kerzen mit Feld 'ny' (datetime)."""
    D = dt.datetime.combine(day, dt.time(0))
    t = lambda h, m=0, d=0: D + dt.timedelta(days=d, hours=h, minutes=m)  # noqa: E731
    prev_days = sorted({x["ny"].date() for x in bars if x["ny"] < D and x["ny"].weekday() < 5
                        and dt.time(9, 30) <= x["ny"].time() < dt.time(16)})
    out = {"day": str(day), "levels": [], "events": {}}
    pd = prev_days[-1] if prev_days else None
    if pd:
        P = dt.datetime.combine(pd, dt.time(0))
        prth = _win(bars, P + dt.timedelta(hours=9, minutes=30), P + dt.timedelta(hours=16))
        if prth:
            h, l = _range_hl(prth)
            out["pdh"], out["pdl"], out["pdc"] = h, l, prth[-1]["c"]
    on = _win(bars, t(18, d=-1), t(9, 30))
    asia = _win(bars, t(20, d=-1), t(0))
    london = _win(bars, t(2), t(5))
    rth = _win(bars, t(9, 30), t(16))
    ib = _win(bars, t(9, 30), t(10, 30))
    mid = _win(bars, t(0), t(0, 30))
    out["onh"], out["onl"] = _range_hl(on)
    out["asia_h"], out["asia_l"] = _range_hl(asia)
    out["lon_h"], out["lon_l"] = _range_hl(london)
    out["ib_h"], out["ib_l"] = _range_hl(ib)
    out["mid_open"] = mid[0]["o"] if mid else None
    out["rth_open"] = rth[0]["o"] if rth else None
    out["rth_bars"] = len(rth)
    out["rth_done"] = bool(rth) and rth[-1]["ny"] >= t(15, 30)
    out["ib_done"] = bool(ib) and ib[-1]["ny"] >= t(10, 15)
    out["lon_done"] = bool(london) and london[-1]["ny"] >= t(4, 45)
    out["asia_done"] = bool(asia) and asia[-1]["ny"] >= t(23, 45, d=-1)
    ev = out["events"]
    # Gap: RTH-Eröffnung gegen Vortagesschluss
    if out.get("pdc") is not None and out["rth_open"] is not None:
        g = out["rth_open"] - out["pdc"]
        ev["gap"] = {"size": round(g, 2), "dir": "hoch" if g > 0 else "runter" if g < 0 else "keins", "filled": False, "when": None}
        for x in rth:
            if (g > 0 and x["l"] <= out["pdc"]) or (g < 0 and x["h"] >= out["pdc"]):
                ev["gap"].update(filled=True, when=x["ny"].strftime("%H:%M"))
                break
    if out["asia_done"]:
        f, w, both = _first_break(_win(bars, t(0), t(16)), out["asia_h"], out["asia_l"])
        ev["asia"] = {"first": f, "when": w, "both": both}
    if out["lon_done"]:
        f, w, both = _first_break(_win(bars, t(5), t(16)), out["lon_h"], out["lon_l"])
        ev["london"] = {"first": f, "when": w, "both": both}
    if out["ib_done"]:
        f, w, both = _first_break(_win(bars, t(10, 30), t(16)), out["ib_h"], out["ib_l"])
        ev["ib"] = {"first": f, "when": w, "both": both}
    if rth and out.get("pdh") is not None:
        ev["pdh"] = next((x["ny"].strftime("%H:%M") for x in rth if x["h"] > out["pdh"]), None)
        ev["pdl"] = next((x["ny"].strftime("%H:%M") for x in rth if x["l"] < out["pdl"]), None)
    if rth and out["mid_open"] is not None:
        ev["mid"] = next((x["ny"].strftime("%H:%M") for x in rth if x["l"] <= out["mid_open"] <= x["h"]), None)
    if rth:
        h, l = _range_hl(rth)
        hi_t = next(x["ny"] for x in rth if x["h"] == h)
        lo_t = next(x["ny"] for x in rth if x["l"] == l)
        ev["hod"], ev["lod"] = hi_t.strftime("%H:%M"), lo_t.strftime("%H:%M")
        ev["rth_close"] = rth[-1]["c"]
    return out


# ───────────────────────── Varianten-Labor: Ausstiegs-Varianten je Signal ─────────────────────────
VARIANTS = {
    "1R": {"tp": 1.0}, "1,5R": {"tp": 1.5}, "2R": {"tp": 2.0}, "3R": {"tp": 3.0},
    "2R + BE": {"tp": 2.0, "be": 1.0}, "3R + BE": {"tp": 3.0, "be": 1.0},
    "Trailing 1R": {"trail": 1.0}, "Bis Session-Ende": {},
    # Ohne feste Regel: wägt nach jeder Kerze anhand ähnlicher früherer Trades ab, ob sich Halten noch lohnt
    "Signal-Ziel + Smart-Ausstieg": {"signal_tp": True, "smart": True},
    # Wägt ab, ob der Stop auf Einstieg (Break-even) gehört, z. B. wenn der Trade zäh wird
    "Signal-Ziel + Smart-BE": {"signal_tp": True, "smart_be": True},
    "Signal-Ziel + Smart-BE + Ausstieg": {"signal_tp": True, "smart": True, "smart_be": True},
}
SMART_EXIT = "Signal-Ziel + Smart-Ausstieg"
SMART_VARS = [k for k, v in VARIANTS.items() if v.get("smart") or v.get("smart_be")]
PAPER_ONLY_VARIANTS = ("Trailing 1R", "Bis Session-Ende")   # brauchen eine Order ohne festes Ziel


def manage_stop(side, entry, risk, stop, best, rule):
    """Neuer Stop nach Break-even-/Trailing-Regel (oder unverändert)."""
    d = 1 if side == "long" else -1
    gain = (best - entry) * d
    new = stop
    if rule.get("be") and gain >= rule["be"] * risk:
        new = max(new, entry) if d > 0 else min(new, entry)
    if rule.get("trail") and gain >= rule["trail"] * risk:
        t = best - d * rule["trail"] * risk
        new = max(new, t) if d > 0 else min(new, t)
    return new


STRAT_NAMES = {"fvg": "FVG", "orderflow": "Orderflow"}

# ───────────────────────── Regel-Finder: Marktlage beim Signal ─────────────────────────
FEATURES = {
    "side": "Richtung", "hour": "Uhrzeit (NY)", "weekday": "Wochentag", "session": "Session",
    "gap": "Opening-Gap", "london": "London-Range", "ib": "Initial Balance", "asia": "Asien-Range",
    "pd": "Lage zum Vortag", "on": "Lage zum Overnight", "mo": "Midnight Open", "ro": "RTH-Open",
    "bias": "Bias der Session", "nconf": "Anzahl Bestätigungen", **{"c_" + k: "Bestätigung " + v["name"] for k, v in CF_FACTORS.items()},
}
WD = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def describe_cond(f, v):
    if f == "bias":
        return {"mit": "mit dem Bias", "gegen": "gegen den Bias", "neutral": "bei neutralem Bias"}.get(v, str(v))
    if f == "nconf":
        return f"{v} Bestätigung{'' if str(v) == '1' else 'en'}"
    if f.startswith("c_") and f[2:] in CF_FACTORS:
        return f"{'mit' if v == 'ja' else 'ohne'} {CF_FACTORS[f[2:]]['name']}"
    if f == "side":
        return "Long" if v == "long" else "Short"
    if f == "hour":
        return f"{v}–{int(v) + 1} Uhr NY"
    if f == "weekday":
        return WD[int(v)] if str(v).isdigit() else v
    if f == "session":
        return TRADING_SESSIONS[v][0] if v in TRADING_SESSIONS else "außerhalb der Sessions"
    if f == "gap":
        return {"hoch": "Gap hoch", "runter": "Gap runter", "keins": "kein Gap"}.get(v, v)
    if f in ("london", "ib", "asia"):
        name = {"london": "London", "ib": "IB", "asia": "Asien"}[f]
        return f"{name} noch nicht gebrochen" if v == "keiner" else f"{name} {v} zuerst gebrochen"
    if f == "pd":
        return {"ueber": "über Vortageshoch", "unter": "unter Vortagestief", "innen": "innerhalb Vortagesrange"}.get(v, v)
    if f == "on":
        return {"ueber": "über Overnight-Hoch", "unter": "unter Overnight-Tief", "innen": "in der Overnight-Range"}.get(v, v)
    if f == "mo":
        return "über Midnight Open" if v == "ueber" else "unter Midnight Open"
    if f == "ro":
        return "über RTH-Open" if v == "ueber" else "unter RTH-Open"
    return f"{f}={v}"


def _ago(sec):
    sec = max(0, int(sec))
    if sec < 90:
        return f"{sec} s"
    if sec < 5400:
        return f"{sec // 60} Min"
    if sec < 172800:
        return f"{sec // 3600} Std"
    return f"{sec // 86400} Tagen"


def _fmt(v, f):
    """Zahl im deutschen Format: 1.234,50 statt 1,234.50."""
    return format(v, f).translate(str.maketrans(",.", ".,"))


def _wd(day):
    return ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")[dt.date.fromisoformat(day).weekday()]


def _mean(x):
    return sum(x) / len(x) if x else 0.0


def _welch_t(a, b):
    """t-Wert für den Unterschied zweier Gruppen. Nutzt die Streuung aller Signale, damit kleine Gruppen
    mit lauter gleichen Ergebnissen (z. B. 8 Verluste in Folge) nicht künstlich sicher wirken."""
    if len(a) < 2 or len(b) < 2:
        return 0.0
    allv = a + b
    m = _mean(allv)
    sd = math.sqrt(sum((x - m) ** 2 for x in allv) / (len(allv) - 1))
    se = sd * math.sqrt(1 / len(a) + 1 / len(b))
    return (_mean(a) - _mean(b)) / se if se > 1e-9 else 0.0


# Alle Strategien des TradingView-Scripts (Name wie im Signal), damit man sie schon vor dem ersten Signal steuern kann
KNOWN_SETUPS = [f"{b} {d}" for b in ("FVG", "iFVG", "Silver Bullet", "ORB", "Sweep", "VWAP") for d in ("Long", "Short")]


class Engine:
    def __init__(self, data_dir):
        os.makedirs(data_dir, exist_ok=True)
        self.lock = threading.RLock()
        self.cfg_path = os.path.join(data_dir, "config.json")
        self.cfg = self._load_cfg()
        self.db = DB(os.path.join(data_dir, "trader.db"))
        self.learn_path = os.path.join(data_dir, "learning.json")
        self.learning = {}
        if os.path.exists(self.learn_path):
            with open(self.learn_path, encoding="utf-8") as f:
                self.learning = json.load(f)
        self.last_msg = None          # Zeitpunkt der letzten TradingView-Nachricht
        self.old_script = None
        self.ticks = {}
        self.data_dir = data_dir
        self.outbox = []              # wartende Discord-Nachrichten (sendet der Server)
        self.discord_state = {"last": None, "error": ""}
        self._notified = {}
        self._silent = False
        self._daystop_day = None   # wird nach dem Laden des Lernstands gesetzt
        self._last_loop = time.time()
        self.paths, self.pm_index, self.pm_info, self.sfit = {}, {}, {}, None
        self._pm_busy = False
        self._ratr_cache, self._smart_pos_cache = {}, {}
        self._conf_cache, self._conf_now, self._late, self.script_v = {}, {}, [], {}
        self._filt_seen = set()
        self._bias, self._bias_st = {}, {}
        self._seen_sig, self._seen_bar, self._dups = {}, {}, {}
        self.disc, self.disc_state, self._disc_sent, self.last_bundle = None, {"busy": False}, set(), 1
        self.last_bar = {}            # Familie (NQ/ES) -> Bar
        self.chart_tf = {}            # Familie -> Kerzenlänge des TradingView-Charts in ms
        self.news_source = lambda: []  # liefert die Termine des Wirtschaftskalenders (setzt der Server)
        self._news_closed = set()
        self.last_tick = {}           # Familie -> {"price", "ts"}: Live-Kurs, solange ein Trade offen ist
        self.broker_status = ""
        self.broker_ok = False
        self._balance_cache = (0, None)
        self.db.on_log = self._on_log
        self._disc_load()
        self._daystop_day = self.learning.get("daystop_day")
        self.broker = BROKERS[self.cfg["broker"]](self.cfg)
        self._connect_broker()
        if int(self.cfg.get("learn_gen") or 0) < self.LEARN_GEN:   # einmalig nach dem Update auf das Bestätigungs-System
            try:
                if self.db.one("SELECT id FROM shadow LIMIT 1") or (self.disc or {}).get("items") or self.learning.get("setups"):
                    self.reset_learning("Update auf das Bestätigungs-System")
                else:   # frische Installation: nichts zu vergessen
                    self.cfg["learn_gen"] = self.LEARN_GEN
                    self._write_cfg(self.cfg)
            except Exception as e:  # noqa: BLE001
                self.db.log(f"Lernstand konnte nicht zurückgesetzt werden: {e}", "error")
        try:
            self._dedupe_history()
        except Exception as e:  # noqa: BLE001
            self.db.log(f"Doppelte Einträge konnten nicht aufgeräumt werden: {e}", "warn")
        self.mt5_link = Mt5Link(self.cfg)
        self.mt5_sources = None   # wird vom Server gesetzt: () -> (Bridge-Quelltext, Chart-Quelltext)
        self.mt5_terms = Mt5Terminals(self.cfg, self.data_dir, lambda: self.mt5_sources())
        self.mt5_terms.link = self.mt5_link   # zum sauberen Schließen über FVG-Bridge
        self._watch_at = 0
        self._ts_cache = {"at": 0}
        self.backup_state = {"last": None, "error": ""}
        self._started = time.time()
        done = os.path.join(self.data_dir, "wiederhergestellt.json")
        if os.path.exists(done):
            try:
                with open(done, encoding="utf-8") as f:
                    info = json.load(f)
                self.db.log(f"Sicherung „{info.get('from')}“ geladen. Der vorherige Stand liegt im Ordner {info.get('old')} "
                            "und als Sicherung in der Liste.", "warn")
                os.remove(done)
            except (OSError, ValueError):
                pass
        self.mt5_copier = Mt5Copier(self.cfg, os.path.join(self.data_dir, "mt5-copytrading.json"))
        threading.Thread(target=self._loop, daemon=True).start()
        threading.Thread(target=self._copy_loop, daemon=True).start()
        _t = threading.Timer(180, lambda: self.learn_paths_async(adopt=self.cfg["learning"].get("auto_adopt", True))); _t.daemon = True; _t.start()
        if time.time() - (self.disc.get("last_run") or 0) > 20 * 3600:
            _t = threading.Timer(1200, self.disc_async); _t.daemon = True; _t.start()   # erst 20 Min nach dem Start (schwere Rechnung)

    # ───────── Konfiguration ─────────
    def _load_cfg(self):
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        if os.path.exists(self.cfg_path):
            with open(self.cfg_path, encoding="utf-8") as f:
                cfg = deep_merge(cfg, json.load(f))
        if cfg.get("public_url") and not re.match(r"^https?://", cfg["public_url"].strip()):
            cfg["public_url"] = ""
        if not cfg.get("update_url") or "QuatratKopf/trading-bot/" in cfg["update_url"]:
            cfg["update_url"] = DEFAULT_UPDATE_URL
        if not cfg["webhook_token"]:
            cfg["webhook_token"] = secrets.token_urlsafe(18)
        # Tradovate wurde mit 3.3.0 entfernt: Zugangsdaten raus, Bot zurück auf Paper (Trades und Kalender bleiben)
        cfg.pop("tradovate", None)
        cfg.pop("own_sync", None)
        if cfg.get("broker") not in BROKERS:
            cfg["broker"] = "paper"
        self._write_cfg(cfg)
        return cfg

    def _write_cfg(self, cfg):
        tmp = self.cfg_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.cfg_path)

    def public_cfg(self):
        c = copy.deepcopy(self.cfg)
        for sec, k in SECRET_PATHS:
            if c.get(sec, {}).get(k):
                c[sec][k] = MASK
        for t in (c.get("mt5") or {}).get("terminals") or []:
            if t.get("password"):
                t["password"] = MASK
        return c

    def update_cfg(self, patch):
        with self.lock:
            for sec, k in SECRET_PATHS:
                part = (patch or {}).get(sec) or {}
                if part.get(k) == MASK:
                    part.pop(k)
            old_pw = {t["id"]: t.get("password", "") for t in (self.cfg.get("mt5") or {}).get("terminals") or []}
            for t in ((patch or {}).get("mt5") or {}).get("terminals") or []:
                if isinstance(t, dict) and (t.get("password") in (MASK, None)):
                    t["password"] = old_pw.get(t.get("id"), "")
            new = deep_merge(self.cfg, patch)
            self._validate_cfg(new)
            broker_changed = new["broker"] != self.cfg["broker"] or new.get("topstep") != self.cfg.get("topstep")
            if new["broker"] != self.cfg["broker"] and self.db.open_positions():
                raise ValueError("Broker kann nur ohne offene Positionen gewechselt werden.")
            if new["auto_mode"] != self.cfg["auto_mode"]:
                self.db.log("Auto-Modus " + ("eingeschaltet" if new["auto_mode"] else "ausgeschaltet: Signale kommen als Vorschlag"))
            if new["paused"] != self.cfg["paused"]:
                self.db.log("Handel pausiert" if new["paused"] else "Handel fortgesetzt", "warn" if new["paused"] else "info")
            self.cfg.clear()
            self.cfg.update(new)
            self._write_cfg(self.cfg)
            if broker_changed:
                self.broker = BROKERS[self.cfg["broker"]](self.cfg)
                self._connect_broker()
            return self.public_cfg()

    @staticmethod
    def _validate_cfg(c):
        s = c["sizing"]
        if s["mode"] not in ("fixed", "risk_usd", "risk_pct"):
            raise ValueError("Unbekannter Größen-Modus")
        if s["contract_type"] not in ("auto", "mini", "micro"):
            raise ValueError("Unbekannter Kontrakttyp")
        for k, lo in (("fixed_qty", 1), ("max_qty", 1)):
            s[k] = int(s[k])
            if s[k] < lo:
                raise ValueError("Kontraktanzahl muss mindestens 1 sein")
        s["risk_usd"] = float(s["risk_usd"])
        s["risk_pct"] = float(s["risk_pct"])
        if not (0 < s["risk_pct"] <= 5):
            raise ValueError("Risiko in % muss zwischen 0 und 5 liegen")
        for fam in ("NQ", "ES"):
            st = c["safe_stop"][fam]
            for k in ("default", "min", "max"):
                st[k] = float(st[k])
            if not (0 < st["min"] <= st["default"] <= st["max"]):
                raise ValueError(f"Safe-Stop {fam}: es muss gelten Min ≤ Standard ≤ Max")
        for k, v in c["setup_rules"].items():
            if v not in ("auto", "an", "aus"):
                raise ValueError(f"Regel für {k} muss auto, an oder aus sein")
        L = c["learning"]
        L["window"], L["min_trades"] = int(L["window"]), int(L["min_trades"])
        L["pause_below_r"], L["half_below_r"] = float(L["pause_below_r"]), float(L["half_below_r"])
        if not (5 <= L["window"] <= 500 and 3 <= L["min_trades"] <= L["window"] and L["pause_below_r"] < L["half_below_r"]):
            raise ValueError("Lernmodul: Fenster 5–500, Mindest-Trades ≤ Fenster, Pause-Schwelle < Halbe-Größe-Schwelle")
        nw = c["news"]
        nw["enabled"], nw["usd_only"], nw["close_before"] = bool(nw["enabled"]), bool(nw["usd_only"]), bool(nw["close_before"])
        nw["before_min"], nw["after_min"] = int(nw["before_min"] or 0), int(nw["after_min"] or 0)
        if not (0 <= nw["before_min"] <= 240 and 0 <= nw["after_min"] <= 240):
            raise ValueError("News-Pause: Minuten vorher/nachher zwischen 0 und 240")
        if nw["impact"] not in ("high", "medium"):
            raise ValueError("News-Pause: Wichtigkeit muss hoch oder mittel sein")
        sc = c.get("session_scale") or {}
        clean_sc = {}
        for k, v in sc.items():
            if v is None:
                continue
            f_, g_ = float(v.get("f", 1)), float(v.get("g", 1))
            if not (0.3 <= f_ <= 1.0 and 0.3 <= g_ <= 1.0):
                raise ValueError("Session-Ziele: Faktoren zwischen 0,3 und 1,0")
            if f_ < 1.0 or g_ < 1.0:
                clean_sc[str(k)[:60]] = {"f": f_, "g": g_, "added": float(v.get("added") or time.time()), "auto": bool(v.get("auto")),
                                         "gain": float(v.get("gain") or 0)}
        c["session_scale"] = clean_sc
        er = c.get("exit_rules") or {}
        c["exit_rules"] = {str(k)[:40]: v for k, v in er.items() if v in VARIANTS}
        rf = c.get("rule_filters") or []
        if not isinstance(rf, list) or len(rf) > 50:
            raise ValueError("Regel-Finder: höchstens 50 Regeln")
        clean = []
        for r in rf:
            if r.get("action") not in ("avoid", "only") or not r.get("conds"):
                raise ValueError("Regel-Finder: ungültige Regel")
            conds = [[str(f), str(v)] for f, v in r["conds"] if f in FEATURES][:3]
            clean.append({"setup": str(r.get("setup", ""))[:40], "conds": conds, "action": r["action"],
                          "label": str(r.get("label", ""))[:160], "added": float(r.get("added") or time.time()),
                          "active": bool(r.get("active", True)), "auto": bool(r.get("auto"))})
        c["rule_filters"] = clean
        ch = c["challenge"]
        for k in ("start_balance", "profit_target", "max_dd", "daily_loss", "consistency_pct", "guard_buffer"):
            ch[k] = float(ch[k] or 0)
            if ch[k] < 0:
                raise ValueError("Fremdkapital: Werte dürfen nicht negativ sein")
        ch["min_days"] = int(ch["min_days"] or 0)
        if ch["dd_type"] not in ("eod", "intraday", "static"):
            raise ValueError("Fremdkapital: unbekannte Drawdown-Art")
        if ch["source"] not in ("alle", "bot", "eigen"):
            raise ValueError("Fremdkapital: unbekannte Trade-Quelle")
        if ch["start_day"] and not re.match(r"^\d{4}-\d{2}-\d{2}$", ch["start_day"]):
            raise ValueError("Fremdkapital: Startdatum als JJJJ-MM-TT")
        if ch["enabled"] and (ch["start_balance"] <= 0 or ch["max_dd"] <= 0):
            raise ValueError("Fremdkapital: Kontogröße und maximaler Drawdown müssen größer als 0 sein")
        dc = c["discord"]
        for k, lbl in (("url", "Haupt-Webhook"), ("url_trades", "Webhook Trades"), ("url_bias", "Webhook Bias"), ("url_errors", "Webhook Fehler")):
            dc[k] = str(dc.get(k) or "").strip()
            if dc[k] and not re.match(DISCORD_RE, dc[k]):
                raise ValueError(f"Discord ({lbl}): bitte die komplette Webhook-URL einfügen (https://discord.com/api/webhooks/…)")
        if dc["enabled"] and not dc["url"]:
            raise ValueError("Discord: zuerst den Haupt-Webhook eintragen (für alles, was keinen eigenen Kanal hat)")
        dc["silence_min"] = max(0, min(600, int(float(dc.get("silence_min") or 0))))
        rk = c["risk"]
        rk["daily_profit_stop"] = float(rk.get("daily_profit_stop") or 0)
        if rk["daily_profit_stop"] < 0 or float(rk["max_daily_loss"] or 0) < 0:
            raise ValueError("Tages-Stopp: Beträge dürfen nicht negativ sein")
        rk["daily_stop_close"] = bool(rk.get("daily_stop_close"))
        if ch["consistency_pct"] > 100:
            raise ValueError("Fremdkapital: Konsistenzregel in % (0–100)")
        pu = (c.get("public_url") or "").strip()
        if pu and not re.match(r"^https?://[^\s/]+\.[^\s]+$", pu):
            raise ValueError("„Eigene feste Adresse“ muss eine Internetadresse sein (https://…). "
                             "Einen ngrok-Schlüssel bitte oben im Bereich TradingView eintragen und dieses Feld leer lassen.")
        tok = ((c.get("tunnel") or {}).get("ngrok_token") or "").strip()
        if tok and tok != MASK:
            if tok.startswith("cr_"):
                raise ValueError("Das ist eine ngrok-Zugangs-ID (beginnt mit cr_), nicht der Authtoken. "
                                 "Den Authtoken findest du im ngrok-Dashboard unter „Your Authtoken“.")
            if len(tok) < 30 or " " in tok:
                raise ValueError("Der ngrok-Authtoken sieht unvollständig aus. Bitte im ngrok-Dashboard unter „Your Authtoken“ komplett kopieren.")
        if c["broker"] not in BROKERS:
            raise ValueError("Unbekannter Broker")
        c["view_accounts"] = [str(x) for x in (c.get("view_accounts") or []) if str(x).isdigit()][:20]
        c["local_no_pw"] = bool(c.get("local_no_pw", True))
        c["manual_trade"] = bool(c.get("manual_trade"))
        try:
            c["stop_mult"] = min(3.0, max(1.0, float(c.get("stop_mult") or 1.0)))
        except (TypeError, ValueError):
            c["stop_mult"] = 1.0
        st = c.get("strategies") or {}
        c["strategies"] = {k: (st.get(k) if st.get(k) in ("echt", "sim", "aus") else dflt)
                           for k, dflt in (("fvg", "echt"), ("orderflow", "sim"))}
        bk = c.setdefault("backup", {})
        bk["enabled"] = bool(bk.get("enabled", True))
        bk["extra_dir"] = str(bk.get("extra_dir") or "").strip().strip('"')
        bk["drive_url"] = str(bk.get("drive_url") or "").strip()
        if bk["drive_url"] and not re.match(r"^https://script\.google\.com/macros/s/[\w-]+/exec$", bk["drive_url"]):
            raise ValueError("Google Drive: Bitte die Web-App-URL einfügen. Sie beginnt mit https://script.google.com/macros/s/ und endet mit /exec.")
        if bk["extra_dir"] and not os.path.isdir(bk["extra_dir"]):
            raise ValueError(f"Sicherung: Ordner „{bk['extra_dir']}“ nicht gefunden. Bitte einen vorhandenen Ordner angeben, z. B. aus OneDrive oder einem USB-Stick.")
        for k, lo, hi in (("keep_daily", 1, 60), ("keep_weekly", 0, 52), ("keep_monthly", 0, 36)):
            try:
                bk[k] = max(lo, min(hi, int(float(bk.get(k) if bk.get(k) is not None else lo))))
            except (TypeError, ValueError):
                raise ValueError("Sicherung: Anzahl als Zahl angeben")
        c["challenge"]["accounts"] = [str(x) for x in (c["challenge"].get("accounts") or []) if str(x).isdigit()][:20]
        tr = []
        for t in c.get("tracked") or []:
            if not isinstance(t, dict):
                continue
            f = PROP_PRESETS.get(t.get("firm"))
            if not f or t.get("program") not in f["programs"] or int(t.get("size") or 0) not in f["programs"][t["program"]]["sizes"]:
                raise ValueError("Meine Konten: Firma, Programm oder Größe ungültig")
            src = str(t.get("source") or "eigen")
            if not (src in ("eigen", "topstep") or re.match(r"^mt5:\d+$", src)):
                raise ValueError("Meine Konten: unbekannte Datenquelle")
            for k in ("start_day", "last_payout"):
                if t.get(k) and not re.match(r"^\d{4}-\d{2}-\d{2}$", str(t[k])):
                    raise ValueError("Meine Konten: Datum als JJJJ-MM-TT")
            tr.append({"id": str(t.get("id") or uuid.uuid4().hex[:8])[:12], "firm": t["firm"], "program": t["program"],
                       "size": int(t["size"]), "source": src, "start_day": str(t.get("start_day") or ""),
                       "last_payout": str(t.get("last_payout") or ""), "payouts": int(t.get("payouts") or 0),
                       "label": str(t.get("label") or "")[:40]})
        c["tracked"] = tr
        m5 = c.setdefault("mt5", {})
        m5["dir"] = str(m5.get("dir") or "").strip().strip('"').rstrip("\\/")
        if m5["dir"] and not os.path.isdir(m5["dir"]):
            raise ValueError(f"MT5-Austausch-Ordner „{m5['dir']}“ nicht gefunden. Den Pfad genau so eintragen, wie ihn FVG-Bridge im MT5-Reiter „Experten“ anzeigt.")
        for fam, dflt in (("NQ", "US100.cash"), ("ES", "US500.cash")):
            m5["sym_" + fam] = str(m5.get("sym_" + fam) or dflt).strip()[:40]
        accs = {}
        for lg, a in (m5.get("accounts") or {}).items():
            if not str(lg).isdigit() or not isinstance(a, dict):
                continue
            try:
                f = float(str(a.get("factor", 1)).replace(",", "."))
            except ValueError:
                raise ValueError(f"MT5-Konto {lg}: Faktor als Zahl eingeben")
            if not 0.01 <= f <= 100:
                raise ValueError(f"MT5-Konto {lg}: Faktor zwischen 0,01 und 100")
            syms = {}
            for fam in ("NQ", "ES"):
                v = str(a.get("sym_" + fam) or "").strip()
                if v and not re.match(r"^[A-Za-z0-9._#\-+!$]{1,40}$", v):
                    raise ValueError(f"MT5-Konto {lg}: Symbolname „{v}“ enthält ungültige Zeichen")
                syms["sym_" + fam] = v
            try:
                cp_ = float(str(a.get("cons_pct") or 0).replace(",", "."))
                ct_ = float(str(a.get("cons_target") or 0).replace(",", "."))
            except ValueError:
                raise ValueError(f"MT5-Konto {lg}: Konsistenzregel als Zahlen eingeben")
            if not 0 <= cp_ <= 100 or ct_ < 0:
                raise ValueError(f"MT5-Konto {lg}: Konsistenz in % (1–100) und Gewinnziel in $ eingeben")
            if a.get("cons_on") and (cp_ <= 0 or ct_ <= 0):
                raise ValueError(f"MT5-Konto {lg}: für die Konsistenzregel Prozent und Gewinnziel eintragen")
            rules = {}
            for k in ("rule_size", "rule_daily", "rule_total", "rule_trade", "rule_target"):
                try:
                    rules[k] = float(str(a.get(k) or 0).replace(",", "."))
                except ValueError:
                    raise ValueError(f"MT5-Konto {lg}: Firmen-Regeln als Zahlen eingeben")
                if rules[k] < 0 or (k != "rule_size" and rules[k] > 100):
                    raise ValueError(f"MT5-Konto {lg}: Firmen-Regeln in % zwischen 0 und 100")
            rules["rules_on"] = bool(a.get("rules_on"))
            rules["rule_trail"] = bool(a.get("rule_trail"))
            if rules["rules_on"] and rules["rule_size"] <= 0:
                raise ValueError(f"MT5-Konto {lg}: für die Firmen-Regeln die Kontogröße eintragen")
            hm_ = a.get("hours_mode") if a.get("hours_mode") in ("all", "sess", "own") else ("sess" if a.get("no_allday") else "all")
            hf_, ht_ = str(a.get("hours_from") or "").strip(), str(a.get("hours_to") or "").strip()
            if hm_ == "own":
                if not (re.match(r"^([01]\d|2[0-3]):[0-5]\d$", hf_) and re.match(r"^([01]\d|2[0-3]):[0-5]\d$", ht_)) or hf_ == ht_:
                    raise ValueError(f"MT5-Konto {lg}: eigene Handelszeit als „von“ und „bis“ eintragen, z. B. 08:00 und 22:00")
            try:
                dw_ = max(0.0, float(str(a.get("day_win") or 0).replace(",", ".")))
                dl_ = max(0.0, float(str(a.get("day_loss") or 0).replace(",", ".")))
            except ValueError:
                raise ValueError(f"MT5-Konto {lg}: Tagesziel und Tagesverlust als Zahl in $ eingeben")
            try:
                ms_ = max(0.0, float(str(a.get("max_spread") or 0).replace(",", ".")))
            except ValueError:
                raise ValueError(f"MT5-Konto {lg}: Max. Spread als Zahl in Punkten eingeben")
            accs[str(lg)] = dict(rules, bot=bool(a.get("bot")), copy=bool(a.get("copy")), factor=f, no_allday=bool(a.get("no_allday")), day_win=dw_, day_loss=dl_,
                                 max_spread=ms_,
                                 hours_mode=hm_, hours_from=hf_, hours_to=ht_,
                                 label=str(a.get("label") or "").strip()[:40],
                                 cons_on=bool(a.get("cons_on")), cons_pct=cp_, cons_target=ct_, **syms)
        m5["accounts"] = accs
        m5["hidden"] = list(dict.fromkeys(str(x) for x in (m5.get("hidden") or []) if str(x).isdigit()))[:200]
        m5["chart_fix"] = bool(m5.get("chart_fix", True))
        if m5.get("spread_buf") not in ("aus", "nacht", "immer"):
            m5["spread_buf"] = "nacht"
        try:
            m5["chart_minutes"] = int(m5.get("chart_minutes") or 5)
        except (TypeError, ValueError):
            m5["chart_minutes"] = 5
        if m5["chart_minutes"] not in (1, 3, 5, 15, 30, 60, 240):
            m5["chart_minutes"] = 5
        terms, seen = [], set()
        for t in m5.get("terminals") or []:
            if not isinstance(t, dict):
                continue
            login, server = str(t.get("login") or "").strip(), str(t.get("server") or "").strip()
            name = str(t.get("name") or "").strip()[:40] or login
            if not login.isdigit():
                raise ValueError(f"MT5-Konto „{name}“: Login ist die Kontonummer (nur Ziffern)")
            if not server or not re.match(r"^[\w.\- ]{2,60}$", server):
                raise ValueError(f"MT5-Konto „{name}“: Server bitte genau wie in den Zugangsdaten eintragen (z. B. FTMO-Demo)")
            if login in seen:
                raise ValueError(f"MT5-Konto {login} ist doppelt eingetragen")
            seen.add(login)
            base = str(t.get("base") or "").strip().strip('"')
            tid = re.sub(r"[^\w-]", "", str(t.get("id") or "")) or uuid.uuid4().hex[:8]
            terms.append({"id": tid[:12], "name": name, "login": login, "password": str(t.get("password") or ""),
                          "server": server, "base": base, "auto": bool(t.get("auto", True))})
        m5["terminals"] = terms
        cc = m5.setdefault("copy", {})
        cc["enabled"], cc["master"] = bool(cc.get("enabled")), str(cc.get("master") or "")
        if cc["enabled"]:
            if not cc["master"]:
                raise ValueError("Copytrading: bitte ein Hauptkonto wählen")
            if accs.get(cc["master"], {}).get("copy"):
                raise ValueError("Copytrading: Das Hauptkonto kann nicht gleichzeitig Kopien empfangen")
        bs = c.setdefault("bias", {})
        if bs.get("mode") not in ("streng", "hinweis", "aus"):
            bs["mode"] = "streng"
        cf = c.setdefault("confluence", {})
        cf["enabled"] = bool(cf.get("enabled", True))
        try:
            cf["min"] = max(1, min(5, int(float(cf.get("min") or 3))))
        except (TypeError, ValueError):
            raise ValueError("Bestätigungen: Mindestzahl als Zahl von 1 bis 5")
        use = cf.get("use") or {}
        cf["use"] = {k: bool(use.get(k, True)) for k in CF_KEYS}
        if cf["enabled"] and cf["min"] > 1 + sum(cf["use"].values()):
            raise ValueError("Bestätigungen: Es sind weniger Bestätigungen angehakt, als mindestens verlangt werden.")
        ses = c["risk"].get("sessions") or {}
        c["risk"]["sessions"] = {k: bool(ses.get(k)) for k in TRADING_SESSIONS}
        c["risk"]["all_day"] = bool(c["risk"].get("all_day"))
        if c["risk"]["enforce_session"] and not any(c["risk"]["sessions"].values()) and not c["risk"]["all_day"]:
            raise ValueError("Bitte mindestens eine Session anhaken, in der der Bot handeln darf.")

    def regenerate_token(self):
        with self.lock:
            self.cfg["webhook_token"] = secrets.token_urlsafe(18)
            self._write_cfg(self.cfg)
            self.db.log("Neue Webhook-URL erzeugt: Alert in TradingView anpassen", "warn")

    def _connect_broker(self):
        try:
            self.broker_status = self.broker.connect()
            self.broker_ok = True
        except BrokerError as e:
            self.broker_status = str(e)
            self.broker_ok = False
            self.db.log(f"Broker-Verbindung: {e}", "error")

    def test_broker(self):
        with self.lock:
            self._connect_broker()
            return {"ok": self.broker_ok, "status": self.broker_status}

    # ───────── Webhook ─────────
    def handle_webhook(self, payload):
        with self.lock:
            self.last_msg = time.time()
            kind = (payload.get("type") or "").lower()
            action = (payload.get("action") or "").lower()
            if kind == "bar":
                return self._on_bar(payload)
            if kind == "tick":
                return self._on_tick(payload)
            if kind == "filtered":
                return self._on_filtered(payload)
            if kind == "exit" or action in ("exit", "close", "flat"):
                return self._on_exit(payload)
            if action in ("buy", "sell", "long", "short"):
                # „test“: true in der Alert-Nachricht → nur prüfen, nie handeln (bei echtem Broker)
                is_test = str(payload.get("test") or "").lower() in ("1", "true", "ja", "yes")
                return self._on_entry(payload, is_test=is_test)
            raise ValueError("Unbekannte Nachricht: 'action' muss buy, sell oder exit sein")

    def _on_filtered(self, p):
        """Setup, das schon in TradingView durch einen Filter (Session, News, Trend, Stop zu groß …) aussortiert wurde.
        Wird nur angezeigt (Chart und Entscheidungen), nie gehandelt und nicht fürs Lernen gezählt."""
        root = self._root(p.get("ticker"))
        fam = family(root)
        side = "long" if str(p.get("action") or "").lower() in ("buy", "long") else "short"
        price, sl = self._num(p.get("price")), self._num(p.get("stopLoss"))
        bt = self._num(p.get("time"))
        why = str(p.get("reason") or "Filter in TradingView")[:160]
        setup = str(p.get("setup") or "Setup")[:40]
        key = (fam, setup, bt)
        if key in self._filt_seen:
            return {"ok": True, "status": "doppelt"}
        self._filt_seen.add(key)
        self.db.add_signal({"id": uuid.uuid4().hex[:10], "ts": time.time(), "ticker": str(p.get("ticker") or "")[:20], "root": root,
                            "side": side, "setup": setup, "entry": price, "sl": sl, "tp": None, "qty": 0, "risk_usd": None,
                            "flags": [], "status": "gefiltert", "reason": "In TradingView gefiltert: " + why,
                            "is_test": 0, "raw": json.dumps(p)[:2000], "bar_time": bt, "confs": ""})
        self.db.log(f"Setup {setup} {fam} in TradingView gefiltert: {why}")
        return {"ok": True, "status": "gefiltert"}

    @staticmethod
    def _root(ticker):
        t = (ticker or "").upper().split(":")[-1]
        for r in ("MNQ", "MES", "NQ", "ES"):
            if t.startswith(r):
                return r
        # CFD-Charts (z. B. US100/NAS100 bei FTMO, Pepperstone, OANDA): wie NQ bzw. ES behandeln
        if re.match(r"^(US100|NAS100|NAS|USTEC|NDX|NSXUSD|USTECH)", t):
            return "NQ"
        if re.match(r"^(US500|SPX500|SPX|SP500|US500CASH|SPXUSD)", t):
            return "ES"
        raise ValueError(f"Symbol {ticker!r} wird nicht unterstützt (NQ, MNQ, ES, MES oder US100/NAS100, US500/SPX500)")

    @staticmethod
    def _num(v):
        if isinstance(v, dict):
            v = v.get("stopPrice", v.get("limitPrice", v.get("price")))
        try:
            f = float(v)
            return f if math.isfinite(f) else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _src_key(ticker, tf):
        """Quelle = Symbol + Zeiteinheit (z. B. „NQ1!@5“): zwei Charts mit gleichem Symbol, aber 1 und 5 Minuten sind zwei Quellen."""
        t = (ticker or "").upper().split(":")[-1].strip()
        try:
            m = int(round(float(tf) / 60000)) if tf else 0
        except (TypeError, ValueError):
            m = 0
        return f"{t}@{m}" if t and m > 0 else t

    @staticmethod
    def _src_tf(key):
        try:
            return int(str(key).split("@")[1])
        except (IndexError, ValueError):
            return 0

    def _bar_source(self, fam, ticker, bar, tf=None):
        """Wechselt die Kerzen-Quelle (z. B. NAS100USD → NQ1!), liegen alte und neue Kerzen auf verschiedenem Preisniveau.
        Dann die alten Kerzen sichern und um den Abstand angleichen, damit kein falscher Kurssprung entsteht.
        Kommen Kerzen abwechselnd von zwei Charts, gilt die zuletzt eingestellte Quelle. Rückgabe False = Kerze ignorieren."""
        t = self._src_key(ticker, tf)
        if not t:
            return True
        src = self.cfg.setdefault("bar_src", {})
        old = src.get(fam)
        if old and "@" not in old and old == t.split("@")[0]:
            old = src[fam] = t        # alte Einstellung ohne Zeiteinheit: still übernehmen, kein Wechsel
            self._write_cfg(self.cfg)
            if ((self.db.one("SELECT COUNT(*) AS n FROM bars WHERE fam=?", (fam,)) or {}).get("n") or 0) < 150:
                # nach einem früheren Hin-und-Her fehlen Kerzen: die gesicherten Kerzen dieser Quelle wieder einsetzen
                self.db.backup_bars(fam, t)
                back = self.db.restore_bars(fam, t, 0.0)
                if back:
                    self.db.log(f"Kerzen für {fam}: {back} gesicherte Kerzen von {self._src_name(t)} wieder eingesetzt.", "warn")
                    self._sum_cache, self._conf_cache, self._conf_now = {}, {}, {}
        if not old:
            src[fam] = t
            self._write_cfg(self.cfg)
            return True
        seen = self.__dict__.setdefault("_src_seen", {})
        seen[(fam, t)] = time.time()
        if old == t:
            return True
        sw = self.cfg.setdefault("bar_switch", {}).get(fam) or {}
        # Die eingestellte Quelle schickt seit 15 Minuten nichts mehr (z. B. dort „Nur Orderflow“ an oder Alarm gelöscht):
        # dann gilt wieder der Chart, der tatsächlich Kerzen liefert
        old_alive = time.time() - seen.get((fam, old), 0) < 15 * 60
        tf_new, tf_old = self._src_tf(t), self._src_tf(old)
        if old_alive and tf_new and tf_old and tf_new != tf_old:
            # Zwei Charts senden gleichzeitig Kerzen mit verschiedener Zeiteinheit: der größere (z. B. 5 Minuten) ist der Haupt-Chart
            if tf_new < tf_old:
                self._two_src_warn(t, old)
                return False
        elif old_alive and time.time() - (sw.get("at") or 0) < 6 * 3600 and sw.get("from") == t:
            # gerade erst umgestellt und jetzt wieder Kerzen der alten Quelle: zwei Charts senden gleichzeitig
            self._two_src_warn(t, old)
            return False
        if old.split("@")[0] == t.split("@")[0]:
            # gleiches Symbol, nur andere Zeiteinheit: gleiches Preisniveau, Kerzen bleiben, nur die Quelle wechselt
            self.db.log(f"Kerzen-Quelle für {fam}: {self._src_name(old)} → {self._src_name(t)} (gleiches Symbol, Kerzen bleiben).", "warn")
            src[fam] = t
            self.cfg["bar_switch"][fam] = {"at": time.time(), "from": old, "to": t, "delta": 0}
            self._write_cfg(self.cfg)
            self._sum_cache, self._conf_cache, self._conf_now = {}, {}, {}
            return True
        last = self.db.one("SELECT t, c FROM bars WHERE fam=? ORDER BY t DESC LIMIT 1", (fam,))
        gap_ok = last and bar.get("time") and 0 < bar["time"] - last["t"] <= 20 * 60000
        delta = round(bar["open"] - last["c"], 2) if gap_ok else None
        n = self.db.backup_bars(fam, old)   # erst sichern, dann ändern
        on, tn = self._src_name(old), self._src_name(t)
        back = self.db.restore_bars(fam, t, delta)
        if back:
            # Diese Quelle hat schon einmal Kerzen geliefert: ihre gesicherten Kerzen wieder einsetzen (keine 150 neuen Kerzen nötig)
            if delta is not None:
                self.db.shift_open(fam, delta)
            msg = (f"Kerzen-Quelle für {fam} gewechselt: {on} → {tn}. Die Kerzen von {on} sind gesichert, die früher gesicherten "
                   f"{back} Kerzen von {tn} sind wieder eingesetzt" + (" und die Lücke mit angeglichenen Kerzen gefüllt." if delta is not None else "."))
        elif delta is not None:
            self.db.shift_bars(fam, delta)
            self.db.shift_open(fam, delta)
            msg = (f"Kerzen-Quelle für {fam} gewechselt: {on} → {tn}. Die bisherigen {n} Kerzen sind gesichert und um "
                   f"{delta:+.2f} Punkte an das neue Preisniveau angeglichen (kein falscher Kurssprung).")
        else:
            self.db.hide_bars(fam)
            msg = (f"Kerzen-Quelle für {fam} gewechselt: {on} → {tn}. Die bisherigen {n} Kerzen sind gesichert und werden nicht mehr "
                   "benutzt (Abstand nicht sicher messbar). Bestätigungen und Bias brauchen jetzt etwa 150 neue Kerzen.")
        self.db.log(msg, "warn")
        self.notify("errors", "Kerzen-Quelle gewechselt", msg, "info")
        src[fam] = t
        self.cfg["bar_switch"][fam] = {"at": time.time(), "from": old, "to": t, "delta": delta}
        self._write_cfg(self.cfg)
        self._sum_cache, self._conf_cache, self._conf_now = {}, {}, {}
        self.ticks[fam] = []            # Live-Kurse der alten Quelle verwerfen
        self.last_tick.pop(fam, None)
        return True

    @staticmethod
    def _src_name(key):
        t, _, m = str(key).partition("@")
        return f"{t} ({m} Min)" if m else t

    def _two_src_warn(self, t, old):
        if time.time() - getattr(self, "_two_src_note", 0) > 1800:
            self._two_src_note = time.time()
            self.db.log(f"Kerzen kommen von zwei TradingView-Charts ({self._src_name(t)} und {self._src_name(old)}). Die App nutzt nur "
                        f"{self._src_name(old)}. Im anderen Chart im Script „Nur Orderflow“ anhaken oder den Alarm dort löschen.", "warn")

    def _second_chart(self, fam, p):
        """Kommt ein Signal von einem anderen Chart als dem Haupt-Chart (der gerade die Kerzen liefert)? Dann Name des Charts, sonst None."""
        main = (self.cfg.get("bar_src") or {}).get(fam)
        if not main or "@" not in main or not p.get("tf"):
            return None
        k = self._src_key(p.get("ticker"), p.get("tf"))
        alive = time.time() - self.__dict__.get("_src_seen", {}).get((fam, main), 0) < 15 * 60
        return self._src_name(k) if k and k != main and alive else None

    def _on_bar(self, p):
        fam = family(self._root(p.get("ticker")))
        bar = {k: self._num(p.get(k)) for k in ("open", "high", "low", "close")}
        if None in bar.values():
            raise ValueError("Bar-Nachricht unvollständig")
        bar["time"] = self._num(p.get("time"))
        if p.get("sv") is not None:   # Script-Version zählt auch, wenn die Kerze selbst ignoriert wird
            self.script_v[fam] = int(self._num(p.get("sv")) or 0)
        if not self._bar_source(fam, p.get("ticker"), bar, p.get("tf")):
            return {"ok": True, "type": "bar", "status": "andere Quelle"}
        bar["ts"] = time.time()
        bar["time"] = self._num(p.get("time"))
        if bar["time"]:
            bk = (fam, bar["time"], bar["close"], len(p.get("m1") or []), len(p.get("bars") or []))
            if bk == self._seen_bar.get(fam) and bar["ts"] - self._seen_bar.get((fam, "ts"), 0) < 120:
                self._dup_note("Eine Kerze")
                return {"ok": True, "type": "bar", "status": "doppelt"}
            self._seen_bar[fam], self._seen_bar[(fam, "ts")] = bk, bar["ts"]
        tf = self._num(p.get("tf"))
        if tf and tf > 0:
            self.chart_tf[fam] = tf
        self.last_bar[fam] = bar
        if bar["time"]:
            try:
                self.db.add_bar(fam, bar["time"], bar["open"], bar["high"], bar["low"], bar["close"])
            except Exception as e:  # noqa: BLE001
                self.db.log(f"Kerze nicht gespeichert: {e}", "warn")
        self.old_script = None if "bars" in p else time.time()   # altes Script schickt jede Kerze einzeln
        # Gebündelte Kerzen (TradingView schickt ohne offenen Trade mehrere Kerzen in einer Nachricht, spart Anfragen)
        extra = []
        for r in (p.get("bars") or [])[:12] if isinstance(p.get("bars"), list) else []:
            if isinstance(r, list) and len(r) >= 5:
                vals = [self._num(x) for x in r[:5]]
                if None not in vals and vals[0] != bar["time"]:
                    extra.append(vals)
        for t_, o_, h_, l_, c_ in sorted(extra):
            try:
                self.db.add_bar(fam, t_, o_, h_, l_, c_)
            except Exception:  # noqa: BLE001
                pass
        subs = []
        for r in (p.get("m1") or [])[:240] if isinstance(p.get("m1"), list) else []:
            if isinstance(r, list) and len(r) >= 5:
                vals = [self._num(x) for x in r[:5]]
                if None not in vals:
                    subs.append(vals)
        subs.sort(key=lambda r: r[0])
        if subs:
            try:
                self.db.add_bars1(fam, subs)
            except Exception as e:  # noqa: BLE001
                self.db.log(f"1-Minuten-Kerzen nicht gespeichert: {e}", "warn")
            # Stop/Ziel minutengenau prüfen statt nur mit der großen Kerze
            for t_, o_, h_, l_, c_ in subs:
                self._process_bar(fam, {"time": t_, "open": o_, "high": h_, "low": l_, "close": c_, "ts": bar["ts"], "len": 60000})
        else:
            tf_ = self.chart_tf.get(fam) or 300000
            for t_, o_, h_, l_, c_ in sorted(extra):
                self._process_bar(fam, {"time": t_, "open": o_, "high": h_, "low": l_, "close": c_, "ts": bar["ts"], "len": tf_})
            bar["len"] = tf_
            self._process_bar(fam, bar)
        self.last_bundle = len(extra) + 1
        self.script_v[fam] = int(self._num(p.get("sv")) or 0)
        self._late_run(fam)
        try:
            self._disc_live(fam)
        except Exception as e:  # noqa: BLE001  ein Fehler im Strategie-Finder darf den Handel nie stören
            self.db.log(f"Strategie-Finder: Live-Prüfung fehlgeschlagen ({e})", "warn")
        return {"ok": True, "type": "bar", "m1": len(subs), "bars": len(extra) + 1}

    def _on_tick(self, p):
        """Live-Kurs aus TradingView (alle ~20 s, solange die Strategie im Trade ist)."""
        fam = family(self._root(p.get("ticker")))
        price = self._num(p.get("price"))
        if price is None:
            raise ValueError("Kurs fehlt")
        self.last_tick[fam] = {"price": price, "ts": time.time(), "time": self._num(p.get("time"))}
        tl = self.ticks.setdefault(fam, [])   # für die laufende Kerze im Chart
        tl.append((time.time() * 1000, price))
        while tl and tl[0][0] < (time.time() - 6 * 3600) * 1000:
            tl.pop(0)
        if self.broker.name == "paper":   # Stop/Ziel sofort prüfen statt erst zum Kerzenschluss
            for pos in self.db.open_positions():
                if family(pos["root"]) != fam or pos["broker"] != "paper" or time.time() - pos["opened"] < 5:
                    continue
                long_ = pos["side"] == "long"
                if (price <= pos["sl"]) if long_ else (price >= pos["sl"]):
                    self.db.update_position(pos["id"], exit_bar=(p.get("time") or time.time() * 1000))
                    self._finish(pos, pos["sl"], "Stop-Loss", slip=True)
                elif pos["tp"] and ((price >= pos["tp"]) if long_ else (price <= pos["tp"])):
                    self.db.update_position(pos["id"], exit_bar=(p.get("time") or time.time() * 1000))
                    self._finish(pos, pos["tp"], "Ziel erreicht", slip=False)
        return {"ok": True, "type": "tick"}

    def _process_bar(self, fam, bar):
        try:
            self._ghost_bar(fam, bar)
        except Exception as e:  # noqa: BLE001  Nachverfolgung darf den Handel nie stören
            self.db.log(f"Nachverfolgung fehlgeschlagen: {e}", "warn")
        try:
            self._sim_bar(fam, bar)
        except Exception as e:  # noqa: BLE001
            self.db.log(f"Simulation: Nachverfolgung fehlgeschlagen: {e}", "warn")
        for sh in self.db.open_shadows():
            if sh["fam"] != fam or not self._bar_after(sh, bar):
                continue
            long_ = sh["side"] == "long"
            if (bar["low"] <= sh["sl"]) if long_ else (bar["high"] >= sh["sl"]):
                self._close_shadow(sh, sh["sl"])
            elif (bar["high"] >= sh["tp"]) if long_ else (bar["low"] <= sh["tp"]):
                self._close_shadow(sh, sh["tp"])
        bar_ny = ny_time(bar["time"] / 1000) if bar.get("time") else None
        if bar_ny:
            for sh in self.db.open_shadows():
                if sh["fam"] == fam and bar_ny >= self._session_end(sh):
                    self._close_shadow(sh, bar["open"])
        for v in self.db.open_variants():
            if v["fam"] != fam or not self._bar_after(v, bar):
                continue
            if bar_ny and bar_ny >= self._session_end(v):
                self._close_variant(v, bar["open"])   # alles, was noch offen ist, endet mit der New-York-Session
                continue
            long_ = v["side"] == "long"
            if (bar["low"] <= v["stop"]) if long_ else (bar["high"] >= v["stop"]):
                self._close_variant(v, v["stop"])
                continue
            if v["tp"] is not None and ((bar["high"] >= v["tp"]) if long_ else (bar["low"] <= v["tp"])):
                self._close_variant(v, v["tp"])
                continue
            best = max(v["best"], bar["high"]) if long_ else min(v["best"], bar["low"])
            vr = VARIANTS.get(v["var"], {})
            stop = v["stop"]
            if (vr.get("smart") or vr.get("smart_be")) and self._chart_close(fam, bar):
                dec = self._smart_for(v, bar, v["entry"], v["risk"], v["stop"], v["tp"], best, v["setup"], fam, v["side"], v["shadow_id"],
                                      want_be=bool(vr.get("smart_be")))
                if dec and dec["exit"] and vr.get("smart"):
                    self._close_variant(v, bar["close"])
                    continue
                if dec and dec["be"] and vr.get("smart_be"):
                    stop = v["entry"]
            stop = manage_stop(v["side"], v["entry"], v["risk"], stop, best, vr)
            if best != v["best"] or stop != v["stop"]:
                self.db.update_variant(v["id"], best=best, stop=stop)
        # Break-even/Trailing für Bot-Positionen mit übernommenem Ausstieg (wirkt ab der nächsten Kerze)
        for pos in self.db.open_positions():
            rule = dict(VARIANTS.get(pos.get("mgmt") or "") or {})
            if not self.cfg.get("early_exit", True):
                rule.pop("smart", None)        # vorzeitiges Schließen abgeschaltet
            if not self.cfg.get("stop_follow", True):
                for k in ("be", "trail", "smart_be"):
                    rule.pop(k, None)          # Stop bleibt, wo er ist
            if not rule or not (rule.get("be") or rule.get("trail") or rule.get("smart") or rule.get("smart_be")) \
                    or family(pos["root"]) != fam or not self._bar_after(pos, bar):
                continue
            long_ = pos["side"] == "long"
            if (bar["low"] <= pos["sl"]) if long_ else (bar["high"] >= pos["sl"]):
                continue   # Stop wird gleich ausgelöst bzw. vom Broker ausgeführt
            if pos["tp"] and ((bar["high"] >= pos["tp"]) if long_ else (bar["low"] <= pos["tp"])):
                continue   # Ziel wird gleich ausgelöst
            risk = abs(pos["entry"] - (pos["initial_sl"] or pos["sl"]))
            prev = pos.get("best") or pos["entry"]
            best = max(prev, bar["high"]) if long_ else min(prev, bar["low"])
            dec = None
            if (rule.get("smart") or rule.get("smart_be")) and self._chart_close(fam, bar):
                dec = self._smart_for(pos, bar, pos["entry"], risk, pos["sl"], pos["tp"], best, pos["setup"], fam, pos["side"],
                                      want_be=bool(rule.get("smart_be")))
            why = "Smart-Ausstieg: " + dec["text"] if dec and dec["exit"] and rule.get("smart") else None
            if why:
                try:
                    if bar.get("time"):
                        self.db.update_position(pos["id"], exit_bar=bar["time"])
                    self._close(pos, bar["close"], why)
                    self.db.log(f"{pos['side'].upper()} {pos['qty']}× {pos['root']} vorzeitig geschlossen · {why}")
                except ValueError as e:
                    self.db.log(f"Smart-Ausstieg fehlgeschlagen: {e}", "error")
                continue
            base_sl = pos["entry"] if dec and dec["be"] and rule.get("smart_be") else pos["sl"]
            new = round_tick(manage_stop(pos["side"], pos["entry"], risk, base_sl, best, rule), INSTR[pos["root"]]["tick"])
            if new != pos["sl"]:
                try:
                    self.broker.modify_stop(pos, new)
                    self.db.update_position(pos["id"], sl=new, best=best)
                    self.db.log(f"Stop {pos['root']} nachgezogen auf {new:.2f} · " + (dec["be_text"] if dec and dec["be"] and base_sl != pos["sl"] else pos["mgmt"]))
                except BrokerError as e:
                    self.db.log(f"Stop nachziehen fehlgeschlagen: {e}", "error")
            elif best != prev:
                self.db.update_position(pos["id"], best=best)
        if self.broker.name == "paper":
            for pos in self.db.open_positions():
                if family(pos["root"]) != fam or pos["broker"] != "paper" or not self._bar_after(pos, bar):
                    continue
                long_ = pos["side"] == "long"
                hit_sl = bar["low"] <= pos["sl"] if long_ else bar["high"] >= pos["sl"]
                hit_tp = pos["tp"] and (bar["high"] >= pos["tp"] if long_ else bar["low"] <= pos["tp"])
                if (hit_sl or hit_tp) and bar.get("time"):
                    self.db.update_position(pos["id"], exit_bar=bar["time"])   # für den Chart: Ausstieg an der richtigen Kerze
                if hit_sl:   # beide in einer Kerze: konservativ als Stop werten
                    self._finish(pos, pos["sl"], "Stop-Loss", slip=True)
                elif hit_tp:
                    self._finish(pos, pos["tp"], "Ziel erreicht", slip=False)

    def _bar_after(self, obj, bar):
        """Die Kerze, auf der das Signal entstand, darf den Trade nicht auslösen.
        Bei 1-Minuten-Kerzen zählen erst die Minuten nach dem Schluss der Signal-Kerze."""
        if bar.get("time") and obj.get("bar_time"):
            fam = obj.get("fam") or family(obj["root"])
            tf = self.chart_tf.get(fam)
            return bar["time"] >= obj["bar_time"] + tf if tf else bar["time"] > obj["bar_time"]
        return bar["ts"] - obj["opened"] > 20

    def _on_exit(self, p):
        root = self._root(p.get("ticker"))
        fam = family(root)
        if not self.cfg["follow_tv_exits"]:
            return {"ok": True, "ignored": "TradingView-Exits sind deaktiviert"}
        price = self._num(p.get("price")) or (self.last_bar.get(fam) or {}).get("close")
        setup = str(p.get("setup") or "")
        for sh in self.db.open_shadows():
            if sh["fam"] == fam and price and (not setup or sh["setup"] == setup):
                self._close_shadow(sh, price)
        n = 0
        for pos in self.db.open_positions():
            if family(pos["root"]) == fam and (not setup or pos["setup"] == setup):
                self._close(pos, price, "Exit-Signal TradingView")
                n += 1
        for s in self.db.pending():
            if family(s["root"]) == fam and (not setup or s["setup"] == setup):
                self.db.update_signal(s["id"], status="verfallen", reason="Strategie hat den Trade bereits beendet")
        return {"ok": True, "closed": n}

    # ───────── Einstieg ─────────
    def _dedupe_history(self):
        """Einmalig: Signale, die doppelt ankamen und doppelt erfasst wurden, auf einen Eintrag zusammenführen
        (samt Schatten-Trades, damit das Lernmodul nicht jedes Signal zweimal zählt). Echte Trades bleiben unberührt."""
        if int(self.cfg.get("dedupe_gen") or 0) >= 1:
            return
        rows = self.db.rows("SELECT id, ts, root, side, setup, bar_time, entry, sl, status FROM signals WHERE is_test=0 ORDER BY ts")
        best, drop = {}, []
        rank = {"ausgeführt": 0, "wird ausgeführt": 0, "offen": 1}
        for r in rows:
            if not r["bar_time"]:
                continue
            key = (r["root"], r["side"], r["setup"], r["bar_time"], r["entry"], r["sl"])
            b = best.get(key)
            if b is None:
                best[key] = r
            elif abs(r["ts"] - b["ts"]) < 900:
                keep, lose = (b, r) if rank.get(b["status"], 2) <= rank.get(r["status"], 2) else (r, b)
                if rank.get(lose["status"], 2) == 0:
                    continue   # beide wurden ausgeführt: nichts anfassen
                best[key] = keep
                drop.append(lose["id"])
        for sid in drop:
            for sh in self.db.rows("SELECT id FROM shadow WHERE signal_id=?", (sid,)):
                self.db._exec("DELETE FROM variants WHERE shadow_id=?", (sh["id"],))
            self.db._exec("DELETE FROM shadow WHERE signal_id=?", (sid,))
            self.db._exec("DELETE FROM signals WHERE id=?", (sid,))
        self.cfg["dedupe_gen"] = 1
        self._write_cfg(self.cfg)
        if drop:
            self.db.log(f"Aufgeräumt: {len(drop)} doppelt erfasste Signale samt Schatten-Trades entfernt")

    def _dup_note(self, what):
        """Doppelt angekommene Nachrichten zählen (für den Gesundheits-Check) und einmal am Tag ins Protokoll schreiben."""
        day = str(ny_date())
        d = self._dups if self._dups.get("day") == day else {"day": day, "n": 0, "last": 0}
        d["n"] += 1
        d["last"] = time.time()
        if d["n"] == 1:
            self.db.log(f"{what} aus TradingView kam doppelt an und wurde nur einmal verarbeitet. Wahrscheinlich sind dort zwei Alarme "
                        "für dieselbe Strategie aktiv – bitte den älteren löschen.", "warn")
        self._dups = d

    def _bar_in(self, fam, bt):
        """Ist die Kerze mit Öffnungszeit bt schon gespeichert (als Chart-Kerze oder vollständig in 1-Minuten-Kerzen)?"""
        if ((self.db.one("SELECT MAX(t) AS t FROM bars WHERE fam=?", (fam,)) or {}).get("t") or 0) >= bt:
            return True
        tf = self.chart_tf.get(fam) or 300000
        return ((self.db.one("SELECT MAX(t) AS t FROM bars1 WHERE fam=?", (fam,)) or {}).get("t") or 0) >= bt + tf - 60000

    def _late_run(self, fam=None, force=False):
        """Zurückgestellte Signale auswerten, sobald ihre Signal-Kerze da ist (oder die Wartezeit um ist)."""
        if not self._late:
            return
        keep = []
        for x in self._late:
            if self._bar_in(x["fam"], x["bt"]) or time.time() >= x["until"] or force:
                try:
                    self._on_entry(dict(x["p"], _late=1))
                except Exception as e:  # noqa: BLE001
                    self.db.log(f"Zurückgestelltes Signal konnte nicht verarbeitet werden: {e}", "error")
            else:
                keep.append(x)
        self._late = keep

    def _on_entry(self, p, is_test=False):
        action = p["action"].lower()
        side = "long" if action in ("buy", "long") else "short"
        sig_root = self._root(p.get("ticker"))
        fam = family(sig_root)
        # Dasselbe Signal kommt doppelt an (z. B. zwei aktive Alarme in TradingView): nur einmal verarbeiten.
        if not is_test and not p.get("_late"):
            dk = (fam, side, str(p.get("setup") or ""), self._num(p.get("time")), self._num(p.get("price")), self._num(p.get("stopLoss")))
            now_ = time.time()
            self._seen_sig = {k: v for k, v in self._seen_sig.items() if now_ - v < 900}
            if dk in self._seen_sig:
                self._dup_note("Signal")
                return {"ok": True, "status": "doppelt", "reason": "Dasselbe Signal kam schon an und wird nicht noch einmal verarbeitet"}
            self._seen_sig[dk] = now_
        # Die Signal-Kerze kommt oft erst Sekunden nach dem Signal an. Für die Bestätigungen kurz darauf warten.
        bt_ = self._num(p.get("time"))
        if (not is_test and not p.get("_late") and not isinstance(p.get("_confs"), dict) and self.cfg["confluence"]["enabled"]
                and (self.cfg.get("strategies") or {}).get(self.strat_of(p.get("setup")), "echt") == "echt"   # Simulation wartet nicht
                and bt_ and abs(bt_ / 1000 - time.time()) < 1800 and len(self._late) < 20):
            if not self._bar_in(fam, bt_):
                self._late.append({"p": dict(p), "fam": fam, "bt": bt_, "until": time.time() + 20})
                return {"ok": True, "status": "wartet", "reason": "wartet kurz auf die Signal-Kerze, dann werden die Bestätigungen geprüft"}
        price = self._num(p.get("price")) or (self.last_bar.get(fam) or {}).get("close")
        sid = uuid.uuid4().hex[:10]
        base = {"id": sid, "ts": time.time(), "ticker": p.get("ticker", ""), "root": fam, "side": side,
                "setup": str(p.get("setup") or p.get("comment") or "Signal")[:40], "is_test": int(is_test),
                "raw": json.dumps(p)[:2000], "entry": price, "bar_time": self._num(p.get("time"))}
        if price is None:
            base.update(status="blockiert", reason="Kein Preis im Signal")
            self.db.add_signal(base)
            return {"ok": False, "status": "blockiert", "reason": base["reason"]}

        sl, tp, flags = self._safe_stop(fam, side, price, self._num(p.get("stopLoss") or p.get("sl")),
                                         self._num(p.get("takeProfit") or p.get("tp")))
        sm = float(self.cfg.get("stop_mult") or 1.0)
        if sm > 1.0 and not is_test:
            # Stop-Check: Stop weiter weg (gegen Stop-Hunts), Ziel bleibt, die Größe passt sich über das $-Risiko an
            d_ = 1 if side == "long" else -1
            dist = abs(price - sl) * sm
            mx = float(self.cfg["safe_stop"][fam]["max"])
            sl = round_tick(price - d_ * min(dist, mx), INSTR[fam]["tick"])
            flags = flags + [f"Stop × {sm:g}".replace(".", ",") + (" (Safe-Stop-Maximum)" if dist > mx else "")]
        # Strategie (FVG oder Orderflow): je nach Einstellung echt handeln, nur simulieren oder ignorieren
        strat = self.strat_of(base["setup"])
        mode = (self.cfg.get("strategies") or {}).get(strat, "echt")
        other = self._second_chart(fam, p) if not is_test and strat == "fvg" and mode == "echt" else None
        if other:
            main = self._src_name(self.cfg["bar_src"][fam])
            base.update(status="blockiert", reason=f"Signal vom zweiten Chart {other}: echte FVG-Trades kommen nur vom Haupt-Chart {main}. "
                                                    f"Im Chart {other} im Script „Nur Orderflow“ anhaken")
            self.db.add_signal(base)
            if time.time() - getattr(self, "_second_note", 0) > 1800:
                self._second_note = time.time()
                self.db.log(base["reason"], "warn")
            return {"ok": False, "status": "blockiert", "reason": base["reason"]}
        if not is_test and mode in ("sim", "aus"):
            name = STRAT_NAMES[strat]
            if mode == "aus":
                base.update(status="blockiert", reason=f"Strategie {name} ist ausgeschaltet (Einstellungen → Strategien)")
                self.db.add_signal(base)
                return {"ok": False, "status": "blockiert", "reason": base["reason"]}
            base.update(status="simuliert", sl=sl, tp=tp, qty=0, flags=[],
                        reason=f"Nur simuliert (Strategie {name}: Simulation) – keine echte Order")
            self.db.add_signal(base)
            self.db.add_sim({"id": uuid.uuid4().hex[:10], "signal_id": sid, "strat": strat, "setup": base["setup"], "fam": fam,
                             "side": side, "entry": price, "sl": sl, "tp": tp, "opened": time.time(), "status": "offen",
                             "bar_time": base["bar_time"], "reason": str(p.get("why") or "")[:160], "tf": self._num(p.get("tf"))})
            self.db.log(f"Simulation {name}: {side.upper()} {fam} @ {price:.2f} · Stop {sl:.2f} · Ziel {tp:.2f} ({base['setup']})")
            return {"ok": True, "status": "simuliert", "id": sid}
        sig_ts = base["bar_time"] / 1000 if base["bar_time"] and abs(base["bar_time"] / 1000 - time.time()) < 400 * 86400 else None
        try:
            ctx = self.context(fam, side, price, sig_ts)
        except Exception as e:  # noqa: BLE001
            ctx = {"side": side}
            self.db.log(f"Marktlage nicht bestimmbar: {e}", "warn")
        # Bestätigungen: welche unabhängigen Gründe sprechen gerade für diesen Trade?
        cf = p.get("_confs") if isinstance(p.get("_confs"), dict) else self._conf_eval(fam, side, base["setup"], base["bar_time"] if sig_ts else None)
        cf_n = len(cf["keys"]) + (1 if cf.get("trigger") else 0)
        base["confs"] = ",".join((["~" + cf["trigger"]] if cf.get("trigger") else []) + cf["keys"])
        if cf.get("ok"):
            ctx["nconf"] = str(min(cf_n, 5))
            for k_ in CF_KEYS:
                ctx["c_" + k_] = "ja" if k_ in cf["keys"] else "nein"
            if cf.get("mss_art"):
                ctx["mss_art"] = cf["mss_art"]
        # Bias: die Tagesrichtung aus der Analyse zu Beginn der Session
        bias, b_mode = None, self.cfg["bias"]["mode"]
        if b_mode != "aus" and not is_test:
            bias = self._bias_get(fam)
            if bias:
                ctx["bias"] = "neutral" if not bias["dir"] else "mit" if bias["dir"] == (1 if side == "long" else -1) else "gegen"
        if not is_test:
            now_ny = ny_time(sig_ts)
            shid = uuid.uuid4().hex[:10]
            self.db.add_shadow({"id": shid, "signal_id": sid, "setup": base["setup"], "fam": fam,
                                "side": side, "entry": price, "sl": sl, "tp": tp, "opened": time.time(),
                                "status": "offen", "ny_hour": now_ny.hour, "ny_weekday": now_ny.weekday(),
                                "bar_time": base["bar_time"], "ctx": json.dumps(ctx)})
            risk = abs(price - sl)
            if risk > 0:
                d = 1 if side == "long" else -1
                self.db.add_variants([{
                    "id": uuid.uuid4().hex[:12], "shadow_id": shid, "setup": base["setup"], "fam": fam, "side": side,
                    "var": k, "entry": price, "stop": sl, "risk": risk,
                    "tp": tp if v.get("signal_tp") else price + d * v["tp"] * risk if v.get("tp") else None, "best": price,
                    "opened": time.time(), "status": "offen", "bar_time": base["bar_time"]} for k, v in VARIANTS.items()])
        # Session-Ziele: Stop/Ziel an die übliche Bewegung der Session anpassen (gelernt, nur wenn bewährt)
        sc = self._session_scale_for(base["setup"], session_of(ny_time(sig_ts)))
        if sc and not is_test:
            d_ = 1 if side == "long" else -1
            tick_ = INSTR[fam]["tick"]
            sl0, tp0 = sl, tp
            sl = round_tick(price - d_ * max(abs(price - sl0) * sc["g"], self.cfg["safe_stop"][fam]["min"]), tick_)
            tp = round_tick(price + d_ * abs(tp0 - price) * sc["f"], tick_)
            flags.append(f"Session-Ziele: Stop {abs(price - sl) / tick_:.0f} statt {abs(price - sl0) / tick_:.0f} Ticks, "
                         f"Ziel {abs(tp - price) / tick_:.0f} statt {abs(tp0 - price) / tick_:.0f} Ticks")
        # Vom Varianten-Labor übernommener Ausstieg für diese Strategie
        mgmt = (self.cfg.get("exit_rules") or {}).get(base["setup"])
        if mgmt in VARIANTS and not (mgmt in PAPER_ONLY_VARIANTS and self.broker.name != "paper"):
            v = VARIANTS[mgmt]
            d = 1 if side == "long" else -1
            tick = INSTR[fam]["tick"]
            tp = tp if v.get("signal_tp") else round_tick(price + d * v["tp"] * abs(price - sl), tick) if v.get("tp") else None
            base["mgmt"] = mgmt
            flags.append(f"Ausstieg {mgmt} (Varianten-Labor)")
        sized = self._size(fam, price, sl)
        base.update(sl=sl, tp=tp, flags=flags)
        if isinstance(sized, str):
            base.update(status="blockiert", reason=sized)
            self.db.add_signal(base)
            self.db.log(f"Signal {side.upper()} {fam} blockiert: {sized}", "warn")
            return {"ok": False, "status": "blockiert", "reason": sized}
        root, qty, risk_usd = sized
        sess_now = session_of(ny_time(sig_ts))
        rule = self.setup_rule(base["setup"], sess_now)
        if rule == "halbe Größe" and qty > 1:
            qty = qty // 2
            risk_usd = round(qty * abs(price - sl) * INSTR[root]["pv"], 2)
            flags.append("Halbe Größe (Lernmodul)")
        base.update(root=root, qty=qty, risk_usd=risk_usd, contract=self.broker.contract_name(root), flags=flags)

        guard = None
        if rule == "aus":
            guard = f"Strategie {base['setup']} ist ausgeschaltet"
        elif rule == "pausiert":
            ses_p = ((self.learning.get("setups", {}).get(base["setup"]) or {}).get("sessions") or {}).get(sess_now, {}).get("status") == "pausiert"
            guard = (f"Strategie {base['setup']} vom Lernmodul in {SESSION_NAMES.get(sess_now, sess_now)} pausiert (läuft im Schatten weiter)"
                     if ses_p else f"Strategie {base['setup']} vom Lernmodul pausiert (läuft im Schatten weiter)")
        if bias:
            flags.append(f"Bias: {self.BIAS_WORD[bias['dir']]} ({bias['score']:+d})")
            if not guard and b_mode == "streng" and ctx.get("bias") == "gegen":
                guard = (f"Gegen den Bias: Die Analyse zu Beginn der Session {SESSION_NAMES.get(bias['sess'], bias['sess'])} ist "
                         f"{self.BIAS_WORD[bias['dir']]} ({bias['score']:+d} von {bias['max']}), deshalb kein {side.upper()}")
        cfc = self.cfg["confluence"]
        flags.append("Bestätigungen: " + (self._conf_text(cf) or "keine") + f" ({cf_n})")
        if not guard and not is_test and cfc["enabled"] and cf_n < int(cfc["min"]):
            if not cf.get("ok"):
                guard = (f"Bestätigungen nicht prüfbar: zu wenig aktuelle Kursdaten für {fam} – "
                         f"nur {cf_n} von {cfc['min']} Bestätigungen sicher ({self._conf_text(cf) or 'keine'})")
            else:
                miss = [CF_FACTORS[k_]["short"] for k_ in CF_KEYS if k_ not in cf["keys"] and cfc["use"].get(k_, True)]
                guard = (f"Nur {cf_n} von {cfc['min']} Bestätigungen ({self._conf_text(cf) or 'keine'}) – "
                         f"es fehl{'t' if int(cfc['min']) - cf_n == 1 else 'en'} noch {int(cfc['min']) - cf_n} (möglich: {', '.join(miss)})")
        if not guard and not is_test:
            guard = self.rule_block(base["setup"], ctx)
        guard = guard or self._dup_block(fam, side, base["setup"], price, sl, base.get("bar_time")) or self._guards(fam, base.get("risk_usd"))
        if guard:
            base.update(status="blockiert", reason=guard)
            self.db.add_signal(base)
            self.db.log(f"Signal {side.upper()} {root} blockiert: {guard}", "warn")
            return {"ok": False, "status": "blockiert", "reason": guard}

        if is_test and self.broker.name != "paper":
            # Test-Signal bei echtem Broker (MT5): nur prüfen, NIE eine Order schicken
            why = (f"Test-Signal: angekommen und geprüft (wäre {qty}× {root} @ {price:.2f}, Stop {sl:.2f}) – "
                   "Test-Signale gehen bei einem echten Broker nie in den Markt")
            base.update(status="test", reason=why)
            self.db.add_signal(base)
            self.db.log(why)
            return {"ok": True, "status": "test", "reason": why}

        for old in self.db.pending():   # ältere offene Vorschläge derselben Familie ersetzen
            if family(old["root"]) == fam:
                self.db.update_signal(old["id"], status="ersetzt", reason="Neueres Signal")

        if self.cfg["auto_mode"]:
            base.update(status="wird ausgeführt")
            self.db.add_signal(base)
            return self._execute(self.db.signal(sid))
        base.update(status="offen", expires=time.time() + int(self.cfg["suggestion_timeout_sec"]))
        self.db.add_signal(base)
        self.db.log(f"Vorschlag: {side.upper()} {qty}× {root} @ {price:.2f}, Stop {sl:.2f}")
        return {"ok": True, "status": "offen", "id": sid}

    BIAS_WORD = {1: "bullisch", -1: "bärisch", 0: "neutral"}

    def _bias_get(self, fam):
        """Bias der laufenden Session (wird zu Session-Beginn einmal bestimmt und gilt bis zur nächsten)."""
        now = time.time()
        hit = self._bias.get(fam)
        key = session_of(ny_time(now))
        if hit:
            info = hit["info"]
            fresh = info and now * 1000 - (info["t"] or 0) < 12 * 3600000 and (key == "aus" or info["sess"] == key)
            if fresh or now - hit["at"] < 120:
                return info
        info = None
        try:
            t, o, h, l, c = self._disc_series(fam, 5, since_ms=now * 1000 - 20 * 86400000)
            if len(t) >= 300:
                P = dc_prepare(o, h, l, c, t, lambda ms: ny_time(ms / 1000))
                _, info = bias_compute(o, h, l, c, P)
                if info and now * 1000 - (info["t"] or 0) > 20 * 3600000:
                    info = None   # veraltet: seit der letzten Analyse kamen keine Kerzen mehr
        except Exception as e:  # noqa: BLE001
            self.db.log(f"Bias-Analyse nicht möglich: {e}", "warn")
        old = (hit or {}).get("info")
        self._bias[fam] = {"at": now, "info": info}
        if info and (not old or (old["sess"], old["t"]) != (info["sess"], info["t"])) and now * 1000 - info["t"] < 30 * 60000 \
                and self.cfg["bias"]["mode"] != "aus":
            why = " ".join(x["text"] for x in info["parts"] if x["v"] == info["dir"] and info["dir"]) or "Die Bausteine widersprechen sich."
            txt = (f"Bias {fam} zur Session {SESSION_NAMES.get(info['sess'], info['sess'])}: {self.BIAS_WORD[info['dir']]} "
                   f"({info['score']:+d} von {info['max']}). {why}")
            self.db.log(txt)
            self.notify("bias", f"Bias {fam}: {self.BIAS_WORD[info['dir']]}", txt,
                        {"bullisch": "good", "bärisch": "bad"}.get(self.BIAS_WORD[info["dir"]], "info"))
        return info

    def _bias_stats(self, fam):
        """Wie oft lief der Kurs bis zum Session-Ende in Bias-Richtung? (letzte 150 Tage, einmal am Tag gerechnet)"""
        day = str(ny_time().date())
        hit = self._bias_st.get(fam)
        if hit and hit[0] == day:
            return hit[1]
        out = {}
        try:
            t, o, h, l, c = self._disc_series(fam, 5, since_ms=time.time() * 1000 - 150 * 86400000)
            if len(t) >= 2000:
                P = dc_prepare(o, h, l, c, t, lambda ms: ny_time(ms / 1000))
                B, _ = bias_compute(o, h, l, c, P)
                hm, prev, start, res = P["hm"], None, None, {}
                for i in range(len(c)):
                    s_ = bs_sess(hm[i])
                    if s_ != prev:
                        if prev and start is not None and B[start]:
                            res.setdefault(prev, []).append((c[i - 1] - o[start]) * B[start] > 0)
                        start = i if s_ else None
                    prev = s_
                out = {k: {"n": len(v), "hit": round(sum(v) / len(v) * 100, 1)} for k, v in res.items() if v}
                allv = [x for v in res.values() for x in v]
                if allv:
                    out["alle"] = {"n": len(allv), "hit": round(sum(allv) / len(allv) * 100, 1)}
        except Exception:  # noqa: BLE001
            out = {}
        self._bias_st[fam] = (day, out)
        return out

    def bias_view(self):
        fams = sorted(set(self.last_bar) | {"NQ"} if self.last_bar else {r["fam"] for r in self.db.rows("SELECT DISTINCT fam FROM bars1")})
        out = {}
        for fam in fams:
            info = self._bias_get(fam)
            if info:
                out[fam] = dict(info, word=self.BIAS_WORD[info["dir"]], sess_name=SESSION_NAMES.get(info["sess"], info["sess"]), stats=self._bias_stats(fam))
        return out

    @staticmethod
    def _conf_text(cf):
        return " + ".join(([cf["trigger"]] if cf.get("trigger") else []) + [CF_FACTORS[k]["short"] for k in cf["keys"] if k in CF_FACTORS])

    def _conf_series(self, fam, bar_ms=None):
        """Kerzen + Bestätigungs-Masken auf der Zeiteinheit des Charts (höchstens 15 Min), bis zur Signal-Kerze."""
        tf = min(15, max(1, int((self.chart_tf.get(fam) or 300000) // 60000)))
        now_ms = bar_ms or time.time() * 1000
        t, o, h, l, c = self._disc_series(fam, tf, since_ms=now_ms - 6 * 86400000)
        if bar_ms:
            cut = bisect.bisect_right(t, bar_ms)
            t, o, h, l, c = t[:cut], o[:cut], h[:cut], l[:cut], c[:cut]
        if len(t) < 150 or now_ms - t[-1] > max(3 * tf, 20) * 60000:
            return None
        key = (fam, tf, t[-1], len(t))
        if self._conf_cache.get("key") != key:
            P = dc_prepare(o, h, l, c, t, lambda ms: ny_time(ms / 1000))
            self._conf_cache = {"key": key, "F": cf_compute(o, h, l, c, P, tf)}
        return self._conf_cache["F"], tf, t[-1]

    def _conf_eval(self, fam, side, setup, bar_ms=None):
        """Bestätigungen für ein Signal von außen (TradingView). Der Auslöser selbst zählt als eine."""
        use = self.cfg["confluence"].get("use") or {}
        name = setup or ""
        own = "fvg" if re.search(r"FVG|Silver", name, re.I) else "sweep" if re.search(r"Sweep|Turtle|Judas", name, re.I) else None
        trig = None if own else (re.sub(r"\s+(Long|Short)$", "", name).strip() or "Signal")[:18]
        out = {"keys": [own] if own else [], "trigger": trig, "ok": False}
        try:
            got = self._conf_series(fam, bar_ms)
            if got:
                F = got[0]
                mask = (F[0] if side == "long" else F[1])[-1]
                keys = [k for k in cf_keys(mask) if use.get(k, True)]
                if own and own not in keys:
                    keys.insert(0, own)
                out.update(keys=keys, ok=True)
                if mask & CF_BIT["mss"]:   # Art des Strukturbruchs (nur fürs Lernmodul, zählt nicht extra)
                    out["mss_art"] = "ChoCH" if mask & CF_CHOCH else "BOS"
        except Exception as e:  # noqa: BLE001  lieber blocken als mit falschen Bestätigungen handeln
            self.db.log(f"Bestätigungen nicht bestimmbar: {e}", "warn")
        return out

    def confluence_now(self):
        """Für das Cockpit: welche Bestätigungen liegen gerade vor (je Markt und Richtung)?"""
        out = {}
        for fam in sorted(self.last_bar):
            stamp = (self.last_bar[fam] or {}).get("ts")
            hit = self._conf_now.get(fam)
            if not hit or hit[0] != stamp:
                try:
                    got = self._conf_series(fam)
                except Exception:  # noqa: BLE001
                    got = None
                hit = (stamp, {"tf": got[1], "t": got[2], "long": cf_keys(got[0][0][-1]), "short": cf_keys(got[0][1][-1])} if got else None)
                self._conf_now[fam] = hit
            if hit[1]:
                out[fam] = hit[1]
        return out

    def confluence_view(self):
        """Lernen aus den Bestätigungen: Wie liefen Signale mit vielen/wenigen und mit/ohne einzelne Bestätigung?"""
        by_n, fac = {}, {k: {"mit": [], "ohne": []} for k in CF_KEYS}
        mss_art = {"ChoCH": [], "BOS": []}
        for x in self.db.rows("SELECT r, ctx FROM shadow WHERE status='geschlossen' AND r IS NOT NULL"):
            try:
                c = json.loads(x["ctx"] or "{}")
            except ValueError:
                continue
            if "nconf" not in c:
                continue
            by_n.setdefault(str(c["nconf"]), []).append(x["r"])
            for k in CF_KEYS:
                if "c_" + k in c:
                    fac[k]["mit" if c["c_" + k] == "ja" else "ohne"].append(x["r"])
            if c.get("mss_art") in mss_art:
                mss_art[c["mss_art"]].append(x["r"])

        def summ(rs):
            n = len(rs)
            m = sum(rs) / n if n else None
            return {"n": n, "avg": round(m, 3) if n else None,
                    "wr": round(sum(1 for r in rs if r > 0) / n * 100, 1) if n else None,
                    "sd": round((sum((r - m) ** 2 for r in rs) / (n - 1)) ** 0.5, 3) if n > 1 else None}
        cfc = self.cfg["confluence"]
        return {"enabled": cfc["enabled"], "min": cfc["min"], "use": cfc["use"],
                "factors": [{"key": k, "name": v["name"], "short": v["short"], "text": v["text"],
                             "mit": summ(fac[k]["mit"]), "ohne": summ(fac[k]["ohne"])} for k, v in CF_FACTORS.items()],
                "by_n": {k: summ(v) for k, v in sorted(by_n.items())}, "now": self.confluence_now(),
                "mss_art": {k: summ(v) for k, v in mss_art.items()},
                "since": self.cfg.get("learn_epoch") or 0}

    def _safe_stop(self, fam, side, entry, sl, tp):
        """Jede Order bekommt einen Stop: fehlt er, liegt er falsch oder zu weit, wird er korrigiert."""
        ss = self.cfg["safe_stop"][fam]
        tick = INSTR[fam]["tick"]
        d = 1 if side == "long" else -1
        flags = []
        if sl is None:
            sl = entry - d * ss["default"]
            flags.append("Safe-Stop gesetzt (Signal ohne Stop)")
        elif (entry - sl) * d <= 0:
            sl = entry - d * ss["default"]
            flags.append("Stop lag auf der falschen Seite, Safe-Stop gesetzt")
        dist = abs(entry - sl)
        if dist > ss["max"]:
            sl = entry - d * ss["max"]
            flags.append(f"Stop auf Maximum {ss['max']:g} Pkt. begrenzt")
        elif dist < ss["min"]:
            sl = entry - d * ss["min"]
            flags.append(f"Stop auf Minimum {ss['min']:g} Pkt. erweitert")
        sl = round_tick(sl, tick)
        risk = abs(entry - sl)
        if tp is None or (tp - entry) * d <= 0:
            tp = entry + d * risk * float(self.cfg["safe_stop"]["default_rr"])
            flags.append(f"Ziel auf {self.cfg['safe_stop']['default_rr']:g}R gesetzt")
        return sl, round_tick(tp, tick), flags

    def set_balance(self, value):
        """Gesamtguthaben des Paper-Kontos von Hand setzen. Trades und Kalender bleiben, verschoben wird nur das Startkapital."""
        with self.lock:
            if self.broker.name != "paper":
                raise ValueError("Der Kontostand kommt bei diesem Broker direkt vom Konto und lässt sich hier nicht ändern.")
            try:
                value = float(str(value).replace(",", "."))
            except (TypeError, ValueError):
                raise ValueError("Bitte einen Betrag als Zahl eingeben")
            if not 0 < value <= 100_000_000:
                raise ValueError("Der Betrag muss größer als 0 sein")
            old = self.balance()
            closed = sum(p["pnl"] or 0 for p in self.db.closed_positions() if p["broker"] == "paper")
            self.cfg["paper"]["start_balance"] = round(value - closed, 2)
            self._write_cfg(self.cfg)
            self.db.log(f"Kontostand von Hand geändert: {old:,.2f} $ → {value:,.2f} $")
            return {"ok": True, "balance": self.balance(), "before": old}

    def balance(self):
        if self.broker.name == "paper":
            closed = sum(p["pnl"] or 0 for p in self.db.closed_positions() if p["broker"] == "paper")
            return float(self.cfg["paper"]["start_balance"]) + closed
        ts, val = self._balance_cache
        if time.time() - ts > 30 and self.broker_ok:
            try:
                val = self.broker.balance()
            except BrokerError:
                pass
            self._balance_cache = (time.time(), val)
        return val

    def size_preview(self, fam, stop_points):
        entry = 10000.0
        return self._size(fam, entry, entry - stop_points)

    def _size(self, fam, entry, sl):
        """Positionsgröße → (Kontrakt, Anzahl, Risiko $) oder Grund, warum nicht gehandelt wird."""
        s = self.cfg["sizing"]
        pts = abs(entry - sl)
        if pts <= 0:
            return "Stop-Abstand ist 0"
        mini, micro = fam, INSTR[fam]["micro"]
        if s["mode"] == "fixed":
            root = micro if s["contract_type"] == "micro" else mini
            qty = int(s["fixed_qty"])
        else:
            if s["mode"] == "risk_usd":
                budget = float(s["risk_usd"])
            else:
                bal = self.balance()
                if not bal:
                    return "Kontostand unbekannt, Risiko in % nicht berechenbar"
                budget = bal * float(s["risk_pct"]) / 100
            q_mini = math.floor(budget / (pts * INSTR[mini]["pv"]))
            q_micro = math.floor(budget / (pts * INSTR[micro]["pv"]))
            if s["contract_type"] == "mini":
                root, qty = mini, q_mini
            elif s["contract_type"] == "micro":
                root, qty = micro, q_micro
            else:   # auto: Mini, wenn mindestens einer ins Budget passt, sonst Micro
                root, qty = (mini, q_mini) if q_mini >= 1 else (micro, q_micro)
            if qty < 1:
                return f"Stop {pts:g} Pkt. zu weit für Risiko {budget:,.0f} $ (selbst 1 Micro wäre zu viel)"
        qty = min(qty, int(s["max_qty"]))
        return root, qty, round(qty * pts * INSTR[root]["pv"], 2)

    def _today_trades(self):
        today = trading_day()
        return [p for p in self.db.rows("SELECT opened, pnl, status, broker, is_test FROM positions")
                if trading_day(p["opened"]) == today and p["broker"] == self.broker.name]

    def _mt5_today(self):
        """Heute laut MT5 (Konten im Filter, sonst alle sichtbaren): (geschlossen, offen) oder None."""
        if self.broker.name != "mt5":
            return None
        accs = self.mt5_link.accounts()
        hidden = set((self.cfg.get("mt5") or {}).get("hidden") or [])
        sel = self._view() or [lg for lg in accs if lg not in hidden]
        closed = opn = 0.0
        found = False
        for lg in sel:
            a = accs.get(lg)
            if not a:
                continue
            found = True
            closed += mt5_closed_today(a)
            if a.get("balance") is not None and a.get("equity") is not None:
                opn += a["equity"] - a["balance"]
        return (round(closed, 2), round(opn, 2)) if found else None

    def today_pnl(self):
        m = self._mt5_today()
        if m is not None:   # MT5: echtes Ergebnis aller Konten heute (geschlossen + offen)
            return m[0] + m[1]
        today = trading_day()
        pnl = sum(p["pnl"] or 0 for p in self.db.closed_positions()
                  if p["broker"] == self.broker.name and trading_day(p["closed"]) == today)
        return pnl + sum(self._unrealized(p) for p in self.db.open_positions())

    def session_now(self, t=None):
        """Schlüssel der gerade laufenden, angehakten Session (bei „ganztägig“: „ganztags“) oder None."""
        t = t or ny_time()
        on = self.cfg["risk"].get("sessions") or {}
        k = next((k for k in TRADING_SESSIONS if on.get(k) and in_session(k, t)), None)
        if not k and self.cfg["risk"].get("all_day") and market_open(t):
            return "ganztags"
        return k

    def news_window(self, now=None):
        """Wichtige Termine, deren Sperrzeit gerade läuft oder in den nächsten 3 Stunden beginnt."""
        nw = self.cfg["news"]
        if not nw["enabled"]:
            return []
        now = now or time.time()
        out = []
        for e in self.news_source() or []:
            if nw["usd_only"] and e.get("country") != "USD":
                continue
            if e.get("impact") not in (("high",) if nw["impact"] == "high" else ("high", "medium")):
                continue
            t = e["ts"] / 1000
            start, end = t - nw["before_min"] * 60, t + nw["after_min"] * 60
            if end >= now and start <= now + 3 * 3600:
                out.append(dict(e, start=start, end=end, active=start <= now <= end))
        return sorted(out, key=lambda x: x["start"])

    def news_block(self):
        act = [e for e in self.news_window() if e["active"]]
        if not act:
            return None
        e = act[0]
        return f"News-Pause: {e['title']} um {ny_time(e['ts'] / 1000).strftime('%H:%M')} NY (bis {ny_time(e['end']).strftime('%H:%M')})"

    def _dup_block(self, fam, side, setup=None, entry=None, sl=None, bar_time=None):
        """Nicht denselben Trade zweimal. Mehrere Trades in dieselbe Richtung sind erlaubt, solange es wirklich
        ein anderer Trade ist: andere Strategie, andere Signal-Kerze und ein deutlich anderer Einstieg."""
        for p in self.db.open_positions():
            if family(p["root"]) != fam:
                continue
            if p["side"] != side:
                return (f"Schon eine Position im Markt: In {fam} läuft ein {p['side'].upper()}-Trade ({p['setup']}). "
                        "Long und Short gleichzeitig im selben Markt heben sich nur auf")
            why = None
            if setup and p["setup"] == setup:
                why = f"die Strategie {setup} hat dort schon einen offenen Trade"
            elif bar_time and p.get("bar_time") and abs(p["bar_time"] - bar_time) < 1000:
                why = f"von derselben Signal-Kerze läuft schon ein Trade ({p['setup']})"
            elif entry is not None and sl is not None and p.get("entry") is not None:
                near = 0.5 * max(abs(entry - sl), abs(p["entry"] - (p.get("initial_sl") or p.get("sl") or p["entry"])))
                if abs(entry - p["entry"]) < near:
                    why = (f"der Einstieg liegt nur {abs(entry - p['entry']):.2f} Punkte neben dem offenen Trade ({p['setup']}), "
                           f"das wäre derselbe Trade noch einmal")
            if why:
                return f"Doppelter Trade in {fam} {side.upper()}: {why}"
        return None

    def _guards(self, fam, risk=None):
        r = self.cfg["risk"]
        if self.cfg["paused"]:
            return "Handel pausiert"
        nb = self.news_block()
        if nb:
            return nb
        ch = self.cfg["challenge"]
        if ch["enabled"] and ch["guard"] and ch["source"] != "eigen":
            c = self.challenge()
            if c["breached"]:
                return "Fremdkapital: Verlustgrenze erreicht, Konto ist verletzt"
            if c["daily_left"] is not None and c["daily_left"] <= ch["guard_buffer"]:
                return f"Fremdkapital: Tageslimit fast erreicht (noch ${c['daily_left']:.0f})"
            if c["can_lose"] <= ch["guard_buffer"]:
                return f"Fremdkapital-Schutz: nur noch ${c['can_lose']:.0f} bis zur Verlustgrenze"
            if risk and risk > c["can_lose"] - ch["guard_buffer"]:
                return f"Fremdkapital-Schutz: Risiko ${risk:.0f} größer als erlaubter Spielraum (${c['can_lose'] - ch['guard_buffer']:.0f})"
        if r["enforce_session"] and not self.session_now():
            return "Außerhalb der gewählten Sessions"
        if len(self.db.open_positions()) >= int(r["max_open"]):
            return "Maximale Anzahl offener Positionen erreicht"
        if len(self._today_trades()) >= int(r["max_trades_day"]):
            return f"Max. {r['max_trades_day']} Trades pro Tag erreicht"
        if self.broker.name == "mt5":
            # Tageslimits gelten pro Konto (prüft der MT5-Broker je Konto); nur wenn alle Konten am Limit sind, ist Schluss
            ds = self.daystop()
            return ds.get("text") if ds.get("hit") else None
        if float(r["max_daily_loss"]) > 0 and self.today_pnl() <= -float(r["max_daily_loss"]):
            return "Tagesverlust-Limit erreicht"
        if float(r.get("daily_profit_stop") or 0) > 0 and self.today_pnl() >= float(r["daily_profit_stop"]):
            return f"Tagesziel von {_fmt(float(r['daily_profit_stop']), ',.0f')} $ erreicht – heute keine neuen Trades"
        return None

    # ───────── Ausführen ─────────
    def _execute(self, sig):
        root, fam = sig["root"], family(sig["root"])
        tick = INSTR[root]["tick"]
        price = (self.last_bar.get(fam) or {}).get("close") if sig["status"] == "offen" else None
        price = price or sig["entry"]
        long_ = sig["side"] == "long"
        dup = self._dup_block(fam, sig["side"], sig["setup"], price, sig["sl"], sig.get("bar_time"))
        if dup:   # z. B. Vorschlag bestätigt, während schon ein gleicher Trade läuft
            self.db.update_signal(sig["id"], status="blockiert", reason=dup)
            return {"ok": False, "status": "blockiert", "reason": dup}
        if (long_ and price <= sig["sl"]) or (not long_ and price >= sig["sl"]):
            self.db.update_signal(sig["id"], status="verfallen", reason="Kurs hat den Stop bereits erreicht")
            return {"ok": False, "status": "verfallen", "reason": "Kurs hat den Stop bereits erreicht"}
        if self.broker.name == "mt5":
            # Konten, die nur in den angehakten Sessions handeln (für sie ist „ganztägig“ aus)
            on = self.cfg["risk"].get("sessions") or {}
            in_sess = any(on.get(k) and in_session(k, ny_time()) for k in TRADING_SESSIONS)
            conf = {lg: c for lg, c in ((self.cfg.get("mt5") or {}).get("accounts") or {}).items() if c.get("bot")}
            now_de = de_time().strftime("%H:%M")
            skip = {}
            for lg, c in conf.items():
                mode = c.get("hours_mode") or ("sess" if c.get("no_allday") else "all")
                if mode == "sess" and not in_sess:
                    skip[lg] = "nur in den angehakten Sessions"
                elif mode == "own" and not in_hours(now_de, c.get("hours_from"), c.get("hours_to")):
                    skip[lg] = f"nur {c.get('hours_from')}–{c.get('hours_to')} Uhr (jetzt {now_de})"
            # Spread-Puffer am Stop: nachts (22–08 Uhr deutsche Zeit) oder immer
            sb = (self.cfg.get("mt5") or {}).get("spread_buf") or "nacht"
            h = de_time().hour
            self.broker.spread_buf = sb == "immer" or (sb == "nacht" and (h >= 22 or h < 8))
            if conf and set(conf) <= set(skip):
                why = "Außerhalb der Handelszeit aller Bot-Konten: " + "; ".join(sorted(set(skip.values())))
                self.db.update_signal(sig["id"], status="blockiert", reason=why)
                return {"ok": False, "status": "blockiert", "reason": why}
            self.broker.skip_accounts = skip
        try:
            fill, ref = self.broker.open(sig["contract"], sig["side"], sig["qty"], price, sig["sl"], sig["tp"], tick)
        except BrokerError as e:
            self.db.update_signal(sig["id"], status="fehler", reason=str(e))
            self.db.log(f"Order fehlgeschlagen: {e}", "error")
            return {"ok": False, "status": "fehler", "reason": str(e)}
        if fill is not None and sig["sl"] and (abs(fill - price) > abs(price - sig["sl"]) * 0.5
                                               or (sig["side"] == "long" and fill <= sig["sl"]) or (sig["side"] == "short" and fill >= sig["sl"])):
            # unplausibler Einstiegskurs (z. B. veralteter Kurs bei der Umrechnung): mit dem Signalkurs rechnen, damit R und Stop stimmen
            self.db.log(f"Einstiegskurs {fill:.2f} unplausibel (Signal {price:.2f}, Stop {sig['sl']:.2f}), rechne mit dem Signalkurs", "warn")
            fill = price
        warns = (ref.pop("warnings", None) or []) if isinstance(ref, dict) else []
        for w in warns:
            self.db.log(w, "warn")
        acc_lines = ""
        if isinstance(ref, dict) and ref.get("accounts") and hasattr(self.broker, "acc_name"):
            acc_lines = "".join(f"\n• {self.broker.acc_name(lg)}: {_fmt(a.get('lots'), '.2f')} Lots" for lg, a in ref["accounts"].items())
            acc_lines += "".join("\n• " + re.sub(r"^MT5-Konto (\d+)", lambda m: self.broker.acc_name(m.group(1)), w) for w in warns)
        pid = uuid.uuid4().hex[:10]
        self.db.add_position({
            "id": pid, "signal_id": sig["id"], "broker": self.broker.name, "root": root, "contract": sig["contract"],
            "side": sig["side"], "setup": sig["setup"], "qty": sig["qty"], "entry": round_tick(fill, tick),
            "sl": sig["sl"], "tp": sig["tp"], "initial_sl": sig["sl"], "opened": time.time(),
            "status": "offen", "broker_ref": ref, "is_test": sig.get("is_test", 0),
            "bar_time": sig.get("bar_time"), "mgmt": sig.get("mgmt"), "best": round_tick(fill, tick), "confs": sig.get("confs")})
        self.db.update_signal(sig["id"], status="ausgeführt", reason="")
        if True:
            pv = INSTR[root]["pv"]
            risk_usd = abs(fill - sig["sl"]) * sig["qty"] * pv
            self.notify("trades", f"{'🟢 LONG' if sig['side'] == 'long' else '🔴 SHORT'} {sig['qty']}× {root} · {sig['setup']}" + (" (Test)" if sig.get("is_test") else ""),
                        f"Einstieg **{_fmt(fill, '.2f')}** · Stop {_fmt(sig['sl'], '.2f')} ({_fmt(-risk_usd, ',.0f')} $)"
                        + (f" · Ziel {_fmt(sig['tp'], '.2f')} (+{_fmt(abs(sig['tp'] - fill) * sig['qty'] * pv, ',.0f')} $)" if sig["tp"] else f" · {sig.get('mgmt')}")
                        + acc_lines, "info")
        self.db.log(f"{sig['side'].upper()} {sig['qty']}× {root} gefüllt @ {fill:.2f} · Stop {sig['sl']:.2f} · "
                    + (f"Ziel {sig['tp']:.2f}" if sig["tp"] else f"ohne festes Ziel ({sig.get('mgmt')})"))
        return {"ok": True, "status": "ausgeführt", "position": pid}

    def accept(self, sid, overrides=None):
        with self.lock:
            sig = self.db.signal(sid)
            if not sig or sig["status"] != "offen":
                raise ValueError("Vorschlag ist nicht mehr offen")
            o = overrides or {}
            fam = family(sig["root"])
            upd = {}
            if o.get("qty") not in (None, ""):
                q = int(o["qty"])
                if not (1 <= q <= int(self.cfg["sizing"]["max_qty"])):
                    raise ValueError(f"Anzahl muss zwischen 1 und {self.cfg['sizing']['max_qty']} liegen")
                upd["qty"] = q
            if o.get("sl") not in (None, "") or o.get("tp") not in (None, ""):
                sl_in = self._num(o.get("sl")) if o.get("sl") not in (None, "") else sig["sl"]
                tp_in = self._num(o.get("tp")) if o.get("tp") not in (None, "") else sig["tp"]
                sl, tp, flags = self._safe_stop(fam, sig["side"], sig["entry"], sl_in, tp_in)
                upd.update(sl=sl, tp=tp, flags=sig["flags"] + [f for f in flags if f not in sig["flags"]])
            if upd:
                q = upd.get("qty", sig["qty"])
                upd["risk_usd"] = round(q * abs(sig["entry"] - upd.get("sl", sig["sl"])) * INSTR[sig["root"]]["pv"], 2)
                self.db.update_signal(sid, **upd)
                sig = self.db.signal(sid)
            guard = self._guards(fam, sig.get("risk_usd"))
            if guard:
                self.db.update_signal(sid, status="blockiert", reason=guard)
                raise ValueError(guard)
            return self._execute(sig)

    def reject(self, sid):
        with self.lock:
            sig = self.db.signal(sid)
            if not sig or sig["status"] != "offen":
                raise ValueError("Vorschlag ist nicht mehr offen")
            self.db.update_signal(sid, status="abgelehnt", reason="Von dir abgelehnt")
            self.db.log(f"Vorschlag {sig['side'].upper()} {sig['root']} abgelehnt")
            return {"ok": True}

    def last_price(self, fam):
        """Aktuellster Kurs: Live-Kurs aus TradingView, sonst Schluss der letzten Kerze."""
        bar, tick = self.last_bar.get(fam), self.last_tick.get(fam)
        if tick and (not bar or tick["ts"] >= bar["ts"]):
            return tick["price"], tick["ts"]
        return (bar["close"], bar["ts"]) if bar else (None, None)

    def _mt5_live(self, pos, use_view=True):
        """Offene MT5-Position live aus MT5: (Kurs umgerechnet auf die App-Skala, Zeit, echter Gewinn $ aller Konten) oder None.
        Kurs = App-Einstieg + echte Bewegung seit dem MT5-Einstieg (erstes Konto mit Kurs)."""
        if pos.get("broker") != "mt5" or self.broker.name != "mt5":
            return None
        ref = pos.get("broker_ref") or {}
        if not isinstance(ref, dict) or not ref.get("accounts"):
            return None
        accs = self.mt5_link.accounts()
        sel = self._view() if use_view else []   # Konten-Filter im Cockpit: nur diese zählen
        last = ts = None
        profit, found, names = 0.0, False, []
        for lg, a in ref["accounts"].items():
            if not a.get("open", True) or (sel and str(lg) not in sel):
                continue
            st = accs.get(str(lg)) or {}
            mp = next((x for x in st.get("positions") or [] if x["ticket"] == a.get("ticket")), None)
            if not mp:
                continue
            found = True
            names.append(self.mt5_broker_name(lg))
            spec = (st.get("symbols") or {}).get(mp["symbol"]) or {}
            now = spec.get("bid") if pos["side"] == "long" else spec.get("ask")
            ent = a.get("entry") or mp.get("price")   # eigener Einstieg dieses Trades (nicht der Durchschnitt mehrerer)
            share = 1.0
            if a.get("lots") and mp.get("volume") and a["lots"] < mp["volume"] - 1e-9:
                share = a["lots"] / mp["volume"]   # MT5-Position gehört mehreren Trades (Netting): Anteil nach Lots
            if share < 1 and now and ent and mp.get("price") and now != mp["price"]:
                # Anteil am Gewinn: Gewinn je Punkt der ganzen Position × Lots-Anteil × eigene Punkte
                d_ = 1 if pos["side"] == "long" else -1
                per_pt = (mp.get("profit") or 0) / ((now - mp["price"]) * d_)
                profit += per_pt * share * (now - ent) * d_
            else:
                profit += mp.get("profit") or 0
            if last is None and now and ent:
                last, ts = pos["entry"] + (now - ent), st.get("seen")
        return (last, ts, round(profit, 2), names) if found else None

    def mt5_broker_name(self, lg):
        lg = str(lg)
        t = next((x for x in (self.cfg.get("mt5") or {}).get("terminals") or [] if str(x.get("login")) == lg), None)
        return (t and t.get("name")) or (((self.cfg.get("mt5") or {}).get("accounts") or {}).get(lg) or {}).get("label") or lg

    def _unrealized(self, pos):
        price, _ = self.last_price(family(pos["root"]))
        if price is None:
            return 0.0
        d = 1 if pos["side"] == "long" else -1
        return (price - pos["entry"]) * d * pos["qty"] * INSTR[pos["root"]]["pv"]

    def _finish(self, pos, exit_price, reason, slip=True, accounts=None):
        tick = INSTR[pos["root"]]["tick"]
        if pos["broker"] == "paper" and slip:
            exit_price = self.broker.close(pos, exit_price, tick) if self.broker.name == "paper" else exit_price
        d = 1 if pos["side"] == "long" else -1
        comm = self._comm(pos["root"]) * pos["qty"] * 2 if pos["broker"] == "paper" else 0.0
        pnl = (exit_price - pos["entry"]) * d * pos["qty"] * INSTR[pos["root"]]["pv"] - comm
        # Nachverfolgung: Bei frühem Ausstieg (oder nachgezogenem Stop) weiter beobachten, was ohne ihn passiert wäre
        cat, gsl, gtp = self._exit_cat(pos, reason)
        self.db.update_position(pos["id"], status="geschlossen", closed=time.time(), exit=round_tick(exit_price, tick),
                                pnl=round(pnl, 2), close_reason=reason, exit_cat=cat,
                                ghost_status="offen" if cat else None, ghost_sl=gsl, ghost_tp=gtp)
        self.db.log(f"{pos['side'].upper()} {pos['qty']}× {pos['root']} geschlossen ({reason}) · {_fmt(pnl, '+,.0f')} $",
                    "info" if pnl >= 0 else "warn")
        if pos["broker"] != "eigen":
            if accounts is None and pos["broker"] == "mt5" and hasattr(self.broker, "close_results") \
                    and (pos.get("broker_ref") or {}).get("accounts"):
                # Von der App geschlossen (Manuell, Sessionende, News …): echte Ergebnisse je Konto aus MT5 abwarten
                threading.Thread(target=self._close_msg_later, args=(dict(pos), exit_price, reason, pnl), daemon=True).start()
                return
            self._close_msg(pos, exit_price, reason, pnl, accounts)

    def _close_msg_later(self, pos, exit_price, reason, pnl, wait=60):
        res, end = None, time.time() + wait
        while True:
            try:
                res = self.broker.close_results(pos)
            except Exception:
                res = res or None
            if (res and all(x.get("found") for x in res)) or time.time() >= end:
                break
            time.sleep(2)
        self._close_msg(pos, exit_price, reason, pnl, res or [])

    def _close_msg(self, pos, exit_price, reason, pnl, accounts):
        """Discord-Nachricht zum geschlossenen Trade, mit echtem Ergebnis je MT5-Konto."""
        r_ = self._r_of(dict(pos, pnl=pnl))
        real = [x["pnl"] for x in accounts or [] if x.get("found") and x.get("pnl") is not None]
        if real and len(real) < len(accounts):
            real = []   # noch nicht alle Konten gemeldet: lieber die Rechnung als eine halbe Summe
        if real:   # Gewinn/Verlust: echte Summe aus MT5, nicht die Rechnung in MNQ-Punkten
            pnl = round(sum(real), 2)
        self.notify("trades", f"{'✅' if pnl > 0 else '❌'} {pos['side'].upper()} {pos['qty']}× {pos['root']} geschlossen · {pos['setup']}" + (" (Test)" if pos.get("is_test") else ""),
                    f"{reason} · {_fmt(pos['entry'], '.2f')} → {_fmt(exit_price, '.2f')} · **{_fmt(pnl, '+,.0f')} $**" + (f" ({_fmt(r_, '+.2f')} R)" if r_ is not None else "")
                    + (" *(Summe aus MT5)*" if real else "")
                    + "".join(f"\n• {x['name']}: " + (f"**{_fmt(x['pnl'], '+,.2f')} $** · {({'tp': 'Ziel', 'sl': 'Stop'}).get(x['why'], 'geschlossen')}"
                                                     if x.get("found") else "Ergebnis noch nicht gemeldet") for x in accounts or [])
                    + f"\nHeute: {_fmt(self.today_pnl(), '+,.0f')} $", "good" if pnl > 0 else "bad")

    @staticmethod
    def _exit_cat(pos, reason):
        """Art des Ausstiegs → (Kategorie, Stop, Ziel für die Nachverfolgung) oder (None, …), wenn es nichts zu verfolgen gibt."""
        if pos["broker"] == "eigen" or not pos.get("initial_sl"):
            return None, None, None
        r = reason or ""
        tick = INSTR[pos["root"]]["tick"]
        if r.startswith("Ziel"):
            return None, None, None
        if r.startswith("Stop-Loss"):
            if abs(pos["sl"] - pos["initial_sl"]) > tick / 2:   # Stop war nachgezogen (BE/Trailing): Was hätte der alte Stop gebracht?
                return "Stop nachgezogen", pos["initial_sl"], pos["tp"]
            return None, None, None
        for key, cat in (("Smart-Ausstieg", "Smart-Ausstieg"), ("Exit-Signal", "TradingView-Exit"), ("News", "News"),
                         ("Sessionende", "Sessionende"), ("Tages-Stopp", "Tages-Stopp"), ("Manuell", "Manuell")):
            if key in r:
                return cat, pos["sl"], pos["tp"]
        return "Sonstiges", pos["sl"], pos["tp"]

    def _ghost_bar(self, fam, bar):
        """Frühzeitig geschlossene Trades weiter verfolgen: Ziel, Stop oder Sessionende?"""
        if not bar.get("time"):
            return
        for p in self.db.rows("SELECT * FROM positions WHERE ghost_status='offen'"):
            if family(p["root"]) != fam or bar["time"] < (p["closed"] or 0) * 1000 - 1000:
                continue
            d = 1 if p["side"] == "long" else -1
            how, px = None, None
            if p["ghost_sl"] is not None and ((bar["low"] <= p["ghost_sl"]) if d > 0 else (bar["high"] >= p["ghost_sl"])):
                how, px = "Stop", p["ghost_sl"]
            elif p["ghost_tp"] is not None and ((bar["high"] >= p["ghost_tp"]) if d > 0 else (bar["low"] <= p["ghost_tp"])):
                how, px = "Ziel", p["ghost_tp"]
            elif ny_time(bar["time"] / 1000) >= self._session_end(p) or bar["time"] / 1000 - p["closed"] > 24 * 3600:
                how, px = "Sessionende", bar["open"]
            if not how:
                continue
            r0 = abs(p["entry"] - p["initial_sl"]) or 1e-9
            gr = (px - p["entry"]) * d / r0
            ar = (p["exit"] - p["entry"]) * d / r0
            self.db.update_position(p["id"], ghost_status="fertig", ghost_exit=px, ghost_r=round(gr, 3), ghost_how=how)
            if not p["is_test"]:
                diff = ar - gr
                verdict = "gerettet" if diff > 0.05 else "verpasst" if diff < -0.05 else "kein Unterschied"
                self.db.log(f"Nachverfolgung {p['side'].upper()} {p['root']} ({p['exit_cat']}): ohne frühen Ausstieg {how} bei "
                            f"{_fmt(gr, '+.2f')} R statt {_fmt(ar, '+.2f')} R – {verdict} {_fmt(abs(diff), '.2f')} R")
                self.notify("trades", f"🔍 Nachverfolgung · {p['setup']} ({p['exit_cat']})",
                            f"Ohne frühen Ausstieg: {how} bei **{_fmt(gr, '+.2f')} R** · tatsächlich {_fmt(ar, '+.2f')} R → "
                            f"**{verdict}{'' if verdict == 'kein Unterschied' else ' ' + _fmt(abs(diff), '.2f') + ' R'}**",
                            "good" if diff > 0.05 else "bad" if diff < -0.05 else "info")

    def exit_review(self):
        """Lohnen sich die frühen Ausstiege? Je Art und Strategie: tatsächlich gegen „hätte ich gehalten“."""
        ep = float(self.cfg.get("learn_epoch") or 0)   # nur Trades seit dem letzten Zurücksetzen des Lernstands
        rows = [p for p in self.db.rows("SELECT * FROM positions WHERE ghost_status IS NOT NULL ORDER BY closed")
                if p["broker"] == self.broker.name and not p["is_test"] and p.get("initial_sl") and (p["opened"] or 0) >= ep]
        groups, open_n = {}, 0
        for p in rows:
            if p["ghost_status"] != "fertig":
                open_n += 1
                continue
            d = 1 if p["side"] == "long" else -1
            r0 = abs(p["entry"] - p["initial_sl"]) or 1e-9
            ar = (p["exit"] - p["entry"]) * d / r0
            for key in (p["exit_cat"], p["exit_cat"] + "|" + (p["setup"] or "")):
                groups.setdefault(key, []).append((ar, p["ghost_r"], p["ghost_how"], p["closed"]))
        out = {}
        for key, lst in groups.items():
            diffs = [a - g for a, g, _, _ in lst]
            k = int(len(diffs) * 0.6)
            out[key] = {"n": len(lst), "actual": round(_mean([a for a, *_ in lst]), 3), "held": round(_mean([g for _, g, *_ in lst]), 3),
                        "diff": round(_mean(diffs), 3), "d1": round(_mean(diffs[:k]), 3) if k else None,
                        "d2": round(_mean(diffs[k:]), 3) if diffs[k:] else None, "sum": round(sum(diffs), 2),
                        "target": sum(1 for *_, how, _ in lst if how == "Ziel"), "stop": sum(1 for *_, how, _ in lst if how == "Stop")}
        recent = []
        for p in reversed(rows[-30:]):
            d = 1 if p["side"] == "long" else -1
            r0 = abs(p["entry"] - p["initial_sl"]) or 1e-9
            recent.append({"id": p["id"], "closed": p["closed"], "setup": p["setup"], "side": p["side"], "cat": p["exit_cat"],
                           "actual": round((p["exit"] - p["entry"]) * d / r0, 2), "held": p["ghost_r"], "how": p["ghost_how"],
                           "status": p["ghost_status"]})
        return {"groups": out, "open": open_n, "recent": recent, "follow_tv": bool(self.cfg["follow_tv_exits"]),
                "auto": self.learning.get("exit_auto") or []}

    def _exit_learn(self, er):
        """Aus den Nachverfolgungen lernen: Ausstiege, die nachweislich Geld kosten, selbst abschalten."""
        done, rv = [], self.exit_review()["groups"]
        g = rv.get("TradingView-Exit")
        if g and self.cfg["follow_tv_exits"] and g["n"] >= 15 and g["diff"] <= -0.1 and (g["d1"] or 0) < 0 and (g["d2"] or 0) < 0:
            self.cfg["follow_tv_exits"] = False
            self._write_cfg(self.cfg)
            done.append(f"TradingView-Exits werden nicht mehr befolgt: Gehalten wären es im Schnitt {_fmt(-g['diff'], '.2f')} R mehr gewesen "
                        f"({g['n']} Trades). Stop und Ziel bleiben aktiv.")
        for key, g in rv.items():
            if "|" not in key:
                continue
            cat, setup = key.split("|", 1)
            if cat not in ("Smart-Ausstieg", "Stop nachgezogen") or setup not in er:
                continue
            if g["n"] >= 12 and g["diff"] <= -0.1 and (g["d1"] or 0) < 0 and (g["d2"] or 0) < 0:
                old = er.pop(setup)
                self.learning.setdefault("exit_blocked", {})[setup] = {"var": old, "until": time.time() + 30 * 86400}
                done.append(f"{setup}: Ausstieg „{old}“ zurück auf das Signal-Ziel – in echten Trades hätte Halten im Schnitt "
                            f"{_fmt(-g['diff'], '.2f')} R mehr gebracht ({g['n']} Trades)")
        return done

    def _close(self, pos, price, reason):
        tick = INSTR[pos["root"]]["tick"]
        price = price or (self.last_bar.get(family(pos["root"])) or {}).get("close") or pos["entry"]
        try:
            exit_price = self.broker.close(pos, price, tick)
        except BrokerError as e:
            self.db.log(f"Schließen fehlgeschlagen: {e}", "error")
            raise ValueError(str(e))
        self._finish(pos, exit_price, reason, slip=False)

    def close_position(self, pid, reason="Manuell geschlossen"):
        with self.lock:
            pos = self.db.position(pid)
            if not pos or pos["status"] != "offen":
                raise ValueError("Position ist nicht mehr offen")
            self._close(pos, None, reason)
            return {"ok": True}

    def move_to_breakeven(self, pid):
        with self.lock:
            pos = self.db.position(pid)
            if not pos or pos["status"] != "offen":
                raise ValueError("Position ist nicht mehr offen")
            bar = self.last_bar.get(family(pos["root"]))
            live = self._mt5_live(pos, use_view=False)
            if live and live[0] is not None:
                bar = {"close": live[0]}
            d = 1 if pos["side"] == "long" else -1
            if bar and (bar["close"] - pos["entry"]) * d <= 0:
                raise ValueError("Position liegt nicht im Gewinn, Break-even würde sofort auslösen")
            self.broker.last_modify_note = ""
            try:
                self.broker.modify_stop(pos, pos["entry"])
            except BrokerError as e:
                raise ValueError(str(e))
            self.db.update_position(pid, sl=pos["entry"])
            self.db.log(f"Stop für {pos['root']} auf Break-even {pos['entry']:.2f} gezogen")
            note = getattr(self.broker, "last_modify_note", "") or ""
            if note:
                self.db.log(f"Nicht auf allen Konten geändert: {note}", "warn")
            return {"ok": True, "note": note}

    def modify_position(self, pid, sl=None, tp=None, clear_tp=False):
        """Stop und/oder Ziel einer offenen Position verschieben. Der Stop bleibt immer bestehen."""
        with self.lock:
            pos = self.db.position(pid)
            if not pos or pos["status"] != "offen":
                raise ValueError("Position ist nicht mehr offen")
            tick = INSTR[pos["root"]]["tick"]
            long_ = pos["side"] == "long"
            live = self._mt5_live(pos, use_view=False)
            last = (live and live[0]) or self.last_price(family(pos["root"]))[0] or pos["entry"]
            upd, msgs = {}, []
            self.broker.last_modify_note = ""
            if sl is not None:
                sl = round_tick(float(sl), tick)
                if (long_ and sl >= last) or (not long_ and sl <= last):
                    raise ValueError(f"Stop muss {'unter' if long_ else 'über'} dem aktuellen Kurs ({last:.2f}) liegen, sonst würde er sofort auslösen")
                mx = float(self.cfg["safe_stop"][family(pos["root"])]["max"])
                if (pos["entry"] - sl if long_ else sl - pos["entry"]) > mx:
                    raise ValueError(f"Safe-Stop: höchstens {mx:g} Punkte vom Einstieg entfernt")
                if sl != pos["sl"]:
                    try:
                        self.broker.modify_stop(pos, sl)
                    except BrokerError as e:
                        raise ValueError(str(e))
                    upd["sl"] = sl
                    msgs.append(f"Stop {pos['sl']:.2f} → {sl:.2f}")
            if clear_tp:
                if self.broker.name != "paper" and pos["broker"] != "paper":
                    raise ValueError("Das Ziel kann beim Broker nicht entfernt werden, nur verschoben")
                upd["tp"] = None
                msgs.append("Ziel entfernt")
            elif tp is not None:
                tp = round_tick(float(tp), tick)
                if (long_ and tp <= last) or (not long_ and tp >= last):
                    raise ValueError(f"Ziel muss {'über' if long_ else 'unter'} dem aktuellen Kurs ({last:.2f}) liegen")
                if tp != pos["tp"]:
                    try:
                        self.broker.modify_target(pos, tp)
                    except BrokerError as e:
                        raise ValueError(str(e))
                    upd["tp"] = tp
                    msgs.append(f"Ziel {(pos['tp'] or 0):.2f} → {tp:.2f}" if pos["tp"] else f"Ziel gesetzt {tp:.2f}")
            note = getattr(self.broker, "last_modify_note", "") or ""
            if upd:
                self.db.update_position(pid, **upd)
                self.db.log(f"{pos['side'].upper()} {pos['qty']}× {pos['root']}: " + " · ".join(msgs))
            if note:
                self.db.log(f"Nicht auf allen Konten geändert: {note}", "warn")
            return {"ok": True, "changed": msgs, "note": note}

    def flatten_all(self):
        with self.lock:
            for s in self.db.pending():
                self.db.update_signal(s["id"], status="abgelehnt", reason="Notaus")
            errors = []
            for pos in self.db.open_positions():
                try:
                    self._close(pos, None, "Notaus")
                except ValueError as e:
                    errors.append(str(e))
            self.cfg["paused"] = True
            self._write_cfg(self.cfg)
            self.db.log("NOTAUS: alles geschlossen, Handel pausiert", "warn")
            if errors:
                raise ValueError("; ".join(errors))
            return {"ok": True}

    def manual_trade(self, b):
        """Trade von Hand aus der App: Einstieg zum aktuellen Kurs, Stop im gewählten Abstand, Ziel = Stop × R,
        Größe nach den Risiko-Einstellungen. Ohne Bias, Bestätigungen und Session-Zeiten (du entscheidest selbst);
        Notaus, News-Pause, max. offene Positionen und Tageslimits gelten weiter. confirm=False = nur Vorschau."""
        if not self.cfg.get("manual_trade"):
            raise ValueError("„Trade von Hand“ ist aus. Einschalten unter Einstellungen → „Trade von Hand“ im Cockpit zeigen.")
        import contextlib
        # Vorschau nur lesen (wartet nicht auf den Bot), Ausführen mit Sperre
        with (self.lock if b.get("confirm") else contextlib.nullcontext()):
            fam = str(b.get("fam") or "NQ").upper()
            if fam not in ("NQ", "ES"):
                raise ValueError("Instrument NQ oder ES")
            side = "long" if str(b.get("side")) == "long" else "short"
            price, ts = self.last_price(fam)
            src = "TradingView"
            if price is None or time.time() - (ts or 0) > 600:
                mp = self._mt5_price_app(fam)   # TradingView schickt gerade nichts: Live-Kurs aus MT5 nehmen
                if mp is None:
                    raise ValueError(f"Kein aktueller Kurs für {fam}: TradingView schickt gerade nichts und von MT5 kommt auch kein Kurs.")
                price, src = mp, "MT5"
            ss = self.cfg["safe_stop"][fam]
            try:
                pts = float(str(b.get("stop_pts") or ss["default"]).replace(",", "."))
                rr = float(str(b.get("rr") or self.cfg["safe_stop"].get("default_rr") or 2).replace(",", "."))
            except ValueError:
                raise ValueError("Stop in Punkten und R als Zahl eingeben")
            if not ss["min"] <= pts <= ss["max"]:
                raise ValueError(f"Stop für {fam} zwischen {ss['min']:g} und {ss['max']:g} Punkten (Safe-Stop-Grenzen)")
            if not 0.5 <= rr <= 10:
                raise ValueError("Ziel zwischen 0,5 und 10 R")
            tick = INSTR[fam]["tick"]
            d = 1 if side == "long" else -1
            sl = round_tick(price - d * pts, tick)
            tp = round_tick(price + d * pts * rr, tick)
            sized = self._size(fam, price, sl)
            if isinstance(sized, str):
                raise ValueError(sized)
            root, qty, risk_usd = sized
            pv = INSTR[root]["pv"]
            prev = {"fam": fam, "side": side, "price": price, "price_src": src, "sl": sl, "tp": tp, "stop_pts": pts, "rr": rr, "root": root, "qty": qty,
                    "risk_usd": round(risk_usd, 2), "win_usd": round(abs(tp - price) * qty * pv, 2), "broker": self.broker.label,
                    "accounts": [self.broker.acc_name(lg) for lg, c in ((self.cfg.get("mt5") or {}).get("accounts") or {}).items() if c.get("bot")]
                    if self.broker.name == "mt5" else []}
            block = None
            if self.cfg["paused"]:
                block = "Handel pausiert (Notaus)"
            else:
                block = self.news_block()
            if not block and len(self.db.open_positions()) >= int(self.cfg["risk"]["max_open"]):
                block = "Maximale Anzahl offener Positionen erreicht (Risiko & Schutz)"
            if not block:
                ds = self.daystop()
                block = ds.get("text") if ds.get("hit") else None
            prev["block"] = block
            if not b.get("confirm"):
                return dict(prev, ok=True, preview=True)
            if block:
                raise ValueError(block)
            sid = uuid.uuid4().hex[:10]
            self.db.add_signal({"id": sid, "ts": time.time(), "ticker": fam + "1!", "root": root, "side": side, "setup": "Manuell",
                                "is_test": 0, "raw": json.dumps({"manuell": True, "stop_pts": pts, "rr": rr}), "entry": price,
                                "sl": sl, "tp": tp, "qty": qty, "risk_usd": risk_usd, "contract": self.broker.contract_name(root),
                                "flags": ["Manuell aus der App"], "status": "wird ausgeführt", "reason": "", "bar_time": None, "confs": ""})
            self.db.log(f"Manueller Trade: {side.upper()} {qty}× {root} @ {price:.2f} · Stop {sl:.2f} · Ziel {tp:.2f}")
            return dict(self._execute(self.db.signal(sid)), **prev)

    def _mt5_price_app(self, fam):
        """Aktueller Kurs aus MT5, umgerechnet auf die App-Skala (TradingView-Kurse): MT5-Mitte minus dem üblichen
        Abstand zwischen MT5- und TradingView-Kerzen (Median der letzten Tage). None, wenn kein MT5-Kurs da ist."""
        if self.broker.name != "mt5":
            return None
        got = self._chart_mt5_src(fam)
        if not got:
            return None
        lg, sym, rows = got
        st = self.mt5_link.accounts().get(str(lg)) or {}
        spec = (st.get("symbols") or {}).get(sym) or {}
        if not st.get("online") or not spec.get("bid"):
            return None
        mid = (spec["bid"] + spec["ask"]) / 2
        since = (time.time() - 5 * 86400) * 1000
        tv = {x[0]: x[1] for x in self.db.read("SELECT t, c FROM bars1 WHERE fam=? AND t>=?", (fam, since))}
        diffs = sorted(r[4] - tv[r[0]] for r in rows if r[0] in tv)
        if not diffs:   # keine 1-Minuten-Kerzen von TradingView: mit der letzten Chart-Kerze vergleichen
            bar = self.last_bar.get(fam)
            if bar and bar.get("time"):   # Kerzen-Beginn; ihr Schluss liegt in der letzten Minute der Kerze
                bt = int(bar["time"] + (self.chart_tf.get(fam) or 300000) - 60000) // 60000 * 60000
                mt = next((r[4] for r in reversed(rows) if r[0] <= bt), None)
                if mt is not None:
                    diffs = [mt - bar["close"]]
        if not diffs:
            return None
        return round_tick(mid - diffs[len(diffs) // 2], INSTR[fam]["tick"])

    def test_signal(self, fam, side):
        with self.lock:
            last = (self.last_bar.get(fam) or {}).get("close")
            price = last or (21000.0 if fam == "NQ" else 6000.0)
            if not last:
                self.last_bar[fam] = {"open": price, "high": price, "low": price, "close": price, "ts": time.time()}
            ss = self.cfg["safe_stop"][fam]["default"] * 0.5
            d = 1 if side == "long" else -1
            return self._on_entry({"ticker": fam + "1!", "action": "buy" if side == "long" else "sell",
                                   "price": price, "stopLoss": price - d * ss, "setup": "Test-Signal"}, is_test=True)

    def reset_paper(self):
        with self.lock:
            if any(p["broker"] == "paper" for p in self.db.open_positions()):
                raise ValueError("Erst alle Paper-Positionen schließen")
            self.db.reset_trades("paper")
            self.db.log("Paper-Konto zurückgesetzt")

    # ───────── Lernmodul ─────────
    @staticmethod
    def strat_of(setup):
        """Zu welcher Strategie ein Signal gehört: Orderflow-Signale beginnen mit „OF “, alles andere ist die FVG-Strategie."""
        return "orderflow" if str(setup or "").upper().startswith("OF ") else "fvg"

    def _sim_bar(self, fam, bar):
        """Simulierte Trades wie echte verfolgen: Stop oder Ziel (Stop zuerst, wenn beides in einer Kerze), sonst Sessionende."""
        bar_ny = ny_time(bar["time"] / 1000) if bar.get("time") else None
        for x in self.db.open_sims():
            if x["fam"] != fam:
                continue
            if x.get("bar_time") and bar.get("time"):
                # erst Kerzen ab dem Schluss der Signal-Kerze (auch bei 1-Minuten-Signalen auf einem 5-Minuten-Hauptchart)
                if bar["time"] < x["bar_time"] + (x.get("tf") or self.chart_tf.get(fam) or 300000):
                    continue
            elif not self._bar_after(x, bar):
                continue
            long_ = x["side"] == "long"
            hit = None
            if (bar["low"] <= x["sl"]) if long_ else (bar["high"] >= x["sl"]):
                hit = (x["sl"], "Stop")
            elif x["tp"] and ((bar["high"] >= x["tp"]) if long_ else (bar["low"] <= x["tp"])):
                hit = (x["tp"], "Ziel")
            elif bar_ny and bar_ny >= self._session_end(x):
                hit = (bar["open"], "Sessionende")
            if hit:
                risk = abs(x["entry"] - x["sl"]) or 1e-9
                d = 1 if long_ else -1
                self.db.update_sim(x["id"], status="geschlossen", closed=time.time(), exit=hit[0],
                                   r=round((hit[0] - x["entry"]) * d / risk, 3), reason=hit[1])

    STOP_VARS = [("Signal-Stop", 1.0), ("Stop +25 %", 1.25), ("Stop +50 %", 1.5), ("Stop doppelt", 2.0)]

    def stop_study(self, days=90):
        """Stop-Check: alle bisherigen Signale (genommen oder nicht) mit weiteren Stops nachspielen – auf den gespeicherten
        1-Minuten-Kerzen bis Sessionende. Ziel bleibt gleich, Ergebnis in R des jeweiligen Stops (= gleiches $-Risiko)."""
        since = time.time() - days * 86400
        rows = self.db.rows("SELECT id, setup, fam, side, entry, sl, tp, bar_time, opened FROM shadow WHERE opened>=? AND bar_time IS NOT NULL "
                            "AND tp IS NOT NULL ORDER BY opened DESC LIMIT 400", (since,))
        res = {name: [] for name, _ in self.STOP_VARS}
        hunted, used = 0, 0
        for x in rows:
            fam = x["fam"]
            tf = self.chart_tf.get(fam) or 300000
            start = x["bar_time"] + tf
            end = self._ny_epoch(self._session_end(x)) * 1000
            if end <= start:
                continue
            bars = self.db.read("SELECT t, o, h, l, c FROM bars1 WHERE fam=? AND t>=? AND t<? ORDER BY t", (fam, start, end))
            if len(bars) < 5:
                continue
            used += 1
            d = 1 if x["side"] == "long" else -1
            base = abs(x["entry"] - x["sl"]) or 1e-9
            out = {}
            for name, m in self.STOP_VARS:
                risk = base * m
                stop = x["entry"] - d * risk
                r = None
                for _, o, h, l, c in bars:
                    if (l <= stop) if d > 0 else (h >= stop):
                        r = -1.0
                        break
                    if (h >= x["tp"]) if d > 0 else (l <= x["tp"]):
                        r = (x["tp"] - x["entry"]) * d / risk
                        break
                if r is None:
                    r = (bars[-1][4] - x["entry"]) * d / risk   # Sessionende
                out[name] = r
            for name in out:
                res[name].append((out[name], out["Signal-Stop"]))
            if out["Signal-Stop"] <= -1.0 and any(out[n] > 0 for n, _ in self.STOP_VARS[1:]):
                hunted += 1   # erst ausgestoppt, mit weiterem Stop wäre es ins Plus gelaufen
        stats = []
        for name, m in self.STOP_VARS:
            pairs = res[name]
            n = len(pairs)
            rs = [p[0] for p in pairs]
            diffs = [p[0] - p[1] for p in pairs]
            md = sum(diffs) / n if n else 0.0
            sd = (sum((v - md) ** 2 for v in diffs) / (n - 1)) ** 0.5 if n > 1 else 0.0
            stats.append({"name": name, "mult": m, "n": n, "wr": round(sum(1 for r in rs if r > 0) / n * 100, 1) if n else None,
                          "avg": round(sum(rs) / n, 3) if n else None, "sum": round(sum(rs), 2) if n else 0.0,
                          "diff": round(md, 3), "z": round(md / (sd / n ** 0.5), 2) if n > 1 and sd > 0 else 0.0})
        return {"n": used, "hunted": hunted, "days": days, "vars": stats, "current": float(self.cfg.get("stop_mult") or 1.0)}

    def sim_view(self):
        """Simulierte Trades je Strategie: Anzahl, Treffer, Ø R, Summe R und die letzten Trades."""
        rows = self.db.rows("SELECT * FROM simtrades ORDER BY opened DESC LIMIT 2000")
        out = {}
        for k, name in STRAT_NAMES.items():
            mine = [x for x in rows if x["strat"] == k]
            done = [x for x in mine if x["status"] == "geschlossen" and x["r"] is not None]
            rs = [x["r"] for x in done]
            n = len(rs)
            out[k] = {"name": name, "mode": (self.cfg.get("strategies") or {}).get(k, "echt"), "open": len(mine) - len(done), "n": n,
                      "wr": round(sum(1 for r in rs if r > 0) / n * 100, 1) if n else None,
                      "avg": round(sum(rs) / n, 3) if n else None, "sum": round(sum(rs), 2) if n else 0.0,
                      "pf": round(sum(r for r in rs if r > 0) / -sum(r for r in rs if r < 0), 2) if any(r < 0 for r in rs) else None,
                      "last": [{k2: x[k2] for k2 in ("setup", "side", "entry", "sl", "tp", "opened", "closed", "exit", "r", "status", "reason")}
                               for x in mine[:30]]}
        return out

    def _close_shadow(self, sh, exit_price):
        risk = abs(sh["entry"] - sh["sl"]) or 1e-9
        d = 1 if sh["side"] == "long" else -1
        self.db.update_shadow(sh["id"], status="geschlossen", closed=time.time(), exit=exit_price,
                              r=round((exit_price - sh["entry"]) * d / risk, 3))

    def _minutes_in(self, obj, bar):
        """Minuten seit dem Einstieg (Schluss der Signal-Kerze) bis zum Schluss dieser Kerze."""
        fam = obj.get("fam") or family(obj["root"])
        if obj.get("bar_time") and bar.get("time"):
            start = obj["bar_time"] + (self.chart_tf.get(fam) or 0)
            return (bar["time"] + (bar.get("len") or 60000) - start) / 60000
        return (time.time() - obj["opened"]) / 60

    @staticmethod
    def _session_end(obj):
        """16:00 NY des Handelstags, an dem das Signal kam (Abend-Signale gehören zum nächsten Tag)."""
        t = ny_time(obj["bar_time"] / 1000) if obj.get("bar_time") else ny_time(obj["opened"])
        day = t.date() if t.time() < dt.time(16) else t.date() + dt.timedelta(days=1)
        while day.weekday() >= 5:
            day += dt.timedelta(days=1)
        return dt.datetime.combine(day, dt.time(16))

    @staticmethod
    def _shadow_session(x):
        try:
            c = json.loads(x.get("ctx") or "{}")
        except ValueError:
            c = {}
        if c.get("session") and c["session"] != "keine":
            return c["session"] if c["session"] in TRADING_SESSIONS else "aus"
        t = ny_time(x["bar_time"] / 1000) if x.get("bar_time") else ny_time(x["opened"])
        return session_of(t)

    def _close_variant(self, v, exit_price):
        d = 1 if v["side"] == "long" else -1
        self.db.update_variant(v["id"], status="geschlossen", closed=time.time(), exit=exit_price,
                               r=round((exit_price - v["entry"]) * d / (v["risk"] or 1e-9), 3))

    def setup_rule(self, setup, sess=None):
        """Status einer Strategie; mit Session: das Schlechtere aus Gesamtbewertung und Bewertung in dieser Session."""
        manual = self.cfg["setup_rules"].get(setup, "auto")
        if manual == "aus":
            return "aus"
        if manual == "an" or not self.cfg["learning"]["enabled"]:
            return "aktiv"
        d = self.learning.get("setups", {}).get(setup) or {}
        st = d.get("status", "lernt")
        if sess:
            ss = ((d.get("sessions") or {}).get(sess) or {}).get("status")
            rank = {"pausiert": 3, "halbe Größe": 2, "aktiv": 1, "lernt": 0}
            if ss and rank.get(ss, 0) > rank.get(st, 0):
                return ss
        return st

    LEARN_GEN = 2   # Generation des Lernmoduls: 2 = Bestätigungs-System (alles davor Gelernte wird einmalig verworfen)

    def reset_learning(self, why="von Hand"):
        """Alles Gelernte vergessen: Strategien, Regeln, Ausstiege, Session-Ziele, Finder. Trades und Konto bleiben. Mit Sicherung."""
        import shutil
        with self.lock:
            stamp = time.strftime("%Y%m%d_%H%M%S")
            bdir = os.path.join(self.data_dir, "sicherung-lernstand-" + stamp)
            os.makedirs(bdir, exist_ok=True)
            for fn in ("learning.json", "strategien.json", "config.json"):
                src = os.path.join(self.data_dir, fn)
                if os.path.exists(src):
                    shutil.copy2(src, os.path.join(bdir, fn))
            n_sh = (self.db.one("SELECT COUNT(*) AS n FROM shadow") or {}).get("n", 0)
            n_it = len((self.disc or {}).get("items") or {})
            self.db.archive_learning(stamp)
            now = time.time()
            self.learning = {"daystop_day": self.learning.get("daystop_day"), "setups": {}, "insights": [],
                             "auto_log": [{"t": now, "text": f"Lernstand zurückgesetzt ({why}): alle bisherigen Strategie-Bewertungen, Regeln, "
                                                             "Ausstiege und gefundenen Strategien vergessen. Ab jetzt zählt nur noch, was neu dazukommt."}]}
            with open(self.learn_path, "w", encoding="utf-8") as fh:
                json.dump(self.learning, fh, indent=2, ensure_ascii=False)
            self.disc = {"items": {}, "last_run": None, "tested": 0, "data": {}}
            self._disc_save()
            self._disc_sent = set()
            self.paths, self.pm_index, self.pm_info, self.sfit = {}, {}, {}, None
            self._ratr_cache, self._smart_pos_cache, self._conf_cache = {}, {}, {}
            self.cfg.update(setup_rules={}, exit_rules={}, rule_filters=[], session_scale={}, learn_epoch=now, learn_gen=self.LEARN_GEN)
            self._write_cfg(self.cfg)
            self.db.log(f"Lernmodul zurückgesetzt ({why}): {n_sh} Schatten-Trades und {n_it} gefundene Strategien archiviert, "
                        f"Regeln/Ausstiege/Session-Ziele geleert. Sicherung im Ordner {os.path.basename(bdir)}", "warn")
            self.notify("learn", "Lernmodul neu gestartet", "Alles bisher Gelernte ist vergessen. Der Bot sucht jetzt neue Strategien "
                        f"mit mindestens {self.cfg['confluence']['min']} Bestätigungen.", "info")
        _t = threading.Timer(240, self.disc_async)
        _t.daemon = True
        _t.start()
        return {"ok": True, "backup": os.path.basename(bdir), "shadows": n_sh, "strategies": n_it}

    def learn(self):
        """Tägliche Auswertung aller Schatten-Trades je Strategie. Senkt Risiko automatisch, erhöht es nie über normal."""
        with self.lock:
            L = self.cfg["learning"]
            by = {}
            for s in self.db.closed_shadows():
                by.setdefault(s["setup"], []).append(s)
            prev = self.learning.get("setups", {})
            setups, insights = {}, []
            for name, lst in sorted(by.items()):
                recent = lst[-int(L["window"]):]
                rs = [x["r"] for x in recent]
                n = len(rs)
                avg = sum(rs) / n
                if n < int(L["min_trades"]):
                    status = "lernt"
                elif avg < float(L["pause_below_r"]):
                    status = "pausiert"
                elif avg < float(L["half_below_r"]):
                    status = "halbe Größe"
                else:
                    status = "aktiv"
                old = (prev.get(name) or {}).get("status")
                if old and old != status:
                    msg = f"{name}: {old} → {status} (Ø {avg:+.2f} R aus den letzten {n} Trades)"
                    insights.append({"kind": "change", "text": msg})
                    self.db.log("Lernmodul: " + msg, "warn" if status in ("pausiert", "halbe Größe") else "info")
                # Je Session getrennt bewerten: schwache Sessions werden nur dort gebremst
                sess_rows = {}
                for x in lst[-max(150, int(L["window"]) * 5):]:
                    sess_rows.setdefault(self._shadow_session(x), []).append(x["r"])
                old_ss = (prev.get(name) or {}).get("sessions") or {}
                sessions = {}
                for sk, srs in sess_rows.items():
                    srs = srs[-int(L["window"]):]
                    sn, savg = len(srs), sum(srs) / len(srs)
                    sst = ("lernt" if sn < int(L["min_trades"]) else "pausiert" if savg < float(L["pause_below_r"])
                           else "halbe Größe" if savg < float(L["half_below_r"]) else "aktiv")
                    sessions[sk] = {"n": sn, "avg_r": round(savg, 3), "status": sst,
                                    "winrate": round(sum(1 for r in srs if r > 0) / sn * 100, 1)}
                    o_ss = (old_ss.get(sk) or {}).get("status")
                    if o_ss and o_ss != sst and sst != "lernt":
                        msg = f"{name} in {SESSION_NAMES.get(sk, sk)}: {o_ss} → {sst} (Ø {savg:+.2f} R aus {sn} Trades)"
                        insights.append({"kind": "change", "text": msg})
                        self.db.log("Lernmodul: " + msg, "warn" if sst in ("pausiert", "halbe Größe") else "info")
                hours = {}
                for x in lst[-150:]:
                    hours.setdefault(x["ny_hour"], []).append(x["r"])
                for h, v in sorted(hours.items()):
                    if len(v) >= 6:
                        m = sum(v) / len(v)
                        if m <= -0.3:
                            insights.append({"kind": "bad", "text": f"{name} verliert um {h}:00 NY (Ø {m:+.2f} R aus {len(v)} Trades)"})
                        elif m >= 0.5:
                            insights.append({"kind": "good", "text": f"{name} läuft stark um {h}:00 NY (Ø {m:+.2f} R aus {len(v)} Trades)"})
                setups[name] = {"sessions": sessions, "status": status, "n": n, "total": len(lst), "avg_r": round(avg, 3),
                                "winrate": round(sum(1 for r in rs if r > 0) / n * 100, 1), "sum_r": round(sum(rs), 2)}
            self.learning = {"last_run": time.time(), "last_day": str(ny_date()), "setups": setups, "insights": insights[:15],
                             "rejected_rules": self.learning.get("rejected_rules") or [], "auto_log": self.learning.get("auto_log") or [],
                             "daystop_day": self.learning.get("daystop_day"), "exit_blocked": self.learning.get("exit_blocked") or {}}
            with open(self.learn_path, "w", encoding="utf-8") as f:
                json.dump(self.learning, f, indent=2, ensure_ascii=False)
            return self.learning

    def auto_adopt(self):
        """Setzt Ergebnisse aus Varianten-Labor und Regel-Finder selbst um – und nimmt sie zurück, wenn sie sich nicht bewähren."""
        if not self.cfg["learning"].get("auto_adopt", True):
            return []
        with self.lock:
            done = []
            # 1) Ausstiege: empfohlene Variante übernehmen (oder zurück aufs Signal-Ziel, wenn das wieder besser ist)
            er = dict(self.cfg.get("exit_rules") or {})
            blocked = self.learning.get("exit_blocked") or {}
            for row in self.variant_view()["setups"]:
                rec = row["rec"]
                if not rec or rec == row["applied"]:
                    continue
                b_ = blocked.get(row["setup"]) or {}
                if b_.get("var") == rec and b_.get("until", 0) > time.time():
                    continue   # in echten Trades gerade erst als schlechter erkannt: 30 Tage nicht wieder übernehmen
                if rec == "Signal-Ziel":
                    er.pop(row["setup"], None)
                else:
                    er[row["setup"]] = rec
                c = row["cols"][rec]
                done.append(f"{row['setup']}: Ausstieg {row['applied']} → {rec} (Ø {_fmt(c['avg'], '+.2f')} R aus {c['n']} Signalen)")
            # 1b) Echte Trades: frühe Ausstiege, die nachweislich kosten, zurücknehmen
            done += self._exit_learn(er)
            # 2) Regeln: bewährte übernehmen, schlecht laufende Auto-Regeln wieder entfernen
            rf = self.rules_find()
            rejected = set(self.learning.get("rejected_rules") or [])
            rules = []
            for r in rf["active"]:
                key = json.dumps([r["setup"], r["conds"], r["action"]])
                if r.get("auto") and r["blocked_n"] >= 15 and r["blocked_r"] > 0:
                    rejected.add(key)
                    done.append(f"Regel verworfen – {r['setup']} {'meiden' if r['action'] == 'avoid' else 'nur'}, wenn {r['label']}: "
                                f"die geblockten {r['blocked_n']} Signale hätten {_fmt(r['blocked_r'], '+.1f')} R gebracht")
                    continue
                rules.append({k: r[k] for k in ("setup", "conds", "action", "label", "added", "active", "auto") if k in r})
            have = {json.dumps([r["setup"], r["conds"], r["action"]]) for r in rules}
            for f in rf["found"]:
                key = json.dumps([f["setup"], f["conds"], f["action"]])
                mine = [r for r in rules if r["setup"] == f["setup"] and r.get("auto")]
                if key in have or key in rejected or len(mine) >= 3 or len(rules) >= 50:
                    continue
                if f["action"] == "only" and any(r["action"] == "only" for r in mine):
                    continue   # höchstens eine „nur wenn“-Regel je Strategie, sonst wird es zu eng
                rules.append({"setup": f["setup"], "conds": f["conds"], "action": f["action"], "label": f["label"],
                              "added": time.time(), "active": True, "auto": True})
                have.add(key)
                done.append(f"Regel übernommen – {f['setup']} {'meiden' if f['action'] == 'avoid' else 'nur'}, wenn {f['label']} "
                            f"(Ø {_fmt(f['avg_match'], '+.2f')} R gegenüber {_fmt(f['avg_rest'], '+.2f')} R, {f['n']} Signale)")
            # 3) Session-Ziele: realistische Stop-/Ziel-Abstände je Session
            sc = {k: dict(v) for k, v in (self.cfg.get("session_scale") or {}).items()}
            fit = (self.sfit or {}).get("groups") or {}
            for key, g in sorted(fit.items()):
                if not g["rec"] or ("|" in key and g["n"] < 60):
                    continue
                name = key if "|" not in key else key.split("|")[0] + " in " + SESSION_NAMES.get(key.split("|")[1], key.split("|")[1])
                name = SESSION_NAMES.get(name, name)
                if g["rec"]["f"] >= 1.0 and g["rec"]["g"] >= 1.0:
                    sc[key] = None
                    done.append(f"Session-Ziele {name}: zurück auf die Abstände aus dem Signal")
                else:
                    sc[key] = {"f": g["rec"]["f"], "g": g["rec"]["g"], "added": time.time(), "auto": True,
                               "gain": round(g["best"]["avg"] - g["cur"]["avg"], 3)}
                    done.append(f"Session-Ziele {name}: Ziel {g['rec']['f'] * 100:.0f} %, Stop {g['rec']['g'] * 100:.0f} % der Signal-Abstände "
                                f"(Ø {_fmt(g['cur']['avg'], '+.2f')} → {_fmt(g['best']['avg'], '+.2f')} R aus {g['n']} Signalen)")
            if done:
                self.cfg["session_scale"] = {k: v for k, v in sc.items() if v}
                self.update_cfg({"exit_rules": er, "rule_filters": rules})
                if any(k not in er for k in (self.cfg.get("exit_rules") or {})):
                    self.cfg["exit_rules"] = er
                    self._write_cfg(self.cfg)
                for d in done:
                    self.db.log("Lernmodul (automatisch): " + d)
            self.learning["rejected_rules"] = sorted(rejected)
            self.learning["auto_log"] = ([{"t": time.time(), "text": d} for d in done] + (self.learning.get("auto_log") or []))[:30]
            with open(self.learn_path, "w", encoding="utf-8") as fh:
                json.dump(self.learning, fh, indent=2, ensure_ascii=False)
            return done

    def learning_view(self):
        rows = []
        names = set(self.learning.get("setups", {})) | set(self.cfg["setup_rules"]) | \
            {s["setup"] for s in self.db.rows("SELECT DISTINCT setup FROM shadow")} | set(KNOWN_SETUPS)
        order = {n: i for i, n in enumerate(KNOWN_SETUPS)}
        for name in sorted(names, key=lambda n: (order.get(n, 99), n)):
            d = dict(self.learning.get("setups", {}).get(name) or {"status": "lernt", "n": 0, "total": 0})
            d["setup"] = name
            d["manual"] = self.cfg["setup_rules"].get(name, "auto")
            d["effective"] = self.setup_rule(name)
            d["open"] = len([s for s in self.db.open_shadows() if s["setup"] == name])
            rows.append(d)
        return {"last_run": self.learning.get("last_run"), "setups": rows,
                "insights": self.learning.get("insights", []), "params": self.cfg["learning"],
                "auto_log": self.learning.get("auto_log", [])}

    # ───────── Hintergrund ─────────
    def _peaks_update(self, accs):
        """Höchststand je Konto merken (für mitlaufende Gesamtgrenzen), auch über einen Neustart der App hinweg."""
        path = os.path.join(self.data_dir, "mt5_hoechststaende.json")
        if not getattr(self, "_peaks_loaded", False):
            self._peaks_loaded = True
            try:
                with open(path, encoding="utf-8") as f:
                    MT5_PEAKS.update({str(k): float(v) for k, v in json.load(f).items()})
            except (OSError, ValueError):
                pass
        changed = False
        for lg, a in accs.items():
            if not a.get("online"):
                continue
            pk = mt5_peak(lg, a)
            if pk > MT5_PEAKS.get(lg, 0) + 0.005:
                MT5_PEAKS[lg] = round(pk, 2)
                changed = True
        if changed:
            try:
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(MT5_PEAKS, f)
                os.replace(tmp, path)
            except OSError:
                pass

    def _cons_watch(self):
        """Konsistenzregel je MT5-Konto: einmal am Tag melden, wenn ein Konto seine Tages-Gewinngrenze erreicht hat."""
        if time.time() - getattr(self, "_cons_at", 0) < 20:
            return
        self._cons_at = time.time()
        seen = getattr(self, "_cons_seen", None)
        if seen is None:
            seen = self._cons_seen = {}
        accs = self.mt5_link.accounts()
        self._peaks_update(accs)
        try:
            self._bridge_autoupdate(accs)
        except Exception:  # noqa: BLE001
            pass
        for lg, c in ((self.cfg.get("mt5") or {}).get("accounts") or {}).items():
            a = accs.get(lg)
            ce = mt5_eff_conf(self.cfg, c)
            if a and a.get("online") and c.get("bot") and (ce.get("day_win") or ce.get("day_loss")):
                room, why = mt5_rule_room(dict(ce, rules_on=False), a)
                key = "d" + lg
                if room == 0 and seen.get(key) != str(a.get("today") or ""):
                    seen[key] = str(a.get("today") or "")
                    name = c.get("label") or next((t["name"] for t in self.cfg["mt5"].get("terminals") or [] if t["login"] == lg), lg)
                    txt = f"{name}: {why}. Die anderen Konten handeln weiter, offene Positionen laufen normal zu Ende."
                    self.db.log(txt)
                    self.notify("daystop", "Tages-Stopp für ein Konto", txt, "good" if "ziel" in why.lower() else "bad")
            cap = mt5_cons_cap(c)
            if cap is None or not a or not a.get("online"):
                continue
            pnl, day = mt5_day_pnl(a), str(a.get("today") or "")
            if pnl >= cap and seen.get(lg) != day:
                seen[lg] = day
                name = c.get("label") or next((t["name"] for t in self.cfg["mt5"].get("terminals") or [] if t["login"] == lg), lg)
                p_, c_ = f"{pnl:+,.0f}".replace(",", "."), f"{cap:,.0f}".replace(",", ".")
                txt = (f"{name}: heute {p_} $ – Grenze für die Konsistenzregel ({c_} $) erreicht. "
                       "Der Bot eröffnet dort heute keine neuen Trades mehr, die anderen Konten handeln weiter. "
                       "Offene Positionen laufen normal zu Ende.")
                self.db.log(txt)
                self.notify("daystop", "Konsistenzregel erreicht", txt, "good")

    def _copy_loop(self):
        """Copytrading läuft getrennt vom Bot, jede Sekunde."""
        while True:
            time.sleep(1)
            cp = self.mt5_copier
            try:
                cp.tick()
            except Exception as e:   # darf nie sterben
                cp.status["error"] = str(e)
            try:
                self._cons_watch()
            except Exception:  # noqa: BLE001  (nur Meldung, darf nie stören)
                pass
            if time.time() - getattr(self, "_syms_at", 0) > 5:
                self._syms_at = time.time()
                try:   # Symbol-Liste für FVG-Bridge aktuell halten (neu eingetragene Symbole sofort prüfen lassen)
                    self.mt5_link.write_symbols()
                except Exception:  # noqa: BLE001
                    pass
            while cp.log:
                level, msg = cp.log.pop(0)
                self.db.log(msg, level)
            mt = self.mt5_terms
            while mt.log:
                level, msg = mt.log.pop(0)
                self.db.log(msg, level)
                if level in ("warn", "error"):
                    self.notify("errors", "MT5-Starter", msg, "bad")
            if time.time() - getattr(self, "_chart_at", 0) > 60:
                self._chart_at = time.time()
                try:
                    self.mt5_chart_fix()
                except Exception as e:   # nur Komfort, darf den Loop nicht stoppen
                    self.db.log(f"Chart-Prüfung: {e}", "warn")
            if mt.terms and time.time() - self._watch_at > 30 and time.time() - self._started > 20:
                self._watch_at = time.time()
                accs = self.mt5_link.accounts()
                threading.Thread(target=mt.watch, args=(accs,), daemon=True).start()
            if time.time() - self._started > 600 and time.time() - self.backup_state.get("checked", 0) > 3600:
                self.backup_state["checked"] = time.time()
                if self.backup_due():
                    try:
                        self.backup_run()
                    except ValueError:
                        pass
            if self.broker.name == "mt5":
                try:
                    self.mt5_fill_pnl()
                except Exception as e:   # nur Anzeige, darf den Loop nicht stoppen
                    cp.status["error"] = cp.status.get("error") or f"Gewinn je Konto: {e}"
            if any(t["source"] == "topstep" for t in self.cfg.get("tracked") or []) and time.time() - self._ts_cache.get("at", 0) > 60:
                self._ts_cache["at"] = time.time()
                try:
                    b = BROKERS["topstep"](self.cfg)
                    b.connect()
                    since = min([dt.datetime.fromisoformat(t["start_day"]).timestamp() for t in self.cfg["tracked"]
                                 if t["source"] == "topstep" and t["start_day"]] or [time.time() - 120 * 86400])
                    self._ts_cache.update(ok=True, error="", balance=b.balance(), days=b.day_summary(since - 86400), seen=time.time())
                except BrokerError as e:
                    self._ts_cache.update(ok=False, error=str(e))

    def mt5_view(self):
        accs = self.mt5_link.accounts()
        conf = self.cfg["mt5"].get("accounts") or {}
        rows = []
        hidden = set(self.cfg["mt5"].get("hidden") or [])
        for lg in sorted(set(accs) | set(conf), key=lambda x: (x not in accs, x)):
            a, c = accs.get(lg) or {}, conf.get(lg) or {}
            if lg in hidden and not a.get("online"):
                continue   # entfernt: erscheint erst wieder, wenn sich das Konto aus MT5 meldet
            rows.append({"login": lg, "server": a.get("server", ""), "company": a.get("company", ""),
                         "currency": a.get("currency", ""), "balance": a.get("balance"), "equity": a.get("equity"),
                         "online": bool(a.get("online")), "can_trade": bool(a.get("can_trade")), "seen": a.get("seen"),
                         "positions": len(a.get("positions") or []), "bot": bool(c.get("bot")), "copy": bool(c.get("copy")),
                         "factor": float(c.get("factor") or 1.0), "no_allday": bool(c.get("no_allday")),
                         "hours_mode": c.get("hours_mode") or ("sess" if c.get("no_allday") else "all"),
                         "hours_from": c.get("hours_from") or "", "hours_to": c.get("hours_to") or "",
                         "day_win": c.get("day_win") or 0, "day_loss": c.get("day_loss") or 0, "max_spread": c.get("max_spread") or 0,
                         "spread": (lambda sp: round(sp["ask"] - sp["bid"], 2) if sp and sp.get("ask") and sp.get("bid") else None)(
                             (a.get("symbols") or {}).get(self.mt5_link.sym_for(lg, "NQ"))) if a else None,
                         "day_block": (lambda ce: mt5_rule_room(dict(ce, rules_on=False), a)[1]
                                       if a and (ce.get("day_win") or ce.get("day_loss")) and mt5_rule_room(dict(ce, rules_on=False), a)[0] == 0 else "")(mt5_eff_conf(self.cfg, c)),
                         "cons": {"on": bool(c.get("cons_on")), "pct": c.get("cons_pct") or 0, "target": c.get("cons_target") or 0,
                                  "cap": mt5_cons_cap(c), "today": mt5_day_pnl(a) if a else None},
                         "rules": dict({k: c.get(k) or 0 for k in ("rule_size", "rule_daily", "rule_total", "rule_trade", "rule_target")},
                                       on=bool(c.get("rules_on")), trail=bool(c.get("rule_trail")),
                                       limits=mt5_rule_limits(c, mt5_peak(lg, a, float(c.get("rule_size") or 0)) if a else None),
                                       room=mt5_rule_room(mt5_eff_conf(self.cfg, c), a) if a and c.get("rules_on") else None),
                         "sym_NQ": c.get("sym_NQ") or "", "sym_ES": c.get("sym_ES") or "",
                         "chart": self._chart_check(lg, a) if a else None,
                         "eff": {fam: {"name": self.mt5_link.sym_for(lg, fam),
                                       "found": bool((a.get("symbols") or {}).get(self.mt5_link.sym_for(lg, fam))) if a else None}
                                 for fam in ("NQ", "ES")},
                         "symbols": {k: bool(v) for k, v in (a.get("symbols") or {}).items()},
                         "nqc": [x for x in (a.get("nqc") or []) if x.get("trade")][:4]})
        st = self.mt5_copier.status
        names = {t["login"]: t["name"] for t in (self.cfg["mt5"].get("terminals") or [])}
        for r in rows:
            r["label"] = (conf.get(r["login"]) or {}).get("label") or names.get(r["login"], "")
        return {"dir": self.mt5_link.dir, "diag": self.mt5_link.diag(), "accounts": rows, "terminals": self.terminals_view(),
                "copy": {"last": st.get("last"), "error": st.get("error"), "copies": st.get("copies"), "waiting": st.get("waiting") or []}}

    def _chart_check(self, login, a):
        """Liegt die Bridge auf dem Nasdaq-Chart dieses Kontos in der eingestellten Zeiteinheit?"""
        ch = a.get("chart")
        if not ch:
            return {"known": False}
        want_sym = self.mt5_link.sym_for(login, "NQ")
        want_min = int(self.cfg["mt5"].get("chart_minutes") or 5)
        return {"known": True, "symbol": ch["symbol"], "minutes": ch["minutes"], "want_symbol": want_sym, "want_minutes": want_min,
                "ok": ch["symbol"] == want_sym and ch["minutes"] == want_min}

    def mt5_chart_fix(self):
        """Bridges auf falschem Chart umstellen lassen (höchstens alle 5 Minuten je Konto)."""
        if not self.cfg["mt5"].get("chart_fix", True):
            return
        last = getattr(self, "_chart_fix_at", {})
        self._chart_fix_at = last
        jobs = []
        for lg, a in self.mt5_link.accounts().items():
            if not a.get("online") or round(self.mt5_link._num(a.get("version"), 0) * 100) < 205:
                continue
            chk = self._chart_check(lg, a)
            if chk.get("known") and not chk["ok"] and time.time() - last.get(lg, 0) > 300:
                if not (a.get("symbols") or {}).get(chk["want_symbol"]):
                    continue   # Symbol auf diesem Konto unbekannt: nichts umstellen, das zeigt die Konto-Karte
                last[lg] = time.time()
                jobs.append((lg, {"action": "chart", "symbol": chk["want_symbol"], "minutes": chk["want_minutes"]}))
                self.db.log(f"MT5-Konto {lg}: Bridge liegt auf {chk['symbol']} {chk['minutes']} Min, wird auf "
                            f"{chk['want_symbol']} {chk['want_minutes']} Min umgestellt")
        if jobs:
            for r in self.mt5_link.send(jobs, wait=5):
                if not r.get("ok"):
                    self.db.log(f"MT5-Konto {r['login']}: Chart umstellen fehlgeschlagen: {r.get('error')}", "warn")

    def terminals_view(self):
        mt = self.mt5_terms
        accs = self.mt5_link.accounts()
        out = []
        for t in mt.terms:
            st = mt.state.get(t["id"]) or {}
            a = accs.get(t["login"]) or {}
            run = mt.running(t)
            hint, lines = "", []
            if not a.get("online") and t["id"] not in mt._busy:
                dc = self._diag_cache.get(t["id"])
                fresh = time.time() - st.get("started", 0) > 45   # direkt nach dem Start: alte Meldung stehen lassen
                if fresh and (not dc or time.time() - dc[0] > 15):
                    try:
                        dc = (time.time(), *mt.diagnose(t))
                    except OSError:
                        dc = (time.time(), "", [])
                    self._diag_cache[t["id"]] = dc
                if dc:
                    hint, lines = dc[1], dc[2]
            out.append({"hint": hint, "lines": lines, "user": st.get("user", ""), "version": a.get("version") or "","id": t["id"], "name": t["name"], "login": t["login"], "server": t["server"], "base": t["base"],
                        "auto": t["auto"], "has_pw": bool(t.get("password")), "running": run,
                        "online": bool(a.get("online")), "balance": a.get("balance"), "company": a.get("company", ""),
                        "step": st.get("step", ""), "error": "" if a.get("online") else st.get("error", ""), "restarts": st.get("restarts", 0),
                        "folder": mt.folder(t), "busy": t["id"] in mt._busy})
        return {"list": out, "installs": self._installs_cached(), "windows": os.name == "nt" or bool(os.environ.get("FVG_MT5_LAUNCH")),
                "bridge": self.bridge_version()}

    _diag_cache = {}

    def _installs_cached(self):
        c = getattr(self, "_inst_cache", (0, []))
        if time.time() - c[0] > 60:
            c = (time.time(), Mt5Terminals.installs())
            self._inst_cache = c
        return c[1]

    def terminal_action(self, b):
        act = str(b.get("action") or "")
        mt = self.mt5_terms
        terms = [dict(t) for t in (self.cfg.get("mt5") or {}).get("terminals") or []]
        if act in ("add", "edit"):
            t = next((x for x in terms if x["id"] == b.get("id")), None) if act == "edit" else None
            if act == "edit" and not t:
                raise ValueError("Konto nicht gefunden")
            if t is None:
                t = {"id": uuid.uuid4().hex[:8]}
                terms.append(t)
            for k in ("name", "login", "server", "base", "auto"):
                if k in b:
                    t[k] = b[k]
            if b.get("password") not in (None, "", MASK):
                t["password"] = b["password"]
            elif act == "add":
                raise ValueError("Bitte das Passwort des MT5-Kontos eintragen (das Trading-/Master-Passwort)")
            login = str(t.get("login") or "").strip()
            accs = dict((self.cfg.get("mt5") or {}).get("accounts") or {})
            a = dict(accs.get(login) or {"bot": False, "copy": False, "factor": 1})
            a["label"] = str(t.get("name") or "").strip()
            if "bot" in b:
                a["bot"] = bool(b["bot"])
            if b.get("sym_NQ") is not None:
                a["sym_NQ"] = str(b["sym_NQ"]).strip()
            accs[login] = a
            hid = [x for x in (self.cfg.get("mt5") or {}).get("hidden") or [] if x != login]   # wieder angelegt: nicht mehr ausblenden
            self.update_cfg({"mt5": {"terminals": terms, "accounts": accs, "hidden": hid}})
            t = next(x for x in self.cfg["mt5"]["terminals"] if x["login"] == login)
            self.db.log(f"MT5-Konto „{t['name']}“ ({login}) {'angelegt' if act == 'add' else 'geändert'}")
            if act == "add" and t["auto"]:
                threading.Thread(target=self._term_start_bg, args=(t,), daemon=True).start()
            return {"ok": True, "id": t["id"]}
        if act == "restart_all":
            terms_ = list(self.cfg["mt5"].get("terminals") or [])
            if not terms_:
                raise ValueError("Keine Konten im MT5-Starter")
            threading.Thread(target=self._restart_all_bg, args=(terms_, "von Hand"), daemon=True).start()
            return {"ok": True, "count": len(terms_)}
        t = next((x for x in self.cfg["mt5"]["terminals"] if x["id"] == b.get("id")), None)
        if not t and act != "remove":
            raise ValueError("Konto nicht gefunden")
        if act == "start":
            mt.state.setdefault(t["id"], {}).update(restarts=0)
            threading.Thread(target=self._term_start_bg, args=(t,), daemon=True).start()
            return {"ok": True, "background": True}
        if act == "stop":
            # „automatisch starten“ bleibt, wie es ist; der Wächter wartet nach einem Stopp aber nicht ewig.
            # Wer ein Konto dauerhaft aus will, schaltet „automatisch starten“ ab.
            return mt.stop(t)
        if act == "restart":
            mt.stop(t, manual=False)
            mt.state.setdefault(t["id"], {}).update(stopped=0, restarts=0, ready=False)   # ready=False: neueste FVG-Bridge einspielen
            threading.Thread(target=self._term_start_bg, args=(t,), daemon=True).start()
            return {"ok": True, "background": True}
        if act == "remove" and t is None:
            # Konto ohne Starter (MT5 von Hand geöffnet): ausblenden und alles abschalten, nichts löschen
            login = str(b.get("login") or "")
            if not login.isdigit():
                raise ValueError("Konto nicht gefunden")
            note = self._acc_release(login)
            m5 = self.cfg.get("mt5") or {}
            acc = dict((m5.get("accounts") or {}).get(login) or {}, bot=False, copy=False)
            patch = {"mt5": {"hidden": list(m5.get("hidden") or []) + [login], "accounts": {login: acc}}}
            if str((m5.get("copy") or {}).get("master") or "") == login:
                patch["mt5"]["copy"] = {"master": "", "enabled": False}   # Hauptkonto weg: Copytrading aus
            self.update_cfg(patch)
            self.db.log(f"MT5-Konto {login} aus der Liste entfernt (Bot und Kopieren dort aus). Es erscheint wieder, sobald es sich aus MT5 meldet.")
            return {"ok": True, "note": note}
        if act == "remove":
            note = self._acc_release(t["login"])
            mt.stop(t)
            self.update_cfg({"mt5": {"terminals": [x for x in terms if x["id"] != t["id"]]}})
            self.db.log(f"MT5-Konto „{t['name']}“ entfernt. Der MT5-Ordner bleibt erhalten: {mt.folder(t)}")
            return {"ok": True, "folder": mt.folder(t), "note": note}
        raise ValueError("Unbekannte Aktion")

    def _acc_release(self, login):
        """Vor dem Entfernen eines MT5-Kontos: Ist dort wirklich noch ein Bot-Trade offen? Maßgeblich ist MT5 selbst,
        nicht der Merker der App. Hängt ein Trade der App noch an dem Konto, obwohl in MT5 nichts mehr offen ist
        (oder das Konto gar nicht mehr erreichbar ist), wird das Konto aus diesem Trade gelöst. Rückgabe: Hinweistext oder ""."""
        login = str(login)
        try:
            st = (self.mt5_link.accounts() or {}).get(login)
        except Exception:  # noqa: BLE001
            st = None
        online = bool(st and st.get("online"))
        live = {p["ticket"] for p in (st or {}).get("positions") or []}
        loose = []
        for p in self.db.open_positions():
            if p.get("broker") != "mt5":
                continue
            ref = p.get("broker_ref") or {}
            a = (ref.get("accounts") or {}).get(login)
            if not a or not a.get("open", True):
                continue
            if online and (st.get("seen") or 0) < (p.get("opened") or 0) + 1:
                raise ValueError("Auf diesem Konto wurde gerade erst ein Trade eröffnet. Bitte ein paar Sekunden warten und noch einmal versuchen.")
            if online and a.get("ticket") in live:
                raise ValueError(f"Auf diesem Konto ist in MT5 noch eine Position offen (Ticket {a.get('ticket')}, {p.get('setup')}). "
                                 "Erst schließen, dann entfernen.")
            loose.append((p, ref, a))
        for p, ref, a in loose:
            a["open"] = False
            a["released"] = time.time()
            self.db.update_position(p["id"], broker_ref=ref)
        if not loose:
            return ""
        if online:
            note = (f"Die App hatte auf Konto {login} noch {len(loose)} Trade(s) als offen vermerkt, in MT5 ist dort aber nichts mehr offen. "
                    "Der Vermerk wurde gelöscht.")
        else:
            note = (f"Konto {login} ist nicht verbunden, die App konnte dort nicht nachsehen. {len(loose)} Trade(s) wurden vom Konto gelöst. "
                    "Falls in MT5 doch noch eine Position läuft, behält sie Stop und Ziel beim Broker, wird aber nicht mehr von der App verwaltet.")
        self.db.log("MT5: " + note, "warn")
        return note

    def bridge_version(self):
        """Version der FVG-Bridge, die in dieser App steckt (aus dem Quelltext)."""
        try:
            m = re.search(r'#define BRIDGE_VERSION "([\d.]+)"', self.mt5_sources()[0])
            return m.group(1) if m else ""
        except Exception:  # noqa: BLE001
            return ""

    def _restart_all_bg(self, terms, why):
        """MT5-Konten nacheinander neu starten (mit neuester FVG-Bridge), damit nicht alle gleichzeitig weg sind."""
        mt = self.mt5_terms
        for t in terms:
            try:
                mt.stop(t, manual=False)
                mt.state.setdefault(t["id"], {}).update(stopped=0, restarts=0, ready=False)
                mt.start(t, reason=why)
            except Exception as e:  # noqa: BLE001
                self.db.log(f"MT5 „{t.get('name')}“ neu starten: {e}", "warn")
            time.sleep(3)

    def _bridge_autoupdate(self, accs):
        """Nach einem App-Update: Konten mit veralteter FVG-Bridge neu starten, sobald dort keine Position offen ist."""
        cur = self.bridge_version()
        if not cur:
            return
        done = getattr(self, "_bridge_done", None)
        if done is None:
            done = self._bridge_done = set()
        todo = []
        for t in (self.cfg.get("mt5") or {}).get("terminals") or []:
            a = accs.get(str(t["login"])) or {}
            if t["id"] in done or not a.get("online") or a.get("positions"):
                continue
            try:
                old = float(a.get("version") or 0) < float(cur) - 1e-9
            except ValueError:
                old = False
            if old and t.get("auto", True) and t["id"] not in self.mt5_terms._busy:
                done.add(t["id"])
                todo.append(t)
                self.db.log(f"MT5 „{t['name']}“: FVG-Bridge {a.get('version')} ist veraltet, starte mit {cur} neu")
        if todo:
            threading.Thread(target=self._restart_all_bg, args=(todo, "neue FVG-Bridge"), daemon=True).start()

    def _term_start_bg(self, t):
        try:
            self.mt5_terms.start(t, reason="von Hand")
        except BrokerError as e:
            self.db.log(str(e), "error")

    def mt5_install(self, source, chart_source=None):
        """Legt den EA (MQL5/Experts) und den Chart-Indikator (MQL5/Indicators) in alle gefundenen MT5-Installationen."""
        base = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "MetaQuotes", "Terminal")
        files = [("Experts", "FVG-Bridge.mq5", source)] + ([("Indicators", "FVG-Chart.mq5", chart_source)] if chart_source else [])
        done = []
        try:
            names = os.listdir(base)
        except OSError:
            names = []
        for n in names:
            ok = False
            for sub, fn, src in files:
                d = os.path.join(base, n, "MQL5", sub)
                if os.path.isdir(d):
                    try:
                        with open(os.path.join(d, fn), "w", encoding="utf-8-sig", newline="\r\n") as f:
                            f.write(src)
                        ok = True
                    except OSError:
                        pass
            if ok:
                done.append(n)
        for _, fn, src in files:
            with open(os.path.join(self.data_dir, fn), "w", encoding="utf-8-sig", newline="\r\n") as f:
                f.write(src)
        self.mt5_link.ensure_dir()
        self.mt5_link.write_symbols()
        self.db.log(f"MT5: EA und Chart-Vorlage in {len(done)} MetaTrader-Installation(en) gelegt")
        return {"ok": True, "count": len(done), "copy": self.data_dir}

    def _loop(self):
        while True:
            time.sleep(2)
            try:
                self.tick()
            except Exception as e:   # Hintergrundschleife darf nie sterben
                self.db.log(f"Hintergrundfehler: {e}", "error")

    def _eval_day(self, set_day=None):
        """Tag des letzten Tagesabschlusses (Datei im Datenordner, übersteht Neustarts)."""
        path = os.path.join(self.data_dir, "letzter_tagesabschluss.txt")
        if set_day:
            self._eval_day_v = set_day
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(set_day)
            except OSError:
                pass
            return set_day
        if getattr(self, "_eval_day_v", None) is None:
            try:
                with open(path, encoding="utf-8") as f:
                    self._eval_day_v = f.read().strip()
            except OSError:   # erstes Mal nach dem Update: bisherigen Stand übernehmen, nichts doppelt senden
                self._eval_day_v = self.learning.get("last_day") or ""
        return self._eval_day_v

    def tick(self):
        with self.lock:
            now = time.time()
            self._last_loop = now
            self._check_daystop()
            self._check_silence()
            self._late_run()
            for s in self.db.pending():
                if s["expires"] and now > s["expires"]:
                    self.db.update_signal(s["id"], status="verfallen", reason="Zeit abgelaufen")
                    self.db.log(f"Vorschlag {s['side'].upper()} {s['root']} verfallen")
            r = self.cfg["risk"]
            t = ny_time()
            if t.weekday() < 5 and now - getattr(self, "_bias_tick", 0) > 60:
                # Bias auch ohne Signal und ohne offenes App-Fenster zu Session-Beginn bestimmen (und nach Discord melden)
                self._bias_tick = now
                for fam_ in sorted(self.last_bar or {}):
                    try:
                        if self.cfg["bias"]["mode"] != "aus":
                            self._bias_get(fam_)
                    except Exception:  # noqa: BLE001
                        pass
            if t.weekday() < 5 and t.strftime("%H:%M") >= "16:00" and self._eval_day() != str(t.date()):
                self._eval_day(str(t.date()))   # eigener Merker: ein Neu-Bewerten im Lernmodul darf den Tagesabschluss nicht verhindern
                for sh in self.db.open_shadows():
                    last = (self.last_bar.get(sh["fam"]) or {}).get("close")
                    if last:
                        self._close_shadow(sh, last)
                for v in self.db.open_variants():
                    last = (self.last_bar.get(v["fam"]) or {}).get("close")
                    if last:
                        self._close_variant(v, last)
                try:
                    self.notify("daily", f"Tagesabschluss {t.strftime('%d.%m.')}", self.day_report_text(), "info")
                except Exception as e:  # noqa: BLE001
                    self.db.log(f"Tagesabschluss konnte nicht erstellt werden: {e}", "error")
                try:
                    self.learn()
                    self.learn_paths_async(adopt=True)   # Kursverläufe, Smart-Ausstieg, Session-Ziele, dann selbst übernehmen
                    self.db.log("Lernmodul: Tagesauswertung abgeschlossen")
                except Exception as e:  # noqa: BLE001
                    self.db.log(f"Lernmodul: Tagesauswertung fehlgeschlagen: {e}", "error")
                if t.weekday() == 4:
                    rep = self.weekly_report()
                    self.notify("weekly", f"Wochenbericht {rep['monday'][8:10]}.{rep['monday'][5:7]}.–{rep['friday'][8:10]}.{rep['friday'][5:7]}.",
                                self.weekly_text(rep), "good" if rep["net"] > 0 else "bad" if rep["net"] < 0 else "info")
                self.db.prune_bars((now - 1100 * 86400) * 1000)  # Kerzen älter als ~3 Jahre löschen
                self.db.prune_bars1((now - 1100 * 86400) * 1000)  # 1-Minuten-Kerzen ~3 Jahre (Strategie-Finder, auch importierte)
                _t = threading.Timer(120, self.disc_async); _t.daemon = True; _t.start()     # nach der Tagesauswertung neue Strategien suchen
            nw = self.cfg["news"]
            if nw["enabled"] and nw["close_before"] and self.db.open_positions():
                for e in self.news_window():
                    news_ts = e["ts"] / 1000
                    key = f"{e['title']}{e['ts']}"
                    # 1 Minute vor dem Termin (bzw. sofort, wenn die Pause schon läuft) offene Positionen schließen
                    if key not in self._news_closed and time.time() >= min(news_ts - 60, e["start"]) and time.time() <= e["end"]:
                        self._news_closed.add(key)
                        for pos in self.db.open_positions():
                            try:
                                self._close(pos, None, f"News: {e['title']}")
                            except ValueError:
                                pass
                        self.db.log(f"Vor News geschlossen: {e['title']} um {ny_time(news_ts).strftime('%H:%M')} NY", "warn")
            if r["flat_at_session_end"] and self.db.open_positions():
                for pos in self.db.open_positions():
                    o = ny_time(pos["opened"])
                    # schließen, sobald keine angehakte Session mehr läuft (wie in der TradingView-Strategie)
                    started_in = next((k for k in TRADING_SESSIONS if in_session(k, o)), None) or \
                        ("ganztags" if r.get("all_day") else None)
                    if started_in and (not self.session_now(t) or time.time() - pos["opened"] > 20 * 3600):
                        try:
                            self._close(pos, None, "Sessionende")
                        except ValueError:
                            pass
            if self.broker.name != "paper" and self.broker_ok:
                mine = [p for p in self.db.open_positions() if p["broker"] == self.broker.name]
                try:
                    for pos, exit_price in self.broker.sync(mine):
                        res = (getattr(self.broker, "close_info", None) or {}).pop(pos["id"], None) or []
                        why = next((x["why"] for x in res if x.get("found")), "")
                        legs = (pos.get("broker_ref") or {}).get("accounts") or {}
                        if exit_price is None and not any(x.get("found") for x in res) and any(a.get("released") for a in legs.values()):
                            # Konto wurde entfernt und MT5 kennt kein Ergebnis: nicht als Stop-Loss verbuchen
                            self._finish(pos, pos["entry"], "Konto entfernt, Ergebnis unbekannt", slip=False, accounts=res)
                            continue
                        if why in ("tp", "sl"):   # MT5 sagt selbst, ob Ziel oder Stop gegriffen hat
                            reason = "Ziel erreicht" if why == "tp" else "Stop-Loss"
                        else:
                            reason = "Stop-Loss" if exit_price and abs(exit_price - pos["sl"]) <= abs(exit_price - (pos["tp"] or 0)) else "Ziel erreicht"
                        self._finish(pos, exit_price or pos["sl"], reason + " (Broker)", slip=False, accounts=res)
                except BrokerError as e:
                    self.broker_status = str(e)

    # ───────── Statistik & Zustand ─────────
    def stats(self, include_tests=False):
        sel = self._view()
        trades = [self._real(p, sel) for p in self.db.closed_positions()
                  if p["broker"] == self.broker.name and (include_tests or not p["is_test"]) and self._shown(p) and self._acc_ok(p, sel)]
        wins = [t for t in trades if t["pnl"] > 0]
        losses = [t for t in trades if t["pnl"] <= 0]
        gp = sum(t["pnl"] for t in wins)
        gl = -sum(t["pnl"] for t in losses)
        eq, peak, mdd, curve = 0.0, 0.0, 0.0, []
        for t in trades:
            eq += t["pnl"]
            peak = max(peak, eq)
            mdd = min(mdd, eq - peak)
            curve.append({"t": t["closed"], "e": round(eq, 2)})
        by_setup = {}
        for t in trades:
            b = by_setup.setdefault(t["setup"] or "–", {"n": 0, "w": 0, "net": 0.0})
            b["n"] += 1
            b["w"] += t["pnl"] > 0
            b["net"] += t["pnl"]
        r_mult = [t["pnl_bot"] / (abs(t["entry"] - t["initial_sl"]) * t["qty"] * INSTR[t["root"]]["pv"])
                  for t in trades if t["initial_sl"] and t["entry"] != t["initial_sl"]]
        return {
            "n": len(trades), "net": round(gp - gl, 2), "winrate": len(wins) / len(trades) * 100 if trades else None,
            "pf": gp / gl if gl > 0 else None, "avg_win": gp / len(wins) if wins else None,
            "avg_loss": -gl / len(losses) if losses else None, "max_dd": round(mdd, 2),
            "avg_r": sum(r_mult) / len(r_mult) if r_mult else None,
            "curve": curve[-500:], "by_setup": by_setup,
            "trades": list(reversed(trades))[:100],
        }

    # ───────── Key Levels & Session-Muster ─────────
    def _bars_ny(self, fam, days):
        rows = self.db.bars(fam, (time.time() - days * 86400) * 1000)
        for x in rows:
            x["ny"] = _ny_dt(x["t"])
        return rows

    def levels(self, fam=None):
        fams = self.db.bar_fams()
        fam = fam if fam in fams else (fams[0] if fams else None)
        if not fam:
            return {"fams": [], "fam": None, "today": None, "price": None}
        bars = self._bars_ny(fam, 6)
        now = ny_time()
        day = now.date()
        if now.weekday() >= 5 or now.time() >= dt.time(18):   # ab 18 Uhr NY gehört alles zum nächsten Handelstag
            day = day + dt.timedelta(days=1)
            while day.weekday() >= 5:
                day += dt.timedelta(days=1)
        lb = self.last_bar.get(fam)
        price = lb["close"] if lb else (bars[-1]["c"] if bars else None)
        return {"fams": fams, "fam": fam, "today": summarize_day(bars, day), "price": price,
                "bars": len(bars), "now_ny": now.strftime("%H:%M")}

    def session_stats(self, fam=None, days=400):
        fams = self.db.bar_fams()
        fam = fam if fam in fams else (fams[0] if fams else None)
        if not fam:
            return {"fams": [], "fam": None, "days": []}
        bars = self._bars_ny(fam, days)
        cache = getattr(self, "_sum_cache", {})
        today = ny_date()
        days_ = sorted({x["ny"].date() for x in bars if x["ny"].weekday() < 5 and x["ny"].date() < today
                        and dt.time(9, 30) <= x["ny"].time() < dt.time(16)})
        out, ts = [], [x["t"] for x in bars]
        for d in days_:
            key = (fam, d)
            if key not in cache:
                mid = dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp() * 1000
                part = bars[bisect.bisect_left(ts, mid - 6 * 864e5):bisect.bisect_right(ts, mid + 2 * 864e5)]
                cache[key] = summarize_day(part, d)
            if cache[key]["rth_done"]:
                out.append({"day": str(d), "events": cache[key]["events"]})
        self._sum_cache = cache
        return {"fams": fams, "fam": fam, "days": out}

    @staticmethod
    def _agg(rows, tf_ms):
        out = []
        for t, o, h, l, c in rows:
            b = t - t % tf_ms
            if out and out[-1][0] == b:
                x = out[-1]
                x[2], x[3], x[4] = max(x[2], h), min(x[3], l), c
            else:
                out.append([b, o, h, l, c])
        return out

    @staticmethod
    def _tf_of(rows):
        diffs = sorted(b[0] - a[0] for a, b in zip(rows, rows[1:]) if b[0] > a[0])
        return diffs[len(diffs) // 4] if diffs else None   # unteres Quartil: Lücken (Nacht, Wochenende) verfälschen nicht

    def chart_data(self, fam=None, days=2, tf_min=5):
        """Kerzen + Trades für den Live-Chart im Cockpit."""
        fams = self.db.bar_fams()
        fam = fam if fam in fams else (fams[0] if fams else None)
        if not fam:
            return {"fams": [], "fam": None, "bars": []}
        last = self.db.one("SELECT MAX(t) t FROM bars WHERE fam=?", (fam,))
        anchor = min(time.time(), (last["t"] or 0) / 1000 + 3600) if last and last["t"] else time.time()
        since = anchor - days * 86400   # am Wochenende/abends: ab der letzten Kerze zurückrechnen, damit der Chart nicht leer ist
        raw = [[x["t"], x["o"], x["h"], x["l"], x["c"]] for x in self.db.bars(fam, since * 1000)]
        src_tf = self.chart_tf.get(fam) or self._tf_of(raw) or 300000
        want = int(tf_min) * 60000
        note = None
        if want >= src_tf * 0.9 or not raw:
            bars = self._agg(raw, want) if want > src_tf * 1.1 else raw
        else:
            m1 = [[x["t"], x["o"], x["h"], x["l"], x["c"]] for x in self.db.bars1(fam, since * 1000)]
            if m1:
                bars = self._agg(m1, want)
            else:
                bars = raw
                note = f"TradingView schickt {round(src_tf / 60000)}-Minuten-Kerzen. 1-Minuten-Kerzen kommen mit dem neuen Script (Einstellungen → TradingView → Strategie-Script kopieren)."
        tf = want if not note else src_tf
        trades = []
        for p in self.db.rows("SELECT * FROM positions WHERE (closed IS NULL OR closed >= ?) OR status='offen'", (since,)):
            if family(p["root"]) != fam or p["broker"] not in (self.broker.name, "eigen"):
                continue
            if p["broker"] == "eigen" and (not p["opened"] or p["opened"] == p["closed"] or not p["entry"]):
                continue   # eigene Trades ohne Uhrzeit/Preis lassen sich nicht einzeichnen
            t_in, t_out = p["opened"], p["closed"]
            ctf = (self.chart_tf.get(fam) or 0) / 1000
            if p.get("bar_time") and abs(p["bar_time"] / 1000 + ctf - p["opened"]) < 86400:
                t_in = p["bar_time"] / 1000 + ctf          # Einstieg zum Schluss der Signal-Kerze
            if p.get("exit_bar"):
                t_out = p["exit_bar"] / 1000
            trades.append({k: p.get(k) for k in ("id", "side", "qty", "root", "entry", "exit", "sl", "tp", "initial_sl",
                                                 "opened", "closed", "pnl", "status", "setup", "is_test", "mgmt")}
                          | {"source": "eigen" if p["broker"] == "eigen" else "bot", "t_in": t_in, "t_out": t_out})
        px_now = (self.last_bar.get(fam) or {}).get("close") or (bars[-1][4] if bars else None)
        for t in trades:
            if t["status"] == "offen" and px_now is not None and t["entry"] is not None:
                d = 1 if t["side"] == "long" else -1
                t["upnl"] = round((px_now - t["entry"]) * d * t["qty"] * INSTR[t["root"]]["pv"], 2)
        pending = [{k: s_.get(k) for k in ("id", "side", "entry", "sl", "tp", "qty", "root", "setup", "ts")}
                   for s_ in self.db.pending() if family(s_["root"]) == fam]
        lv = self.levels(fam).get("today") or {}
        keys = (("pdh", "PDH"), ("pdl", "PDL"), ("pdc", "PDC"), ("onh", "ONH"), ("onl", "ONL"), ("asia_h", "AH"), ("asia_l", "AL"),
                ("lon_h", "LH"), ("lon_l", "LL"), ("mid_open", "MO"), ("ib_h", "IBH"), ("ib_l", "IBL"))
        levels = [{"k": lab, "v": lv[k]} for k, lab in keys if lv.get(k) is not None]
        return {"fams": fams, "fam": fam, "bars": bars, "tf": tf, "src_tf": src_tf, "note": note, "trades": trades,
                "pending": pending, "levels": levels, "last": (self.last_bar.get(fam) or {}).get("close"),
                "has_m1": bool(self.db.one("SELECT 1 x FROM bars1 WHERE fam=? LIMIT 1", (fam,)))}

    def live_backtest(self):
        """Alle abgeschlossenen Strategie-Signale (Schatten-Trades) als Trade-Liste in $ für 1 Micro-Kontrakt."""
        com = self._comm("MNQ") * 2
        out = []
        for x in self.db.rows("SELECT setup, side, fam, entry, exit, opened, bar_time FROM shadow "
                              "WHERE status='geschlossen' AND exit IS NOT NULL ORDER BY opened"):
            micro = INSTR.get(x["fam"], {}).get("micro") or x["fam"]
            pv = INSTR.get(micro, INSTR.get(x["fam"], {"pv": 1}))["pv"]
            d = 1 if x["side"] == "long" else -1
            t = x["bar_time"] if x.get("bar_time") and abs(x["bar_time"] / 1000 - x["opened"]) < 86400 * 400 else x["opened"] * 1000
            out.append({"time": t, "setup": x["setup"], "dir": "Long" if d > 0 else "Short",
                        "pnl": round((x["exit"] - x["entry"]) * d * pv - com, 2)})
        return {"trades": out[-20000:], "micro_note": True}

    def edge_data(self):
        rows = self.db.rows("SELECT setup, side, r, ny_hour, ny_weekday, opened, closed FROM shadow "
                            "WHERE status='geschlossen' AND r IS NOT NULL ORDER BY closed")
        return {"trades": rows[-5000:]}

    # ───────── Lernlabor: Marktlage, Varianten, Regeln ─────────
    def context(self, fam, side, price, now=None):
        """Marktlage beim Signal (für den Regel-Finder). Nur Dinge, die zu diesem Zeitpunkt schon feststehen."""
        t = ny_time(now)
        ctx = {"side": side, "hour": t.hour, "weekday": t.weekday(),
               "session": next((k for k in TRADING_SESSIONS if in_session(k, t)), "keine")}
        bars = [x for x in self._bars_ny(fam, 6) if x["ny"] <= t]
        if not bars or price is None:
            return ctx
        day = t.date() if t.time() < dt.time(18) else t.date() + dt.timedelta(days=1)
        while day.weekday() >= 5:
            day += dt.timedelta(days=1)
        T = summarize_day(bars, day)
        ev, hm = T["events"], t.time()
        if T.get("pdh") is not None:
            ctx["pd"] = "ueber" if price > T["pdh"] else "unter" if price < T["pdl"] else "innen"
        if T.get("onh") is not None and hm >= dt.time(9, 30):
            ctx["on"] = "ueber" if price > T["onh"] else "unter" if price < T["onl"] else "innen"
        if T.get("mid_open") is not None and dt.time(0, 30) <= hm < dt.time(18):
            ctx["mo"] = "ueber" if price >= T["mid_open"] else "unter"
        if T.get("rth_open") is not None and dt.time(9, 35) <= hm < dt.time(18):
            ctx["ro"] = "ueber" if price >= T["rth_open"] else "unter"
            if "gap" in ev:
                ctx["gap"] = ev["gap"]["dir"]
        for k, start in (("asia", dt.time(0)), ("london", dt.time(5)), ("ib", dt.time(10, 30))):
            if start <= hm < dt.time(18) and T.get(f"{k}_done"):
                e = ev.get(k) or {}
                ctx[k] = e.get("first") or "keiner"
        return ctx

    def rule_block(self, setup, ctx):
        for r in self.cfg.get("rule_filters") or []:
            if not r.get("active", True) or r["setup"] not in (setup, "*"):
                continue
            match = all(str(ctx.get(f)) == str(v) for f, v in r["conds"])
            if r["action"] == "avoid" and match:
                return f"Regel-Finder: {setup} meiden, wenn {r['label']}"
            if r["action"] == "only" and not match:
                return f"Regel-Finder: {setup} nur, wenn {r['label']}"
        return None

    def _lab_shadows(self):
        rows = self.db.rows("SELECT id, setup, side, r, ny_hour, ny_weekday, opened, ctx FROM shadow "
                            "WHERE status='geschlossen' AND r IS NOT NULL ORDER BY opened")
        for x in rows:
            try:
                c = json.loads(x["ctx"]) if x["ctx"] else {}
            except ValueError:
                c = {}
            c.setdefault("side", x["side"])
            c.setdefault("hour", x["ny_hour"])
            c.setdefault("weekday", x["ny_weekday"])
            x["c"] = {k: str(v) for k, v in c.items() if v is not None}
        return rows

    def variant_view(self, min_n=20):
        base, by = {}, {}
        for s in self._lab_shadows():
            base.setdefault(s["setup"], []).append((s["opened"], s["r"]))
        ids = {}
        for v in self.db.closed_variants():
            by.setdefault(v["setup"], {}).setdefault(v["var"], []).append((v["opened"], v["r"]))
            ids.setdefault((v["setup"], v["var"]), {})[v["shadow_id"]] = v["r"]
        applied = self.cfg.get("exit_rules") or {}
        out = []
        for setup in sorted(set(base) | set(by)):
            def summ(lst):
                lst = sorted(lst)
                rs = [r for _, r in lst]
                k = int(len(rs) * 0.6)
                return {"n": len(rs), "avg": round(_mean(rs), 3), "wr": round(sum(1 for r in rs if r > 0) / len(rs) * 100, 1) if rs else None,
                        "sum": round(sum(rs), 2), "a1": round(_mean(rs[:k]), 3) if k else None, "a2": round(_mean(rs[k:]), 3) if rs[k:] else None}
            cols = {"Signal-Ziel": summ(base.get(setup, []))}
            for k in VARIANTS:
                cols[k] = summ(by.get(setup, {}).get(k, []))
            cur_key = applied.get(setup) if applied.get(setup) in VARIANTS else "Signal-Ziel"
            cur = cols[cur_key]
            rec = None
            base_r = {x["id"]: x["r"] for x in self._lab_shadows() if x["setup"] == setup}
            for k, c in cols.items():
                if k == cur_key or c["n"] < min_n or c["a1"] is None or c["a2"] is None or cur["n"] == 0:
                    continue
                # Auf denselben Signalen vergleichen (neue Varianten gibt es erst ab ihrem Einbau)
                mine = base_r if k == "Signal-Ziel" else ids.get((setup, k), {})
                other = base_r if cur_key == "Signal-Ziel" else ids.get((setup, cur_key), {})
                common = [sid for sid in mine if sid in other]
                if len(common) < min_n:
                    continue
                k1 = int(len(common) * 0.6)
                dm = [mine[x] - other[x] for x in common]
                d_all, d1, d2 = _mean(dm), _mean(dm[:k1]), _mean(dm[k1:])
                if k in PAPER_ONLY_VARIANTS and self.broker.name != "paper":
                    continue
                if d_all >= 0.15 and d1 > 0 and d2 > 0 and c["avg"] > 0:
                    if not rec or c["avg"] > cols[rec]["avg"]:
                        rec = k
            out.append({"setup": setup, "cols": cols, "applied": cur_key, "rec": rec,
                        "paper_only": list(PAPER_ONLY_VARIANTS)})
        return {"setups": out, "variants": ["Signal-Ziel"] + list(VARIANTS), "min_n": min_n,
                "broker": self.broker.name}

    def rules_find(self, min_scope=20, min_n=12):
        rows = self._lab_shadows()
        by = {}
        for x in rows:
            by.setdefault(x["setup"], []).append(x)
        found, watch, tests = [], [], 0
        for setup, lst in sorted(by.items()):
            n = len(lst)
            if n < min_scope:
                continue
            k = int(n * 0.6)
            vals = {}
            for x in lst:
                for f, v in x["c"].items():
                    if f in FEATURES:
                        vals.setdefault((f, v), 0)
                        vals[(f, v)] += 1
            singles = [fv for fv, c in vals.items() if c >= min_n and c <= n - min_n // 2]
            conds = [(a,) for a in singles]
            for i, a in enumerate(singles):
                for b in singles[i + 1:]:
                    if a[0] != b[0]:
                        conds.append((a, b))
            single_eff = {}
            for cond in conds:
                m = [x for x in lst if all(x["c"].get(f) == v for f, v in cond)]
                if len(m) < min_n:
                    continue
                tests += 1
                ids = {x["id"] for x in m}
                rest = [x for x in lst if x["id"] not in ids]
                mi, ri = [x["r"] for x in lst[:k] if x["id"] in ids], [x["r"] for x in lst[:k] if x["id"] not in ids]
                mo, ro = [x["r"] for x in lst[k:] if x["id"] in ids], [x["r"] for x in lst[k:] if x["id"] not in ids]
                ma, ra = [x["r"] for x in m], [x["r"] for x in rest]
                t = _welch_t(ma, ra)
                d_all = _mean(ma) - _mean(ra)
                if len(cond) == 1:
                    single_eff[cond[0]] = d_all
                elif abs(d_all) < max(abs(single_eff.get(c, 0)) for c in cond) + 0.1:
                    continue   # Kombination bringt nichts über die Einzelbedingung hinaus
                d1 = _mean(mi) - _mean(ri) if mi and ri else None
                d2 = _mean(mo) - _mean(ro) if mo and ro else None
                action = "avoid" if d_all < 0 else "only"
                item = {"setup": setup, "conds": [list(c) for c in cond], "action": action,
                        "label": " und ".join(describe_cond(f, v) for f, v in cond),
                        "n": len(m), "n_all": n, "avg_match": round(_mean(ma), 3), "avg_rest": round(_mean(ra), 3),
                        "wr_match": round(sum(1 for r in ma if r > 0) / len(ma) * 100, 1),
                        "d1": round(d1, 3) if d1 is not None else None, "d2": round(d2, 3) if d2 is not None else None,
                        "n_oos": len(mo), "t": round(t, 2),
                        "effect": round(-sum(ma) if action == "avoid" else -sum(ra), 2)}
                ok_oos = d1 is not None and d2 is not None and len(mo) >= 4 and (
                    (action == "avoid" and d1 <= -0.25 and d2 <= -0.15 and _mean(ma) < 0) or
                    (action == "only" and d1 >= 0.25 and d2 >= 0.15 and _mean(ma) > 0.1))
                if ok_oos and abs(t) >= 2.5 and item["effect"] > 0:
                    found.append(item)
                elif abs(t) >= 1.6 and abs(d_all) >= 0.3 and item["effect"] > 0:
                    watch.append(item)
        key = lambda x: -abs(x["t"])  # noqa: E731
        found.sort(key=key)
        watch.sort(key=key)
        seen = {json.dumps([r["setup"], r["conds"], r["action"]]) for r in self.cfg.get("rule_filters") or []}
        for x in found + watch:
            x["applied"] = json.dumps([x["setup"], x["conds"], x["action"]]) in seen
        # Bilanz der übernommenen Regeln seit Übernahme (was sie geblockt hätten)
        active = []
        for r in self.cfg.get("rule_filters") or []:
            lst = [x for x in by.get(r["setup"], []) if x["opened"] >= r.get("added", 0)]
            hit = [x for x in lst if all(x["c"].get(f) == str(v) for f, v in r["conds"])]
            blocked = hit if r["action"] == "avoid" else [x for x in lst if x not in hit]
            active.append(dict(r, since_n=len(lst), blocked_n=len(blocked), blocked_r=round(sum(x["r"] for x in blocked), 2)))
        return {"found": found[:20], "watch": watch[:6], "tests": tests, "signals": len(rows),
                "setups": {s: len(v) for s, v in by.items()}, "min_scope": min_scope, "active": active}

    # ───────── Automatische Sicherungen ─────────
    BACKUP_FILES = ("config.json", "learning.json", "strategien.json", "mt5-copytrading.json", "backtest.json", "auth.json")
    BACKUP_RX = re.compile(r"^FVG-Sicherung-(\d{4}-\d{2}-\d{2})_(\d{4})\.zip$")

    @property
    def backup_dir(self):
        return os.path.join(self.data_dir, "sicherungen")

    def backup_run(self, reason="automatisch"):
        """Packt Datenbank (sicher im laufenden Betrieb), Einstellungen, Lernstand und Journal-Bilder in eine ZIP-Datei."""
        import sqlite3
        import zipfile
        if getattr(self, "_backup_busy", False):
            raise ValueError("Sicherung läuft gerade schon")
        self._backup_busy = True
        st = self.backup_state
        try:
            os.makedirs(self.backup_dir, exist_ok=True)
            stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M")
            name = f"FVG-Sicherung-{stamp}.zip"
            path = os.path.join(self.backup_dir, name)
            tmp_db = os.path.join(self.backup_dir, "trader-kopie.db")
            if os.path.exists(tmp_db):
                os.remove(tmp_db)
            dst = sqlite3.connect(tmp_db)
            try:
                with self.db.lock:
                    self.db.con.backup(dst)   # vollständige, stimmige Kopie, auch während der Bot läuft
            finally:
                dst.close()
            with zipfile.ZipFile(path + ".tmp", "w", zipfile.ZIP_DEFLATED) as z:
                z.write(tmp_db, "trader.db")
                for fn in self.BACKUP_FILES:
                    fp = os.path.join(self.data_dir, fn)
                    if os.path.isfile(fp):
                        z.write(fp, fn)
                shots = os.path.join(self.data_dir, "screenshots")
                if os.path.isdir(shots):
                    for fn in os.listdir(shots):
                        if os.path.isfile(os.path.join(shots, fn)):
                            z.write(os.path.join(shots, fn), "screenshots/" + fn)
                z.writestr("LIESMICH.txt", "FVG Trader - Sicherung vom " + dt.datetime.now().strftime("%d.%m.%Y %H:%M") + "\r\n\r\n"
                           "Wiederherstellen:\r\n1. FVG Trader beenden (Einstellungen -> App & Updates -> Beenden).\r\n"
                           "2. Den Ordner FVG-Trader-Daten zur Sicherheit umbenennen (z. B. FVG-Trader-Daten-alt).\r\n"
                           "3. Einen neuen, leeren Ordner FVG-Trader-Daten anlegen und den Inhalt dieser ZIP-Datei hineinkopieren.\r\n"
                           "4. FVG Trader starten.\r\n\r\nEnthaelt Zugangsdaten (config.json): nicht weitergeben.\r\n")
            os.replace(path + ".tmp", path)
            os.remove(tmp_db)
            extra_err = ""
            extra = (self.cfg.get("backup") or {}).get("extra_dir") or ""
            if extra:
                try:
                    import shutil
                    shutil.copy2(path, os.path.join(extra, name))
                    self._backup_prune(extra)
                except OSError as e:
                    extra_err = f"Kopie in {extra} fehlgeschlagen: {e}"
            self._backup_prune(self.backup_dir)
            if (self.cfg.get("backup") or {}).get("drive_url"):
                try:
                    self.drive_upload(path)
                except ValueError as e:
                    extra_err = (extra_err + " · " if extra_err else "") + str(e)
            size = os.path.getsize(path)
            st.update(last=time.time(), error=extra_err, name=name)
            self.db.log(f"Sicherung erstellt ({reason}): {name}, {size / 1e6:.1f} MB" + (f". {extra_err}" if extra_err else ""),
                        "warn" if extra_err else "info")
            return {"ok": True, "name": name, "size": size, "error": extra_err}
        except Exception as e:   # Sicherung darf den Bot nie stören
            st.update(error=str(e))
            self.db.log(f"Sicherung fehlgeschlagen: {e}", "error")
            raise ValueError(f"Sicherung fehlgeschlagen: {e}")
        finally:
            self._backup_busy = False

    # ───────── Sicherung laden ─────────
    RESTORE_FILES = ("config.json", "learning.json", "strategien.json", "mt5-copytrading.json", "backtest.json")

    def restore_prepare(self, name=None, zip_path=None):
        """Prüft eine Sicherung und legt sie bereit. Eingesetzt wird sie beim nächsten Start (vorher wird der jetzige Stand gesichert)."""
        import shutil
        import sqlite3
        import zipfile
        if any(p["broker"] != "eigen" for p in self.db.open_positions()):
            raise ValueError("Erst alle offenen Positionen schließen. Sonst wüsste der Bot nach dem Laden nichts mehr von ihnen.")
        if name:
            if not self.BACKUP_RX.match(name):
                raise ValueError("Unbekannte Sicherung")
            zip_path = os.path.join(self.backup_dir, name)
        if not zip_path or not os.path.isfile(zip_path):
            raise ValueError("Sicherung nicht gefunden")
        stage = os.path.join(self.data_dir, "wiederherstellen")
        shutil.rmtree(stage, ignore_errors=True)
        os.makedirs(stage)
        try:
            with zipfile.ZipFile(zip_path) as z:
                names = z.namelist()
                if "trader.db" not in names:
                    raise ValueError("Das ist keine FVG-Trader-Sicherung (trader.db fehlt)")
                if z.testzip() is not None:
                    raise ValueError("Die Sicherungsdatei ist beschädigt")
                for n in names:
                    # nur bekannte Dateien, keine Pfade nach außen
                    if n == "trader.db" or n in self.RESTORE_FILES or (n.startswith("screenshots/") and "/" not in n[12:] and ".." not in n and n[12:]):
                        target = os.path.join(stage, *n.split("/"))
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        with z.open(n) as src, open(target, "wb") as dst:
                            shutil.copyfileobj(src, dst)
            con = sqlite3.connect(os.path.join(stage, "trader.db"))
            try:
                ok = con.execute("PRAGMA integrity_check").fetchone()[0]
                n_pos = con.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
            finally:
                con.close()
            if ok != "ok":
                raise ValueError("Die Datenbank in der Sicherung ist beschädigt")
        except zipfile.BadZipFile:
            shutil.rmtree(stage, ignore_errors=True)
            raise ValueError("Das ist keine gültige ZIP-Datei")
        except (ValueError, sqlite3.DatabaseError) as e:
            shutil.rmtree(stage, ignore_errors=True)
            raise ValueError(str(e))
        label = name or os.path.basename(zip_path)
        self.backup_run("vor dem Laden einer Sicherung")   # jetziger Stand bleibt als Sicherung erhalten
        with open(os.path.join(stage, "bereit.json"), "w", encoding="utf-8") as f:
            json.dump({"from": label, "ts": time.time(), "trades": n_pos}, f)
        self.db.log(f"Sicherung „{label}“ wird geladen ({n_pos} Trades). Die App startet dafür neu.", "warn")
        return {"ok": True, "from": label, "trades": n_pos}

    def _drive_post(self, body, timeout=120):
        """Schickt JSON an das Google-Apps-Script des Nutzers (folgt der Weiterleitung von Google)."""
        import urllib.error
        import urllib.request
        url = (self.cfg.get("backup") or {}).get("drive_url") or ""
        if not url:
            raise ValueError("Kein Google-Drive-Link eingetragen")
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise ValueError(f"Google Drive: Fehler {e.code}. Ist die Web-App mit Zugriff „Jeder“ bereitgestellt?")
        except (urllib.error.URLError, OSError) as e:
            raise ValueError(f"Google Drive nicht erreichbar: {getattr(e, 'reason', e)}")
        try:
            res = json.loads(raw)
        except ValueError:
            raise ValueError("Google Drive: unerwartete Antwort. Meist fehlt die Freigabe „Zugriff: Jeder“ oder das Script wurde nicht neu bereitgestellt.")
        if not res.get("ok"):
            raise ValueError("Google Drive: " + str(res.get("error") or "abgelehnt"))
        return res

    def drive_upload(self, path):
        import base64
        size = os.path.getsize(path)
        if size > 35_000_000:
            raise ValueError(f"Google Drive: Sicherung zu groß für den Link ({size / 1e6:.0f} MB, höchstens 35 MB). Bitte Ordner-Kopie nutzen.")
        bk = self.cfg.get("backup") or {}
        keep = int(bk.get("keep_daily", 7)) + int(bk.get("keep_weekly", 4)) + int(bk.get("keep_monthly", 6))
        with open(path, "rb") as f:
            data = base64.b64encode(f.read()).decode()
        res = self._drive_post({"name": os.path.basename(path), "data": data, "keep": keep})
        self.backup_state["drive"] = {"last": time.time(), "folder": res.get("folder", "")}
        return res

    def drive_test(self):
        res = self._drive_post({"ping": True}, timeout=30)
        self.backup_state["drive"] = dict(self.backup_state.get("drive") or {}, folder=res.get("folder", ""), tested=time.time())
        return {"ok": True, "folder": res.get("folder", "")}

    def _backup_prune(self, folder):
        """Behält alles aus den letzten 48 Stunden, dazu die neuesten X täglichen, je eine pro Woche (Y Wochen)
        und je eine pro Monat (Z Monate). Fasst nur eigene Sicherungsdateien an."""
        bk = self.cfg.get("backup") or {}
        files = []
        for fn in os.listdir(folder):
            m = self.BACKUP_RX.match(fn)
            if m:
                files.append((m.group(1) + m.group(2), dt.date.fromisoformat(m.group(1)), fn))
        files.sort(reverse=True)
        keep, days, weeks, months = set(), [], [], []
        for _, d, fn in files:
            if d not in days and len(days) < int(bk.get("keep_daily", 7)):
                days.append(d)
                keep.add(fn)
            wk = d.isocalendar()[:2]
            if wk not in weeks and len(weeks) < int(bk.get("keep_weekly", 4)):
                weeks.append(wk)
                keep.add(fn)
            mo = (d.year, d.month)
            if mo not in months and len(months) < int(bk.get("keep_monthly", 6)):
                months.append(mo)
                keep.add(fn)
        recent = time.time() - 48 * 3600   # alles aus den letzten 48 Stunden bleibt immer (z. B. mehrere am selben Tag)
        for key, _, fn in files:
            if fn not in keep and dt.datetime.strptime(key, "%Y-%m-%d%H%M").timestamp() < recent:
                try:
                    os.remove(os.path.join(folder, fn))
                except OSError:
                    pass

    def backup_view(self):
        out = []
        try:
            for fn in sorted(os.listdir(self.backup_dir), reverse=True):
                m = self.BACKUP_RX.match(fn)
                if m:   # Zeitpunkt aus dem Dateinamen (das Änderungsdatum kann sich beim Kopieren ändern)
                    ts = dt.datetime.strptime(m.group(1) + m.group(2), "%Y-%m-%d%H%M").timestamp()
                    out.append({"name": fn, "size": os.path.getsize(os.path.join(self.backup_dir, fn)), "ts": ts})
        except OSError:
            pass
        st = self.backup_state
        return {"enabled": (self.cfg.get("backup") or {}).get("enabled", True), "folder": self.backup_dir, "list": out[:20],
                "count": len(out), "total": sum(x["size"] for x in out), "last": st.get("last") or (out[0]["ts"] if out else None),
                "error": st.get("error", ""), "busy": bool(getattr(self, "_backup_busy", False)),
                "drive": st.get("drive") or {}, "drive_on": bool((self.cfg.get("backup") or {}).get("drive_url"))}

    def backup_due(self):
        """Einmal am Tag: Ist die neueste Sicherung älter als 23 Stunden, wird eine neue gemacht."""
        if not (self.cfg.get("backup") or {}).get("enabled", True) or getattr(self, "_backup_busy", False):
            return False
        v = self.backup_view()
        return not v["last"] or time.time() - v["last"] > 23 * 3600

    # ───────── Konten-Filter (MT5) ─────────
    @staticmethod
    def _acc_of(p):
        """MT5-Konten, auf denen dieser Bot-Trade lief."""
        if p.get("broker") != "mt5":
            return []
        return list(((p.get("broker_ref") or {}).get("accounts") or {}).keys())

    def _acc_ok(self, p, sel):
        if not sel or p.get("broker") != "mt5":
            return True
        return any(a in sel for a in self._acc_of(p))

    def _acc_pnl(self, p, sel):
        """Echter Gewinn/Verlust der gewählten Konten (aus MT5), sonst der rechnerische Wert des Bots."""
        if p.get("broker") != "mt5":
            return p["pnl"]
        accs = (p.get("broker_ref") or {}).get("accounts") or {}
        vals = [a["pnl"] for lg, a in accs.items() if (not sel or lg in sel) and a.get("pnl") is not None]
        return round(sum(vals), 2) if vals else p["pnl"]

    def _real(self, p, sel=None):
        """Trade mit echtem $-Ergebnis aus MT5 (gewählte Konten); die Bot-Rechnung bleibt als pnl_bot für R erhalten."""
        return dict(p, pnl=self._acc_pnl(p, self._view() if sel is None else sel), pnl_bot=p.get("pnl_bot", p.get("pnl")))

    def _view(self):
        return [str(x) for x in self.cfg.get("view_accounts") or []]

    def balance_view(self):
        """Kontostand fürs Cockpit: bei MT5 die Summe der gewählten Konten, sonst wie gehabt."""
        if self.broker.name != "mt5":
            return self.balance()
        accs = self.mt5_link.accounts()
        sel = self._view() or [lg for lg, a in accs.items() if a.get("online")]
        vals = [accs[lg]["balance"] for lg in sel if lg in accs and accs[lg].get("balance") is not None]
        return round(sum(vals), 2) if vals else self.balance()

    def balance_note(self):
        """Warum im Cockpit kein oder nur ein Teil-Kontostand steht (MT5-Konten ohne Verbindung)."""
        if self.broker.name != "mt5":
            return ""
        accs = self.mt5_link.accounts()
        sel = self._view() or [lg for lg, c in (self.cfg["mt5"].get("accounts") or {}).items() if c.get("bot")]
        if not accs and not sel:
            return "Noch kein MT5-Konto verbunden: MT5 öffnen, FVG-Bridge auf einen Chart ziehen, Algo-Handel an."
        off = [lg for lg in sel if not (accs.get(lg) or {}).get("online")]
        if not off:
            return ""
        return ("Konto " if len(off) == 1 else "Konten ") + ", ".join(off) + " nicht verbunden: MT5 offen? FVG-Bridge auf dem Chart, Algo-Handel an?"

    def mt5_fill_pnl(self):
        """Echten Gewinn je Konto aus den MT5-Deals nachtragen (für Trades der letzten 3 Tage)."""
        since = time.time() - 3 * 86400
        accs = None
        rows = self.db.rows("SELECT * FROM positions WHERE broker='mt5' AND status='geschlossen' AND closed>=?", (since,))
        for p in (self.db._decode_pos(r) for r in rows):
            ref = p.get("broker_ref") or {}
            todo = [lg for lg, a in (ref.get("accounts") or {}).items() if a.get("pnl") is None or a.get("srv_t") is None]
            if not todo:
                continue
            accs = accs if accs is not None else self.mt5_link.accounts()
            changed = False
            for lg in todo:
                a = ref["accounts"][lg]
                deals = [d for d in (accs.get(lg) or {}).get("deals", []) if d["position"] == a.get("ticket")]
                if deals:
                    a["pnl"] = round(sum(d["pnl"] for d in deals), 2)
                    a["srv_t"] = max(d["time"] for d in deals)   # Schlusszeit in MT5-Serverzeit: daraus der Handelstag wie in MT5
                    changed = True
            if changed:
                self.db.update_position(p["id"], broker_ref=ref)

    # ───────── Kalender: Bot-Trades + eigene Trades ─────────
    def _shown(self, p):
        """Zählt der Trade für Kalender und Statistik? (ältere können ausgeblendet sein – sie bleiben gespeichert)"""
        cut = self.cfg.get("calendar_from") or ""
        ts = float(self.cfg.get("calendar_from_ts") or 0)
        if ts and (p.get("closed") or 0) < ts:
            return False
        return not cut or (p.get("trade_day") or str(ny_date(p["closed"]))) >= cut

    def calendar_clear(self, restore=False, everything=False):
        """Kalender leeren: alle Tage vor heute ausblenden (nichts wird gelöscht). everything=True blendet auch heute aus
        (alle bis jetzt geschlossenen Trades). restore=True zeigt wieder alles."""
        with self.lock:
            if everything and not restore:
                now = time.time()
                hidden = [p for p in self.db.closed_positions() if (p["closed"] or 0) < now]
                self.cfg["calendar_from_ts"] = now
                self.cfg["calendar_from"] = str(ny_date())
                self._write_cfg(self.cfg)
                self.db.log(f"Kalender komplett geleert: {len(hidden)} Trades ausgeblendet, auch die von heute "
                            "(bleiben gespeichert, Kontostand unverändert)")
                return {"ok": True, "from": self.cfg["calendar_from"], "hidden": len(hidden)}
            if restore:
                self.cfg["calendar_from_ts"] = 0
                self.cfg["calendar_from"] = ""
                self._write_cfg(self.cfg)
                self.db.log("Kalender zeigt wieder alle Trades")
                return {"ok": True, "from": "", "hidden": 0}
            today = str(ny_date())
            hidden = [p for p in self.db.closed_positions() if (p.get("trade_day") or str(ny_date(p["closed"]))) < today]
            self.cfg["calendar_from"] = today
            self.cfg["calendar_from_ts"] = 0
            self._write_cfg(self.cfg)
            self.db.log(f"Kalender geleert: {len(hidden)} Trades an {len({p.get('trade_day') or str(ny_date(p['closed'])) for p in hidden})} "
                        f"Tagen vor dem {today} ausgeblendet (bleiben gespeichert, Kontostand unverändert)")
            return {"ok": True, "from": today, "hidden": len(hidden)}

    def _calendar_trades(self, include_tests=False, accounts=None):
        """Abgeschlossene Trades für Kalender/Statistik. accounts: MT5-Konten-Filter (None = Cockpit-Filter)."""
        sel = self._view() if accounts is None else [str(x) for x in accounts]
        out = []
        for t in self.db.closed_positions():
            if not self._shown(t):
                continue
            if t["broker"] == "eigen":
                t["source"] = "eigen"
            elif t["broker"] == self.broker.name and (include_tests or not t["is_test"]) and self._acc_ok(t, sel):
                t["source"] = "bot"
                t["pnl_bot"] = t["pnl"]
                t["pnl"] = self._acc_pnl(t, sel)
            else:
                continue
            srv_t = next((a.get("srv_t") for a in ((t.get("broker_ref") or {}).get("accounts") or {}).values() if a.get("srv_t")), None) \
                if t["broker"] == "mt5" and isinstance(t.get("broker_ref"), dict) else None
            off = self._mt5_srv_offset() if t["broker"] == "mt5" and not srv_t else None
            t["day"] = t.get("trade_day") or (str(dt.datetime.fromtimestamp(srv_t, dt.timezone.utc).date()) if srv_t
                                              else str(dt.datetime.fromtimestamp(t["closed"] + off, dt.timezone.utc).date())
                                              if off is not None and t.get("closed") else str(ny_date(t["closed"])))
            out.append(t)
        return out

    def challenge(self):
        """Live-Stand der Fremdkapital-Challenge: Verlustgrenze (EOD/Intraday/statisch), Ziel, Tageslimit, Konsistenz."""
        ch = self.cfg["challenge"]
        start, dd = float(ch["start_balance"]), float(ch["max_dd"])
        today = str(ny_date())
        csel = [str(x) for x in ch.get("accounts") or []]
        trades = [t for t in self._calendar_trades(accounts=csel)
                  if (ch["source"] == "alle" or t["source"] == ch["source"]) and (not ch["start_day"] or t["day"] >= ch["start_day"])]
        trades.sort(key=lambda t: (t["day"], t["closed"] or 0))
        upnl = 0.0
        if ch["source"] != "eigen":
            upnl = sum(self._unrealized(p) for p in self.db.open_positions()
                       if p["broker"] == self.broker.name and not p["is_test"] and self._acc_ok(p, csel))

        def thr(hwm):
            if ch["dd_type"] == "static":
                return start - dd
            v = hwm - dd
            return min(v, start) if ch["lock_at_start"] else v

        bal, hwm, days, by_day = start, start, [], {}
        for t in trades:
            by_day.setdefault(t["day"], []).append(t)
        for d in sorted(by_day):
            pnl = 0.0
            for t in by_day[d]:
                pnl += t["pnl"]
                bal += t["pnl"]
                if ch["dd_type"] == "intraday":
                    hwm = max(hwm, bal)
            if ch["dd_type"] == "eod" and d < today:
                hwm = max(hwm, bal)
            days.append({"day": d, "pnl": round(pnl, 2), "n": len(by_day[d]), "balance": round(bal, 2),
                         "threshold": round(thr(hwm), 2)})
        equity = bal + upnl
        if ch["dd_type"] == "intraday":
            hwm = max(hwm, equity)
        threshold = thr(hwm)
        buffer = equity - threshold
        today_pnl = sum(t["pnl"] for t in by_day.get(today, [])) + upnl
        daily_left = (float(ch["daily_loss"]) + today_pnl) if float(ch["daily_loss"]) > 0 else None
        can_lose = min(buffer, daily_left) if daily_left is not None else buffer
        profit = bal - start
        to_target = max(0.0, float(ch["profit_target"]) - profit)
        win_days = [x["pnl"] for x in days if x["pnl"] > 0]
        best = max(win_days) if win_days else 0.0
        cons = None
        if float(ch["consistency_pct"]) > 0:
            need = best / (float(ch["consistency_pct"]) / 100) if best else 0.0
            share = best / profit * 100 if profit > 0 else None
            cons = {"pct": ch["consistency_pct"], "best": round(best, 2), "share": round(share, 1) if share is not None else None,
                    "ok": profit > 0 and best <= profit * float(ch["consistency_pct"]) / 100 + 1e-9,
                    "need_total": round(need, 2), "extra": round(max(0.0, need - profit), 2)}
        n_days = len(days)
        breached = buffer <= 0
        passed = (not breached and to_target <= 0 and (cons is None or cons["ok"]) and n_days >= int(ch["min_days"] or 0))
        return {
            "enabled": ch["enabled"], "cfg": ch, "start": start, "balance": round(bal, 2), "equity": round(equity, 2),
            "upnl": round(upnl, 2), "profit": round(profit, 2), "threshold": round(threshold, 2), "hwm": round(hwm, 2),
            "locked": ch["dd_type"] != "static" and ch["lock_at_start"] and hwm - dd >= start,
            "buffer": round(buffer, 2), "today_pnl": round(today_pnl, 2),
            "daily_left": round(daily_left, 2) if daily_left is not None else None, "can_lose": round(can_lose, 2),
            "to_target": round(to_target, 2), "consistency": cons, "days_traded": n_days,
            "best_day": round(best, 2), "breached": breached, "passed": passed,
            "daily_hit": daily_left is not None and daily_left <= 0, "days": days[-120:], "n_trades": len(trades),
        }

    def _mt5_srv_offset(self):
        """Zeitversatz des MT5-Servers zu UTC in Sekunden (MT5 zählt Handelstage nach Serverzeit), oder None."""
        c = getattr(self, "_srv_off", (0, None))
        if time.time() - c[0] < 60:
            return c[1]
        vals = []
        for a in self.mt5_link.accounts().values():
            try:
                vals.append(round((float(a["srv"]) - float(a["time"])) / 900) * 900)
            except (KeyError, TypeError, ValueError):
                pass
        off = sorted(vals)[len(vals) // 2] if vals else None
        self._srv_off = (time.time(), off)
        return off

    def _mt5_days(self):
        """Tagesergebnisse direkt aus MT5 (wie in der MT5-Historie): {Tag: {pnl, n}} für die Konten im Filter, oder {}."""
        if self.broker.name != "mt5":
            return {}
        accs = self.mt5_link.accounts()
        hidden = set((self.cfg.get("mt5") or {}).get("hidden") or [])
        sel = self._view() or [lg for lg in accs if lg not in hidden]
        out = {}
        for lg in sel:
            for d in (accs.get(lg) or {}).get("days") or []:
                x = out.setdefault(d["day"], {"pnl": 0.0, "n": 0})
                x["pnl"] += d["pnl"]
                x["n"] += d.get("n") or 0
        return out

    def daily(self):
        """P&L je Handelstag, getrennt nach Bot und eigenen Trades. Bei MT5 kommen die Tageswerte direkt aus MT5."""
        days = {}
        for t in self._calendar_trades(include_tests=True):
            d = days.setdefault(t["day"], {s: {"pnl": 0.0, "n": 0, "w": 0} for s in ("bot", "eigen")})
            b = d[t["source"]]
            b["pnl"] += t["pnl"] or 0
            b["n"] += 1
            b["w"] += (t["pnl"] or 0) > 0
        mt = self._mt5_days()
        if mt:
            first = min(mt)   # ab hier kennt MT5 jeden Tag: dann gelten nur noch die MT5-Zahlen (auch eigene Trades auf dem Konto)
            cut = self.cfg.get("calendar_from") or ""
            ts = float(self.cfg.get("calendar_from_ts") or 0)
            cut_ts = str(dt.datetime.fromtimestamp(ts, dt.timezone.utc).date()) if ts else ""
            app = {}
            for k in [k for k in days if k >= first]:
                app[k] = (days[k]["bot"]["n"], days[k]["bot"]["w"])
                days[k]["bot"] = {"pnl": 0.0, "n": 0, "w": 0}
            for k, x in mt.items():
                if (cut and k < cut) or (cut_ts and k < cut_ts) or (not x["n"] and not x["pnl"]):
                    continue
                d = days.setdefault(k, {s: {"pnl": 0.0, "n": 0, "w": 0} for s in ("bot", "eigen")})
                an, aw = app.get(k, (0, 0))
                # Punkte im Kalender: je Bot-Trade einer (nicht je Konto); ohne Bot-Trades die Abschlüsse aus MT5
                d["bot"] = {"pnl": x["pnl"], "n": an or x["n"], "w": aw if an else (x["n"] if x["pnl"] > 0 else 0), "mt5": True}
            for k in [k for k, d in days.items() if not any(b["n"] or b["pnl"] for b in d.values())]:
                del days[k]
        for d in days.values():
            for b in d.values():
                b["pnl"] = round(b["pnl"], 2)
        return days

    def day_trades(self, day):
        return sorted([t for t in self._calendar_trades(include_tests=True) if t["day"] == day], key=lambda t: t["opened"] or t["closed"])

    def _own_insert(self, t):
        pid = uuid.uuid4().hex[:10]
        self.db.add_position({
            "id": pid, "signal_id": "", "broker": "eigen", "source": "eigen", "root": t["root"], "contract": t["root"],
            "side": t["side"], "setup": "Eigener Trade", "qty": t["qty"], "entry": t.get("entry"), "exit": t.get("exit"),
            "sl": None, "tp": None, "initial_sl": None, "opened": t["opened"], "closed": t["closed"],
            "pnl": round(t["pnl"], 2), "status": "geschlossen", "close_reason": t.get("note") or "Eigener Trade",
            "broker_ref": {"key": t.get("key", "")}, "is_test": 0, "trade_day": t["day"], "note": t.get("note", "")})
        return pid

    def own_add(self, b):
        """Eigenen Trade von Hand eintragen. P&L direkt oder aus Punkten × Punktwert × Anzahl − Gebühren."""
        with self.lock:
            day = str(b.get("day") or "")
            dt.date.fromisoformat(day)
            root = str(b.get("root") or "NQ").upper()
            side = "short" if str(b.get("side")).lower() == "short" else "long"
            qty = int(b.get("qty") or 1)
            if qty < 1:
                raise ValueError("Anzahl muss mindestens 1 sein")
            entry, exit_, fees = self._num(b.get("entry")), self._num(b.get("exit")), self._num(b.get("fees")) or 0.0
            pnl = self._num(b.get("pnl"))
            if pnl is None:
                if entry is None or exit_ is None or root not in INSTR:
                    raise ValueError("Bitte Ein- und Ausstieg angeben oder das P&L direkt eintragen")
                d = 1 if side == "long" else -1
                pnl = (exit_ - entry) * d * qty * INSTR[root]["pv"] - fees
            ts = self._num(b.get("ts")) or dt.datetime.combine(dt.date.fromisoformat(day), dt.time(16), dt.timezone.utc).timestamp()
            pid = self._own_insert({"root": root, "side": side, "qty": qty, "entry": entry, "exit": exit_, "pnl": pnl,
                                    "opened": self._num(b.get("ts_in")) or ts, "closed": ts, "day": day,
                                    "note": str(b.get("note") or "")[:120]})
            self.db.log(f"Eigener Trade eingetragen: {day} {side.upper()} {qty}× {root} · {_fmt(pnl, '+,.0f')} $")
            return {"ok": True, "id": pid}

    # ───────── Fremdkapital-Vorlagen ─────────
    @staticmethod
    def prop_program_rules(p, size):
        """Regeln eines Programms für eine Kontogröße in $."""
        if "usd" in p:
            u = p["usd"].get(size) or p["usd"].get(str(size))
            target, dd, daily = u["target"], u["dd"], u["daily"]
        else:
            q = p["pct"]
            target, dd, daily = size * q["target"] / 100, size * q["dd"] / 100, size * q["daily"] / 100
        if p.get("funded"):
            target = 0
        if p.get("no_daily"):
            daily = 0
        return {"target": float(target), "dd": float(dd), "daily": float(daily)}

    def prop_rules(self, firm, prog, size):
        f = PROP_PRESETS.get(firm)
        if not f or prog not in f["programs"]:
            raise ValueError("Unbekannte Firma oder unbekanntes Programm")
        p = f["programs"][prog]
        size = int(size)
        if size not in p["sizes"]:
            raise ValueError("Diese Kontogröße gibt es bei " + f["name"] + " in diesem Programm nicht")
        r = self.prop_program_rules(p, size)
        return {"name": f"{f['name']} {size // 1000}K", "phase": p["phase"], "start_balance": float(size),
                "profit_target": r["target"], "max_dd": r["dd"], "dd_type": p["dd_type"], "lock_at_start": True,
                "daily_loss": r["daily"], "consistency_pct": float(p["cons"]), "min_days": int(p["min_days"])}

    def apply_prop(self, b):
        """Firma + Programm + Größe wählen: Challenge-Regeln setzen und den Bot passend einstellen."""
        firm, prog, size = str(b.get("firm") or ""), str(b.get("program") or ""), b.get("size") or 0
        risk_key = str(b.get("risk") or "normal")
        if risk_key not in PROP_RISK:
            raise ValueError("Unbekannte Risiko-Stufe")
        rules = self.prop_rules(firm, prog, size)
        cap = PROP_PRESETS[firm]["programs"][prog].get("max_risk")
        if cap and PROP_RISK[risk_key] > cap:
            raise ValueError(f"Bei diesem Programm sind höchstens {cap:g} % Risiko pro Trade erlaubt".replace(".", ","))
        start_day = str(b.get("start_day") or ny_date())
        size = rules["start_balance"]
        risk_usd = round(size * PROP_RISK[risk_key] / 100, 0)
        daily = rules["daily_loss"]
        buffer = round(max(100.0, min(daily * 0.15 if daily else rules["max_dd"] * 0.1, risk_usd)), 0)
        accs = [str(x) for x in b.get("accounts") or [] if str(x).isdigit()]
        patch = {"challenge": dict(rules, enabled=True, start_day=start_day, guard=True, guard_buffer=buffer, accounts=accs,
                                   preset={"firm": firm, "program": prog, "size": int(size), "risk": risk_key})}
        changes = []
        if b.get("adapt", True):
            # Tages-Stopp des Bots vor dem Limit der Firma (80 %), Risiko pro Trade als fester Betrag
            stop = round((daily or rules["max_dd"] * 0.5) * 0.8, 0)
            max_qty = int(min(50, max(5, math.ceil(risk_usd / 20))))
            patch["sizing"] = {"mode": "risk_usd", "risk_usd": risk_usd, "max_qty": max_qty}
            patch["risk"] = {"max_daily_loss": stop}
            pct = f"{PROP_RISK[risk_key]:g}".replace(".", ",")
            changes += [f"Risiko pro Trade {risk_usd:,.0f} $".replace(",", ".") + f" ({pct} %)",
                        f"Tages-Stopp des Bots bei −{stop:,.0f} $".replace(",", ".")]
            if rules["consistency_pct"] > 0 and rules["profit_target"] > 0:
                # Konsistenzregel: an einem Tag nicht zu viel gewinnen, sonst muss man länger weiter handeln
                pstop = round(rules["profit_target"] * rules["consistency_pct"] / 100 * 0.8, 0)
                patch["risk"]["daily_profit_stop"] = pstop
                changes.append(f"Tages-Gewinnstopp bei +{pstop:,.0f} $ wegen der Konsistenzregel".replace(",", "."))
            else:
                patch["risk"]["daily_profit_stop"] = 0.0
            changes.append("Bot-Schutz an, Puffer " + f"{buffer:,.0f} $".replace(",", "."))
        self.update_cfg(patch)
        if b.get("paper_balance") and self.broker.name == "paper":
            self.set_balance(size)
            changes.append(f"Paper-Konto auf {size:,.0f} $ gesetzt".replace(",", "."))
        self.db.log(f"Fremdkapital: {rules['name']} {rules['phase']} gewählt · " + " · ".join(changes))
        return {"ok": True, "rules": rules, "changes": changes}

    # ───────── Meine Konten: echte Daten, Challenge-Stand, Auszahlung ─────────
    def _track_source(self, t):
        """Daten der verknüpften Quelle: Kontostand, Equity, Tagesergebnisse, heutiger Tag."""
        src = t["source"]
        if src.startswith("mt5:"):
            a = self.mt5_link.accounts().get(src[4:])
            if not a:
                return {"ok": False, "error": "MT5-Konto meldet sich nicht (MT5 offen? FVG-Bridge auf dem Chart?)"}
            if int(self.mt5_link._num(a.get("version"), 1)) < 2:
                return {"ok": False, "error": "FVG-Bridge ist veraltet: in den Einstellungen „In MT5 installieren“ drücken und den EA neu auf den Chart ziehen"}
            return {"ok": True, "online": a["online"], "balance": a.get("balance"), "equity": a.get("equity"),
                    "days": a.get("days") or [], "today": str(a.get("today") or ny_date()).replace(".", "-"), "seen": a.get("seen")}
        if src == "topstep":
            c = self._ts_cache
            if not c.get("ok"):
                return {"ok": False, "error": c.get("error") or "Topstep-Daten werden geladen …"}
            return {"ok": True, "online": time.time() - c.get("seen", 0) < 180, "balance": c.get("balance"),
                    "equity": c.get("balance"), "days": c.get("days") or [], "today": str(ny_date()), "seen": c.get("seen")}
        days = {}
        for x in self._calendar_trades():
            if x["source"] != "eigen":
                continue
            d = days.setdefault(x["day"], {"day": x["day"], "pnl": 0.0, "cash": 0.0, "n": 0})
            d["pnl"] += x["pnl"] or 0
            d["n"] += 1
        rows = sorted(days.values(), key=lambda d: d["day"])
        bal = t["size"] + sum(d["pnl"] for d in rows if not t["start_day"] or d["day"] >= t["start_day"])
        return {"ok": True, "online": True, "balance": bal, "equity": bal, "days": rows, "today": str(ny_date()), "seen": time.time()}

    def track_eval(self, t):
        f = PROP_PRESETS[t["firm"]]
        p = f["programs"][t["program"]]
        size = float(t["size"])
        r = self.prop_program_rules(p, int(size))
        out = {"id": t["id"], "firm": f["name"], "firm_key": t["firm"], "program": p["label"], "phase": p["phase"],
               "size": size, "source": t["source"], "start_day": t["start_day"], "label": t["label"],
               "funded": bool(p.get("funded")), "rules": dict(r, dd_type=p["dd_type"], min_days=p["min_days"], cons=p["cons"]),
               "no_bot": bool(p.get("no_bot"))}
        src = self._track_source(t)
        out["online"] = bool(src.get("online"))
        if not src.get("ok") or src.get("balance") is None:
            out["error"] = src.get("error") or "Noch keine Daten"
            return out
        bal, eq, today = float(src["balance"]), float(src.get("equity") or src["balance"]), src["today"]
        days = sorted(src["days"], key=lambda d: d["day"])
        # Tagesend-Stände rückwärts aus dem aktuellen Kontostand
        later, eod = 0.0, {}
        for d in reversed(days):
            eod[d["day"]] = bal - later
            later += d["pnl"] + d["cash"]
        mine = [d for d in days if not t["start_day"] or d["day"] >= t["start_day"]]
        profit = bal - size
        if p["dd_type"] == "static":
            thr = size - r["dd"]
        else:
            peak = max([size] + [eod[d["day"]] for d in mine if d["day"] < today])
            thr = min(peak - r["dd"], size)
        buffer = eq - thr
        today_pnl = sum(d["pnl"] for d in days if d["day"] == today) + (eq - bal)
        daily_left = r["daily"] + today_pnl if r["daily"] > 0 else None
        traded = [d for d in mine if d["n"] > 0]
        win = [d["pnl"] for d in mine if d["pnl"] > 0]
        best = max(win) if win else 0.0
        cons = None
        if p["cons"]:
            share = best / profit * 100 if profit > 0 else None
            cons = {"pct": p["cons"], "best": round(best, 2), "share": round(share, 1) if share is not None else None,
                    "ok": profit > 0 and best <= profit * p["cons"] / 100 + 1e-9,
                    "need": round(max(0.0, best / (p["cons"] / 100) - profit), 2) if best else 0.0}
        to_target = max(0.0, r["target"] - profit) if r["target"] > 0 else None
        breached = buffer <= 0
        out.update(balance=round(bal, 2), equity=round(eq, 2), profit=round(profit, 2), threshold=round(thr, 2),
                   buffer=round(buffer, 2), today_pnl=round(today_pnl, 2),
                   daily_left=round(daily_left, 2) if daily_left is not None else None,
                   can_lose=round(min(buffer, daily_left) if daily_left is not None else buffer, 2),
                   to_target=round(to_target, 2) if to_target is not None else None, days_traded=len(traded),
                   consistency=cons, breached=breached, daily_hit=daily_left is not None and daily_left <= 0,
                   seen=src.get("seen"), today=today,
                   days=[{"day": d["day"], "pnl": round(d["pnl"], 2), "n": d["n"], "eod": round(eod[d["day"]], 2)} for d in mine][-30:])
        if not p.get("funded"):
            out["passed"] = (not breached and to_target == 0 and len(traded) >= p["min_days"] and (cons is None or cons["ok"]))
            return out
        out["payout"] = self._payout(f, t, p, size, profit, mine, cons)
        return out

    def _payout(self, f, t, p, size, profit, mine, cons):
        po = f["payout"]
        since = t["last_payout"]
        period = [d for d in mine if not since or d["day"] > since]
        need, prog, ready_at = [], "", None
        if po["kind"] == "calendar_days":
            first = since or next((d["day"] for d in mine if d["n"] > 0), "")
            if not first:
                need.append("noch kein Trade im Funded-Konto")
            else:
                ready_at = (dt.date.fromisoformat(first) + dt.timedelta(days=po["n"])).isoformat()
                left = (dt.date.fromisoformat(ready_at) - ny_date()).days
                prog = f"ab {dt.date.fromisoformat(ready_at).strftime('%d.%m.%Y')}"
                if left > 0:
                    need.append(f"noch {left} {'Tag' if left == 1 else 'Tage'} (ab {dt.date.fromisoformat(ready_at).strftime('%d.%m.')})")
        elif po["kind"] == "win_days":
            n = sum(1 for d in period if d["pnl"] >= po["win_min"])
            prog = f"{n} von {po['n']} Gewinntagen (ab {po['win_min']:,.0f} $)".replace(",", ".")
            if n < po["n"]:
                need.append(f"noch {po['n'] - n} Gewinntag{'' if po['n'] - n == 1 else 'e'} mit mindestens {po['win_min']:,.0f} $".replace(",", "."))
        else:
            n = sum(1 for d in period if d["n"] > 0)
            prog = f"{n} von {po['n']} Handelstagen"
            if n < po["n"]:
                need.append(f"noch {po['n'] - n} Handelstag{'' if po['n'] - n == 1 else 'e'}")
        if profit <= 0:
            need.append("Konto muss im Gewinn sein")
        if cons and not cons["ok"] and profit > 0:
            need.append(f"Konsistenz: bester Tag zu groß, noch etwa {cons['need']:,.0f} $ Gewinn nötig".replace(",", "."))
        caps = po.get("cap_usd") or {}
        cap = caps.get(int(size)) or caps.get(str(int(size))) or po.get("cap_default")
        amount = max(0.0, profit) * po["cap_pct"] / 100
        if cap:
            amount = min(amount, cap)
        if 0 < amount < po["min"]:
            need.append(f"mindestens {po['min']:,.0f} $ auszahlbar nötig (jetzt {amount:,.0f} $)".replace(",", "."))
        split = po.get("split_1s") if t["program"].startswith("1s") and po.get("split_1s") else po["split"]
        return {"ready": not need, "need": need, "progress": prog, "amount": round(amount, 2),
                "net": round(amount * split / 100, 2), "split": split, "cap": cap, "last": since, "payouts": t["payouts"],
                "rule": po["text"]}

    def tracked_view(self):
        out = []
        for t in self.cfg.get("tracked") or []:
            try:
                out.append(self.track_eval(t))
            except (KeyError, ValueError, TypeError) as e:
                out.append({"id": t.get("id"), "firm": t.get("firm"), "program": t.get("program"), "error": f"Fehler: {e}"})
        return out

    def tracked_action(self, b):
        act = str(b.get("action") or "")
        lst = [dict(x) for x in self.cfg.get("tracked") or []]
        if act == "add":
            if len(lst) >= 20:
                raise ValueError("Höchstens 20 Konten")
            lst.append({"id": uuid.uuid4().hex[:8], "firm": b.get("firm"), "program": b.get("program"), "size": int(b.get("size") or 0),
                        "source": b.get("source") or "eigen", "start_day": b.get("start_day") or "", "label": b.get("label") or ""})
            self.update_cfg({"tracked": lst})
            self.db.log("Meine Konten: Konto hinzugefügt")
            return {"ok": True}
        t = next((x for x in lst if x["id"] == b.get("id")), None)
        if not t:
            raise ValueError("Konto nicht gefunden")
        if act == "remove":
            lst.remove(t)
        elif act == "payout":
            t["last_payout"] = str(ny_date())
            t["payouts"] = int(t.get("payouts") or 0) + 1
        elif act == "edit":
            for k in ("start_day", "label", "source", "program"):
                if k in b:
                    t[k] = b[k]
        else:
            raise ValueError("Unbekannte Aktion")
        self.update_cfg({"tracked": lst})
        return {"ok": True}

    # ───────── Topstep ─────────
    def test_topstep(self):
        b = BROKERS["topstep"](self.cfg)
        try:
            status = b.connect()
            return {"ok": True, "status": status, "accounts": b.account_names()}
        except BrokerError as e:
            return {"ok": False, "status": str(e), "accounts": b.account_names()}

    def own_delete(self, pid):
        """Löscht einen eigenen Trade oder einen Test-Trade (samt Test-Signal). Echte Bot-Trades bleiben."""
        with self.lock:
            p = self.db.position(pid)
            if not p or not (p["broker"] == "eigen" or p["is_test"]):
                raise ValueError("Nur eigene Trades und Test-Trades können gelöscht werden")
            if p["status"] == "offen" and p["broker"] not in ("paper", "eigen"):
                raise ValueError("Test-Position ist beim Broker noch offen. Bitte zuerst schließen.")
            self.db._exec("DELETE FROM positions WHERE id=?", (pid,))
            if p["is_test"] and p.get("signal_id"):
                self.db._exec("DELETE FROM signals WHERE id=?", (p["signal_id"],))
            return {"ok": True}

    def delete_tests(self):
        """Alle Test-Signale und Test-Trades entfernen (offene Test-Positionen beim Broker bleiben bestehen)."""
        with self.lock:
            keep = [p["id"] for p in self.db.open_positions() if p["is_test"] and p["broker"] != "paper"]
            q = "DELETE FROM positions WHERE is_test=1" + (f" AND id NOT IN ({','.join('?' * len(keep))})" if keep else "")
            n = self.db._exec(q, keep).rowcount
            m = self.db._exec("DELETE FROM signals WHERE is_test=1 AND status != 'ausgeführt'" if keep else
                              "DELETE FROM signals WHERE is_test=1").rowcount
            self.db.log(f"Test-Daten gelöscht: {n} Trades, {m} Signale" + (f" ({len(keep)} offene Broker-Position bleibt)" if keep else ""))
            return {"ok": True, "trades": n, "signals": m, "kept": len(keep)}

    def own_import(self, text, subtract_fees=True):
        """CSV-Import eigener Trades (Topstep/ProjectX, NinjaTrader, MT5 u. a.). Spalten werden automatisch erkannt."""
        import csv
        import hashlib
        import io
        text = text.lstrip("\ufeff")
        try:
            dialect = csv.Sniffer().sniff(text[:4000], delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        rows = list(csv.reader(io.StringIO(text), dialect))
        if len(rows) < 2:
            raise ValueError("Die Datei enthält keine Trades")
        norm = lambda h: re.sub(r"[^a-z0-9&%]", "", h.lower())   # noqa: E731
        head = [norm(h) for h in rows[0]]

        def col(*names, avoid=("%", "cum", "kum", "total", "percent")):
            for n in names:
                for i, h in enumerate(head):
                    if n in h and not any(a in h for a in avoid):
                        return i
            return None

        c_pnl = col("netpnl", "netprofit", "pnl", "p&l", "profit", "gewinn", "realized")
        if c_pnl is None:
            raise ValueError("Keine P&L-Spalte gefunden (z. B. „PnL“, „Profit“, „P&L“)")
        c_exit = col("exitedat", "exittime", "soldtimestamp", "closetime", "closedat", "exitdate", "closed", "sold")
        c_entry = col("enteredat", "entrytime", "boughttimestamp", "opentime", "openedat", "entrydate", "bought")
        c_date = col("tradeday", "tradedate", "datetime", "date", "time", "datum")
        c_sym = col("contractname", "contract", "symbol", "instrument", "ticker", "product")
        c_qty = col("size", "qty", "quantity", "contracts", "menge")
        c_side = col("type", "side", "direction", "richtung")
        c_ein = col("entryprice", "buyprice", "openprice", "avgentry")
        c_aus = col("exitprice", "sellprice", "closeprice", "avgexit")
        c_fee = [i for i, h in enumerate(head) if any(k in h for k in ("fee", "commission", "gebuehr", "gebühr"))]
        if c_exit is None and c_date is None and c_entry is None:
            raise ValueError("Keine Datums-Spalte gefunden")

        def num(v):
            v = (v or "").strip().replace("$", "").replace("€", "").replace(" ", "").replace("−", "-")
            if v.startswith("(") and v.endswith(")"):
                v = "-" + v[1:-1]
            if v.count(",") and v.count("."):
                v = v.replace(",", "") if v.rfind(".") > v.rfind(",") else v.replace(".", "").replace(",", ".")
            elif v.count(",") == 1:
                v = v.replace(",", ".")
            try:
                return float(v)
            except ValueError:
                return None

        def when(v):
            v = (v or "").strip()
            if not v:
                return None
            iso = v.replace(" ", "T", 1) if re.match(r"\d{4}-\d{2}-\d{2} ", v) else v
            try:
                d = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
                return d if d.tzinfo else d.astimezone()
            except ValueError:
                pass
            base = re.sub(r"\s*[+-]\d{2}:?\d{2}$", "", v)
            for f in ("%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y",
                      "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    return dt.datetime.strptime(base, f).astimezone()
                except ValueError:
                    continue
            return None

        existing = {(p.get("broker_ref") or {}).get("key") for p in self.db.closed_positions() if p["broker"] == "eigen"}
        added, skipped, bad = 0, 0, 0
        with self.lock:
            for r in rows[1:]:
                if not any(x.strip() for x in r):
                    continue
                g = lambda i: r[i] if i is not None and i < len(r) else ""   # noqa: E731
                pnl = num(g(c_pnl))
                t_exit = when(g(c_exit)) or when(g(c_date)) or when(g(c_entry))
                if pnl is None or t_exit is None:
                    bad += 1
                    continue
                fees = sum(num(g(i)) or 0 for i in c_fee) if subtract_fees else 0.0
                t_entry = when(g(c_entry)) or t_exit
                day_raw = when(g(c_date)) if c_date is not None and "tradeday" in head[c_date] else None
                day = str(day_raw.date()) if day_raw else str(ny_date(t_exit.timestamp()))
                sym = g(c_sym).strip().upper()
                m = re.match(r"^/?(MNQ|MES|NQ|ES|MYM|YM|M2K|RTY|MGC|GC|MCL|CL)", sym.split(":")[-1])
                root = m.group(1) if m else (sym[:12] or "?")
                side_raw = g(c_side).lower()
                side = "short" if any(k in side_raw for k in ("short", "sell", "verkauf")) else "long"
                qty = abs(int(num(g(c_qty)) or 1)) or 1
                key = hashlib.sha1("|".join([day, sym, g(c_entry), g(c_exit), g(c_pnl), g(c_ein), g(c_aus)]).encode()).hexdigest()
                if key in existing:
                    skipped += 1
                    continue
                existing.add(key)
                self._own_insert({"root": root, "side": side, "qty": qty, "entry": num(g(c_ein)), "exit": num(g(c_aus)),
                                  "pnl": pnl - fees, "opened": t_entry.timestamp(), "closed": t_exit.timestamp(),
                                  "day": day, "key": key, "note": "Import"})
                added += 1
            self.db.log(f"Eigene Trades importiert: {added} neu, {skipped} schon vorhanden, {bad} nicht lesbar")
        return {"ok": True, "added": added, "skipped": skipped, "bad": bad, "fees": bool(c_fee) and subtract_fees}

    # ───────── Gelerntes Abwägen: Kursverläufe vergangener Signale ─────────
    # Für jedes abgeschlossene Signal wird der Kursverlauf nach dem Einstieg (bis 16:00 NY) in R gespeichert.
    # Daraus lernt der Bot (1) ob sich ein laufender Trade noch lohnt (Smart-Ausstieg, ohne feste Regel)
    # und (2) welche Stop-/Ziel-Abstände in welcher Session realistisch sind (Session-Ziele).

    def _ny_epoch(self, naive):
        guess = (naive - dt.datetime(1970, 1, 1)).total_seconds() + 5 * 3600
        off = (ny_time(guess) - dt.datetime.fromtimestamp(guess, dt.timezone.utc).replace(tzinfo=None)).total_seconds()
        return (naive - dt.datetime(1970, 1, 1)).total_seconds() - off

    def _entry_ms(self, obj, tf):
        bt = obj.get("bar_time")
        if bt and abs(bt / 1000 - obj["opened"]) < 400 * 86400:
            return bt + tf
        return obj["opened"] * 1000

    def _ratr(self, fam, entry_ms, r0, tf=None):
        """Stop-Abstand im Verhältnis zur normalen Kerzen-Spanne vor dem Einstieg."""
        key = (fam, int(entry_ms // 60000), round(r0, 2))
        if key in self._ratr_cache:
            return self._ratr_cache[key]
        tf = tf or self.chart_tf.get(fam) or 300000
        rows = self.db.rows("SELECT h, l FROM bars WHERE fam=? AND t<? AND t>=? ORDER BY t DESC LIMIT 12",
                            (fam, entry_ms, entry_ms - 40 * tf))
        rng = [x["h"] - x["l"] for x in rows if x["h"] > x["l"]]
        val = r0 / (sum(rng) / len(rng)) if len(rng) >= 4 else None
        if len(self._ratr_cache) > 5000:
            self._ratr_cache.clear()
        self._ratr_cache[key] = val
        return val

    @staticmethod
    def _pm_keys(setup, mins, r_now, best, ratr):
        mb = 0 if mins < 10 else 1 if mins < 20 else 2 if mins < 40 else 3 if mins < 80 else 4 if mins < 160 else 5
        rb = max(-4, min(8, math.floor(r_now / 0.25)))
        bb = max(0, min(4, math.floor(max(0.0, best) / 0.5)))
        ab = 9 if ratr is None else 0 if ratr < 1.5 else 1 if ratr < 3 else 2 if ratr < 6 else 3
        return [(setup, mb, rb, bb, ab), ("*", mb, rb, bb, ab), ("*", mb, rb, bb), ("*", mb, rb)]

    def paths_build(self):
        """Kursverläufe aller fertigen Signale aufbauen (läuft im Hintergrund, ändert nichts am Handel)."""
        now = time.time()
        paths = dict(self.paths)
        for sh in self.db.rows("SELECT id, setup, fam, side, entry, sl, tp, opened, closed, r, bar_time, ctx FROM shadow "
                               "WHERE status='geschlossen' AND r IS NOT NULL ORDER BY opened"):
            if sh["id"] in paths:
                continue
            end = self._ny_epoch(self._session_end(sh))
            if end > now - 300:
                continue   # Verlauf bis Sessionende noch nicht komplett
            r0 = abs(sh["entry"] - sh["sl"])
            if r0 <= 0:
                paths[sh["id"]] = None
                continue
            probe = self.db.rows("SELECT t FROM bars WHERE fam=? AND t>=? ORDER BY t LIMIT 40",
                                 (sh["fam"], (sh["bar_time"] or sh["opened"] * 1000) - 40 * 3600 * 1000))
            tf = self._tf_of([[x["t"]] for x in probe]) or self.chart_tf.get(sh["fam"]) or 300000
            e_ms = self._entry_ms(sh, tf)
            bars = self.db.rows("SELECT t, h, l, c FROM bars WHERE fam=? AND t>=? AND t<? ORDER BY t LIMIT 300",
                                (sh["fam"], e_ms, end * 1000))
            if not bars:
                paths[sh["id"]] = None
                continue
            d = 1 if sh["side"] == "long" else -1
            e = sh["entry"]
            fav = [((x["h"] if d > 0 else x["l"]) - e) * d / r0 for x in bars]
            adv = [((x["l"] if d > 0 else x["h"]) - e) * d / r0 for x in bars]
            cl = [(x["c"] - e) * d / r0 for x in bars]
            paths[sh["id"]] = {"id": sh["id"], "setup": sh["setup"], "fam": sh["fam"], "side": sh["side"], "entry": e, "r0": r0,
                               "t_r0": abs(sh["tp"] - e) / r0 if sh["tp"] else 2.0, "tf_min": tf / 60000, "entry_ms": e_ms,
                               "end_ms": end * 1000, "opened": sh["opened"], "closed": sh["closed"], "r": sh["r"],
                               "sess": self._shadow_session(sh), "ratr": self._ratr(sh["fam"], e_ms, r0, tf),
                               "fav": fav, "adv": adv, "cl": cl, "bar_time": sh["bar_time"], "sl": sh["sl"], "tp": sh["tp"]}
        index = {}
        for p in paths.values():
            if not p:
                continue
            best = -9.0
            for k in range(min(len(p["cl"]), 96)):
                best = max(best, p["fav"][k])
                for key in self._pm_keys(p["setup"], (k + 1) * p["tf_min"], p["cl"][k], best, p["ratr"]):
                    index.setdefault(key, []).append((p["id"], k))
        self.paths, self.pm_index = paths, index
        self.pm_info = {"built": time.time(), "trades": sum(1 for p in paths.values() if p),
                        "snapshots": sum(len(v) for k, v in index.items() if len(k) == 5 and k[0] != "*")}
        return self.pm_info

    def smart_check(self, setup, mins, r_now, best, ratr, s_r, t_r, max_bars, before_ms, exclude=None, want_be=True):
        """Wägt ab: Was bringt Halten im Schnitt, wenn ähnliche Trades in der Vergangenheit so standen?
        Keine feste Regel – entschieden wird nach Erfahrung und nur, wenn der Unterschied deutlich ist."""
        idx = self.pm_index
        if not idx:
            return None
        cand = None
        for key in self._pm_keys(setup, mins, r_now, best, ratr):
            seen = {}
            for sid, k in idx.get(key, ()):
                if sid == exclude or sid in seen:
                    continue
                p = self.paths.get(sid)
                if not p or p["end_ms"] >= before_ms or k + 1 >= len(p["cl"]):
                    continue
                seen[sid] = k
            if len(seen) >= 25:
                cand = seen
                break
        if not cand:
            return None
        picks = sorted(cand.items(), key=lambda kv: -self.paths[kv[0]]["opened"])[:40]
        # Break-even nur prüfen, wenn der Stop noch unter dem Einstieg liegt und der Kurs darüber
        be_ok = want_be and s_r < -0.02 and r_now > 0.05

        def run(stop_r):
            res = []
            for sid, k in picks:
                p = self.paths[sid]
                base = p["cl"][k]
                r = None
                last = min(len(p["cl"]), k + 1 + max(1, int(max_bars)))
                for j in range(k + 1, last):
                    if r_now + p["adv"][j] - base <= stop_r:
                        r = stop_r
                        break
                    if t_r is not None and r_now + p["fav"][j] - base >= t_r:
                        r = t_r
                        break
                res.append(r if r is not None else r_now + p["cl"][last - 1] - base)
            return res

        def mse(v):
            m = sum(v) / len(v)
            sd = (sum((x - m) ** 2 for x in v) / (len(v) - 1)) ** 0.5 if len(v) > 1 else 1.0
            return m, sd / len(v) ** 0.5

        out = run(s_r)
        n = len(out)
        hold, se = mse(out)
        res = {"exit": r_now - hold > 0.05 + se, "be": False, "hold": round(hold, 3), "now": round(r_now, 3), "n": n,
               "se": round(se, 3), "p_win": round(sum(1 for x in out if x > r_now) / n * 100), "be_val": None,
               "text": f"Halten bringt bei {n} ähnlichen Trades im Schnitt {_fmt(hold, '+.2f')} R, jetzt raus {_fmt(r_now, '+.2f')} R"}
        if be_ok:
            be = run(0.0)
            # gepaarter Vergleich auf denselben Verläufen: Stop auf Einstieg gegen Stop lassen
            dm, dse = mse([b - h for b, h in zip(be, out)])
            bm, bse = mse(be)
            res["be_val"] = round(bm, 3)
            res["be"] = dm > 0.03 + dse
            if res["exit"] and r_now - bm <= 0.05 + bse:
                res["exit"] = False   # Break-even ist mindestens so gut wie Aussteigen: drin bleiben, Stop hoch
                res["be"] = res["be"] or dm > 0
            if res["be"]:
                res["be_text"] = (f"Stop auf Einstieg: bei {n} ähnlichen Trades {_fmt(bm, '+.2f')} R statt {_fmt(hold, '+.2f')} R "
                                  f"mit altem Stop (jetzt {_fmt(r_now, '+.2f')} R)")
        return res

    def _smart_for(self, obj, bar, entry, r0, stop, tp, best_px, setup, fam, side, exclude=None, want_be=True):
        tf = self.chart_tf.get(fam) or 300000
        d = 1 if side == "long" else -1
        e_ms = self._entry_ms(obj, tf)
        end_ms = self._ny_epoch(self._session_end(obj)) * 1000
        bar_end = bar["time"] + (bar.get("len") or tf) if bar.get("time") else time.time() * 1000
        return self.smart_check(setup, (bar_end - e_ms) / 60000, (bar["close"] - entry) * d / r0, (best_px - entry) * d / r0,
                                self._ratr(fam, e_ms, r0, tf), (stop - entry) * d / r0, (tp - entry) * d / r0 if tp else None,
                                max(1, (end_ms - bar_end) / tf), time.time() * 1000, exclude, want_be)

    def _chart_close(self, fam, bar):
        tf = self.chart_tf.get(fam) or 300000
        if (bar.get("len") or tf) >= tf:
            return True
        return bool(bar.get("time")) and (bar["time"] + bar["len"]) % tf == 0

    def smart_backfill(self):
        """Smart-Varianten rückwirkend für alle fertigen Signale durchrechnen – jeweils nur mit dem Wissen,
        das zum Zeitpunkt des Signals schon da war (kein Blick in die Zukunft)."""
        total = 0
        for var in SMART_VARS:
            vr = VARIANTS[var]
            have = {x["shadow_id"] for x in self.db.rows("SELECT shadow_id FROM variants WHERE var=?", (var,))}
            rows = []
            for p in sorted((p for p in self.paths.values() if p and p["id"] not in have), key=lambda p: p["opened"]):
                r, best, stop, acted = None, -9.0, -1.0, False
                for k in range(len(p["cl"])):
                    if p["adv"][k] <= stop:
                        r = stop
                        break
                    if p["fav"][k] >= p["t_r0"]:
                        r = p["t_r0"]
                        break
                    best = max(best, p["fav"][k])
                    if k >= 96:
                        break
                    dec = self.smart_check(p["setup"], (k + 1) * p["tf_min"], p["cl"][k], best, p["ratr"], stop, p["t_r0"],
                                           len(p["cl"]) - k - 1, p["entry_ms"], p["id"], bool(vr.get("smart_be")))
                    if dec and dec["exit"] and vr.get("smart"):
                        r = p["cl"][k]
                        acted = True
                        break
                    if dec and dec["be"] and vr.get("smart_be") and stop < 0:
                        stop = 0.0
                        acted = True
                if not acted:
                    r = p["r"]   # nicht eingegriffen: genau wie das Signal-Ziel
                elif r is None:
                    if stop >= 0 and len(p["cl"]) > 96:   # nach BE weiter bis Sessionende verfolgen
                        for k in range(97, len(p["cl"])):
                            if p["adv"][k] <= stop:
                                r = stop
                                break
                            if p["fav"][k] >= p["t_r0"]:
                                r = p["t_r0"]
                                break
                    if r is None:
                        r = p["cl"][-1]
                d = 1 if p["side"] == "long" else -1
                rows.append({"id": uuid.uuid4().hex[:12], "shadow_id": p["id"], "setup": p["setup"], "fam": p["fam"], "side": p["side"],
                             "var": var, "entry": p["entry"], "stop": p["sl"], "risk": p["r0"], "tp": p["tp"],
                             "best": p["entry"], "opened": p["opened"], "closed": p["closed"], "exit": p["entry"] + d * r * p["r0"],
                             "r": round(r, 3), "status": "geschlossen", "bar_time": p["bar_time"]})
            self.db.add_variants(rows)
            total += len(rows)
        return total

    def learn_paths_async(self, adopt=False):
        def run():
            if self._pm_busy:
                return
            self._pm_busy = True
            try:
                self.paths_build()
                n = self.smart_backfill()
                self.sfit = self.session_fit()
                if n:
                    self.db.log(f"Lernmodul: Smart-Ausstieg für {n} vergangene Signale durchgerechnet")
                if adopt:
                    self.auto_adopt()
            except Exception as e:  # noqa: BLE001
                self.db.log(f"Lernmodul: Kursverläufe konnten nicht ausgewertet werden ({e})", "warn")
            finally:
                self._pm_busy = False
        threading.Thread(target=run, daemon=True).start()

    def smart_view_pos(self, pos):
        """Aktuelle Einschätzung für eine offene Position (für das Cockpit)."""
        key = (pos["id"], int(time.time() // 20))
        if self._smart_pos_cache.get(pos["id"], (None,))[0] == key:
            return self._smart_pos_cache[pos["id"]][1]
        price, _ = self.last_price(family(pos["root"]))
        res = None
        if price is not None and pos.get("initial_sl") and pos["entry"] != pos["initial_sl"]:
            long_ = pos["side"] == "long"
            best = pos.get("best") or pos["entry"]
            best = max(best, price) if long_ else min(best, price)
            fam = family(pos["root"])
            res = self._smart_for(pos, {"close": price, "time": None, "len": None}, pos["entry"], abs(pos["entry"] - pos["initial_sl"]),
                                  pos["sl"], pos["tp"], best, pos["setup"], fam, pos["side"])
        self._smart_pos_cache[pos["id"]] = (key, res)
        return res

    # ───────── Session-Ziele: realistische Abstände je Session ─────────
    def _comm(self, root):
        """Gebühr pro Kontrakt und Seite: Micros (MNQ/MES) kosten deutlich weniger als Minis."""
        p = self.cfg["paper"]
        if root in ("MNQ", "MES"):
            return float(p.get("commission_micro", 0.75) if p.get("commission_micro") is not None else 0.75)
        return float(p["commission"])

    def _cost_r(self, fam, entry, stop_pts):
        """Gebühr + Slippage in R. Bei engerem Stop handelt der Bot mehr Kontrakte, dadurch wiegen Kosten schwerer."""
        sz = self._size(fam, entry, entry - stop_pts)
        root = sz[0] if not isinstance(sz, str) else INSTR[fam]["micro"]
        pv, tick = INSTR[root]["pv"], INSTR[root]["tick"]
        per = 2 * self._comm(root) + float(self.cfg["paper"]["slippage_ticks"]) * tick * pv
        return per / (stop_pts * pv)

    def session_fit(self):
        F = (0.4, 0.5, 0.6, 0.75, 0.9, 1.0)
        G = (0.5, 0.6, 0.75, 0.9, 1.0)
        groups = {}
        for p in self.paths.values():
            if p:
                groups.setdefault(p["sess"], []).append(p)
                groups.setdefault(p["setup"] + "|" + p["sess"], []).append(p)
        cur = self.cfg.get("session_scale") or {}
        out = {}
        cost_cache = {}
        for key, lst in groups.items():
            lst = sorted(lst, key=lambda p: p["opened"])
            n = len(lst)
            tick = INSTR[lst[0]["fam"]]["tick"]
            res = {}
            for f in F:
                for g in G:
                    rs = []
                    for p in lst:
                        t, s = p["t_r0"] * f, -g
                        r = None
                        for a, b in zip(p["adv"], p["fav"]):
                            if a <= s:
                                r = s
                                break
                            if b >= t:
                                r = t
                                break
                        if r is None:
                            r = p["cl"][-1]
                        ck = (p["id"], g)
                        if ck not in cost_cache:
                            cost_cache[ck] = self._cost_r(p["fam"], p["entry"], p["r0"] * g)
                        rs.append(r / g - cost_cache[ck])
                    res[(f, g)] = rs
            k = int(n * 0.6)
            summ = {fg: (_mean(rs), _mean(rs[:k]) if k else 0.0, _mean(rs[k:]) if rs[k:] else 0.0) for fg, rs in res.items()}
            c = cur.get(key) or {}
            cur_fg = (c.get("f", 1.0), c.get("g", 1.0)) if c else (1.0, 1.0)
            if cur_fg not in summ:
                cur_fg = (1.0, 1.0)
            best_fg = max(summ, key=lambda fg: summ[fg][0])
            b, cu = summ[best_fg], summ[cur_fg]
            rec = None
            if n >= 30 and best_fg != cur_fg and b[0] - cu[0] >= 0.1 and b[1] - cu[1] > 0.03 and b[2] - cu[2] > 0.03 and b[0] > 0:
                rec = {"f": best_fg[0], "g": best_fg[1]}
            base_hits = sum(1 for p in lst if any(x >= p["t_r0"] for x in p["fav"]) and
                            next((i for i, x in enumerate(p["fav"]) if x >= p["t_r0"]), 1e9) <
                            next((i for i, x in enumerate(p["adv"]) if x <= -1), 1e9))
            mfe2h = sorted(max(p["fav"][:max(1, int(120 / p["tf_min"]))]) * p["r0"] / tick for p in lst)
            out[key] = {"n": n, "sl_ticks": round(_mean([p["r0"] / tick for p in lst])), "tp_ticks": round(_mean([p["t_r0"] * p["r0"] / tick for p in lst])),
                        "mfe_ticks": round(mfe2h[len(mfe2h) // 2]) if mfe2h else None, "tp_hit": round(base_hits / n * 100, 1),
                        "base": round(summ[(1.0, 1.0)][0], 3), "cur": {"f": cur_fg[0], "g": cur_fg[1], "avg": round(cu[0], 3)},
                        "best": {"f": best_fg[0], "g": best_fg[1], "avg": round(b[0], 3), "a1": round(b[1], 3), "a2": round(b[2], 3)},
                        "rec": rec, "applied": key in cur}
        return {"groups": out, "built": time.time(), "trades": sum(1 for p in self.paths.values() if p)}

    def session_vol(self, days=20):
        """Ø Kerzen-Spanne je Session in Ticks (letzte 20 Tage)."""
        out = {}
        for fam in self.db.bar_fams():
            rows = self.db.bars(fam, (time.time() - days * 86400) * 1000)
            tick = INSTR[fam]["tick"]
            tf = self._tf_of([[x["t"]] for x in rows]) or 300000
            for x in rows:
                k = session_of(ny_time(x["t"] / 1000))
                o = out.setdefault(fam, {}).setdefault(k, [0.0, 0])
                o[0] += (x["h"] - x["l"]) / tick
                o[1] += 1
            out[fam] = {k: round(v[0] / v[1], 1) for k, v in out.get(fam, {}).items() if v[1]}
            out[fam]["_tf_min"] = round(tf / 60000)
        return out

    def session_targets_view(self):
        if not self.sfit:
            self.sfit = self.session_fit()
        return {"fit": self.sfit, "vol": self.session_vol(), "applied": self.cfg.get("session_scale") or {},
                "smart": dict(self.pm_info or {}, busy=self._pm_busy), "names": SESSION_NAMES}

    def _session_scale_for(self, setup, sess):
        sc = self.cfg.get("session_scale") or {}
        return sc.get(f"{setup}|{sess}") or sc.get(sess)

    # ───────── Chart: Kerzen + alles, was der Bot sieht (Struktur, Liquidität, Zonen, Trades, Signale) ─────────
    def _trading_day_bounds(self, day):
        """Handelstag = 18:00 New York am Vortag bis 17:00 New York."""
        prev = day - dt.timedelta(days=1)
        a = self._ny_epoch(dt.datetime(prev.year, prev.month, prev.day, 18, 0))
        b = self._ny_epoch(dt.datetime(day.year, day.month, day.day, 17, 0))
        return a, b

    def chart_days(self, fam):
        """Handelstage mit Kerzen (für die Tagesauswahl)."""
        rows = self.db.rows("SELECT MIN(t) a, MAX(t) b FROM bars WHERE fam=?", (fam,))
        r1 = self.db.rows("SELECT MIN(t) a, MAX(t) b FROM bars1 WHERE fam=?", (fam,))
        lo = min(x for x in (rows[0]["a"], r1[0]["a"]) if x) if (rows[0]["a"] or r1[0]["a"]) else None
        hi = max(x for x in (rows[0]["b"], r1[0]["b"]) if x) if (rows[0]["b"] or r1[0]["b"]) else None
        if not hi:
            return None, None
        def tday(ms):
            t = ny_time(ms / 1000)
            d = t.date() + dt.timedelta(days=1 if t.hour >= 18 else 0)
            while d.weekday() >= 5:
                d += dt.timedelta(days=1)
            return d
        return tday(lo), tday(hi)

    def _chart_mt5_src(self, fam):
        """Konto und Symbol, aus dem der Chart MT5-Kerzen holt: erstes Konto im Filter, sonst ein Bot-Konto mit Kerzen."""
        if self.broker.name != "mt5" and not (self.cfg.get("mt5") or {}).get("accounts"):
            return None
        accs = self.mt5_link.accounts()
        bots = [lg for lg, c in ((self.cfg.get("mt5") or {}).get("accounts") or {}).items() if c.get("bot")]
        order = self._view() + bots + [lg for lg, a in accs.items() if a.get("online")]
        stale_ok = not market_open(ny_time())   # Markt zu: alte Kerzen sind normal
        fallback = None
        for lg in dict.fromkeys(order):
            if lg not in accs:
                continue
            sym = self.mt5_link.sym_for(lg, fam)
            rows = self.mt5_link.candles(lg, sym)
            if not rows:
                continue
            newest = (getattr(self.mt5_link, "_bars_newest", {}) or {}).get((str(lg), sym), 0)
            if stale_ok or time.time() - newest < 1200:
                return lg, sym, rows
            fallback = fallback or (lg, sym, rows)   # Kerzen-Datei veraltet: lieber ein anderes Konto nehmen
        self._mt5_bars_stale = bool(fallback)
        return None

    def chart_view(self, fam=None, day=None, tf_min=5, src="tv"):
        fams = sorted(set(self.db.bar_fams()) | {r["fam"] for r in self.db.rows("SELECT DISTINCT fam FROM bars1")})
        if src == "mt5":
            fams = sorted(set(fams) | {"NQ", "ES"})
            fam = fam if fam in fams else "NQ"
            self._mt5_bars_stale = False
            got = self._chart_mt5_src(fam)
            if not got:
                why = ("MT5 liefert gerade keine aktuellen Kerzen (FVG-Bridge ab 2.13 nötig: Einstellungen → MetaTrader → „Alle MT5 neu starten“)"
                       if self._mt5_bars_stale else
                       "Keine MT5-Kerzen: Die FVG-Bridge ab Version 2.10 muss in MT5 laufen (Einstellungen → MetaTrader → „Alle MT5 neu starten“)")
                out = self.chart_view(fam, day, tf_min, "tv")
                if out.get("candles"):   # statt leerem Chart: TradingView-Kerzen mit Hinweis
                    out["note"] = why + " – angezeigt werden die TradingView-Kerzen."
                    return out
                return {"fams": fams, "fam": fam, "candles": [], "src": "mt5", "layers": {}, "counts": {}, "error": why + "."}
            res = self._chart_view_mt5(fam, fams, day, tf_min, *got)
            if res is not None:
                return res
            # Tag älter als die MT5-Kerzen: mit den gespeicherten TradingView-Kerzen zeigen
            out = self.chart_view(fam, day, tf_min, "tv")
            if out.get("candles"):
                out["note"] = "Für diesen Tag hat MT5 keine Kerzen mehr (MT5 liefert die letzten 5 Tage) – angezeigt werden die TradingView-Kerzen."
            return out
        fam = fam if fam in fams else (fams[0] if fams else None)
        if not fam:
            return {"fams": [], "fam": None, "candles": []}
        first, last = self.chart_days(fam)
        d = dt.date.fromisoformat(day) if day else last
        if d.weekday() >= 5:
            d -= dt.timedelta(days=d.weekday() - 4)
        span = {30: 3, 60: 5, 240: 20}.get(int(tf_min), 1)   # große Zeiteinheiten zeigen mehrere Tage
        d0 = d
        for _ in range(span - 1):
            d0 -= dt.timedelta(days=1)
            while d0.weekday() >= 5:
                d0 -= dt.timedelta(days=1)
        a, _ = self._trading_day_bounds(d0)
        _, b = self._trading_day_bounds(d)
        tf = int(tf_min) * 60000
        ctx_a = a - 3 * 86400   # Vorlauf für Vortag, Struktur und Zonen
        m1 = [list(x) for x in self.db.read("SELECT t, o, h, l, c FROM bars1 WHERE fam=? AND t>=? AND t<? ORDER BY t", (fam, ctx_a * 1000, b * 1000))]
        ch = [list(x) for x in self.db.read("SELECT t, o, h, l, c FROM bars WHERE fam=? AND t>=? AND t<? ORDER BY t", (fam, ctx_a * 1000, b * 1000))]
        src = self._tf_of(ch) or 300000
        note = None
        if m1 and (tf < src or len(m1) * 60000 >= len(ch) * src * 0.8):
            allb = self._agg(m1, tf)
            # Lücken in den 1-Minuten-Kerzen mit Chart-Kerzen füllen
            if ch and tf >= src:
                have = {x[0] for x in allb}
                allb = sorted(allb + [x for x in self._agg(ch, tf) if x[0] not in have])
        elif ch:
            if tf < src:
                note = f"Für {tf_min} Minuten fehlen 1-Minuten-Kerzen in diesem Zeitraum – angezeigt wird {round(src / 60000)} Min."
                tf = src
            allb = self._agg(ch, tf) if tf > src else ch
        else:
            allb = []
        # nur fertige Kerzen bis „jetzt“
        allb = [x for x in allb if x[0] < b * 1000]
        k0 = next((i for i, x in enumerate(allb) if x[0] >= a * 1000), len(allb))
        candles = allb[k0:]
        tick = INSTR[fam]["tick"]
        L = self._chart_layers(fam, allb, k0, tf, tick, a, b)
        L["trades"], L["seen"] = self._chart_trades(fam, a, b, tf)
        for t in L["trades"]:
            t.pop("_acc", None)
        L["sessions"] = self._chart_sessions(a, b)
        counts = {k: len(v) for k, v in L.items()}
        # Laufende Kerze(n) aus dem Live-Kurs (TradingView schickt ihn, solange ein Trade offen ist)
        forming, live_px = [], None
        lp, lts = self.last_price(fam)
        if candles and time.time() < b + 600:
            start = candles[-1][0] + tf
            prev_c = candles[-1][4]
            for ts, px_ in self.ticks.get(fam, []):
                if ts < start:
                    continue
                bkt = ts - ts % tf
                if forming and forming[-1][0] == bkt:
                    f = forming[-1]
                    f[2], f[3], f[4] = max(f[2], px_), min(f[3], px_), px_
                else:
                    o_ = forming[-1][4] if forming else prev_c
                    forming.append([bkt, o_, max(o_, px_), min(o_, px_), px_])
            if lp is not None and lts and lts * 1000 >= start - tf:
                live_px = {"price": lp, "ts": lts * 1000}
        return {"fams": fams, "fam": fam, "day": str(d), "first": str(first) if first else None, "last": str(last) if last else None,
                "tf": tf // 60000, "candles": candles, "forming": forming, "live_px": live_px, "layers": L, "counts": counts, "note": note, "tick": tick,
                "from": a * 1000, "to": b * 1000, "live": d == last and time.time() < b + 600}

    def _chart_view_mt5(self, fam, fams, day, tf_min, login, sym, m1_all):
        """Chart mit den echten 1-Minuten-Kerzen aus MT5; Trades und Signale auf die MT5-Kurse umgerechnet."""
        first, last = trading_day(m1_all[0][0] / 1000), trading_day()
        d = dt.date.fromisoformat(day) if day else last
        if d < first:
            return None
        d = min(d, last)
        if d.weekday() >= 5:
            d -= dt.timedelta(days=d.weekday() - 4)
        span = {30: 3, 60: 5, 240: 20}.get(int(tf_min), 1)
        d0 = d
        for _ in range(span - 1):
            d0 -= dt.timedelta(days=1)
            while d0.weekday() >= 5:
                d0 -= dt.timedelta(days=1)
        a, _ = self._trading_day_bounds(d0)
        _, b = self._trading_day_bounds(d)
        tf = int(tf_min) * 60000
        ctx_a = a - 3 * 86400
        m1 = [x for x in m1_all if ctx_a * 1000 <= x[0] < b * 1000]
        allb = self._agg(m1, tf) if tf > 60000 else [list(x) for x in m1]
        now_ms = time.time() * 1000
        forming = [x for x in allb if x[0] + tf > now_ms]   # laufende Kerze
        allb = [x for x in allb if x[0] + tf <= now_ms]
        k0 = next((i for i, x in enumerate(allb) if x[0] >= a * 1000), len(allb))
        candles = allb[k0:]
        tick = INSTR[fam]["tick"]
        L = self._chart_layers(fam, allb, k0, tf, tick, a, b)
        L["trades"], L["seen"] = self._chart_trades(fam, a, b, tf)
        # Verschiebung App-Kurs → MT5-Kurs: aus gleichzeitigen Kerzen (Median), sonst aktueller Abstand
        tv = {x[0]: x[4] for x in self.db.read("SELECT t, o, h, l, c FROM bars1 WHERE fam=? AND t>=? AND t<? ORDER BY t", (fam, ctx_a * 1000, b * 1000))}
        diffs = sorted(x[4] - tv[x[0]] for x in m1 if x[0] in tv)
        shift = diffs[len(diffs) // 2] if diffs else None
        if shift is None:
            lp = self.last_price(fam)[0]
            spec = ((self.mt5_link.accounts().get(login) or {}).get("symbols") or {}).get(sym) or {}
            if lp and spec.get("bid"):
                shift = (spec["bid"] + spec["ask"]) / 2 - lp
        shift = shift or 0.0

        def mv(o, keys, k):
            for key in keys:
                if o.get(key) is not None:
                    o[key] = round(o[key] + k, 2)
        for t in L["trades"]:
            acc = t.pop("_acc", None) or {}
            k = (acc[login] - t["entry"]) if acc.get(login) else shift   # eigenes Konto: echter MT5-Einstieg
            mv(t, ("entry", "exit", "sl0", "sl", "tp"), k)
        for x in L["seen"]:
            mv(x, ("entry", "sl", "tp"), shift)
            if x.get("shadow"):
                mv(x["shadow"], ("exit",), shift)
        L["sessions"] = self._chart_sessions(a, b)
        counts = {k: len(v) for k, v in L.items()}
        spec = ((self.mt5_link.accounts().get(login) or {}).get("symbols") or {}).get(sym) or {}
        live_px = {"price": spec["bid"], "ts": (self.mt5_link.accounts().get(login) or {}).get("seen", time.time()) * 1000} \
            if spec.get("bid") and d == last else None
        note = None
        newest = m1_all[-1][0] / 1000
        if d == last and time.time() - newest > 900 and market_open(ny_time()):
            note = (f"MT5 ({self.mt5_broker_name(login)}) liefert seit {de_time(newest).strftime('%d.%m. %H:%M')} Uhr keine neuen Kerzen "
                    "– läuft MT5 und ist das Konto verbunden?")
        return {"fams": fams, "fam": fam, "day": str(d), "first": str(first), "last": str(last), "tf": tf // 60000,
                "candles": candles, "forming": forming if d == last else [], "live_px": live_px, "layers": L, "counts": counts,
                "note": note, "tick": tick, "from": a * 1000, "to": b * 1000, "live": d == last,
                "src": "mt5", "src_name": f"{self.mt5_broker_name(login)} · {sym}"}

    def chart_view_timed(self, fam=None, day=None, tf_min=5, src="tv"):
        """chart_view mit Zeitmessung: dauert es ungewöhnlich lange, steht es im Protokoll (zur Fehlersuche)."""
        t0 = time.time()
        try:
            return self.chart_view(fam, day, tf_min, src)
        finally:
            dt_ = time.time() - t0
            if dt_ > 3:
                self.db.log(f"Chart langsam: {dt_:.1f} s ({fam or 'auto'}, {day or 'heute'}, {tf_min} Min, Quelle {src})", "warn")

    def chart_live(self, fam, tf_min, src="tv"):
        """Schnelle Live-Daten für den Chart (jede Sekunde): letzter Kurs und die laufende Kerze."""
        tf = int(tf_min) * 60000
        now_ms = time.time() * 1000
        start = now_ms - now_ms % tf
        if src == "mt5":
            got = self._chart_mt5_src(fam)
            if not got:
                return {"ok": False}
            lg, sym, rows = got
            part = [r for r in rows[-(int(tf_min) + 2):] if r[0] >= start]
            spec = ((self.mt5_link.accounts().get(lg) or {}).get("symbols") or {}).get(sym) or {}
            bar = [start, part[0][1], max(r[2] for r in part), min(r[3] for r in part), part[-1][4]] if part else None
            px_ = spec.get("bid") or (bar and bar[4])
            if bar and px_:
                bar[2], bar[3], bar[4] = max(bar[2], px_), min(bar[3], px_), px_
            return {"ok": True, "price": px_, "ts": now_ms, "bar": bar}
        lp, lts = self.last_price(fam)
        return {"ok": lp is not None, "price": lp, "ts": (lts or 0) * 1000, "bar": None}

    def _chart_sessions(self, a, b):
        out = []
        day = ny_time(a).date()
        end = ny_time(b).date()
        while day <= end:
            for k, (name, s, e) in TRADING_SESSIONS.items():
                hs, ms = map(int, s.split(":"))
                he, me = map(int, e.split(":"))
                t0 = dt.datetime(day.year, day.month, day.day, hs, ms)
                t1 = dt.datetime(day.year, day.month, day.day, he, me) + (dt.timedelta(days=1) if e <= s else dt.timedelta())
                x0, x1 = self._ny_epoch(t0), self._ny_epoch(t1)
                if x1 > a and x0 < b and t0.weekday() < 5 or (k == "asia" and t0.weekday() == 6 and x1 > a and x0 < b):
                    out.append({"id": f"s-{k}-{day}", "key": k, "name": name, "t0": max(x0, a) * 1000, "t1": min(x1, b) * 1000,
                                "open_t": x0 * 1000})
            day += dt.timedelta(days=1)
        return out

    def _chart_layers(self, fam, bars, k0, tf, tick, a, b):
        """Struktur, Liquidität, Sweeps, Orderblöcke und FVGs – so wie der Bot den Markt liest."""
        n = len(bars)
        out = {"structure": [], "zigzag": [], "breaks": [], "pools": [], "sweeps": [], "ob": [], "fvg": []}
        if n < 10:
            return out
        t = [x[0] for x in bars]
        o = [x[1] for x in bars]
        h = [x[2] for x in bars]
        l = [x[3] for x in bars]
        c = [x[4] for x in bars]
        atr = dc_prepare(o, h, l, c)["atr"]
        start_ms = a * 1000
        end_t = t[-1] + tf
        K = 3 if tf <= 300000 else 2
        # 1) Swings (Pivot links/rechts K Kerzen) → HH/HL/LH/LL und Zickzack
        piv = []
        for i in range(K, n - K):
            if h[i] == max(h[i - K:i + K + 1]) and h[i] > max(h[i - K:i]):
                piv.append([i, "H", h[i]])
            if l[i] == min(l[i - K:i + K + 1]) and l[i] < min(l[i - K:i]):
                piv.append([i, "L", l[i]])
        zz = []
        for p in piv:   # aufeinanderfolgende gleiche Art → nur das Extrem behalten
            if zz and zz[-1][1] == p[1]:
                if (p[1] == "H" and p[2] >= zz[-1][2]) or (p[1] == "L" and p[2] <= zz[-1][2]):
                    zz[-1] = p
            else:
                zz.append(p)
        lastH = lastL = None
        for i, kind, price in zz:
            if kind == "H":
                lab = "HH" if lastH is None or price > lastH else "LH"
                lastH = price
            else:
                lab = "HL" if lastL is None or price > lastL else "LL"
                lastL = price
            if t[i] >= start_ms:
                out["structure"].append({"id": f"sw{t[i]}{kind}", "t": t[i], "p": price, "kind": kind, "label": lab})
        out["zigzag"] = [{"t": t[i], "p": p} for i, _, p in zz if t[i] >= start_ms - 6 * tf]
        # 2) Struktur-Brüche (BOS = mit dem Trend, MSS = Richtungswechsel) und Orderblöcke
        trend = 0
        hs = [(i, p) for i, k, p in zz if k == "H"]
        ls = [(i, p) for i, k, p in zz if k == "L"]
        used_h, used_l = set(), set()
        for j in range(n):
            ch_ = [x for x in hs if x[0] + K < j and x[0] not in used_h]
            cl_ = [x for x in ls if x[0] + K < j and x[0] not in used_l]
            if ch_:
                i, p = ch_[-1]
                if c[j] > p:
                    used_h.update(x[0] for x in ch_)
                    kind = "BOS" if trend >= 0 else "MSS"
                    trend = 1
                    if t[j] >= start_ms:
                        out["breaks"].append({"id": f"br{t[j]}u", "t0": t[i], "t": t[j], "p": p, "dir": 1, "kind": kind})
                    # Orderblock: letzte rote Kerze vor dem Anstieg
                    for q in range(j - 1, max(i - 1, j - 15), -1):
                        if c[q] < o[q]:
                            out["ob"].append(self._zone_life({"id": f"ob{t[q]}u", "t0": t[q], "top": h[q], "bot": l[q], "dir": 1,
                                                              "from_break": kind}, t, h, l, c, q + 1, end_t, tf, "ob"))
                            break
            if cl_:
                i, p = cl_[-1]
                if c[j] < p:
                    used_l.update(x[0] for x in cl_)
                    kind = "BOS" if trend <= 0 else "MSS"
                    trend = -1
                    if t[j] >= start_ms:
                        out["breaks"].append({"id": f"br{t[j]}d", "t0": t[i], "t": t[j], "p": p, "dir": -1, "kind": kind})
                    for q in range(j - 1, max(i - 1, j - 15), -1):
                        if c[q] > o[q]:
                            out["ob"].append(self._zone_life({"id": f"ob{t[q]}d", "t0": t[q], "top": h[q], "bot": l[q], "dir": -1,
                                                              "from_break": kind}, t, h, l, c, q + 1, end_t, tf, "ob"))
                            break
        out["ob"] = [z for z in out["ob"] if z["t1"] >= start_ms]
        # 3) FVGs (3-Kerzen-Lücken ab ¼ der normalen Kerzen-Spanne)
        for i in range(2, n):
            if not atr[i]:
                continue
            if l[i] > h[i - 2] and l[i] - h[i - 2] >= 0.25 * atr[i]:
                out["fvg"].append(self._zone_life({"id": f"fvg{t[i - 1]}u", "t0": t[i - 1], "top": l[i], "bot": h[i - 2], "dir": 1},
                                                  t, h, l, c, i + 1, end_t, tf, "fvg"))
            elif h[i] < l[i - 2] and l[i - 2] - h[i] >= 0.25 * atr[i]:
                out["fvg"].append(self._zone_life({"id": f"fvg{t[i - 1]}d", "t0": t[i - 1], "top": l[i - 2], "bot": h[i], "dir": -1},
                                                  t, h, l, c, i + 1, end_t, tf, "fvg"))
        out["fvg"] = [z for z in out["fvg"] if z["t1"] >= start_ms][-150:]
        # 4) Liquidität: Vortag, Asien, London, Mitternachts-Eröffnung, gleiche Hochs/Tiefs
        def rng(t0, t1):
            idx = [i for i in range(n) if t0 <= t[i] < t1]
            return (max(h[i] for i in idx), min(l[i] for i in idx)) if idx else (None, None)
        day = ny_time(b).date()
        days = sorted({ny_time(x / 1000).date() + dt.timedelta(days=1 if ny_time(x / 1000).hour >= 18 else 0) for x in t if x >= start_ms})
        for dd in days:
            da, db_ = self._trading_day_bounds(dd)
            prev = dd - dt.timedelta(days=1)
            while prev.weekday() >= 5:
                prev -= dt.timedelta(days=1)
            pa, pb = self._trading_day_bounds(prev)
            lv = []
            ph, pl = rng(pa * 1000, pb * 1000)
            lv += [("PDH", ph, 1), ("PDL", pl, -1)]
            pd_ = dd - dt.timedelta(days=1)
            ah, al = rng(self._ny_epoch(dt.datetime(pd_.year, pd_.month, pd_.day, 20)) * 1000, self._ny_epoch(dt.datetime(dd.year, dd.month, dd.day, 0)) * 1000)
            lv += [("Asien-Hoch", ah, 1), ("Asien-Tief", al, -1)]
            lh, ll = rng(self._ny_epoch(dt.datetime(dd.year, dd.month, dd.day, 2)) * 1000, self._ny_epoch(dt.datetime(dd.year, dd.month, dd.day, 5)) * 1000)
            lv += [("London-Hoch", lh, 1), ("London-Tief", ll, -1)]
            for name, price, side in lv:
                if price is None:
                    continue
                if name.startswith("Asien"):
                    t0 = self._ny_epoch(dt.datetime(dd.year, dd.month, dd.day, 0)) * 1000
                elif name.startswith("London"):
                    t0 = self._ny_epoch(dt.datetime(dd.year, dd.month, dd.day, 5)) * 1000
                else:
                    t0 = da * 1000
                if t0 >= db_ * 1000:
                    continue
                out["pools"].append(self._pool_life({"id": f"pl{name}{dd}", "name": name, "p": price, "side": side, "t0": t0,
                                                     "kind": "BSL" if side > 0 else "SSL"}, t, h, l, c, o, db_ * 1000, out["sweeps"]))
            mo = self._ny_epoch(dt.datetime(dd.year, dd.month, dd.day, 0)) * 1000
            k = next((i for i in range(n) if t[i] >= mo), None)
            if k is not None and t[k] < db_ * 1000:
                out["pools"].append({"id": f"mo{dd}", "name": "Mitternachts-Eröffnung", "p": o[k], "side": 0, "t0": t[k],
                                     "t1": min(db_ * 1000, end_t), "kind": "Eröffnung", "swept": None})
        # gleiche Hochs/Tiefs (EQH/EQL): zwei Swings innerhalb von 0,1 × Kerzen-Spanne
        for kind, lst, side in (("EQH", hs, 1), ("EQL", ls, -1)):
            for (i1, p1), (i2, p2) in zip(lst, lst[1:]):
                if t[i2] < start_ms or not atr[i2]:
                    continue
                if abs(p1 - p2) <= max(2 * tick, 0.1 * atr[i2]):
                    p = max(p1, p2) if side > 0 else min(p1, p2)
                    out["pools"].append(self._pool_life({"id": f"eq{t[i2]}{kind}", "name": kind, "p": p, "side": side, "t0": t[i1],
                                                         "kind": kind}, t, h, l, c, o, end_t, out["sweeps"], start=i2 + 1))
        return out

    @staticmethod
    def _zone_life(z, t, h, l, c, start, end_t, tf, kind):
        """Wie lange eine Zone gilt: berührt (mitigiert), durchbrochen (ungültig / bei FVG: invertiert) oder noch offen."""
        z["t1"], z["state"], z["touched"] = end_t, "offen", None
        for j in range(start, len(t)):
            if z["dir"] > 0:
                if z["touched"] is None and l[j] <= z["top"]:
                    z["touched"] = t[j]
                if c[j] < z["bot"]:
                    z["t1"], z["state"] = t[j] + tf, ("invertiert" if kind == "fvg" else "ungültig")
                    break
            else:
                if z["touched"] is None and h[j] >= z["bot"]:
                    z["touched"] = t[j]
                if c[j] > z["top"]:
                    z["t1"], z["state"] = t[j] + tf, ("invertiert" if kind == "fvg" else "ungültig")
                    break
            if kind == "fvg" and z["touched"] is not None and ((z["dir"] > 0 and l[j] <= z["bot"]) or (z["dir"] < 0 and h[j] >= z["top"])):
                z["t1"], z["state"] = t[j] + tf, "gefüllt"
                break
            if t[j] - z["t0"] > 2 * 86400000:
                z["t1"], z["state"] = t[j], "abgelaufen"
                break
        if z["state"] == "offen" and z["touched"]:
            z["state"] = "berührt"
        return z

    @staticmethod
    def _pool_life(pl, t, h, l, c, o, end, sweeps, start=0):
        """Liquiditäts-Level bis zum Sweep (Docht drüber, Schluss zurück) oder Durchbruch."""
        pl["t1"], pl["swept"] = end, None
        for j in range(start, len(t)):
            if t[j] < pl["t0"]:
                continue
            if t[j] >= end:
                break
            if pl["side"] > 0 and h[j] > pl["p"]:
                pl["t1"] = t[j]
                if c[j] < pl["p"]:
                    pl["swept"] = t[j]
                    sweeps.append({"id": f"sw{t[j]}{pl['id']}", "t": t[j], "p": h[j], "level": pl["p"], "name": pl["name"], "dir": -1})
                else:
                    pl["broken"] = t[j]
                break
            if pl["side"] < 0 and l[j] < pl["p"]:
                pl["t1"] = t[j]
                if c[j] > pl["p"]:
                    pl["swept"] = t[j]
                    sweeps.append({"id": f"sw{t[j]}{pl['id']}", "t": t[j], "p": l[j], "level": pl["p"], "name": pl["name"], "dir": 1})
                else:
                    pl["broken"] = t[j]
                break
        return pl

    def _chart_trades(self, fam, a, b, tf):
        trades, seen = [], []
        for p in self.db.rows("SELECT * FROM positions WHERE (opened < ? AND (closed IS NULL OR closed >= ?))", (b, a)):
            if family(p["root"]) != fam or p["broker"] not in (self.broker.name, "eigen") or not p.get("entry"):
                continue
            if p["broker"] == "eigen" and (not p["opened"] or p["opened"] == p["closed"]):
                continue
            t0 = p["opened"] * 1000
            if p.get("bar_time") and abs(p["bar_time"] / 1000 - p["opened"]) < 86400:
                t0 = p["bar_time"] + (self.chart_tf.get(fam) or 300000)
            t1 = (p["closed"] or time.time()) * 1000
            r_ = self._r_of(p) if p["status"] == "geschlossen" else None
            trades.append({"id": p["id"], "signal_id": p.get("signal_id"), "t0": t0, "t1": t1, "side": p["side"], "setup": p["setup"], "qty": p["qty"], "root": p["root"],
                           "entry": p["entry"], "exit": p["exit"], "sl0": p.get("initial_sl") or p["sl"], "sl": p["sl"], "tp": p["tp"],
                           "pnl": self._acc_pnl(self.db._decode_pos(dict(p)), self._view()) if p["status"] == "geschlossen" else p["pnl"],
                           "r": round(r_, 2) if r_ is not None else None, "reason": p["close_reason"],
                           "status": p["status"], "broker": p["broker"], "test": bool(p["is_test"]), "mgmt": p.get("mgmt"),
                           "_acc": {lg: a.get("entry") for lg, a in ((self.db._decode_pos(dict(p)).get("broker_ref") or {}).get("accounts") or {}).items()}
                           if p["broker"] == "mt5" else {},
                           "ghost": {"how": p.get("ghost_how"), "r": p.get("ghost_r"), "status": p.get("ghost_status")} if p.get("ghost_status") else None})
        sh = {x["signal_id"]: x for x in self.db.rows("SELECT signal_id, status, r, exit, closed FROM shadow WHERE opened>=? AND opened<?", (a - 3600, b))}
        for s in self.db.rows("SELECT * FROM signals WHERE ts>=? AND ts<? ORDER BY ts", (a, b)):
            if family(s["root"] or fam) != fam or s["status"] == "ausgeführt":
                continue
            x = sh.get(s["id"])
            seen.append({"id": s["id"], "t": (s.get("bar_time") + (self.chart_tf.get(fam) or 300000)) if s.get("bar_time") and abs(s["bar_time"] / 1000 - s["ts"]) < 86400 else s["ts"] * 1000,
                         "side": s["side"], "setup": s["setup"], "entry": s["entry"], "sl": s["sl"], "tp": s["tp"], "status": s["status"],
                         "reason": s["reason"], "test": bool(s["is_test"]),
                         "shadow": {"status": x["status"], "r": x["r"], "exit": x["exit"], "t1": x["closed"] * 1000 if x["closed"] else None} if x else None})
        return trades, seen

    # ───────── Strategie-Finder: neue Einstiege selbst suchen ─────────
    def _disc_path(self):
        return os.path.join(self.data_dir, "strategien.json")

    def _disc_load(self):
        if self.disc is None:
            try:
                with open(self._disc_path(), encoding="utf-8") as f:
                    self.disc = json.load(f)
            except (OSError, ValueError):
                self.disc = {"items": {}, "last_run": None, "tested": 0, "data": {}}
        return self.disc

    def _disc_save(self):
        tmp = self._disc_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.disc, f, ensure_ascii=False)
        os.replace(tmp, self._disc_path())

    def _disc_series(self, fam, tf_min, since_ms=0, limit=None):
        """Kerzen einer Zeiteinheit: aus den 1-Minuten-Kerzen gebaut, ergänzt um die Chart-Kerzen."""
        tf_ms = tf_min * 60000
        if limit:
            rows = self.db.read("SELECT t, o, h, l, c FROM bars1 WHERE fam=? AND t>=? ORDER BY t DESC LIMIT ?",
                                (fam, since_ms, limit * tf_min + tf_min))[::-1]
        else:
            rows = self.db.read("SELECT t, o, h, l, c FROM bars1 WHERE fam=? AND t>=? ORDER BY t", (fam, since_ms))
        if tf_min == 1:
            bars = rows
        else:
            # nur vollständige Blöcke (sonst ist die letzte Kerze noch nicht fertig)
            agg = {}
            for t_, o_, h_, l_, c_ in rows:
                b = t_ - t_ % tf_ms
                x = agg.get(b)
                if x is None:
                    agg[b] = [b, o_, h_, l_, c_, 1, t_]
                else:
                    x[2], x[3], x[4], x[5], x[6] = max(x[2], h_), min(x[3], l_), c_, x[5] + 1, t_
            merged = {b: x[:5] for b, x in agg.items() if x[6] >= b + tf_ms - 60000}
            if not limit:
                chart = self.db.read("SELECT t, o, h, l, c FROM bars WHERE fam=? AND t>=? ORDER BY t", (fam, since_ms))
                if chart and (self._tf_of([[x[0]] for x in chart[:200]]) or 0) == tf_ms:
                    for x in chart:
                        merged.setdefault(x[0], list(x))
            bars = [merged[k] for k in sorted(merged)]
            if limit:
                bars = bars[-limit:]
        return [list(col) for col in zip(*bars)] if bars else [[], [], [], [], []]

    @staticmethod
    def _disc_entry_fn(t, tf_ms, chart_ms):
        """Live kommen Kerzen erst zum Schluss der Chart-Kerze an: Einstieg erst dann (wie im echten Betrieb)."""
        if tf_ms >= chart_ms:
            return lambda i: i
        nxt = [None] * len(t)
        for i in range(len(t) - 1, -1, -1):
            if (t[i] + tf_ms) % chart_ms == 0:
                nxt[i] = i
            elif i + 1 < len(t) and nxt[i + 1] is not None and t[nxt[i + 1]] - t[i] < chart_ms:
                nxt[i] = nxt[i + 1]
        return lambda i: nxt[i]

    def _disc_ctx(self, fam, tf_min, series):
        t, o, h, l, c = series
        chart_ms = self.chart_tf.get(fam) or 300000
        sess_cache = {}

        def sess_of(ts):
            k = ts // 60000
            if k not in sess_cache:
                sess_cache[k] = session_of(ny_time(ts / 1000))
            return sess_cache[k]
        P = dc_prepare(o, h, l, c, t, lambda ms: ny_time(ms / 1000))
        return {"P": P, "F": cf_compute(o, h, l, c, P, tf_min), "B": bias_compute(o, h, l, c, P)[0] if self.cfg["bias"]["mode"] == "streng" else None, "entry": self._disc_entry_fn(t, tf_min * 60000, chart_ms), "sess_of": sess_of,
                "cost": lambda entry, risk: self._cost_r(fam, entry, risk), "min_stop": float(self.cfg["safe_stop"][fam]["min"]),
                "tick": INSTR[fam]["tick"], "hold": 60 if tf_min == 1 else 36}

    def _disc_trades(self, it, series, ctx):
        t, o, h, l, c = series
        sigs = dc_detect(it["det"], it["n"], it["k"], o, h, l, c, ctx["P"], ctx["tick"])
        tr = dc_simulate(sigs, o, h, l, c, t, it["tf"] * 60000, ctx["entry"], ctx["cost"], ctx["min_stop"], ctx["hold"],
                         F=ctx["F"], own=CF_BIT.get(DC_OWN.get(it["det"]), 0))
        if ctx.get("B"):
            tr = [x for x in tr if ctx["B"][x["e"]] * x["d"] >= 0]
        return dc_evaluate(tr, ctx["sess_of"], DC_TPS.index(it["tp"]), it["d"], it["sess"],
                           need=cf_mask(it.get("req") or ()), hm=ctx["P"].get("hm"))

    def disc_run(self):
        """Durchsucht alle gespeicherten Kerzen nach neuen Strategien (läuft im Hintergrund, 1–3 Minuten)."""
        if self.disc_state.get("busy"):
            return
        self.disc_state.update(busy=True, step="Lade Kursdaten", done=0, total=0, error="")
        try:
            D = self._disc_load()
            items = D.setdefault("items", {})
            found, tested, data = [], 0, {}
            cfc = self.cfg["confluence"]
            min_conf, use = (int(cfc["min"]) if cfc["enabled"] else 1), cfc.get("use") or {}
            fams = self.db.bar_fams() or [r["fam"] for r in self.db.rows("SELECT DISTINCT fam FROM bars1")]
            plan = [(fam, tf) for fam in fams for tf in (1, 5)]
            combos = sum(len(v["N"]) * len(v["K"]) for v in DC_DETECTORS.values())
            self.disc_state["total"] = len(plan) * combos
            since = (time.time() - 400 * 86400) * 1000   # gut 1 Jahr: genug Trades, aber Rechenzeit und Speicher im Rahmen
            for fam, tf in plan:
                series = self._disc_series(fam, tf, since_ms=since)
                t = series[0]
                days = len({str(ny_date(x / 1000)) for x in t[::max(1, 60 // tf)]})
                data[f"{fam} {tf}m"] = {"bars": len(t), "days": days,
                                         "from": t[0] if t else None, "to": t[-1] if t else None}
                need = 3000 if tf == 1 else 1500
                if len(t) < need:
                    self.disc_state["done"] += combos
                    continue
                ctx = self._disc_ctx(fam, tf, series)
                _, o, h, l, c = series
                hm = ctx["P"].get("hm")
                for det, spec in DC_DETECTORS.items():
                    own = CF_BIT.get(DC_OWN.get(det), 0)
                    reqs = [(r, cf_mask(r)) for r in cf_reqs(det, min_conf) if all(use.get(x, True) for x in r)] if min_conf > 1 else [((), 0)]
                    for n in spec["N"]:
                        for k in spec["K"]:
                            self.disc_state.update(step=f"{fam} {tf} Min · {spec['name']}", done=self.disc_state["done"] + 1)
                            sigs = dc_detect(det, n, k, o, h, l, c, ctx["P"], ctx["tick"])
                            trs = dc_simulate(sigs, o, h, l, c, t, tf * 60000, ctx["entry"], ctx["cost"], ctx["min_stop"], ctx["hold"],
                                              F=ctx["F"], own=own)
                            if ctx.get("B"):
                                trs = [x for x in trs if ctx["B"][x["e"]] * x["d"] >= 0]
                            if len(trs) < 40:
                                continue
                            for d in (1, -1):
                                for sess in DC_SESSIONS:
                                    if sess == "alle":
                                        base = [tr for tr in trs if tr["d"] == d]
                                    elif sess == "sb":
                                        base = [tr for tr in trs if tr["d"] == d and dc_in_sb(hm[tr["e"]])] if hm else []
                                    else:
                                        base = [tr for tr in trs if tr["d"] == d and ctx["sess_of"](tr["t"]) == sess]
                                    if len(base) < 40:
                                        continue
                                    for req, need in reqs:
                                        sub = base if not need else [tr for tr in base if tr["m"] & need == need]
                                        if len(sub) < 40:
                                            continue
                                        for x, tp in enumerate(DC_TPS):
                                            ev = dc_evaluate(sub, None, x, d, "alle")
                                            if len(ev) < 40:
                                                continue
                                            tested += 1
                                            rs = [r for _, r in ev]
                                            st = dc_stats(rs)
                                            if st["n"] < 50 or st["avg"] < 0.08 or st["t"] < 2.5:
                                                continue
                                            k6 = int(len(rs) * 0.6)
                                            s1, s2 = dc_stats(rs[:k6]), dc_stats(rs[k6:])
                                            if s1["avg"] > 0 and s2["avg"] > 0.03 and s2["n"] >= 20:
                                                weeks = max(1.0, (ev[-1][0] - ev[0][0]) / 86400000 / 7)
                                                cum, curve = 0.0, []
                                                step = max(1, len(rs) // 60)
                                                for idx, r in enumerate(rs):
                                                    cum += r
                                                    if idx % step == 0 or idx == len(rs) - 1:
                                                        curve.append(round(cum, 2))
                                                found.append({
                                                    "id": f"{fam}-{det}-{tf}-{n}-{k}-{d}-{sess}-{tp}-{'+'.join(req)}", "fam": fam, "det": det, "tf": tf,
                                                    "n": n, "k": k, "d": d, "sess": sess, "tp": tp, "req": list(req), "confs": 1 + len(req),
                                                    "model": dc_model(det, req, sess), "origin": DC_ORIGIN.get(det, ""),
                                                    "name": dc_name_of(det, tf, d, sess, req, fam),
                                                    "desc": dc_describe(det, n, k, tf, d, tp, req, sess),
                                                    "stats": {"n": st["n"], "avg": round(st["avg"], 3), "wr": round(st["wr"], 1),
                                                              "pf": round(st["pf"], 2) if st["pf"] else None, "t": round(st["t"], 2),
                                                              "avg1": round(s1["avg"], 3), "avg2": round(s2["avg"], 3), "n2": s2["n"],
                                                              "per_week": round(st["n"] / weeks, 1)},
                                                    "curve": curve})
            # beste je Modell/Zeiteinheit/Richtung/Session/Bestätigungen, höchstens 4 je Auslöser, insgesamt 30
            found.sort(key=lambda x: -x["stats"]["t"])
            # Zufallstreffer aussieben: Ein echtes Muster darf nicht an einer einzigen Einstellung hängen.
            # Es muss mit mindestens zwei verschiedenen Einstellungen (Parameter oder Ziel) bestehen.
            sib = {}
            for f in found:
                sib.setdefault((f["fam"], f["det"], f["tf"], f["d"], f["sess"], tuple(f["req"])), set()).add((f["n"], f["k"], f["tp"]))
            found = [f for f in found if len(sib[(f["fam"], f["det"], f["tf"], f["d"], f["sess"], tuple(f["req"]))]) >= 2]
            seen, per_det, top = set(), {}, []
            taken = {v["name"] for v in items.values() if v["status"] != "gefunden"}
            for f in found:
                key = (f["fam"], f["det"], f["tf"], f["d"], f["sess"], tuple(f["req"]))
                same_tr = (f["fam"], f["det"], f["tf"], f["d"], f["stats"]["n"], f["stats"]["avg"])   # z. B. ORB „ganztags“ = „NY-Vorm.“
                near = (f["fam"], f["det"], f["tf"], f["d"], f["sess"])   # dasselbe Modell nicht in fünf fast gleichen Fassungen
                if key in seen or same_tr in seen or f["name"] in seen or per_det.get(f["det"], 0) >= 4 or per_det.get(near, 0) >= 2:
                    continue
                if f["name"] in taken and f["id"] not in items:
                    continue
                seen.update((key, same_tr, f["name"]))
                per_det[f["det"]] = per_det.get(f["det"], 0) + 1
                per_det[near] = per_det.get(near, 0) + 1
                top.append(f)
                if len(top) >= 30:
                    break
            now = time.time()
            # Mitlernen: Gibt es für eine laufende Strategie inzwischen eine klar bessere Einstellung desselben Musters?
            for it in list(items.values()):
                if it["status"] not in ("aktiv", "probe") or it.get("succ"):
                    continue
                same = [f for f in found if (f["fam"], f["det"], f["tf"], f["d"], f["sess"], f["req"]) ==
                        (it["fam"], it["det"], it["tf"], it["d"], it["sess"], list(it.get("req") or []))
                        and f["id"] != it["id"] and f["id"] not in items]
                if not same:
                    continue
                b = max(same, key=lambda f: f["stats"]["t"])
                if b["stats"]["t"] >= it["stats"]["t"] + 0.5 and b["stats"]["avg"] >= it["stats"]["avg"] + 0.08:
                    ver = it.get("ver", 1) + 1
                    items[b["id"]] = dict(b, name=f"{it['name'][:35]} v{ver}", ver=ver, parent=it["id"], status="probe",
                                          found_at=now, promoted_at=now, auto=True)
                    it["succ"] = b["id"]
                    self.db.log(f"Lernmodul (automatisch): Strategie-Finder – verbesserte Einstellung für {it['name']} gefunden, startet als "
                                f"„{items[b['id']]['name']}“ den Probelauf (Ø {_fmt(b['stats']['avg'], '+.2f')} statt {_fmt(it['stats']['avg'], '+.2f')} R)")
            for f in top:
                old = items.get(f["id"])
                if old and old["status"] != "gefunden":
                    old.update(stats=f["stats"], curve=f["curve"], desc=f["desc"])
                else:
                    items[f["id"]] = dict(f, status="gefunden", found_at=(old or {}).get("found_at") or now)
            fresh = {f["id"] for f in top}
            for iid in [i for i, v in items.items() if v["status"] == "gefunden" and i not in fresh]:
                del items[iid]   # nicht mehr unter den besten: aus der Liste nehmen
            self.disc_state["step"] = "Probelauf auswerten"
            self._disc_forward(items)
            D.update(last_run=now, tested=tested, data=data, combos=len(plan) * combos)
            if self.cfg["learning"].get("auto_adopt", True):
                with self.lock:
                    self._disc_auto(items)
            self._disc_save()
            self.db.log(f"Strategie-Finder: {tested:,} Varianten geprüft".replace(",", ".") + f" (jede mit mindestens {min_conf} Bestätigungen), {len(top)} vielversprechend")
        except Exception as e:  # noqa: BLE001
            self.disc_state["error"] = str(e)
            self.db.log(f"Strategie-Finder fehlgeschlagen: {e}", "warn")
        finally:
            self.disc_state.update(busy=False, step="")

    def _disc_forward(self, items):
        """Probelauf: Ergebnis nur auf Kerzen NACH dem Fund – der ehrliche Test gegen Zufallstreffer."""
        cache = {}
        for it in items.values():
            if it["status"] not in ("probe", "aktiv", "bereit"):
                continue
            key = (it["fam"], it["tf"])
            if key not in cache:
                ser = self._disc_series(it["fam"], it["tf"])
                cache[key] = (ser, self._disc_ctx(it["fam"], it["tf"], ser))
            ser, ctx = cache[key]
            ev = [r for ts, r in self._disc_trades(it, ser, ctx) if ts >= (it.get("promoted_at") or it["found_at"]) * 1000]
            st = dc_stats(ev)
            it["fwd"] = {"n": len(ev), "avg": round(st["avg"], 3) if st else None, "wr": round(st["wr"], 1) if st else None,
                         "t": round(st["t"], 2) if st else None, "sum": round(sum(ev), 2)}

    def _disc_auto(self, items):
        probe = [i for i in items.values() if i["status"] == "probe"]
        for it in sorted((i for i in items.values() if i["status"] == "gefunden" and i["stats"]["t"] >= 3.0),
                         key=lambda i: -i["stats"]["t"]):
            if len(probe) >= 6:
                break
            it.update(status="probe", promoted_at=time.time(), auto=True)
            probe.append(it)
            self.db.log(f"Lernmodul (automatisch): Strategie-Finder – {it['name']} startet den Probelauf")
        for it in items.values():
            f = it.get("fwd") or {}
            if it["status"] in ("probe", "aktiv", "bereit") and f.get("n", 0) >= 20 and (f.get("avg") or 0) <= 0:
                was = it["status"]
                it.update(status="verworfen", dropped_at=time.time())
                if was == "aktiv":
                    self.cfg["setup_rules"][it["name"]] = "aus"
                    self._write_cfg(self.cfg)
                self.db.log(f"Lernmodul (automatisch): Strategie-Finder – {it['name']} verworfen "
                            f"(Probelauf {f['n']} Trades, Ø {_fmt(f['avg'] or 0, '+.2f')} R)")
            elif it["status"] == "probe" and f.get("n", 0) >= 25 and f["avg"] >= 0.1 and (f.get("t") or 0) >= 1.5:
                if self.broker.name == "paper":
                    self._disc_activate(it)
                    self.db.log(f"Lernmodul (automatisch): Strategie-Finder – {it['name']} handelt ab jetzt mit "
                                f"(Probelauf {f['n']} Trades, Ø {_fmt(f['avg'], '+.2f')} R)")
                else:
                    it["status"] = "bereit"
                    self.db.log(f"Strategie-Finder: {it['name']} hat den Probelauf bestanden – Freigabe für den Echtgeld-Broker im Lernmodul")

    def _disc_activate(self, it):
        it.update(status="aktiv", activated_at=time.time())
        self.cfg["setup_rules"][it["name"]] = "auto"
        par = (self.disc or {}).get("items", {}).get(it.get("parent") or "")
        if par and par["status"] in ("aktiv", "probe", "bereit"):   # die verbesserte Version löst die alte ab
            if par["status"] == "aktiv":
                self.cfg["setup_rules"][par["name"]] = "aus"
            par.update(status="verworfen", dropped_at=time.time(), replaced_by=it["id"])
            self.db.log(f"Strategie-Finder: {it['name']} löst {par['name']} ab")
        self._write_cfg(self.cfg)

    def disc_action(self, iid, action):
        with self.lock:
            D = self._disc_load()
            it = D["items"].get(iid)
            if not it:
                raise ValueError("Strategie nicht gefunden")
            if action == "probe":
                it.update(status="probe", promoted_at=time.time(), auto=False, fwd=None)
            elif action == "activate":
                self._disc_activate(it)
            elif action == "deactivate":
                it["status"] = "probe"
                self.cfg["setup_rules"][it["name"]] = "aus"
                self._write_cfg(self.cfg)
            elif action == "discard":
                if it["status"] == "aktiv":
                    self.cfg["setup_rules"][it["name"]] = "aus"
                    self._write_cfg(self.cfg)
                it.update(status="verworfen", dropped_at=time.time())
            else:
                raise ValueError("Unbekannte Aktion")
            self._disc_save()
            return {"ok": True}

    def disc_view(self):
        D = self._disc_load()
        bundle = getattr(self, "last_bundle", 1)
        return {"items": list(D.get("items", {}).values()), "last_run": D.get("last_run"), "tested": D.get("tested", 0),
                "data": D.get("data", {}), "state": dict(self.disc_state), "detectors": {k: v["name"] for k, v in DC_DETECTORS.items()},
                "origins": DC_ORIGIN, "factors": {k: v["short"] for k, v in CF_FACTORS.items()}, "min_conf": self.cfg["confluence"]["min"],
                "bundle": bundle, "chart_tf": {k: v / 60000 for k, v in self.chart_tf.items()}, "broker": self.broker.name}

    def disc_async(self):
        if not self.disc_state.get("busy"):
            threading.Thread(target=self.disc_run, daemon=True).start()

    def _disc_live(self, fam):
        """Aktive gefundene Strategien: Signal prüfen, sobald frische Kerzen da sind, und wie ein TradingView-Signal behandeln."""
        D = self.disc
        if not D:
            return
        act = [i for i in D.get("items", {}).values() if i["status"] == "aktiv" and i["fam"] == fam]
        if not act:
            return
        now_ms = time.time() * 1000
        chart_ms = self.chart_tf.get(fam) or 300000
        for tf in sorted({i["tf"] for i in act}):
            ser = self._disc_series(fam, tf, since_ms=now_ms - 6 * 86400000, limit=4000 if tf == 1 else 1200)
            t, o, h, l, c = ser
            if len(t) < 100 or t[-1] + tf * 60000 < now_ms - 150000:
                continue   # keine frischen Kerzen (z. B. gebündelt): lieber kein Signal als ein veraltetes
            ctx = self._disc_ctx(fam, tf, ser)
            last = len(t) - 1
            for it in (i for i in act if i["tf"] == tf):
                for i, d, stop in dc_detect(it["det"], it["n"], it["k"], o, h, l, c, ctx["P"], ctx["tick"], start=max(0, last - 120)):
                    if d != it["d"] or ctx["entry"](i) != last:
                        continue
                    if it["sess"] == "sb":
                        if not dc_in_sb(ctx["P"]["hm"][last]):
                            continue
                    elif it["sess"] != "alle" and ctx["sess_of"](t[last]) != it["sess"]:
                        continue
                    own_k = DC_OWN.get(it["det"])
                    mask = (ctx["F"][0] if d > 0 else ctx["F"][1])[i] | CF_BIT.get(own_k, 0)
                    need = cf_mask(it.get("req") or ())
                    if mask & need != need:
                        continue   # Pflicht-Bestätigungen fehlen
                    key = (it["id"], t[i])
                    if key in self._disc_sent:
                        continue
                    self._disc_sent.add(key)
                    entry = c[last]
                    risk = (entry - stop) * d
                    if risk < ctx["min_stop"]:
                        continue
                    self.db.log(f"Strategie-Finder: Signal {it['name']}")
                    self._on_entry({"action": "buy" if d > 0 else "sell", "ticker": fam, "price": entry, "stopLoss": stop,
                                    "takeProfit": entry + d * it["tp"] * risk, "setup": it["name"],
                                    "time": t[last] + tf * 60000 - chart_ms,
                                    "_confs": {"keys": [k_ for k_ in cf_keys(mask) if k_ == own_k or k_ in (it.get("req") or ()) or self.cfg["confluence"]["use"].get(k_, True)],
                                               "trigger": None if own_k else DC_DETECTORS[it["det"]]["short"], "ok": True}})

    def import_ohlc(self, fam, text):
        """Kursdaten einlesen: TradingView-Export, Databento-CSV oder NinjaTrader-Export, 1- oder 5-Minuten-Kerzen."""
        import csv
        import io
        if fam not in ("NQ", "ES"):
            raise ValueError("Bitte NQ oder ES wählen")
        sample = text[:5000]
        delim = ";" if sample.count(";") > sample.count(",") else "\t" if sample.count("\t") > sample.count(",") else ","
        def reader():   # Zeile für Zeile, damit große Dateien wenig Speicher brauchen
            return csv.reader(io.StringIO(text), delimiter=delim)
        first = next(reader(), None)
        if not first:
            raise ValueError("Datei ist leer")
        head = [x.strip().lower() for x in first]
        out = []

        def fnum(v):
            v = v.strip()
            if delim == ";" and "," in v:
                v = v.replace(".", "").replace(",", ".")
            f = float(v)
            return f / 1e9 if f > 1e7 else f   # Databento ohne „pretty prices“: Festkomma ×1e9

        def berlin_to_utc(x):
            # NinjaTrader exportiert in PC-Zeit (hier Deutschland): MEZ/MESZ ohne Zeitzonen-Datenbank umrechnen
            y = x.year
            last_sun = lambda m: max(dt.date(y, m, d) for d in range(25, 32) if dt.date(y, m, d).weekday() == 6)  # noqa: E731
            dst = dt.datetime.combine(last_sun(3), dt.time(2)) <= x < dt.datetime.combine(last_sun(10), dt.time(3))
            return x - dt.timedelta(hours=2 if dst else 1)

        def parse_ts(ts):
            ts = ts.strip()
            if ts[:1].isdigit() and ts.replace(".", "", 1).isdigit():
                v = float(ts)
                return v / 1e6 if v > 1e17 else v if v > 1e11 else v * 1000   # Nanosekunden / ms / s
            if len(ts) >= 19 and ts[10] in "T " and ts.endswith("Z"):   # schneller Weg für Databento/UTC
                return dt.datetime(int(ts[0:4]), int(ts[5:7]), int(ts[8:10]), int(ts[11:13]), int(ts[14:16]), int(ts[17:19]),
                                   tzinfo=dt.timezone.utc).timestamp() * 1000
            x = dt.datetime.fromisoformat(re.sub(r"\.\d+", "", ts.replace("Z", "+00:00")).replace(" ", "T", 1))
            if x.tzinfo is None:
                x = x.replace(tzinfo=dt.timezone.utc)
            return x.timestamp() * 1000

        tcol = next((head.index(x) for x in ("ts_event", "time", "datetime", "date", "timestamp") if x in head), None)
        if tcol is not None and all(x in head for x in ("open", "high", "low", "close")):
            io_, ih, il, ic = (head.index(x) for x in ("open", "high", "low", "close"))
            sym = head.index("symbol") if "symbol" in head else None
            main = None
            if sym is not None:
                # 1. Durchgang: je Tag den Kontrakt mit den meisten Kerzen bestimmen (Spreads auslassen)
                cnt = {}
                it_ = reader()
                next(it_, None)
                for r in it_:
                    if len(r) <= sym or "-" in r[sym]:
                        continue
                    k = (r[tcol][:10], r[sym])
                    cnt[k] = cnt.get(k, 0) + 1
                main = {}
                for (d_, sname), n_ in cnt.items():
                    if n_ > main.get(d_, ("", 0))[1]:
                        main[d_] = (sname, n_)
                main = {d_: v[0] for d_, v in main.items()}
            it_ = reader()
            next(it_, None)
            for r in it_:
                try:
                    if main is not None and main.get(r[tcol][:10]) != r[sym]:
                        continue
                    out.append([parse_ts(r[tcol]), fnum(r[io_]), fnum(r[ih]), fnum(r[il]), fnum(r[ic])])
                except (ValueError, IndexError):
                    continue
        else:
            # NinjaTrader-Export ohne Kopfzeile: yyyyMMdd HHmmss;open;high;low;close;volume (Zeit = Ende der Kerze)
            for r in reader():
                try:
                    x = dt.datetime.strptime(r[0].strip(), "%Y%m%d %H%M%S")
                    utc = berlin_to_utc(x)
                    ms = utc.replace(tzinfo=dt.timezone.utc).timestamp() * 1000
                    out.append([ms, fnum(r[1]), fnum(r[2]), fnum(r[3]), fnum(r[4])])
                except (ValueError, IndexError):
                    continue
            if not out:
                raise ValueError("Format nicht erkannt. Unterstützt: TradingView-Export, Databento-CSV (OHLCV-1m) und NinjaTrader-Export.")
            tf_ = self._tf_of(sorted(out)) or 60000
            out = [[r[0] - tf_] + r[1:] for r in out]   # NinjaTrader stempelt das Kerzen-Ende
        out.sort()
        if len(out) < 50:
            raise ValueError("Keine Kerzen erkannt")
        tf = self._tf_of(out)
        if tf == 60000:
            for i in range(0, len(out), 2000):
                self.db.add_bars1(fam, out[i:i + 2000])
            kind = "1-Minuten-Kerzen"
        elif tf == 300000:
            for x in out:
                self.db.add_bar(fam, *x)
            kind = "5-Minuten-Kerzen"
        else:
            raise ValueError(f"Die Datei hat {round((tf or 0) / 60000)}-Minuten-Kerzen. Bitte den Chart auf 1 oder 5 Minuten stellen und neu exportieren.")
        days = len({str(ny_date(x[0] / 1000)) for x in out})
        self.db.log(f"Kursdaten importiert: {len(out):,} {kind} ({days} Handelstage) für {fam}".replace(",", "."))
        return {"ok": True, "bars": len(out), "kind": kind, "days": days,
                "from": out[0][0], "to": out[-1][0]}

    # ───────── Tageszusammenfassung, Timeline, Tages-Stopp ─────────
    @staticmethod
    def _r_of(p):
        pnl = p.get("pnl_bot", p.get("pnl"))
        if not p.get("initial_sl") or pnl is None or p["entry"] == p["initial_sl"]:
            return None
        pv = INSTR.get(p["root"], {"pv": 1})["pv"]
        return pnl / (abs(p["entry"] - p["initial_sl"]) * (p["qty"] or 1) * pv)

    @staticmethod
    def _reason_cat(reason):
        r = reason or ""
        for key, label in (("Doppelter Trade", "Doppelter Trade"), ("Schon eine Position im Markt", "Gegenrichtung offen"), ("Gegen den Bias", "Gegen den Bias"), ("Bestätigung", "Zu wenig Bestätigungen"), ("News", "News-Pause"), ("Lernmodul", "Lernmodul-Pause"), ("ausgeschaltet", "Strategie aus"),
                           ("Regel-Finder", "Regel-Finder"), ("Fremdkapital", "Fremdkapital-Schutz"),
                           ("Session", "Außerhalb Session"), ("Tagesziel", "Tages-Stopp"), ("Tagesverlust", "Tages-Stopp"),
                           ("Trades pro Tag", "Max. Trades"), ("offener Positionen", "Max. Positionen"),
                           ("pausiert", "Handel pausiert"), ("zu weit", "Stop zu weit")):
            if key in r:
                return label
        return "Sonstiges"

    def _bot_closed(self, since=0, until=None):
        until = until or time.time() + 1
        return [p for p in self.db.closed_positions()
                if p["broker"] == self.broker.name and not p["is_test"] and since <= (p["closed"] or 0) < until and self._shown(p)]

    def daystop(self):
        """Tages-Stopp: Tagesziel oder Tagesverlust erreicht → heute keine neuen Trades.
        Bei MT5 gilt er pro Konto (echtes Ergebnis aus MT5); gestoppt wird nur das betroffene Konto."""
        r = self.cfg["risk"]
        if self.broker.name == "mt5":
            accs = self.mt5_link.accounts()
            names = {str(t["login"]): t["name"] for t in (self.cfg.get("mt5") or {}).get("terminals") or []}
            rows = []
            for lg, c in ((self.cfg.get("mt5") or {}).get("accounts") or {}).items():
                if not c.get("bot"):
                    continue
                ce, a = mt5_eff_conf(self.cfg, c), accs.get(lg) or {}
                pnl = mt5_day_pnl(a) if a else None
                room, why = mt5_rule_room(dict(ce, rules_on=False), a) if a and (ce["day_win"] or ce["day_loss"]) else (None, "")
                rows.append({"login": lg, "name": names.get(lg) or c.get("label") or lg, "pnl": pnl, "loss": ce["day_loss"], "goal": ce["day_win"],
                             "hit": "ziel" if room == 0 and "ziel" in why.lower() else "verlust" if room == 0 else None})
            pnl = round(sum(x["pnl"] or 0 for x in rows), 2)
            stopped = [x for x in rows if x["hit"]]
            out = {"hit": None, "per_acc": True, "accounts": rows, "stopped": len(stopped), "pnl": pnl,
                   "goal": float(r.get("daily_profit_stop") or 0), "loss": float(r.get("max_daily_loss") or 0)}
            if rows and len(stopped) == len(rows):   # alle Bot-Konten am Tageslimit: dann ist für heute wirklich Schluss
                out.update(hit="ziel" if all(x["hit"] == "ziel" for x in stopped) else "verlust",
                           text="Alle Bot-Konten haben heute ihr Tageslimit erreicht – keine neuen Trades")
            return out
        pnl = self.today_pnl()
        goal, loss = float(r.get("daily_profit_stop") or 0), float(r.get("max_daily_loss") or 0)
        if goal > 0 and pnl >= goal:
            return {"hit": "ziel", "text": f"Tagesziel erreicht ({_fmt(pnl, '+,.0f')} $) – heute keine neuen Trades", "pnl": pnl}
        if loss > 0 and pnl <= -loss:
            return {"hit": "verlust", "text": f"Tagesverlust-Limit erreicht ({_fmt(pnl, '+,.0f')} $) – heute keine neuen Trades", "pnl": pnl}
        return {"hit": None, "pnl": pnl, "goal": goal, "loss": loss}

    def _check_daystop(self):
        ds = self.daystop()
        today = str(trading_day())
        if not ds["hit"] or self._daystop_day == today:
            return
        self._daystop_day = today
        self.learning["daystop_day"] = today   # merkt sich den Stopp über einen Neustart hinweg
        try:
            with open(self.learn_path, "w", encoding="utf-8") as fh:
                json.dump(self.learning, fh, indent=2, ensure_ascii=False)
        except OSError:
            pass
        self.db.log(ds["text"], "warn")
        closed = 0
        if self.cfg["risk"].get("daily_stop_close"):
            for pos in self.db.open_positions():
                if pos["broker"] == self.broker.name:
                    try:
                        self._close(pos, None, "Tages-Stopp")
                        closed += 1
                    except ValueError:
                        pass
        self.notify("daystop", "Tages-Stopp", ds["text"] + (f"\n{closed} offene Position(en) geschlossen." if closed else ""),
                    "good" if ds["hit"] == "ziel" else "bad")

    def summary(self):
        start = self._trading_day_bounds(trading_day())[0]   # seit 18:00 New York am Vortag (Mitternacht bei dir)
        sel = self._view()
        closed = [self._real(p, sel) for p in self._bot_closed(start) if self._acc_ok(p, sel)]
        rs = [x for x in (self._r_of(p) for p in closed) if x is not None]
        opens = [p for p in self.db.open_positions() if p["broker"] == self.broker.name and self._acc_ok(p, sel)]
        sigs = [s for s in self.db.rows("SELECT status, reason, is_test FROM signals WHERE ts>=?", (start,))
                if not s["is_test"] and s["status"] not in ("gefiltert", "simuliert")]   # gefilterte/simulierte zählen nicht
        blocked = {}
        for s in sigs:
            if s["status"] == "blockiert":
                k = self._reason_cat(s["reason"])
                blocked[k] = blocked.get(k, 0) + 1
        ds = self.daystop()
        own = [t for t in self._calendar_trades() if t["source"] == "eigen" and t["day"] == str(trading_day())]
        m = self._mt5_today()
        if m is not None:   # MT5: Tageszahlen aus MT5 (alle Konten im Filter), Anzahl und R weiter aus den Bot-Trades
            return {"n": len(closed), "wins": sum(1 for p in closed if p["pnl"] > 0), "losses": sum(1 for p in closed if p["pnl"] <= 0),
                    "realized": m[0], "upnl": m[1], "mt5": True,
                    "r": round(sum(rs), 2) if rs else 0.0, "open": len(opens), "signals": len(sigs),
                    "executed": sum(1 for s in sigs if s["status"] == "ausgeführt"), "blocked": blocked,
                    "own_n": len(own), "own_pnl": round(sum(t["pnl"] or 0 for t in own), 2),
                    "daystop": ds, "daystop_close": bool(self.cfg["risk"].get("daily_stop_close"))}
        return {"n": len(closed), "wins": sum(1 for p in closed if p["pnl"] > 0), "losses": sum(1 for p in closed if p["pnl"] <= 0),
                "realized": round(sum(p["pnl"] for p in closed), 2), "upnl": round(sum(self._unrealized(p) for p in opens), 2),
                "r": round(sum(rs), 2) if rs else 0.0, "open": len(opens), "signals": len(sigs),
                "executed": sum(1 for s in sigs if s["status"] == "ausgeführt"), "blocked": blocked,
                "own_n": len(own), "own_pnl": round(sum(t["pnl"] or 0 for t in own), 2),
                "daystop": ds, "daystop_close": bool(self.cfg["risk"].get("daily_stop_close"))}

    def _ny_day_start(self, day=None):
        """Unix-Zeit von 00:00 New York an einem Datum (Standard: heute)."""
        import calendar
        d = day or ny_date()
        t = calendar.timegm((d.year, d.month, d.day, 4, 0, 0)) - 3600   # 03:00 UTC, dann vorwärts bis NY-Mitternacht
        while ny_date(t) < d:
            t += 900
        return t

    def timeline(self, day=None):
        """Alle Signale eines Tages mit Entscheidung, Grund und Ergebnis (auch, was geblockte gebracht hätten)."""
        d = dt.date.fromisoformat(day) if day else trading_day()
        a = self._trading_day_bounds(d)[0]        # Handelstag: ab 18:00 New York am Vortag (Mitternacht bei dir)
        b = a + 86400 + 3600
        sigs = self.db.rows("SELECT id, ts, root, side, setup, entry, sl, tp, qty, risk_usd, flags, status, reason, is_test, mgmt, confs "
                            "FROM signals WHERE ts>=? AND ts<? ORDER BY ts", (a, b))
        # in TradingView gefilterte Setups nicht in den Entscheidungen zeigen (im Chart bleiben sie als kleine Kreise)
        sigs = [s for s in sigs if trading_day(s["ts"]) == d and s["status"] != "gefiltert"]
        pos = {p["signal_id"]: p for p in self.db.rows(
            "SELECT signal_id, status, exit, pnl, close_reason, entry, initial_sl, qty, root, closed, broker, broker_ref FROM positions WHERE opened>=? AND opened<?", (a, b))}
        sh = {x["signal_id"]: x for x in self.db.rows("SELECT signal_id, status, r FROM shadow WHERE opened>=? AND opened<?", (a, b))}
        sims = {x["signal_id"]: x for x in self.db.rows("SELECT signal_id, status, r, reason FROM simtrades WHERE opened>=? AND opened<?", (a, b))}
        out = []
        for s in sigs:
            try:
                s["flags"] = json.loads(s["flags"]) if s["flags"] else []
            except ValueError:
                s["flags"] = []
            p = pos.get(s["id"])
            if p:
                p = self._real(self.db._decode_pos(dict(p))) if p["status"] == "geschlossen" else p
                s["pos"] = {"status": p["status"], "exit": p["exit"], "pnl": p["pnl"], "reason": p["close_reason"],
                            "r": round(self._r_of(p), 2) if self._r_of(p) is not None else None}
            x = sh.get(s["id"]) or sims.get(s["id"])   # Simulation wird wie ein Schatten-Trade angezeigt
            if x:
                s["shadow"] = {"status": x["status"], "r": x["r"]}
            if s["status"] == "blockiert":
                s["cat"] = self._reason_cat(s["reason"])
            out.append(s)
        return {"day": str(d), "items": out}

    # ───────── Discord ─────────
    def discord_url(self, kind):
        """Webhook für diese Art Nachricht: eigener Kanal (Trades, Bias, Fehler), sonst der Haupt-Webhook."""
        dc = self.cfg.get("discord") or {}
        return dc.get(DISCORD_CHANNEL.get(kind, "")) or dc.get("url") or ""

    def notify(self, kind, title, text, tone="info"):
        dc = self.cfg.get("discord") or {}
        url = self.discord_url(kind)
        if not dc.get("enabled") or not url or (kind != "test" and not dc.get(kind, True)):
            return
        key = (kind, title, text)
        now = time.time()
        if kind == "errors" and now - self._notified.get(key, 0) < 1800:
            return   # gleiche Fehlermeldung höchstens alle 30 Minuten
        self._notified[key] = now
        if len(self.outbox) < 200:
            self.outbox.append({"title": title, "text": text, "tone": tone, "ts": now, "url": url})

    def _on_log(self, text, level):
        if level == "error":
            self.notify("errors", "Fehler", text, "bad")
        elif text.startswith("Lernmodul (automatisch)") or (text.startswith("Lernmodul:") and "→" in text):
            self.notify("learn", "Lernmodul", text.split(": ", 1)[-1], "info")

    def _check_silence(self):
        dc = self.cfg.get("discord") or {}
        mins = float(dc.get("silence_min") or 0)
        if mins <= 0 or not self.last_msg:
            return
        now = time.time()
        quiet = now - self.last_msg > mins * 60
        if quiet and not self._silent and market_open(ny_time()) and market_open(ny_time(now - mins * 60)):
            self._silent = True
            self.notify("silence", "TradingView schweigt",
                        f"Seit {round((now - self.last_msg) / 60)} Minuten kam keine Nachricht von TradingView, obwohl der Markt offen ist. "
                        "Prüfe den Alert in TradingView (abgelaufen, gelöscht oder pausiert?).", "bad")
        elif not quiet and self._silent:
            self._silent = False
            self.notify("silence", "TradingView wieder da", "Es kommen wieder Nachrichten von TradingView an.", "good")

    def day_report_text(self):
        s = self.summary()
        lines = [f"**{s['n']} Trades** · {s['wins']} Gewinner / {s['losses']} Verlierer",
                 f"Ergebnis{' laut MT5 (alle Konten)' if s.get('mt5') else ''}: **{_fmt(s['realized'], '+,.0f')} $** ({_fmt(s['r'], '+.2f')} R)"]
        if s["signals"]:
            lines.append(f"Signale: {s['signals']} · ausgeführt {s['executed']}" +
                         (" · geblockt: " + ", ".join(f"{k} {v}" for k, v in s["blocked"].items()) if s["blocked"] else ""))
        if s["open"]:
            lines.append(f"Noch offen: {s['open']} Position(en), {_fmt(s['upnl'], '+,.0f')} $")
        if self.cfg["challenge"]["enabled"]:
            c = self.challenge()
            lines.append(f"Fremdkapital: {_fmt(c['buffer'], ',.0f')} $ Puffer bis zur Verlustgrenze · noch {_fmt(c['to_target'], ',.0f')} $ bis zum Ziel")
        acc = self._mt5_day_lines()
        if acc:
            lines += ["", "**Konten heute (laut MT5):**"] + acc
        return "\n".join(lines)

    def _mt5_day_lines(self):
        """Je MT5-Konto: heutiges Ergebnis (Tag des MT5-Servers, offene Positionen eingerechnet) und Kontostand."""
        if self.broker.name != "mt5":
            return []
        m5 = self.cfg.get("mt5") or {}
        hidden = set(m5.get("hidden") or [])
        names = {str(t["login"]): t["name"] for t in m5.get("terminals") or []}
        out, total = [], 0.0
        for lg, a in sorted(self.mt5_link.accounts().items(), key=lambda x: names.get(x[0]) or ((m5.get("accounts") or {}).get(x[0]) or {}).get("label") or x[0]):
            if lg in hidden:
                continue
            name = names.get(lg) or ((m5.get("accounts") or {}).get(lg) or {}).get("label") or lg
            day = mt5_day_pnl(a)
            total += day
            n = sum(int(d.get("n") or 0) for d in a.get("days") or [] if d.get("day") == str(a.get("today") or "").replace(".", "-"))
            icon = "🟢" if day > 0.005 else "🔴" if day < -0.005 else "⚪"
            out.append(f"{icon} {name}: **{_fmt(day, '+,.2f')} $**" + (f" · {n} Abschl." if n else "")
                       + (f" · Stand {_fmt(a['equity'] if a.get('equity') is not None else a.get('balance'), ',.0f')} $" if a.get("balance") is not None else "")
                       + ("" if a.get("online") else " · *meldet sich nicht*"))
        if len(out) > 1:
            out.append(f"**Zusammen: {_fmt(total, '+,.2f')} $**")
        return out

    # ───────── Gesundheits-Check ─────────
    def health(self):
        now = time.time()
        items = []
        t = ny_time()
        mo = market_open(t)
        tf = max(self.chart_tf.values() or [300000]) / 1000
        if not self.last_msg:
            items.append(("tv", "TradingView", "bad" if market_open(t) else "off", "Seit dem Start der App noch keine Nachricht"))
        else:
            age = now - self.last_msg
            txt = f"Letzte Nachricht vor {_ago(age)}"
            st = "ok" if age < tf * 3 + 300 else ("off" if not mo else "warn" if age < 2400 else "bad")   # Kerzen kommen ggf. gebündelt (alle 15 Min)
            if not mo and st != "ok":
                hc = holiday_closed(t)
                txt += f" · Markt geschlossen ({hc[0]})" if hc else " · Markt geschlossen"
            items.append(("tv", "TradingView", st, txt))
        ai = getattr(self, "alert_issue", None)
        if ai:
            items.append(("alert", "Alert-Einstellung", "bad", str(ai.get("text") if isinstance(ai, dict) else ai)[:140]))
        if self.broker.name == "paper":
            items.append(("broker", "Broker", "ok", "Paper-Trading (simuliert)"))
        else:
            items.append(("broker", self.broker.label, "ok" if self.broker_ok else "bad", "verbunden" if self.broker_ok else (self.broker_status or "nicht verbunden")))
        lt = now - self._last_loop
        items.append(("loop", "Hintergrund", "ok" if lt < 20 else "bad", "läuft" if lt < 20 else f"hängt seit {_ago(lt)}"))
        try:
            import shutil
            free = shutil.disk_usage(self.data_dir).free / 1e9
            size = os.path.getsize(os.path.join(self.data_dir, "trader.db")) / 1e6
            items.append(("disk", "Speicher", "ok" if free > 2 else "warn" if free > 0.5 else "bad",
                          f"{_fmt(free, ',.1f')} GB frei · Datenbank {_fmt(size, ',.0f')} MB"))
        except OSError:
            pass
        dc = self.cfg.get("discord") or {}
        if dc.get("enabled") and dc.get("url"):
            ds = self.discord_state
            st = "bad" if ds.get("error") else "ok"
            items.append(("discord", "Discord", st, ds.get("error") or (f"zuletzt gesendet vor {_ago(now - ds['last'])}" if ds.get("last") else "bereit")))
        if self._dups.get("day") == str(ny_date()) and time.time() - self._dups.get("last", 0) < 6 * 3600:
            items.append(("dups", "Doppelte Nachrichten", "warn",
                          f"TradingView hat heute {self._dups['n']} Nachrichten doppelt geschickt (die App hat jede nur einmal verarbeitet). "
                          "Wahrscheinlich sind zwei Alarme für die Strategie aktiv: in TradingView unter Alarme den älteren löschen"))
        cfc = self.cfg["confluence"]
        if cfc["enabled"] and self.last_bar:
            cn = self.confluence_now()
            miss = [f for f in self.last_bar if f not in cn]
            old = [f for f, v_ in self.script_v.items() if v_ < 212]
            if miss:
                items.append(("conf", "Bestätigungen", "warn" if mo else "off",
                              f"Für {', '.join(miss)} fehlen aktuelle Kursdaten (mind. 150 Kerzen): Signale werden so lange nicht genommen"))
            elif old and getattr(self, "last_bundle", 1) > 1:
                items.append(("conf", "Bestätigungen", "warn", "TradingView-Script ist älter als 2.12: Die Signal-Kerze kommt gebündelt bis zu "
                                                               "10 Minuten später an. Neues Script einspielen (Einstellungen → TradingView), dann sind die Bestätigungen aktuell"))
            else:
                items.append(("conf", "Bestätigungen", "ok", f"mindestens {cfc['min']} je Trade · Kursdaten aktuell"))
        if self.script_v and max(self.script_v.values()) < 218:
            items.append(("script", "TradingView-Script", "off", "Neues Script 2.18 verfügbar: Orderflow-Backtest im Strategietester, Ausstiege nur für das eigene Setup. "
                                                                  "Einstellungen → TradingView → „Strategie-Script kopieren“, in TradingView ersetzen "
                                                                  "und den Alarm neu speichern"))
        ds = self.daystop()
        if ds["hit"]:
            items.append(("daystop", "Tages-Stopp", "warn", ds["text"]))
        return [{"key": k, "label": l, "status": s, "text": x} for k, l, s, x in items]

    # ───────── Wochenbericht ─────────
    def weekly_report(self, offset=0):
        today = ny_date()
        monday = today - dt.timedelta(days=today.weekday()) - dt.timedelta(weeks=int(offset))
        a = self._ny_day_start(monday)
        b = a + 7 * 86400
        pa = a - 7 * 86400
        sel = self._view()
        trades = [self._real(p, sel) for p in self._bot_closed(a, b) if self._acc_ok(p, sel)]
        prev = [self._real(p, sel) for p in self._bot_closed(pa, a) if self._acc_ok(p, sel)]
        rs = [self._r_of(p) for p in trades]
        wins = [p for p in trades if p["pnl"] > 0]
        gp, gl = sum(p["pnl"] for p in wins), -sum(p["pnl"] for p in trades if p["pnl"] <= 0)
        days = {}
        for p in trades:
            d = str(ny_date(p["closed"]))
            x = days.setdefault(d, {"day": d, "n": 0, "pnl": 0.0})
            x["n"] += 1
            x["pnl"] = round(x["pnl"] + p["pnl"], 2)
        by_setup, by_sess = {}, {}
        for p, r in zip(trades, rs):
            for key, bucket in ((p["setup"] or "–", by_setup), (SESSION_NAMES.get(session_of(ny_time(p["opened"])), "außerhalb"), by_sess)):
                x = bucket.setdefault(key, {"n": 0, "w": 0, "pnl": 0.0, "r": 0.0})
                x["n"] += 1
                x["w"] += p["pnl"] > 0
                x["pnl"] = round(x["pnl"] + p["pnl"], 2)
                x["r"] = round(x["r"] + (r or 0), 2)
        sigs = [s for s in self.db.rows("SELECT id, status, reason, setup, is_test FROM signals WHERE ts>=? AND ts<?", (a, b))
                if not s["is_test"] and s["status"] not in ("gefiltert", "simuliert")]
        shr = {x["signal_id"]: x["r"] for x in self.db.rows("SELECT signal_id, r FROM shadow WHERE opened>=? AND opened<? AND r IS NOT NULL", (a, b))}
        blocked = {}
        for s in sigs:
            if s["status"] == "blockiert":
                k = self._reason_cat(s["reason"])
                x = blocked.setdefault(k, {"n": 0, "r": 0.0, "known": 0})
                x["n"] += 1
                if s["id"] in shr:
                    x["r"] = round(x["r"] + shr[s["id"]], 2)
                    x["known"] += 1
        all_r = [shr[s["id"]] for s in sigs if s["id"] in shr]
        learn = [x for x in (self.learning.get("auto_log") or []) if a <= x["t"] < b]
        own = [t for t in self._calendar_trades() if t["source"] == "eigen" and str(monday) <= t["day"] < str(monday + dt.timedelta(days=7))]
        net, pnet = gp - gl, sum(p["pnl"] for p in prev)
        hl = []
        if trades:
            hl.append(f"{len(trades)} Trades, {len(wins)} Gewinner ({_fmt(len(wins) / len(trades) * 100, '.0f')} %), netto {_fmt(net, '+,.0f')} $"
                      + (f" – {'besser' if net > pnet else 'schwächer'} als letzte Woche ({_fmt(pnet, '+,.0f')} $)" if prev else ""))
            best = max(trades, key=lambda p: p["pnl"])
            worst = min(trades, key=lambda p: p["pnl"])
            hl.append(f"Bester Trade: {best['setup']} {_fmt(best['pnl'], '+,.0f')} $ · schlechtester: {worst['setup']} {_fmt(worst['pnl'], '+,.0f')} $")
            if len(days) > 1:
                bd = max(days.values(), key=lambda x: x["pnl"])
                wd = min(days.values(), key=lambda x: x["pnl"])
                hl.append(f"Bester Tag {_wd(bd['day'])} ({_fmt(bd['pnl'], '+,.0f')} $), schwächster {_wd(wd['day'])} ({_fmt(wd['pnl'], '+,.0f')} $)")
            if len(by_setup) > 1:
                top = max(by_setup.items(), key=lambda kv: kv[1]["pnl"])
                low = min(by_setup.items(), key=lambda kv: kv[1]["pnl"])
                hl.append(f"Stärkste Strategie: {top[0]} ({_fmt(top[1]['pnl'], '+,.0f')} $), schwächste: {low[0]} ({_fmt(low[1]['pnl'], '+,.0f')} $)")
        else:
            hl.append("Keine Bot-Trades in dieser Woche.")
        for k, x in sorted(blocked.items(), key=lambda kv: -kv[1]["n"]):
            if x["known"]:
                hl.append(f"{k}: {x['n']} Signale geblockt – die hätten zusammen {_fmt(x['r'], '+.1f')} R gebracht "
                          + ("(Filter hat geholfen)" if x["r"] < 0 else "(Filter hat Gewinn gekostet)" if x["r"] > 0 else ""))
        for x in learn:
            hl.append("Selbst umgestellt: " + x["text"])
        return {"monday": str(monday), "friday": str(monday + dt.timedelta(days=4)), "offset": int(offset),
                "n": len(trades), "wins": len(wins), "net": round(net, 2), "prev_net": round(pnet, 2), "prev_n": len(prev),
                "winrate": round(len(wins) / len(trades) * 100, 1) if trades else None, "pf": round(gp / gl, 2) if gl > 0 else None,
                "r": round(sum(r for r in rs if r is not None), 2), "days": sorted(days.values(), key=lambda x: x["day"]),
                "by_setup": by_setup, "by_session": by_sess, "signals": len(sigs), "executed": sum(1 for s in sigs if s["status"] == "ausgeführt"),
                "blocked": blocked, "signals_r": round(sum(all_r), 2), "signals_known": len(all_r),
                "learn": learn, "own_n": len(own), "own_pnl": round(sum(t["pnl"] or 0 for t in own), 2),
                "statuses": {k: {"status": v.get("status"), "avg_r": v.get("avg_r")} for k, v in (self.learning.get("setups") or {}).items()},
                "highlights": hl}

    def weekly_text(self, rep):
        return "\n".join(["• " + h for h in rep["highlights"][:10]])

    # ───────── Bot gegen Backtest ─────────
    def compare_backtest(self, bt, same_period=True):
        """Kennzahlen TradingView-Backtest ↔ alle Signale (live) ↔ echte Bot-Trades, plus Abgleich einzelner Trades."""
        bt = [dict(t) for t in (bt or []) if t.get("time") and t.get("pnl") is not None]
        live = self.live_backtest()["trades"]
        bot = []
        for p in (self._real(x) for x in self._bot_closed()):
            t = p["bar_time"] if p.get("bar_time") and abs(p["bar_time"] / 1000 - p["opened"]) < 86400 * 400 else p["opened"] * 1000
            bot.append({"time": t, "setup": p["setup"], "dir": "Long" if p["side"] == "long" else "Short", "pnl": p["pnl"],
                        "r": self._r_of(p), "slip": None})
        period = None
        firsts = [x[0]["time"] for x in (live, bot) if x]
        if same_period and bt and firsts:
            a = min(firsts)
            b = max(t["time"] for t in bt)
            if b > a:
                period = (a, b + 86400000)
                bt = [t for t in bt if period[0] <= t["time"] <= period[1]]
                live = [t for t in live if period[0] <= t["time"] <= period[1]]
                bot = [t for t in bot if period[0] <= t["time"] <= period[1]]

        def kpis(lst):
            if not lst:
                return {"n": 0}
            w = [t["pnl"] for t in lst if t["pnl"] > 0]
            lo = [-t["pnl"] for t in lst if t["pnl"] <= 0]
            days = {str(ny_date(t["time"] / 1000)) for t in lst}
            setups = {}
            for t in lst:
                x = setups.setdefault(t.get("setup") or "–", {"n": 0, "w": 0})
                x["n"] += 1
                x["w"] += t["pnl"] > 0
            return {"n": len(lst), "winrate": round(len(w) / len(lst) * 100, 1), "pf": round(sum(w) / sum(lo), 2) if sum(lo) > 0 else None,
                    "payoff": round((sum(w) / len(w)) / (sum(lo) / len(lo)), 2) if w and lo and sum(lo) > 0 else None,
                    "per_day": round(len(lst) / max(1, len(days)), 2), "days": len(days),
                    "long_share": round(sum(1 for t in lst if t["dir"] == "Long") / len(lst) * 100, 1),
                    "setups": {k: {"n": v["n"], "wr": round(v["w"] / v["n"] * 100, 1)} for k, v in setups.items()}}

        def match(a_list, b_list, tol=15 * 60000):
            used, pairs = set(), []
            bs = sorted(range(len(b_list)), key=lambda i: b_list[i]["time"])
            for x in a_list:
                best = None
                for i in bs:
                    if i in used or b_list[i]["dir"] != x["dir"]:
                        continue
                    d = abs(b_list[i]["time"] - x["time"])
                    if d <= tol and (best is None or d < best[0]):
                        best = (d, i)
                if best:
                    used.add(best[1])
                    pairs.append((x, b_list[best[1]]))
            same = sum(1 for x, y in pairs if (x["pnl"] > 0) == (y["pnl"] > 0))
            return {"matched": len(pairs), "only_a": len(a_list) - len(pairs), "only_b": len(b_list) - len(used),
                    "same_outcome": round(same / len(pairs) * 100, 1) if pairs else None}

        res = {"backtest": kpis(bt), "signals": kpis(live), "bot": kpis(bot),
               "period": [period[0], period[1]] if period else None,
               "match_bt_signals": match(bt, live) if bt and live else None,
               "match_signals_bot": match(live, bot) if live and bot else None}
        notes = []
        B, L, R = res["backtest"], res["signals"], res["bot"]
        if B.get("n") and L.get("n"):
            d = L["winrate"] - B["winrate"]
            if abs(d) >= 10 and L["n"] >= 20:
                notes.append(("warn", f"Trefferquote live {_fmt(L['winrate'], '.0f')} % gegenüber {_fmt(B['winrate'], '.0f')} % im Backtest ({_fmt(d, '+.0f')} Prozentpunkte)."))
            else:
                notes.append(("ok", f"Trefferquote live und im Backtest ähnlich ({_fmt(L['winrate'], '.0f')} % zu {_fmt(B['winrate'], '.0f')} %)."))
            if L["per_day"] < B["per_day"] * 0.6 and L["days"] >= 5:
                notes.append(("warn", f"Live kommen deutlich weniger Signale an ({L['per_day']} statt {B['per_day']} pro Tag). Läuft der Alert durchgehend?"))
            m = res["match_bt_signals"]
            if m and m["matched"] + m["only_a"] >= 10 and m["only_a"] > (m["matched"] + m["only_a"]) * 0.25:
                notes.append(("warn", f"{m['only_a']} Backtest-Trades kamen live nie als Signal an – Alert war evtl. aus, oder das Script im Alert ist veraltet."))
            if m and m["same_outcome"] is not None and m["matched"] >= 10 and m["same_outcome"] < 75:
                notes.append(("warn", f"Nur {_fmt(m['same_outcome'], '.0f')} % der gleichen Trades endeten gleich – Hinweis auf Repainting oder andere Einstellungen."))
        if L.get("n") and R.get("n"):
            m = res["match_signals_bot"]
            if m and m["only_a"] > 0:
                notes.append(("info", f"{m['only_a']} Signale hat der Bot bewusst nicht genommen (Filter, Lernmodul, News, Limits)."))
        if not B.get("n"):
            notes.append(("info", "Noch kein TradingView-Backtest geladen – unter Lernmodul → Backtest eine Export-Datei einlesen."))
        res["notes"] = [{"tone": a, "text": b} for a, b in notes]
        return res

    # ───────── Monte-Carlo für die Fremdkapital-Challenge ─────────
    def monte_carlo(self, pool_src="auto", runs=3000, max_days=60, bt=None, fresh=False):
        import random
        ch = self.cfg["challenge"]
        c = self.challenge()
        start, dd = float(ch["start_balance"]), float(ch["max_dd"])
        target = start + float(ch["profit_target"])
        dloss = float(ch["daily_loss"] or 0)
        pools = {}
        cal = self._calendar_trades()
        for key, rows in (("bot", [t for t in cal if t["source"] == "bot"]), ("eigen", [t for t in cal if t["source"] == "eigen"]),
                          ("alle", cal)):
            days = {}
            for t in sorted(rows, key=lambda t: t["closed"] or 0):
                days.setdefault(t["day"], []).append(t["pnl"] or 0)
            pools[key] = list(days.values())
        for key, rows in (("signale", self.live_backtest()["trades"]), ("backtest", bt or [])):
            days = {}
            for t in sorted(rows, key=lambda t: t["time"]):
                days.setdefault(str(ny_date(t["time"] / 1000)), []).append(t["pnl"])
            pools[key] = list(days.values())
        if pool_src == "auto":
            pool_src = next((k for k in (ch["source"], "bot", "backtest", "signale") if len(pools.get(k, [])) >= 10), ch["source"])
        days_pool = pools.get(pool_src) or []
        info = {"source": pool_src, "pool_days": len(days_pool), "pool_trades": sum(len(d) for d in days_pool),
                "sizes": {k: len(v) for k, v in pools.items()}}
        if len(days_pool) < 5:
            return dict(info, ok=False, error="Zu wenig Handelstage für eine Simulation (mindestens 5).")
        use_now = not fresh and c["n_trades"] > 0 and not c["breached"] and not c["passed"]
        bal0 = c["balance"] if use_now else start
        hwm0 = c["hwm"] if use_now else start

        def thr(h):
            if ch["dd_type"] == "static":
                return start - dd
            v = h - dd
            return min(v, start) if ch["lock_at_start"] else v

        rnd = random.Random(42)
        passed = failed = 0
        t_pass, t_fail = [], []
        curves = [[] for _ in range(max_days + 1)]
        for _ in range(runs):
            bal, hwm, done = bal0, hwm0, None
            curves[0].append(bal)
            for day in range(1, max_days + 1):
                if done is None:
                    dp = 0.0
                    for p in rnd.choice(days_pool):
                        bal += p
                        dp += p
                        if ch["dd_type"] == "intraday":
                            hwm = max(hwm, bal)
                        if bal <= thr(hwm):
                            done = "fail"
                            break
                        if dloss > 0 and dp <= -dloss:
                            break   # Tageslimit: für heute Schluss (der Bot stoppt dann selbst)
                    if done is None and ch["dd_type"] == "eod":
                        hwm = max(hwm, bal)
                    if done is None and bal >= target:
                        done = "pass"
                    if done == "pass":
                        passed += 1
                        t_pass.append(day)
                    elif done == "fail":
                        failed += 1
                        t_fail.append(day)
                curves[day].append(bal)
        def q(v, p):
            v = sorted(v)
            return v[min(len(v) - 1, int(p * len(v)))] if v else None
        fan = [{"d": d, "p10": round(q(v, .1), 0), "p50": round(q(v, .5), 0), "p90": round(q(v, .9), 0)} for d, v in enumerate(curves)]
        avg_day = sum(sum(d) for d in days_pool) / len(days_pool)
        return dict(info, ok=True, runs=runs, max_days=max_days, from_now=use_now, start=bal0,
                    target=target, threshold=round(thr(hwm0), 2),
                    p_pass=round(passed / runs * 100, 1), p_fail=round(failed / runs * 100, 1),
                    p_open=round((runs - passed - failed) / runs * 100, 1),
                    med_pass=q(t_pass, .5), med_fail=q(t_fail, .5), avg_day=round(avg_day, 2), fan=fan)

    # ───────── Journal: Notizen und Screenshots je Trade ─────────
    def journal_set(self, pid, text):
        p = self.db.position(pid)
        if not p:
            raise ValueError("Trade nicht gefunden")
        self.db.update_position(pid, journal=str(text or "")[:4000])
        return {"ok": True}

    def shots_dir(self):
        d = os.path.join(self.data_dir, "screenshots")
        os.makedirs(d, exist_ok=True)
        return d

    def shot_add(self, pid, data):
        p = self.db.position(pid)
        if not p:
            raise ValueError("Trade nicht gefunden")
        shots = json.loads(p.get("shots") or "[]")
        if len(shots) >= 6:
            raise ValueError("Höchstens 6 Bilder pro Trade")
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            ext = "png"
        elif data[:3] == b"\xff\xd8\xff":
            ext = "jpg"
        elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            ext = "webp"
        else:
            raise ValueError("Nur PNG-, JPG- oder WEBP-Bilder")
        if len(data) > 6_000_000:
            raise ValueError("Bild ist größer als 6 MB")
        name = f"{pid}_{uuid.uuid4().hex[:8]}.{ext}"
        with open(os.path.join(self.shots_dir(), name), "wb") as f:
            f.write(data)
        shots.append(name)
        self.db.update_position(pid, shots=json.dumps(shots))
        return {"ok": True, "name": name, "shots": shots}

    def shot_delete(self, pid, name):
        p = self.db.position(pid)
        if not p:
            raise ValueError("Trade nicht gefunden")
        shots = [s for s in json.loads(p.get("shots") or "[]") if s != name]
        self.db.update_position(pid, shots=json.dumps(shots))
        try:
            os.remove(os.path.join(self.shots_dir(), os.path.basename(name)))
        except OSError:
            pass
        return {"ok": True, "shots": shots}

    def state(self):
        with self.lock:
            opens = self.db.open_positions()
            for p in opens:
                p["upnl"] = round(self._unrealized(p), 2)
                try:
                    p["smart"] = self.smart_view_pos(p)
                except Exception:   # noqa: BLE001  Einschätzung ist nur Anzeige
                    p["smart"] = None
                p["last"], p["last_ts"] = self.last_price(family(p["root"]))
                live = self._mt5_live(p)
                if live:   # MT5: Kurs und Gewinn so, wie sie auf den Konten wirklich stehen
                    p["upnl"], p["mt5_live"], p["mt5_accs"] = live[2], True, live[3]
                    if live[0] is not None:
                        p["last"], p["last_ts"] = round(live[0], 2), live[1] or p["last_ts"]
            r = self.cfg["risk"]
            now_ny = ny_time()
            return {
                "config": self.public_cfg(),
                "instruments": INSTR,
                "now_ny": now_ny.strftime("%H:%M"),
                "session_open": bool(self.session_now(now_ny)),
                "session_name": SESSION_NAMES.get(self.session_now(now_ny), "") if self.session_now(now_ny) else "",
                "holiday": (lambda h: {"name": h[0], "close": h[1], "close_de": ny_hm_to_de(now_ny.date(), h[1]) if h[1] else None,
                                       "closed": holiday_closed(now_ny) is not None} if h else None)(holiday_today(now_ny) or holiday_closed(now_ny)),
                "session_names": SESSION_NAMES,
                "sessions": {k: {"name": v[0], "start": v[1], "end": v[2]} for k, v in TRADING_SESSIONS.items()},
                "tv": {"last_msg": self.last_msg,
                       "last_bar": {k: v for k, v in self.last_bar.items()}},
                "broker": {"name": self.broker.name, "label": self.broker.label, "ok": self.broker_ok,
                           "status": self.broker.status_text() if hasattr(self.broker, "status_text") else self.broker_status},
                "balance": self.balance_view(),
                "balance_note": self.balance_note(),
                "view_accounts": self._view(),
                "today": {"pnl": round(self.today_pnl(), 2), "trades": len(self._today_trades()),
                          "max_trades": r["max_trades_day"], "max_loss": r["max_daily_loss"]},
                "pending": self.db.pending(),
                "positions": opens,
                "signals": self.db.signals(40),
                "events": self.db.events(30),
                "stats": self.stats(),
                "learning": self.learning_view(),
                "daily": self.daily(),
                "has_tests": bool(self.db.one("SELECT 1 x FROM positions WHERE is_test=1 LIMIT 1")),
                "challenge": self.challenge() if self.cfg["challenge"]["enabled"] else None,
                "backups": self.backup_view(),
                "prop_presets": PROP_PRESETS, "prop_risk": PROP_RISK, "tracked": self.tracked_view(),
                "news_pause": self.news_block(),
                "old_script": self.old_script,
                "summary": self.summary(),
                "timeline": self.timeline(),
                "health": self.health(),
                "bias": self.bias_view() if self.cfg["bias"]["mode"] != "aus" else {},
                "confluence": {"now": self.confluence_now(), "factors": {k: {"name": v["name"], "short": v["short"], "text": v["text"]} for k, v in CF_FACTORS.items()}},
                "news_next": next(({"title": e["title"], "ts": e["ts"], "start": e["start"], "end": e["end"]}
                                   for e in self.news_window() if not e["active"]), None),
                "mt5": self.mt5_view(),
                "sizing_preview": {fam: [self.size_preview(fam, pts) for pts in
                                         ((10, 20, 40, 60) if fam == "NQ" else (3, 5, 10, 15))]
                                   for fam in ("NQ", "ES")},
            }
