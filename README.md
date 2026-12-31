# Contador H1

Cuenta cuántos tokens graduados de pump.fun llegan vivos a 6 horas, con qué liquidez y con qué concentración de supply. **No mide rendimiento y no guarda precios.**

## Puesta en marcha

1. Crea un repositorio nuevo **público** en GitHub y sube el contenido de esta carpeta, incluida `.github`. En los públicos, los minutos de Actions son gratis. En uno privado, 48 corridas al día pueden agotar la cuota.
2. Crea una cuenta gratuita en Helius y copia tu URL de RPC de mainnet.
3. En el repositorio: Settings → Secrets and variables → Actions → New repository secret. Nombre: `SOLANA_RPC_URL`. Valor: la URL completa. No la pegues en ningún archivo ni en un chat.
4. En la pestaña Actions, abre `contador-h1` y ejecútalo a mano con el modo `check`. Prueba un lote real de 30 pools, comprueba que mint y par coincidan y estima el gasto mensual de créditos. Debe terminar en `Todo listo.`
5. Si todo da OK, ejecútalo una vez con el modo `run`. Desde ahí corre solo cada 30 minutos.

`REPORT.md` se actualiza en cada corrida.

## Cómo funciona

| Paso | Fuente | Detalle |
|---|---|---|
| Descubrir pools | RPC de Solana | Lee la cuenta por la que pasa toda migración de pump.fun. Si una corrida se salta, la siguiente recupera lo que faltó. |
| Foto en T+6h | DexScreener | Primera corrida con edad de 6 h o más. Margen de 90 min; después cuenta como `missed`. |
| Concentración | RPC de Solana | Solo si la liquidez es de $10.000 o más. |

## Qué significa cada columna

- **Vivos:** pools que en T+6h tienen al menos esa liquidez.
- **Máx. limpios** (`top10_wallets_pct` ≤ 20): excluye el pool y toda cuenta controlada por un programa. Es el techo: agrupar wallets del mismo origen solo puede reducir este número.
- **Estricto** (`top10_raw_pct` ≤ 20): excluye solo el pool. Un locker o un segundo pool cuentan como si fueran una ballena.
- **Parciales:** tokens con menos de 10 wallets visibles entre las 20 cuentas mayores. Su cifra de wallets es un mínimo.
- **Captura:** porcentaje de pools fotografiados a tiempo. Por debajo de 90%, el conteo no es fiable.

Una wallet de exchange cuenta como un solo dueño, así que puede hacer que un token repartido parezca concentrado.

## Regla de decisión, fijada antes de contar

Con 7 días completos:

El veredicto se da por separado para pares en SOL, pares en PUMP y todos juntos. Qué grupo usa H1 se decide antes de congelarla.

- **21 o más máx. limpios al día con $50.000:** se pasa a agrupar wallets y a congelar H1.
- **Menos de 21:** se cambia el umbral usando solo estos conteos, o se alarga la validación. Nunca mirando rendimientos.

Los tokens contados en esta fase no se usan para validar H1.

## Veredictos de H1 (para cuando se congele)

- **PASA:** el intervalo de confianza del 95% de la ventaja neta queda por encima de cero.
- **MUERE:** el intervalo queda por debajo de la ventaja mínima que valga la pena operar.
- **NO CONCLUYENTE:** ni una cosa ni la otra. Se alarga la muestra o se archiva, pero no se declara muerta.

## Archivos de datos

`data/pools.jsonl` (migraciones), `data/snapshots.jsonl` (fotos), `data/runs.jsonl` (bitácora), `data/firmas_perdidas.jsonl` (transacciones ilegibles tras 20 intentos) y `data/state.json` (cursor). No los edites a mano.

## Pruebas

`python -m pytest -q`. Usan una cadena simulada, sin red.
