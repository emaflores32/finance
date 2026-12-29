# -*- coding: utf-8 -*-
"""Genera una API estatica (JSON/CSV) a partir de la tabla de TIR.

Flujo tipico:
    python script_finance_improved.py --todos --solo-d --precio-original --csv tir_bonos.csv
    python export_api.py

Salidas (por defecto en ``docs/v1``):
    precios/ultimo.json            ultima rueda
    precios/ultimo.csv             ultima rueda para abrir en Excel
    precios/AAAA-MM-DD.json        snapshot inmutable de una rueda
    precios/AAAA-MM.json           toda la serie de un mes
    tickers.json                   indice de tickers disponibles
    tickers/<SYMBOL>.json          historico de un ticker
    ../index.html                  pagina de entrada de GitHub Pages

El historico se acumula en ``datos/historico.parquet`` (idempotente: la clave
``(fecha, symbol)`` se deduplica y gana la ultima corrida). Ese archivo es la
fuente de verdad; los JSON son solo una vista publica.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

CAMPOS_API = ["fecha", "symbol", "precio", "tir_pct", "volumen", "vr"]
CAMPOS_NUMERICOS = [
    "precio", "volumen", "vr", "inversion", "frecuencia", "pagos", "suma_pagos",
    "tir_periodo_pct", "tir_anual_pct", "xirr_pct",
    "duracion_macaulay_anios", "duracion_modificada_anios",
    "convexidad_anios2", "dv01",
]

INDEX_HTML = """<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>API de precios de bonos</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 720px; margin: 3rem auto; padding: 0 1rem; color: #1f2933; }}
    code {{ background: #f1f5f9; padding: .15rem .35rem; border-radius: 4px; }}
    a {{ color: #1f4e79; }}
    .muted {{ color: #64748b; }}
  </style>
</head>
<body>
  <h1>API de precios de bonos</h1>
  <p class="muted">Ultima actualizacion: {generado} &middot; {count} bonos</p>
  <ul>
    <li><a href="v1/precios/ultimo.json">v1/precios/ultimo.json</a> &mdash; ultima rueda (JSON)</li>
    <li><a href="v1/precios/ultimo.csv">v1/precios/ultimo.csv</a> &mdash; ultima rueda (CSV)</li>
    <li><a href="v1/tickers.json">v1/tickers.json</a> &mdash; indice de tickers</li>
    <li><a href="v1/precios/{fecha}.json">v1/precios/{fecha}.json</a> &mdash; snapshot del dia</li>
  </ul>
  <p>Historico por ticker: <code>v1/tickers/&lt;SYMBOL&gt;.json</code>, por ejemplo
     <a href="v1/tickers/GD29D.json">GD29D</a>.</p>
  <p class="muted">Version: v1 &middot; Moneda: USD &middot; Fuente: data912</p>
</body>
</html>
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Exporta la tabla de TIR como API estatica.")
    parser.add_argument("--tir-csv", type=Path, default=Path("tir_bonos.csv"),
                        help="Tabla generada por script_finance_improved.py")
    parser.add_argument("--historial", type=Path, default=Path("datos/historico.parquet"),
                        help="Archivo acumulado de todo el historico")
    parser.add_argument("--salida", type=Path, default=Path("docs/v1"),
                        help="Directorio publico de la API")
    parser.add_argument("--fecha", default=None,
                        help="Fecha de la rueda (YYYY-MM-DD); por defecto, hoy en Argentina")
    parser.add_argument("--fuente", default="data912", help="Fuente de los precios")
    return parser.parse_args()


def fecha_hoy_argentina() -> str:
    """Fecha local de Buenos Aires sin depender de tzdata del sistema."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Argentina/Buenos_Aires")).date().isoformat()
    except Exception:  # pragma: no cover - entornos sin tzdata
        return datetime.now(timezone.utc).date().isoformat()


def cargar_tir(path: Path) -> pd.DataFrame:
    if not path.exists():
        raise SystemExit(f"No existe {path}. Corre primero script_finance_improved.py")
    df = pd.read_csv(path, encoding="utf-8-sig")
    if "symbol" not in df.columns or "xirr_pct" not in df.columns:
        raise SystemExit(f"{path} no tiene las columnas symbol/xirr_pct esperadas")

    for col in CAMPOS_NUMERICOS:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    # Nombre publico estable: tir_pct es el XIRR anual en porcentaje.
    df["tir_pct"] = df["xirr_pct"]
    df["symbol"] = df["symbol"].astype(str).str.strip()
    return df


def cargar_historial(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame(columns=["fecha", "symbol", *CAMPOS_NUMERICOS, "tir_pct"])
    return pd.read_parquet(path)


def escribir_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def escribir_csv(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    df.to_csv(tmp, index=False, encoding="utf-8-sig")
    os.replace(tmp, path)


def guardar_parquet(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    df.sort_values(["symbol", "fecha"]).to_parquet(
        tmp, engine="pyarrow", compression="zstd", index=False
    )
    os.replace(tmp, path)


def registros(df: pd.DataFrame, columnas: list[str]) -> list[dict]:
    """Convierte a lista de dicts con NaN -> null y fecha como string ISO."""
    data = df.copy()
    data["fecha"] = data["fecha"].astype(str)
    data = data[[c for c in columnas if c in data.columns]]
    return json.loads(data.to_json(orient="records", force_ascii=False))


def main() -> int:
    args = parse_args()
    fecha = args.fecha or fecha_hoy_argentina()
    fecha_ts = pd.Timestamp(fecha).normalize()

    tir = cargar_tir(args.tir_csv)
    tir["fecha"] = fecha_ts

    historial = cargar_historial(args.historial)
    if historial.empty:
        historial = tir.copy()
    else:
        historial["fecha"] = pd.to_datetime(historial["fecha"]).dt.normalize()
        historial = pd.concat([historial, tir], ignore_index=True)
    historial = (
        historial.drop_duplicates(subset=["fecha", "symbol"], keep="last")
        .sort_values(["fecha", "symbol"])
        .reset_index(drop=True)
    )
    guardar_parquet(historial, args.historial)

    salida = args.salida
    salida.mkdir(parents=True, exist_ok=True)

    generado = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    meta = {
        "version": "v1",
        "generado": generado,
        "fecha": fecha,
        "fuente": args.fuente,
        "moneda": "USD",
        "count": int(len(tir)),
    }

    hoy = tir.sort_values("tir_pct", ascending=False, na_position="last")
    ultimo = {"meta": meta, "data": registros(hoy, CAMPOS_API)}
    escribir_json(salida / "precios" / "ultimo.json", ultimo)
    escribir_csv(hoy[CAMPOS_API], salida / "precios" / "ultimo.csv")

    snapshot = {"meta": {**meta, "tipo": "snapshot"}, "data": registros(hoy, CAMPOS_API)}
    escribir_json(salida / "precios" / f"{fecha}.json", snapshot)

    mes = fecha_ts.strftime("%Y-%m")
    del_mes = historial[historial["fecha"].dt.strftime("%Y-%m") == mes]
    escribir_json(
        salida / "precios" / f"{mes}.json",
        {
            "meta": {**meta, "mes": mes, "tipo": "serie-mensual", "count": int(len(del_mes))},
            "data": registros(del_mes, CAMPOS_API),
        },
    )

    (salida / "tickers").mkdir(parents=True, exist_ok=True)
    indice = []
    for symbol, serie in historial.groupby("symbol", sort=True):
        serie = serie.sort_values("fecha")
        ultima = serie.iloc[-1]
        escribir_json(
            salida / "tickers" / f"{symbol}.json",
            {
                "meta": {
                    "version": "v1",
                    "symbol": symbol,
                    "moneda": "USD",
                    "count": int(len(serie)),
                    "desde": str(serie["fecha"].iloc[0].date()),
                    "hasta": str(ultima["fecha"].date()),
                    "ultima_actualizacion": generado,
                },
                "data": registros(serie, CAMPOS_API),
            },
        )
        indice.append({
            "symbol": symbol,
            "ultima_fecha": str(ultima["fecha"].date()),
            "ultimo_precio": None if pd.isna(ultima["precio"]) else float(ultima["precio"]),
            "ultima_tir_pct": None if pd.isna(ultima["tir_pct"]) else float(ultima["tir_pct"]),
        })

    escribir_json(
        salida / "tickers.json",
        {"meta": {**meta, "tipo": "indice", "count": len(indice)}, "data": indice},
    )

    (salida.parent / "index.html").write_text(
        INDEX_HTML.format(generado=generado, count=len(tir), fecha=fecha),
        encoding="utf-8",
    )

    print(f"API generada en {salida.resolve()}")
    print(f"  rueda {fecha}: {len(tir)} bonos, {len(historial)} filas historicas")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
