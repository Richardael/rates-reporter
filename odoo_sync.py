#!/usr/bin/env python3
"""Carga en Odoo las tasas BCV USD, BCV EUR y Binance P2P (compra y venta).

- Registra una fila en el modelo x_tasa_cambio ("Tasas de cambio") con las 4 tasas.
- Escribe las tasas contables (res.currency.rate) en todas las empresas activas, sobrescribiendo la del mismo dia:
  - por defecto, BCV USD/EUR con fecha = fecha valor del BCV;
  - en las empresas de BINANCE_RATE_COMPANY_IDS, el bolivar a Binance compra con fecha = hoy (hora Venezuela);
    el EUR mantiene la relacion EUR/USD del BCV. La ultima ejecucion del dia deja la tasa del dia.

Variables de entorno: ODOO_BASE_URL, ODOO_DATABASE, ODOO_API_KEY, TIMEZONE (America/Caracas),
BINANCE_RATE_COMPANY_IDS (ids separados por coma; vacio = todas con BCV).
Uso: python odoo_sync.py [--dry-run]
"""

import argparse
import os
import sys
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import pytz
from dotenv import load_dotenv

from src.logger import setup_logger
from src.odoo_client import OdooClient
from src.providers import bcv, binance_p2p

load_dotenv()

TIMEZONE = os.environ.get("TIMEZONE", "America/Caracas")
BCV_CURRENCY = "VEF"  # En esta base el bolivar es la moneda "VEF" (Bolivar Soberano)
ALL_COMPANIES_CONTEXT = {"active_test": False}
BINANCE_RATE_COMPANY_IDS = {int(x) for x in os.environ.get("BINANCE_RATE_COMPANY_IDS", "").split(",") if x.strip()}

logger = setup_logger("odoo_sync")


def company_rates(bs_per: Dict[str, float], company_currency: str) -> Dict[str, float]:
    """Tasa contable de cada moneda para una empresa: unidades de la moneda por 1 unidad de la moneda de la empresa."""
    base = bs_per[company_currency]
    return {name: base / value for name, value in bs_per.items() if name != company_currency}


def fetch_binance(trade_type: str) -> Optional[float]:
    try:
        return binance_p2p.fetch_p2p_rate(trade_type=trade_type, rows=10, aggregation="median").promedio
    except Exception as e:  # noqa: BLE001 - una tasa caida no debe impedir cargar las demas
        logger.error(f"Binance {trade_type}: {e}")
        return None


def rate_plan(company_id: int, bcv_rates: Optional[bcv.BcvRates], compra: Optional[float], today: date) -> Optional[Tuple[str, Dict[str, float]]]:
    """Fecha y Bs por unidad de cada moneda que se usan como tasa contable de la empresa (None si no hay tasa)."""
    if company_id in BINANCE_RATE_COMPANY_IDS:
        if not compra:
            return None
        bs_per = {BCV_CURRENCY: 1.0, "USD": compra}
        if bcv_rates:
            bs_per["EUR"] = compra * bcv_rates.eur / bcv_rates.usd  # EUR/USD del BCV
        return today.isoformat(), bs_per
    if not bcv_rates:
        return None
    return bcv_rates.fecha_valor.isoformat(), {BCV_CURRENCY: 1.0, "USD": bcv_rates.usd, "EUR": bcv_rates.eur}


