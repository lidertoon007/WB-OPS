"""ОПиУ (отчёт о прибылях и убытках) маркетплейсов.

Расчёт — скрипты в папке opiu (перенесены из mp_opiu_excel). Отчёт собирает opiu_all.py, здесь
читается готовый opiu_all_*.xlsx (листы «Свод», «Контроль», «Товары») и запускается пересборка.
"""
from __future__ import annotations

import errno
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from app.services import finance_worker

SUMMARY_SHEET = "Свод"
CONTROL_SHEET = "Контроль"
GOODS_SHEET = "Товары"
DETAIL_GRAINS = ("day", "week")
MARKETPLACE_NAMES = {"Wildberries", "Ozon", "Яндекс Маркет"}
TOTAL_PREFIXES = ("ИТОГО", "ВАЛОВАЯ", "ПРИБЫЛЬ", "Выручка за вычетом", "Итого расходы")
KPI_LABELS = {
    "revenue": "Выручка за вычетом возвратов",
    "mp_expenses": "Итого расходы маркетплейсов",
    "mp_result": "ИТОГО: РЕЗУЛЬТАТ ПО ДАННЫМ МАРКЕТПЛЕЙСОВ",
    "cogs": "Себестоимость проданных товаров",
    "gross": "ВАЛОВАЯ ПРИБЫЛЬ (после себестоимости)",
    "prep": "Подготовка товара, ₽",
    "tax": "Налог с выручки, ₽",
    "profit": "ПРИБЫЛЬ (после себестоимости, подготовки и налога)",
}
OK_STATUSES = {"", "OK", "ОК"}
# Площадка кабинета панели → её название в отчёте ОПиУ (листы и столбец «Маркетплейс»)
REPORT_MP = {"wildberries": "Wildberries", "ozon": "Ozon", "yandex": "Яндекс Маркет"}
# Заголовок листа ОПиУ площадки или кабинета: «ОПиУ Ozon», «ОПиУ Ozon — Еврозоо»
SHEET_TITLE = re.compile(r"^ОПиУ (Wildberries|Ozon|Яндекс Маркет)(?: — (.+?))?(?: по (?:неделям|дням))?$")
GOODS_LIMIT = 200
# Движок ОПиУ живёт внутри WB OPS: папка opiu рядом с app (свои скрипты, настройки кабинетов, cost.csv, кэш).
ENGINE_DIR = Path(__file__).resolve().parents[2] / "opiu"
DEFAULT_DIR_CANDIDATES = (ENGINE_DIR,)


def default_python() -> str:
    """Python для opiu_all.py: тот же, что у WB OPS, если в нём есть openpyxl, иначе системный."""
    import importlib.util
    return sys.executable if importlib.util.find_spec("openpyxl") else "python"


class FinanceError(Exception):
    pass


