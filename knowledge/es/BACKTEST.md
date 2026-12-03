# BACKTEST · BTC perpetuo en Lighter · seis meses

- Fuente exclusiva: BTC perpetuo de Lighter Mainnet, mercado 1, velas de 15 min. El CSV local `Lighter-BTC-PERP-15m-20260513T0300Z--20261124T0300Z.csv` contiene 18.720 velas continuas. El periodo va del 24/05/2026 al 24/11/2026 a las 03:00 UTC, con 17.664 velas y calentamiento desde el 13/05. Columnas `open_time_ms,open,high,low,close,volume`. [API oficial de velas](https://github.com/elliottech/lighter-python/blob/main/docs/CandlestickApi.md)
- Escenario de referencia: US$ 100 de saldo inicial y margen base, 10×, reinversión, coste simulado fijo del 0,05% por lado y límite de pérdida desactivado. El modelo empieza sin posición, ejecuta en la apertura siguiente, limita el margen al patrimonio disponible y valora la posición restante al final. ROI = patrimonio final valorado ÷ patrimonio inicial − 1. La caída se mide en los cierres de 15 min. Funding, deslizamiento, liquidación y tamaño mínimo de orden quedan fuera del modelo.
- Misma muestra: EMA v0.1.14 +454,91% de ROI, caída del 82,04% y 163 operaciones cerradas. EMA con filtro de entrada +478,40%, caída del 80,05% y 160 operaciones. La EMA de 30 min dio +418,05%, caída del 63,41% y 101 operaciones. En la validación del 24/11 al 03/12, la referencia y el filtro dieron −40,23%; la EMA de 30 min dio −58,87%. Del 01/04 al 13/05, la referencia dio −82,90% y el filtro −81,80%.
- La regla de producción exige tendencia long en la última vela cerrada de 1 h y cierre real de 15 min por encima de su apertura y de la banda superior para girar de short a long. [SIGNALS](SIGNALS.md) · [Criterio de cambios futuros](VERIFY.md)

```sh
python backtest.py Lighter-BTC-PERP-15m-20260513T0300Z--20261124T0300Z.csv --input-minutes 15 --start 2026-05-24T03:00:00Z --end 2026-11-24T03:00:00Z --margin-usd 100 --leverage 10 --compound --fee-bps 5 --trend-confirm-short-exit --entry-conflict-delay
```

Quita `--entry-conflict-delay` para reproducir la EMA v0.1.14. La validación usa el mismo coste, tamaño y apalancamiento, reiniciando el saldo en US$ 100.
