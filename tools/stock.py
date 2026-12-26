"""Хмарне оновлення наявності (запускається в GitHub Actions за розкладом, 24/7, без комп'ютера).

Читає stock_map.json (товари «до вивантаження», його публікує програма), завантажує фіди постачальників за посиланнями
з секрету SUPPLIER_FEEDS ({"код_постачальника": "https://..."}) і пише prom-stock.yml: наявність, кількість і ціну
лише цих товарів. Prom забирає prom-stock.yml за посиланням з автооновленням (лише ціна й наявність).
Якщо задано секрет PROM_TOKEN, наявність ще й одразу записується в кабінет через API.

Захист: недоступний, порожній або обрізаний (менше 70 % від минулого разу) фід постачальника не змінює наявність
його товарів; запуск завершується помилкою, і GitHub надсилає власнику лист. Лише стандартна бібліотека Python.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

SHRINK = 0.7
UA = "Mozilla/5.0 (compatible; PivObertaStock/1.0)"


def _num(t):
    try:
        return float(str(t).replace(",", ".").strip())
    except (TypeError, ValueError):
        return None


def parse_feed(data: bytes) -> dict:
    """{sku: (available, qty)} з YML/XML постачальника. Кодування береться з заголовка (cp1251 теж)."""
    root = ET.fromstring(data)
    out = {}
    for o in root.iter():
        if o.tag not in ("offer", "item"):
            continue
        sku = o.get("id") or (o.findtext("vendorCode") or "").strip()
        if not sku:
            continue
        q = None
        for tag in ("quantity_in_stock", "stock_quantity", "quantity"):
            if o.findtext(tag) is not None:
                q = _num(o.findtext(tag))
                break
        av = (o.get("available") or o.findtext("available") or "true").strip().lower() not in ("false", "0", "no")
        out[sku] = (av and (q is None or q > 0), int(q) if q is not None else None)
    return out


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def build_yml(items: list[dict]) -> str:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    rows = []
    for it in items:
        rows.append(f'<offer id="{escape(it["id"])}" available="{"true" if it["available"] else "false"}">'
                    f'<name>{escape(it.get("name", ""))}</name>'
                    + (f'<price>{it["price"]}</price><currencyId>UAH</currencyId>' if it.get("price") else "")
                    + (f'<quantity_in_stock>{it["qty"]}</quantity_in_stock>' if it.get("qty") is not None else "")
                    + "</offer>")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<yml_catalog date="{now}"><shop><name>Piv Oberta</name><currencies><currency id="UAH" rate="1"/></currencies>'
            "<offers>\n" + "\n".join(rows) + "\n</offers></shop></yml_catalog>\n")


def prom_update(token: str, items: list[dict]) -> dict:
    done, errors = 0, {}
    body = [{"id": it["id"], "presence": "available" if it["available"] else "not_available",
             **({"quantity_in_stock": it["qty"]} if it.get("qty") is not None else {})} for it in items]
    for i in range(0, len(body), 50):
        req = urllib.request.Request("https://my.prom.ua/api/v1/products/edit_by_external_id",
                                     data=json.dumps(body[i:i + 50]).encode(), method="POST",
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            res = json.loads(r.read().decode())
        done += len(res.get("processed_ids", []))
        errors.update(res.get("errors") or {})
    return {"processed": done, "errors": len(errors)}


def run(root: Path, feeds: dict, token: str = "") -> int:
    m = json.loads((root / "stock_map.json").read_text(encoding="utf-8"))
    state_p = root / "stock_state.json"
    state = json.loads(state_p.read_text(encoding="utf-8")) if state_p.exists() else {}
    prev_p = root / "prom-stock.yml"
    prev = {}
    if prev_p.exists():           # минулий стан: для постачальника зі збоєм лишаємо як було
        for o in ET.fromstring(prev_p.read_bytes()).iter("offer"):
            q = o.findtext("quantity_in_stock")
            prev[o.get("id")] = (o.get("available") == "true", int(q) if q else None)
    errors, report = [], {}
    stocks = {}
    for code in {it["supplier"] for it in m["items"]}:
        url = feeds.get(code)
        if not url:
            errors.append(f"{code}: немає посилання на фід у секреті SUPPLIER_FEEDS")
            continue
        try:
            st = parse_feed(fetch(url))
        except Exception as e:
            msg = str(e).replace(url, "<посилання>")          # посилання на фід секретне: не пишемо його в публічний звіт
            errors.append(f"{code}: фід недоступний або битий ({type(e).__name__}: {msg[:120]})")
            continue
        last = state.get(code, {}).get("count") or m.get("supplier_counts", {}).get(code)
        if not st or (last and len(st) < last * SHRINK):
            errors.append(f"{code}: у фіді {len(st)} товарів, а минулого разу {last}: схоже на обрізаний фід, наявність не змінюю")
            continue
        stocks[code] = st
        state[code] = {"count": len(st), "at": datetime.now(timezone.utc).isoformat(timespec="minutes")}
    out = []
    for it in m["items"]:
        st = stocks.get(it["supplier"])
        if st is None:
            av, q = prev.get(it["id"], (it.get("available", True), it.get("qty")))
        else:
            av, q = st.get(it["sku"], (False, 0))
            if q is not None and it.get("reserve"):
                q = max(0, q - it["reserve"])
                av = av and q > 0
        out.append({**it, "available": av, "qty": q})
    report["items"] = len(out)
    report["available"] = sum(1 for x in out if x["available"])
    prev_p.write_text(build_yml(out), encoding="utf-8")
    if token:
        try:
            report["prom"] = prom_update(token, out)
        except Exception as e:
            errors.append(f"Prom API: {str(e).replace(token, '***')[:150]}")
    state["last_run"] = {"at": datetime.now(timezone.utc).isoformat(timespec="minutes"), **report, "errors": errors}
    state_p.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(state["last_run"], ensure_ascii=False))
    return 1 if errors else 0


if __name__ == "__main__":
    feeds = json.loads(os.environ.get("SUPPLIER_FEEDS") or "{}")
    sys.exit(run(Path.cwd(), feeds, os.environ.get("PROM_TOKEN", "").strip()))