def _num(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _text(value):
    return "" if value is None else str(value).strip()


def find_project_dir(configured: str | None) -> Path | None:
    candidates = [Path(configured)] if configured else list(DEFAULT_DIR_CANDIDATES)
    for path in candidates:
        try:
            path = path.resolve()
        except OSError:
            continue
        if (path / "opiu_all.py").is_file():
            return path
    return None


DEFAULT_PERIOD_FROM = "2026-01"   # как DEFAULT_FROM в opiu_all.py


def _account_keys(cabinet) -> dict:
    """Поля ключей API в конфиге ОПиУ для кабинета панели."""
    if cabinet.marketplace == "ozon":
        return {"client_id": cabinet.client_id, "api_key": cabinet.token}
    if cabinet.marketplace == "yandex":
        return {"api_key": cabinet.token}
    return {"token": cabinet.token}


def sync_accounts(project: Path, cabinets) -> dict[str, int]:
    """Записать ключи API кабинетов панели в конфиги ОПиУ (opiu/<площадка>/<...>_accounts.json).

    Кабинеты панели — главный источник ключей. Кабинет сопоставляется с записью конфига так же, как ставка
    налога (tax._match); у найденной записи сохраняются название (на нём держится кэш) и свои поля
    (business_id, campaign_ids, interval_seconds), меняются ключи, ставка налога и «включён» (кабинет включён
    и у него включён сбор статистики и продаж). Записи конфига
    без кабинета в панели выключаются. Площадку без кабинетов с ключом в панели не трогаем.
    Возвращает {площадка: сколько включённых кабинетов записано}.
    """
    from app.services import tax

    result = {}
    for marketplace, rel in tax.CONFIGS.items():
        own = [c for c in cabinets if c.marketplace == marketplace and c.token]
        if not own:
            continue
        path = Path(project) / rel
        try:
            cfg, bom = tax._read(path)
        except FileNotFoundError:
            cfg, bom = {"period": {"from": DEFAULT_PERIOD_FROM}, "tax_percent": 0, "accounts": []}, False
        except (OSError, ValueError) as exc:
            raise FinanceError(f"Не удалось прочитать {rel}: {exc}") from exc
        before = json.dumps(cfg, ensure_ascii=False, sort_keys=True)
        accounts = cfg.setdefault("accounts", [])
        used = set()
        for cabinet in own:
            i = tax._match(cabinet, accounts, len(own))
            if i is None or i in used:
                names = {str(a.get("name") or "") for a in accounts}
                name = cabinet.name if cabinet.name not in names else f"{cabinet.name} ({cabinet.id})"
                accounts.append({"name": name})
                i = len(accounts) - 1
            used.add(i)
            account = accounts[i]
            account.update(_account_keys(cabinet), enabled=cabinet.enabled and cabinet.stats)
            if marketplace == "yandex" and not account.get("business_id") and not account.get("campaign_ids"):
                account["business_id"] = int(cabinet.client_id) if cabinet.client_id.isdigit() else None
            if cabinet.tax_percent is not None:
                rate = cabinet.tax_percent
                account["tax_percent"] = int(rate) if float(rate).is_integer() else rate
        for i, account in enumerate(accounts):
            if i not in used:
                account["enabled"] = False
        result[marketplace] = sum(1 for c in own if c.enabled and c.stats)
        if json.dumps(cfg, ensure_ascii=False, sort_keys=True) == before:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            shutil.copy2(path, path.with_name(path.name + ".bak"))
        tmp = path.with_name(path.name + ".tmp")
        text = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
        tmp.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
        os.replace(tmp, path)
    return result


def latest_report(project: Path) -> Path | None:
    """Самый свежий сводный ОПиУ по месяцам (без недельных, дневных и юнит-экономики)."""
    files = [p for p in project.glob("opiu_all_*.xlsx") if not p.name.startswith("~$")]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


class _XlsxSheet:
    def __init__(self, rows):
        self._rows = rows

    def iter_rows(self, values_only=True, **_):
        return iter(self._rows)


class _XlsxBook:
    """Минимальное чтение .xlsx стандартной библиотекой (значения ячеек), если openpyxl не установлен."""
    NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
          "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
          "p": "http://schemas.openxmlformats.org/package/2006/relationships"}

    def __init__(self, path: Path):
        import zipfile
        import xml.etree.ElementTree as ET
        self._zip = zipfile.ZipFile(path)
        self._ET = ET
        names = set(self._zip.namelist())
        self._shared = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(self._zip.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", self.NS):
                self._shared.append("".join(t.text or "" for t in si.iter(f"{{{self.NS['m']}}}t")))
        book = ET.fromstring(self._zip.read("xl/workbook.xml"))
        rels = ET.fromstring(self._zip.read("xl/_rels/workbook.xml.rels"))
        targets = {r.get("Id"): r.get("Target") for r in rels.findall("p:Relationship", self.NS)}
        self._sheets = {}
        for sheet in book.findall("m:sheets/m:sheet", self.NS):
            target = targets.get(sheet.get(f"{{{self.NS['r']}}}id"), "")
            target = target.lstrip("/")
            self._sheets[sheet.get("name")] = target if target.startswith("xl/") else "xl/" + target
        self.sheetnames = list(self._sheets)

    @staticmethod
    def _col(ref):
        n = 0
        for ch in ref:
            if not ch.isalpha():
                break
            n = n * 26 + ord(ch.upper()) - 64
        return n - 1

    def __getitem__(self, name):
        root = self._ET.fromstring(self._zip.read(self._sheets[name]))
        rows, m = [], "{" + self.NS["m"] + "}"
        for row in root.iter(m + "row"):
            idx = int(row.get("r", len(rows) + 1)) - 1
            while len(rows) < idx:
                rows.append(())
            cells = {}
            for c in row.findall(m + "c"):
                kind, v = c.get("t"), c.find(m + "v")
                if kind == "inlineStr":
                    value = "".join(t.text or "" for t in c.iter(m + "t"))
                elif v is None or v.text is None:
                    value = None
                elif kind == "s":
                    value = self._shared[int(v.text)]
                elif kind in ("str", "e"):
                    value = v.text
                elif kind == "b":
                    value = v.text == "1"
                else:
                    number = float(v.text)
                    value = int(number) if number.is_integer() and "." not in v.text and "E" not in v.text.upper() else number
                cells[self._col(c.get("r", "A"))] = None if value == "" else value
            width = max(cells) + 1 if cells else 0
            rows.append(tuple(cells.get(i) for i in range(width)))
        return _XlsxSheet(rows)

    def close(self):
        self._zip.close()


def _load_workbook(path: Path):
    try:
        from openpyxl import load_workbook
    except ImportError:
        load_workbook = None
    try:
        if load_workbook is None:
            return _XlsxBook(path)
        return load_workbook(path, data_only=True, read_only=True)
    except Exception as exc:
        raise FinanceError(f"Не удалось открыть {path.name}: {type(exc).__name__}") from exc


def parse_summary(ws, articles: set | None = None, detail: bool = False) -> dict:
    """Лист ОПиУ: «Свод» (расшифровка статей — по маркетплейсам) или лист площадки/кабинета.

    articles — статьи «Свода»: на листе площадки расшифровка — исходные строки отчёта маркетплейса,
    это всё, что не статья «Свода» (или строка с тем же названием сразу под своей статьёй).
    """
    rows = list(ws.iter_rows(values_only=True))
    header_index = next((i for i, r in enumerate(rows) if r and _text(r[0]) == "Статья"), None)
    if header_index is None:
        raise FinanceError("На листе «Свод» не найдена строка заголовка «Статья»")
    header = rows[header_index]
    title = _text(rows[0][0]) if rows and rows[0] else ""
    subtitle = _text(rows[1][0]) if len(rows) > 1 and rows[1] else ""
    period_cols, forecast = [], None
    for col, value in enumerate(header):
        name = _text(value)
        if col < 3 or not name:
            continue
        if name.lower().startswith("прогноз"):
            forecast = {"col": col, "title": name}
        else:
            period_cols.append((col, name))
    periods = [name for _, name in period_cols]

    out, section, parent, prev_article = [], "", None, None
    for r in rows[header_index + 1:]:
        if not r or r[0] is None:
            continue
        label = _text(r[0])
        values = [_num(r[c]) if c < len(r) else None for c, _ in period_cols]
        total = _num(r[1]) if len(r) > 1 else None
        pct = _num(r[2]) if len(r) > 2 else None
        fc = _num(r[forecast["col"]]) if forecast and forecast["col"] < len(r) else None
        has_numbers = total is not None or any(v is not None for v in values)
        if not has_numbers:
            if (label.isupper() and len(label) > 3
                    or label.upper().startswith(("СПРАВОЧНО", "ДОЛЯ ОТ ВЫРУЧКИ"))):
                # Заголовок раздела: ВЫРУЧКА, ДОЛЯ ОТ ВЫРУЧКИ, «СПРАВОЧНО (в итоги не входит)».
                section = label
                out.append({"kind": "section", "label": label})
            continue                                  # пояснения и пустые строки
        is_share = section.startswith("ДОЛЯ") or label.endswith("% от выручки")
        is_detail = (label in MARKETPLACE_NAMES if articles is None
                     else label not in articles or label == prev_article)
        prev_article = None
        if is_detail and parent is not None and not is_share:
            kind = "detail"
        elif is_share:
            kind = "share"
        elif label.startswith(TOTAL_PREFIXES):
            kind = "total"
        else:
            kind = "article"
        if kind == "article":
            parent = prev_article = label
        out.append({"kind": kind, "label": label, "section": section, "total": total, "pct": pct,
                    "values": values, "forecast": fc, "parent": parent if kind == "detail" else None})
    kpi = {}
    for key, label in KPI_LABELS.items():
        row = next((x for x in out if x["kind"] != "detail" and x.get("label") == label), None)
        if row:
            kpi[key] = {"total": row["total"], "last": row["values"][-1] if row["values"] else None,
                        "forecast": row["forecast"]}
    revenue = (kpi.get("revenue") or {}).get("total")
    profit = (kpi.get("profit") or {}).get("total")
    kpi["margin"] = {"total": profit / revenue if revenue and profit is not None else None}
    summary = {"title": title, "subtitle": subtitle, "periods": periods,
               "forecast_title": forecast["title"] if forecast else None, "rows": out, "kpi": kpi}
    if detail:
        key_row = rows[header_index - 1] if header_index else ()
        summary["period_keys"] = [_text(key_row[col]) if col < len(key_row) else "" for col, _ in period_cols]
    return summary


def parse_control(ws) -> list[dict]:
    rows = list(ws.iter_rows(values_only=True))
    out = []
    for r in rows[1:]:
        if not r or not any(v is not None for v in r[:5]):
            continue
        cells = list(r[:5]) + [None] * (5 - len(r[:5]))
        mp, cabinet, metric, value, status = (_text(cells[0]), _text(cells[1]), _text(cells[2]), cells[3], _text(cells[4]))
        if not metric and not mp:
            continue
        out.append({"marketplace": mp, "cabinet": cabinet, "metric": metric,
                    "value": value if isinstance(value, (int, float, str)) or value is None else str(value),
                    "status": status, "problem": status.upper() not in OK_STATUSES})
    return out


def parse_goods(ws, limit: int | None = None, *, by_marketplace: bool = False) -> dict:
    # read_only workbooks stream rows: never materialize the full goods sheet.
    rows = iter(ws.iter_rows(values_only=True))
    header = None
    for _ in range(10):
        row = next(rows, None)
        if row is None:
            break
        if any(_text(v) == "Артикул" for v in row):
            header = [_text(v) for v in row]
            break
    if header is None:
        return {"header": [], "rows": []}
    while header and not header[-1]:
        header.pop()
    width = len(header)
    items = []
    counts = {}
    mp_col = header.index("Маркетплейс") if "Маркетплейс" in header else None
    for r in rows:
        if not r or all(v is None for v in r[:width]):
            continue
        if limit and by_marketplace and mp_col is not None:
            mp = _text(r[mp_col]) if mp_col < len(r) else ""
            # Preserve the first 200 overall and the first 200 per filter scope.
            # Unknown marketplace labels cannot grow the in-memory cache.
            if len(items) >= limit and (mp not in MARKETPLACE_NAMES or counts.get(mp, 0) >= limit):
                continue
            counts[mp] = counts.get(mp, 0) + 1
        items.append([v if isinstance(v, (int, float, str)) or v is None else str(v) for v in r[:width]])
        if limit and len(items) >= limit and (not by_marketplace or mp_col is None):
            break
        if limit and by_marketplace and all(counts.get(mp, 0) >= limit for mp in MARKETPLACE_NAMES):
            break
    return {"header": header, "rows": items}


def parse_views(wb, articles: set, grain: str = "") -> tuple[dict, list[dict]]:
    """Листы ОПиУ площадок и кабинетов → ({ключ: свод}, [кабинеты отчёта]).

    Ключ «Ozon» — площадка целиком, «Ozon|Еврозоо» — кабинет. У площадки с одним кабинетом лист один
    («ОПиУ Ozon — Еврозоо»): он и площадка, и кабинет. При нескольких кабинетах — лист «ОПиУ Ozon» и листы
    кабинетов.
    """
    views, cabinets = {}, []
    if grain:
        prefix = f"_{grain}_"
        names = [name for name in wb.sheetnames if name.startswith(prefix) and name != prefix + SUMMARY_SHEET]
    else:
        reserved = (SUMMARY_SHEET, CONTROL_SHEET, GOODS_SHEET)
        prefixes = tuple(f"_{g}_" for g in DETAIL_GRAINS)
        names = [name for name in wb.sheetnames if name not in reserved and not name.startswith(prefixes)]
    for name in names:
        ws = wb[name]
        first = next(iter(ws.iter_rows(max_row=1, values_only=True)), ())
        m = SHEET_TITLE.match(_text(first[0]) if first else "")
        if not m:
            continue
        mp, cab = m.group(1), m.group(2)
        try:
            view = parse_summary(ws, articles, detail=bool(grain))
        except FinanceError:
            continue
        if cab:
            key = f"{mp}|{cab}"
            if key not in views:
                views[key] = view
                cabinets.append({"key": key, "marketplace": mp, "cabinet": cab})
        else:
            views[mp] = view
    for mp in dict.fromkeys(c["marketplace"] for c in cabinets):
        own = [c for c in cabinets if c["marketplace"] == mp]
        if mp not in views and len(own) == 1:
            views[mp] = views[own[0]["key"]]
    return views, cabinets


def cabinet_options(report_cabinets: list[dict], project: Path | None, panel_cabinets) -> list[dict]:
    """Кабинеты отчёта с юрлицом и id кабинета панели (сопоставление — как у ставки налога, tax._match)."""
    from app.services import tax

    panel, by_name = {}, {}
    for c in panel_cabinets:
        same = sum(1 for x in panel_cabinets if x.marketplace == c.marketplace)
        account = tax.opiu_rate(project, c, same)["account"]
        if account:
            panel.setdefault((REPORT_MP.get(c.marketplace), account), c)
        by_name.setdefault((REPORT_MP.get(c.marketplace), tax._norm(c.name)), c)   # нет конфига — по названию
    out = []
    for item in report_cabinets:
        c = (panel.get((item["marketplace"], item["cabinet"]))
             or by_name.get((item["marketplace"], tax._norm(item["cabinet"]))))
        out.append({**item, "legal_name": c.legal_name if c else "", "panel_id": c.id if c else "",
                    "panel_name": c.name if c else ""})
    return out


def report_view(data: dict, key: str = "") -> dict:
    """Отчёт под выбранный кабинет: свод (плашки и таблица), «Контроль» и «Товары» только по нему.

    key: "" — все кабинеты, «Ozon» — площадка, «Ozon|Еврозоо» — кабинет. Неизвестный ключ — все кабинеты.
    """
    views = data.get("views") or {}
    control = data.get("control") or []
    summary_all = data.get("summary") or {}
    kpi_all = summary_all.get("kpi") or {}
    reasons = []
    for row in control:
        if row.get("problem"):
            text = " ".join(str(row.get(x) or "") for x in ("metric", "status"))
            if any(x in text.lower() for x in ("api", "кэш", "кеш", "нет в отч", "не ответ", "ошиб")):
                reasons.append(f"{row.get('marketplace') or ''} {row.get('cabinet') or ''}: {text}".strip())
    cogs = (kpi_all.get("cogs") or {}).get("total")
    if cogs is None or cogs == 0:
        reasons.append("Себестоимость не загружена или равна нулю")
    quality = {"level": "reliable" if not reasons else "partial", "reliable": not reasons,
               "reasons": reasons[:20]}
    if key not in views:
        key = ""
    out = {k: v for k, v in data.items() if k not in ("views", "detail")}
    out["detail"] = {g: summary for g, views in data.get("detail", {}).items() if (summary := views.get(key))}
    goods = data["goods"]
    if not key:
        out["goods"] = {**goods, "rows": goods["rows"][:GOODS_LIMIT], "scope": "Все маркетплейсы"}
        return {**out, "selected": "", "quality": quality}
    mp, _, cab = key.partition("|")
    summary = dict(views[key])
    period = summary["subtitle"].split(". Строки")[0].rstrip(".")
    summary["subtitle"] = f"{period}. {mp} — " + (f"кабинет {cab}." if cab else "все кабинеты.")
    out["summary"] = summary
    out["control"] = [r for r in data["control"] if not r["marketplace"] or (
        r["marketplace"] == mp and (not cab or r["cabinet"] in (cab, "", "—")))]
    i_mp = goods["header"].index("Маркетплейс") if "Маркетплейс" in goods["header"] else None
    rows = [r for r in goods["rows"] if i_mp is None or r[i_mp] == mp]
    out["goods"] = {**goods, "rows": rows[:GOODS_LIMIT], "scope": mp}
    return {**out, "selected": key, "quality": quality}


_cache: dict = {}


def read_report(path: Path) -> dict:
    stamp = path.stat().st_mtime
    cached = _cache.get(str(path))
    if cached and cached[0] == stamp:
        return cached[1]
    wb = _load_workbook(path)
    try:
        if SUMMARY_SHEET not in wb.sheetnames:
            raise FinanceError(f"В файле {path.name} нет листа «{SUMMARY_SHEET}»")
        summary = parse_summary(wb[SUMMARY_SHEET])
        views, cabinets = parse_views(wb, pnl_articles(summary))
        detail = {}
        for grain in DETAIL_GRAINS:
            name = f"_{grain}_{SUMMARY_SHEET}"
            if name not in wb.sheetnames:
                continue
            variant = parse_summary(wb[name], detail=True)
            variant_views, _ = parse_views(wb, pnl_articles(variant), grain)
            detail[grain] = {"": variant, **variant_views}
        data = {"summary": summary, "views": views, "cabinets": cabinets,
                "detail": detail,
                "control": parse_control(wb[CONTROL_SHEET]) if CONTROL_SHEET in wb.sheetnames else [],
                "goods": parse_goods(wb[GOODS_SHEET], GOODS_LIMIT, by_marketplace=True)
                         if GOODS_SHEET in wb.sheetnames else {"header": [], "rows": []},
                "file": path.name, "updated_at": datetime.fromtimestamp(stamp).isoformat(timespec="minutes")}
    finally:
        wb.close()
    _cache.clear()
    _cache[str(path)] = (stamp, data)
    return data


def pnl_articles(summary):
    return {r["label"] for r in summary["rows"] if r["kind"] not in ("detail", "section")}


class ReportRunner:
    """Пересборка ОПиУ в фоне: один запуск за раз, вывод скрипта сохраняется для панели."""

    def __init__(self, status_path: Path | None = None):
        self.lock = threading.Lock()
        self.process: subprocess.Popen | None = None
        self.run_lock: BinaryIO | None = None
        self.stop_requested = False
        self.log: deque[str] = deque(maxlen=400)
        self.status_path = Path(status_path or "data/finance_status.json")
        self.state = self._idle_state()
        self.last_pnl = self._snapshot()

    @staticmethod
    def _idle_state() -> dict:
        return {"status": "idle", "mode": None, "marketplace": None, "cabinet": None, "started_at": None,
                "finished_at": None, "code": None, "cabinets": {}, "warnings": [], "message": ""}

    def _snapshot(self, limit: int = 60) -> dict:
        return {**self.state, "log": list(self.log)[-limit:]}

    def try_run_lock(self) -> BinaryIO | None:
        """Reserve access to the finance cache across workers until the file is closed."""
        self.status_path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.status_path.with_suffix(".lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                return None
            raise
        return handle

    def _load_state(self, *, recover: bool = False):
        try:
            saved = json.loads(self.status_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                self.state.update({k: saved[k] for k in self.state if k in saved})
                self.log.clear()
                self.log.extend(str(x) for x in saved.get("log", [])[-400:])
                if self.state["mode"] == "unit":
                    pnl = saved.get("last_pnl")
                    self.last_pnl = pnl if isinstance(pnl, dict) else {**self._idle_state(), "log": []}
                interrupted = self.state.get("status") == "running" or (
                    self.state.get("status") == "error" and self.state.get("code") == -15
                )
                if interrupted and recover:
                    for item in self.state.setdefault("cabinets", {}).values():
                        if item.get("status") == "loading":
                            item.update(status="interrupted", message="Сборка прервана")
                    self.state.update(status="interrupted", finished_at=time.time(), code=-15)
                elif self.state.get("status") == "done":
                    selected = self.state.get("cabinet")
                    for name, item in self.state.setdefault("cabinets", {}).items():
                        if item.get("status") != "loading":
                            continue
                        if selected and name == selected and self.state.get("code") == 0:
                            item.update(status="complete", message="Загрузка завершена")
                        else:
                            item.update(status="cache", message="Сохранено из кэша")
                if interrupted and recover:
                    self._persist()
        except (OSError, ValueError, TypeError):
            pass

    def _persist(self):
        payload = self._snapshot(limit=400)
        if self.state["mode"] == "unit":
            payload["last_pnl"] = self.last_pnl
        try:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.status_path.with_suffix(self.status_path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.status_path)
        except OSError:
            pass

    @staticmethod
    def _cabinet_line(line: str) -> tuple[str, dict] | None:
        # Only explicit ``[кабинет]`` prefixes are cabinet events.  Generic script
        # output (paths, timings and JSON files) must not become fake cabinet names.
        m = re.match(r"\s*\[([^\]]+)\]", line)
        if not m:
            return None
        name = m.group(1).strip()
        if (not name or name.lower().endswith((".json", ".csv"))
                or name.lower() in {"api", "загрузка", "данные", "времени"}):
            return None
        if name.lower().startswith(("api ", "загрузка", "из кэша", "данные ")):
            name = ""
        if not name:
            return None
        low = line.lower()
        state = "loading"
        if "429" in low or "не ответ" in low or "ошиб" in low or "error" in low:
            state = "api_error"
        elif "нет в отч" in low or "пропущ" in low or "skip" in low:
            state = "skipped"
        elif "кэш" in low or "cache" in low:
            state = "cache"
        elif "готов" in low or "заверш" in low or "строк" in low:
            state = "complete"
        rows = None
        rm = re.search(r"(\d[\d\s]*)\s*строк", line, re.I)
        if rm:
            rows = int(rm.group(1).replace(" ", ""))
        return name, {"status": state, "message": line, **({"rows": rows} if rows is not None else {})}

    def _refresh_status(self):
        if self.run_lock is None:
            self._load_state()
            if self.state["status"] == "running" or (
                self.state["status"] == "error" and self.state["code"] == -15
            ):
                run_lock = self.try_run_lock()
                if run_lock is not None:
                    with run_lock:
                        # Reload under the lock in case the owner finished meanwhile.
                        self._load_state(recover=True)

    def status(self) -> dict:
        with self.lock:
            self._refresh_status()
            return self._snapshot()

    def pnl_status(self, *, show_busy: bool = False) -> dict:
        with self.lock:
            self._refresh_status()
            if self.state["mode"] != "unit":
                return self._snapshot()
            if show_busy and self.state["status"] == "running":
                return {**self._idle_state(), "status": "running", "log": [],
                        "message": "Собирается юнит-экономика. Дождитесь окончания."}
            return {**self.last_pnl}

    def start(self, project: Path, python: str, mode: str, note: str = "", marketplace: str | None = None,
              cabinet: str | None = None) -> dict:
        with self.lock:
            if self.run_lock is not None:
                raise FinanceError("Отчёт уже собирается. Дождитесь окончания.")
            cmd = [python or sys.executable, str(Path(finance_worker.__file__).resolve())]
            if mode == "penalties":
                cmd += ["Wildberries/wb_finance.py", "--refresh-cache-only", "--no-excel"]
            else:
                cmd += ["opiu_all.py"]
                cmd += ["--only-unit", "--from-cache"] if mode == "unit" else ["--no-unit"]
            if mode == "cache":
                cmd += ["--from-cache", "--fill-missing"]   # чего нет в кэше — загрузить из API
            elif mode == "reload":
                cmd += ["--reload"]   # WB: все недели заново (full догружает к кэшу только новые)
            if marketplace:
                cache_for = ",".join(key for key in ("wb", "ym", "ozon") if key != marketplace)
                cmd += ["--cache-for", cache_for]
            if cabinet:
                cmd += ["--cabinet", cabinet]
            env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
            try:
                run_lock = self.try_run_lock()
            except OSError as exc:
                raise FinanceError(f"Не удалось заблокировать запуск ОПиУ: {exc}") from exc
            if run_lock is None:
                raise FinanceError("Отчёт уже собирается или обновляется индекс штрафов. Дождитесь окончания.")
            try:
                finance_worker.check_resources(project, finance_worker.Limits.configured())
            except (OSError, ValueError) as exc:
                run_lock.close()
                raise FinanceError(str(exc)) from exc
            if mode == "unit":
                # Capture the last P&L status while no other build can replace it.
                self._load_state(recover=True)
                if self.state["mode"] != "unit":
                    self.last_pnl = self._snapshot()
            # On Unix the child retains the lock if the serving worker exits unexpectedly.
            process_options = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                               else {"pass_fds": (run_lock.fileno(),), "start_new_session": True})
            try:
                self.process = subprocess.Popen(cmd, cwd=project, env=env, stdout=subprocess.PIPE,
                                                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                                errors="replace", **process_options)
            except OSError as exc:
                run_lock.close()
                raise FinanceError(f"Не удалось запустить Python ({cmd[0]}): {exc}") from exc
            self.run_lock = run_lock
            self.log.clear()
            self.stop_requested = False
            if note:
                self.log.append(note)
            self.state = {"status": "running", "mode": mode, "marketplace": marketplace, "cabinet": cabinet,
                          "started_at": time.time(), "finished_at": None, "code": None,
                          "cabinets": {}, "warnings": [], "message": ""}
            self._persist()
        threading.Thread(target=self._pump, daemon=True).start()
        return self.status()

    def _pump(self):
        process = self.process
        try:
            with process.stdout as output:
                self._read_output(output)
        finally:
            code = process.wait()
            with self.lock:
                try:
                    self._finish(code)
                finally:
                    self.run_lock.close()
                    self.run_lock = None

    def _read_output(self, output):
        for line in output:
            line = line.rstrip()
            if line:
                with self.lock:
                    self.log.append(line)
                    if line.startswith(finance_worker.ERROR_PREFIX):
                        self.state["message"] = line[len(finance_worker.ERROR_PREFIX):]
                    parsed = self._cabinet_line(line)
                    if parsed:
                        name, item = parsed
                        self.state.setdefault("cabinets", {})[name] = {**self.state["cabinets"].get(name, {}), **item}
                        if item["status"] in ("api_error", "skipped"):
                            self.state.setdefault("warnings", []).append(line)
                    self._persist()

    def _finish(self, code):
        interrupted = self.stop_requested or code in (-15, 130)
        if code and self.state.get("message"):
            for item in self.state.setdefault("cabinets", {}).values():
                if item.get("status") in ("loading", "complete"):
                    item.update(status="interrupted", message=self.state["message"])
        elif interrupted:
            # A terminated worker must not leave its last cabinet marked as loading.
            for item in self.state.setdefault("cabinets", {}).values():
                if item.get("status") == "loading":
                    item.update(status="interrupted", message="Сборка прервана")
        else:
            # A script can finish without an explicit terminal line for every
            # cabinet. Cache baseline entries are complete as cache; the
            # selected scoped cabinet gets the actual run result.
            selected = self.state.get("cabinet")
            for name, item in self.state.setdefault("cabinets", {}).items():
                if item.get("status") != "loading":
                    continue
                if selected and name == selected:
                    item.update(status="complete" if code == 0 else "api_error",
                                message="Загрузка завершена" if code == 0 else "Ошибка API")
                else:
                    item.update(status="cache", message="Сохранено из кэша")
        self.state.update(status="interrupted" if interrupted else ("done" if code == 0 else "error"),
                          code=code, finished_at=time.time())
        self._persist()

    def stop(self):
        with self.lock:
            process = self.process
            if process and process.poll() is None:
                self.stop_requested = True
                process.terminate()