def anclajes_rotos(filas: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Las filas de la MONEDA DE LA EMPRESA cuyo `rate` no es 1.

    En Odoo 19 (`res.currency.rate`):

        company_rate = rate / last_rate[empresa]

    donde `last_rate[empresa]` es la fila mas RECIENTE de la MONEDA DE LA
    EMPRESA (si no hay, vale 1). Ese valor es el ANCLAJE: multiplica TODAS
    las tasas de la empresa.

    Una fila de la moneda de la empresa con `rate` = 1 es la fila de
    referencia (1 USD = 1 USD). Si su `rate` vale otra cosa (por ejemplo la
    INVERSA de la tasa de ese dia), el anclaje multiplica todas las tasas de
    la empresa por ese factor.

    Eso fue lo que paso en Corporacion Garmont (33): una fila de USD del
    21/07/2026 con `rate` = 0,0013564287942704448 (la inversa de la tasa de
    ese dia) dejo el anclaje en 0,00135643, y las 109 filas de VEF/EUR
    quedaron con el `rate` multiplicado por ese factor (1,44867 en vez de
    1068). La contabilidad (`company_rate`) no se rompio nunca.

    Odoo usa la fila MAS RECIENTE por fecha, asi que solo se avisa si la
    mas reciente es la que esta rota: si la mas reciente vale 1, el anclaje
    es 1 y todo esta bien (las filas anteriores da igual).

    Se devuelven las filas IMPLICADAS (las que no valen 1), para poder decir
    en el aviso cual es la que hay que arreglar.
    """
    if not filas:
        return []
    mas_reciente = max(filas, key=lambda f: str(f["name"]))
    if abs(float(mas_reciente["rate"]) - 1.0) <= 1e-12:
        return []
    return [f for f in filas if abs(float(f["rate"]) - 1.0) > 1e-12]


def avisos_de_la_tasa(
    empresa: str,
    moneda: str,
    dia: str,
    fila: Dict[str, Any],
    valor_bcv: float,
    anclas: Optional[List[Dict[str, Any]]] = None,
) -> List[str]:
    """Lo que hay que avisar de una tasa recien escrita en Odoo (vacio si esta bien).

    Odoo guarda DOS cosas en cada fila de `res.currency.rate`:

    - `rate`: la tasa CRUDA (la columna que se guarda).
    - `company_rate`: la tasa RELATIVA a la moneda de la empresa (campo
      CALCULADO). Es la que usa Odoo para convertir, asi que es la que no
      puede quedar mal.

    `company_rate` sale de `rate` dividida por el ANCLAJE de la empresa (ver
    `anclajes_rotos`). Si el anclaje no es 1, todas las tasas de la empresa
    quedan multiplicadas por ese error: la contabilidad sigue bien, pero el
    `rate` deja de ser la tasa del BCV.

    Por eso, despues de escribir, se relee la fila y se compara:

      - si la tasa contable NO es la del BCV, es que la escritura no se
        aplico (o que el anclaje esta roto y Odoo rehizo el calculo);
      - si la tasa cruda NO coincide con la contable, el anclaje esta roto.
    """

    contable = float(fila.get("company_rate") or 0.0)
    cruda = float(fila.get("rate") or 0.0)
    margen = max(1e-6, abs(valor_bcv) * 1e-9)

    if abs(contable - valor_bcv) > margen:
        return [
            f"{empresa}: la tasa contable de {moneda} del {dia} quedo en {contable:.8f} y no en "
            f"la del BCV ({valor_bcv:.8f}): no se ha podido escribir."
        ]
    if abs(cruda - contable) > margen:
        factor = cruda / contable if contable else 0.0
        detalle = ""
        if anclas:
            detalle = " La fila que lo ancla es " + ", ".join(
                f"#{a['id']} ({a['name']}, rate={float(a['rate']):.8f})" for a in anclas
            ) + "."
        return [
            f"{empresa}: el 'rate' de {moneda} del {dia} es {cruda:.8f} y no coincide con su "
            f"tasa contable ({contable:.8f}): el ANCLAJE de la empresa esta roto (factor "
            f"{factor:.8f}). La contabilidad sigue bien, pero el 'rate' ya no es la tasa del "
            f"BCV: hay que ejecutar la reparacion de tasas "
            f"(backend/scripts/reparar-tasas-vef-garmont.ts).{detalle}"
        ]
    return []


def upsert_rates(odoo: OdooClient, bcv_rates: Optional[bcv.BcvRates], compra: Optional[float], today: date, dry_run: bool) -> list:
    notes = []
    currencies = {c["name"]: c["id"] for c in odoo.search_read("res.currency", [["name", "in", [BCV_CURRENCY, "USD", "EUR"]]], ["name"], ALL_COMPANIES_CONTEXT)}
    # Solo empresas activas: Odoo rechaza escribir con una empresa archivada en allowed_company_ids.
    companies = odoo.search_read("res.company", [["active", "=", True]], ["name", "currency_id"], ALL_COMPANIES_CONTEXT)

    for company in companies:
        company_currency = company["currency_id"][1]
        nuevas: list = []
        plan = rate_plan(company["id"], bcv_rates, compra, today)
        if plan is None:
            notes.append(f"{company['name']}: sin tasa ({'Binance' if company['id'] in BINANCE_RATE_COMPANY_IDS else 'BCV'} no disponible), se mantiene la anterior")
            continue
        day, bs_per = plan
        if company_currency not in bs_per:
            notes.append(f"{company['name']}: moneda {company_currency} no soportada, omitida")
            continue
        context = {"allowed_company_ids": [company["id"]], "active_test": False}
        # El ANCLAJE de la empresa: la fila mas reciente de su MONEDA. Si su
        # `rate` no es 1, multiplica TODAS las tasas de la empresa (ver
        # `anclajes_rotos`). Se mira UNA vez por empresa, antes de escribir.
        try:
            filas_moneda = odoo.search_read(
                "res.currency.rate",
                [["currency_id", "=", company["currency_id"][0]], ["company_id", "=", company["id"]]],
                ["id", "name", "rate"],
                context,
            )
            anclas = anclajes_rotos(filas_moneda)
            if anclas:
                mas_reciente = max(anclas, key=lambda f: str(f["name"]))
                notes.append(
                    f"{company['name']}: el ANCLAJE de la empresa esta roto: la fila mas "
                    f"reciente de su moneda (#{mas_reciente['id']}, {mas_reciente['name']}) "
                    f"tiene 'rate' = {float(mas_reciente['rate']):.8f} en vez de 1. Eso "
                    f"multiplica TODAS las tasas de la empresa por ese factor: la "
                    f"contabilidad sigue bien, pero el 'rate' deja de ser la tasa del BCV. "
                    f"Hay que ejecutar la reparacion de tasas "
                    f"(backend/scripts/reparar-tasas-vef-garmont.ts)."
                )
        except Exception as e:  # noqa: BLE001 - una comprobacion fallida no debe parar la carga
            logger.warning(f"{company['name']}: no se pudo comprobar el anclaje de la empresa: {e}")
            anclas = []
        for currency, value in company_rates(bs_per, company_currency).items():
            currency_id = currencies.get(currency)
            if not currency_id:
                notes.append(f"moneda {currency} no existe en Odoo")
                continue
            # En empresas a Binance, las tasas con fecha posterior (fecha valor BCV adelantada) tambien se igualan
            op = ">=" if company["id"] in BINANCE_RATE_COMPANY_IDS else "="
            existing = odoo.search_read(
                "res.currency.rate",
                [["currency_id", "=", currency_id], ["company_id", "=", company["id"]], ["name", op, day]],
                ["id", "name", "company_rate"],
                context,
            )
            same_day = [r for r in existing if r["name"] == day]
            logger.info(f"{company['name']}: {'actualiza' if same_day else 'crea'} {currency} {day} = {value:.8f}")
            nuevas = [r["id"] for r in existing]
            if dry_run:
                continue
            if existing:
                odoo.write("res.currency.rate", [r["id"] for r in existing], {"company_rate": value}, context)
            if not same_day:
                nuevo_id = odoo.create("res.currency.rate", {"currency_id": currency_id, "company_id": company["id"], "name": day, "company_rate": value}, context)
                nuevas.append(nuevo_id)

            # ── LA COMPROBACION (02/12/2026) ──────────────────────────────────
            #
            # Se relee lo que se acaba de escribir y se comprueba que la tasa
            # que ha quedado en Odoo es la del BCV. Si no lo es, se AVISA (con
            # el motivo y lo que hay que hacer) en vez de que el fallo pase en
            # silencio.
            #
            # Una comprobacion que falle NO puede parar la carga: si falla, se
            # avisa en el log y se sigue.
            try:
                leidas = odoo.search_read(
                    "res.currency.rate",
                    [["id", "in", nuevas]],
                    ["rate", "company_rate"],
                    context,
                )
                for l in leidas:
                    notes.extend(avisos_de_la_tasa(company["name"], currency, day, l, value, anclas))
            except Exception as e:  # noqa: BLE001 - una comprobacion fallida no debe parar la carga
                logger.warning(f"{company['name']}: no se pudo comprobar la tasa de {currency} {day}: {e}")
    return notes


def run(dry_run: bool) -> int:
    odoo = OdooClient(os.environ["ODOO_BASE_URL"], os.environ["ODOO_DATABASE"], os.environ["ODOO_API_KEY"])
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(pytz.timezone(TIMEZONE))
    notes = []

    rates: Optional[bcv.BcvRates] = None
    try:
        rates = bcv.fetch_bcv_with_fallback()
        logger.info(f"BCV ({rates.fuente}): USD {rates.usd} EUR {rates.eur} fecha valor {rates.fecha_valor}")
        if rates.fuente != "bcv.org.ve":
            notes.append(rates.fuente)
    except Exception as e:  # noqa: BLE001
        logger.error(f"BCV: {e}")
        notes.append(f"BCV no disponible: {e}")

    compra = fetch_binance("BUY")
    venta = fetch_binance("SELL")
    logger.info(f"Binance P2P USDT/VES: compra {compra} venta {venta}")
    if compra is None or venta is None:
        notes.append("Binance P2P no disponible (ver log)")

    notes.extend(upsert_rates(odoo, rates, compra, now_local.date(), dry_run))

    row = {
        "x_name": now_local.strftime("%Y-%m-%d %H:%M"),
        "x_fecha_hora": now_utc.strftime("%Y-%m-%d %H:%M:%S"),
        "x_fecha_valor_bcv": rates.fecha_valor.isoformat() if rates else False,
        "x_bcv_usd": rates.usd if rates else 0.0,
        "x_bcv_eur": rates.eur if rates else 0.0,
        "x_binance_compra": compra or 0.0,
        "x_binance_venta": venta or 0.0,
        "x_nota": "\n".join(notes) or False,
    }
    if dry_run:
        logger.info(f"[dry-run] fila x_tasa_cambio: {row}")
    else:
        row_id = odoo.create("x_tasa_cambio", row)
        logger.info(f"Fila x_tasa_cambio {row_id} creada")

    if rates is None and compra is None and venta is None:
        logger.error("Ninguna tasa disponible")
        return 1
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Carga las tasas BCV y Binance en Odoo")
    parser.add_argument("--dry-run", action="store_true", help="Consulta las tasas pero no escribe en Odoo")
    sys.exit(run(parser.parse_args().dry_run))


if __name__ == "__main__":
    main()
