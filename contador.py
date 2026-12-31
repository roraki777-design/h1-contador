#!/usr/bin/env python3
"""Contador H1: cuántos tokens graduados de pump.fun llegan a T+6h y con qué liquidez y supply.

No mide rendimiento. No guarda precios. Nada de lo que registra es posterior a T+6h
(más el retraso real de la corrida, que queda anotado en age_seconds).

Uso:
    python contador.py check    prueba en vivo cada fuente de datos, sin escribir nada
    python contador.py run      descubre migraciones nuevas y fotografía las que cumplen 6 h
    python contador.py report   genera REPORT.md con los conteos por día

Solo usa la biblioteca estándar. Necesita la variable SOLANA_RPC_URL.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------- reglas congeladas
SPEC = "h1c-v0.2"
TARGET_AGE = 6 * 3600          # la foto se toma en la primera corrida con edad >= 6 h
GRACE = 90 * 60                # margen por retrasos del cron; después cuenta como perdida
FLOOR_USD = 10_000             # desde aquí también se mide la concentración de supply
CLEAN_PCT = 20.0               # tope de concentración de H1 (top 10, % del supply total)
THRESHOLDS = (10_000, 25_000, 30_000, 50_000, 100_000)
H1_THRESHOLD = 50_000
TARGET_PER_DAY = 21            # tokens limpios/día para ~590 trades en 28 días

# ---------------------------------------------------------------- constantes on-chain
PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_AMM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
MIGRATION_ACCOUNT = "39azUYFWPz3VHgKCf3VChUwbpURdCHRxjWVowf5jUJjg"
WSOL = "So11111111111111111111111111111111111111112"
PUMP_TOKEN = "pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn"


def _disc(name: str) -> bytes:
    """Discriminador Anchor de una instrucción."""
    return hashlib.sha256(f"global:{name}".encode()).digest()[:8]


MIGRATE, MIGRATE_V2, CREATE_POOL = _disc("migrate"), _disc("migrate_v2"), _disc("create_pool")

MAX_PAGES = 20                 # 20.000 firmas, unos 15 días de migraciones
MAX_SIG_ATTEMPTS = 20
RUN_BUDGET = 9 * 60            # segundos; lo que no alcance queda para la próxima corrida
CURSOR_MARGIN = 3600           # red de seguridad si el RPC no reconoce la firma del cursor
DEX_BATCH = 30
FREE_CREDITS = 1_000_000       # cuota mensual del plan gratis de Helius

# Lo que lanza una respuesta con forma inesperada
BAD_DATA = (KeyError, IndexError, TypeError, ValueError, AttributeError)


class SourceError(Exception):
    """Fallo de una fuente externa. El mensaje nunca incluye la URL: puede llevar la clave."""


# ---------------------------------------------------------------- base58 y curva
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {c: i for i, c in enumerate(_B58)}


def b58decode(text: str) -> bytes:
    number = 0
    for char in text:
        number = number * 58 + _B58_INDEX[char]
    body = number.to_bytes((number.bit_length() + 7) // 8, "big")
    return b"\0" * (len(text) - len(text.lstrip("1"))) + body


_P = 2**255 - 19
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def is_wallet(address: str) -> bool:
    """True si la dirección está en la curva ed25519 (puede tener clave privada).

    Las que no lo están son PDA: pools, lockers, multisigs y otras cuentas de programas.
    """
    raw = b58decode(address)
    if len(raw) != 32:
        return False
    y = int.from_bytes(raw, "little") & ((1 << 255) - 1)
    u, v = (y * y - 1) % _P, (_D * y * y + 1) % _P
    x2 = u * pow(v, _P - 2, _P) % _P
    return x2 == 0 or pow(x2, (_P - 1) // 2, _P) == 1


# ---------------------------------------------------------------- red
def http_json(url: str, payload: dict | None = None, timeout: int = 25, tries: int = 5):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Accept": "application/json", "User-Agent": "h1-contador/0.1"}
    if data:
        headers["Content-Type"] = "application/json"
    last = "sin respuesta"
    for attempt in range(tries):
        wait = 2**attempt
        try:
            request = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            last = f"HTTP {error.code}"
            if error.code not in (408, 425, 429) and error.code < 500:
                break
            retry_after = (error.headers or {}).get("Retry-After", "")
            if retry_after.isdigit():
                wait = min(int(retry_after), 30)
        except (OSError, http.client.HTTPException, ValueError) as error:
            last = type(error).__name__
        if attempt < tries - 1:
            time.sleep(wait)
    raise SourceError(last)


class Rpc:
    def __init__(self, url: str, min_interval: float = 0.13):
        self._url, self._interval, self._last = url, min_interval, 0.0

    def __call__(self, method: str, params: list):
        pause = self._interval - (time.monotonic() - self._last)
        if pause > 0:
            time.sleep(pause)
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        try:
            answer = http_json(self._url, body)
        except SourceError as error:
            raise SourceError(f"{method}: {error}") from None
        finally:
            self._last = time.monotonic()
        try:
            if "error" in answer:
                raise SourceError(f"{method}: RPC {answer['error'].get('code')}")
            return answer["result"]
        except BAD_DATA:
            raise SourceError(f"{method}: respuesta inesperada") from None


class Dex:
    BASE = "https://api.dexscreener.com/latest/dex/pairs/solana/"

    def __call__(self, pools: list[str]) -> dict[str, dict]:
        time.sleep(0.3)
        answer = http_json(self.BASE + ",".join(pools))
        try:
            return {pair["pairAddress"]: pair for pair in (answer.get("pairs") or [])}
        except BAD_DATA:
            raise SourceError("DexScreener: respuesta inesperada") from None


# ---------------------------------------------------------------- archivos append-only
class Store:
    def __init__(self, root: Path):
        self.root = root
        self.pools_path = root / "pools.jsonl"
        self.snaps_path = root / "snapshots.jsonl"
        self.lost_path = root / "firmas_perdidas.jsonl"
        self.runs_path = root / "runs.jsonl"
        self.state_path = root / "state.json"

    @staticmethod
    def read(path: Path) -> list[dict]:
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]

    def append(self, path: Path, row: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")

    def state(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text("utf-8"))
        return {"cursor_sig": None, "cursor_time": None, "retry": []}

    def save_state(self, state: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, indent=1) + "\n", "utf-8")
        temporary.replace(self.state_path)


# ---------------------------------------------------------------- descubrimiento
def parse_migrations(tx: dict | None) -> list[dict]:
    """Migraciones reales de una transacción. Las repetidas no crean pool y se ignoran."""
    if not tx or (tx.get("meta") or {}).get("err"):
        return []
    inner = {g["index"]: g["instructions"] for g in (tx["meta"].get("innerInstructions") or [])}
    found = []
    for index, top in enumerate(tx["transaction"]["message"]["instructions"]):
        nested = inner.get(index, [])
        for instruction in [top, *nested]:
            if instruction.get("programId") != PUMP or "data" not in instruction:
                continue
            kind = b58decode(instruction["data"])[:8]
            accounts = instruction.get("accounts") or []
            if kind not in (MIGRATE, MIGRATE_V2) or PUMP_AMM not in accounts:
                continue
            pool = accounts[accounts.index(PUMP_AMM) + 1]
            created = any(
                call.get("programId") == PUMP_AMM
                and pool in (call.get("accounts") or [])
                and b58decode(call.get("data", ""))[:8] == CREATE_POOL
                for call in nested
            )
            if created:
                found.append({
                    "mint": accounts[2],
                    "pool": pool,
                    "quote_mint": accounts[3] if kind == MIGRATE_V2 else WSOL,
                    "ix": "migrate_v2" if kind == MIGRATE_V2 else "migrate",
                })
    return found


def fetch_tx(rpc, signature: str) -> dict:
    options = {"encoding": "jsonParsed", "commitment": "finalized",
               "maxSupportedTransactionVersion": 0}
    try:
        tx = rpc("getTransaction", [signature, options])
    except SourceError as error:
        if "-32015" not in str(error):
            raise
        tx = rpc("getTransaction", [signature, {**options, "maxSupportedTransactionVersion": 1}])
    if not tx or not tx.get("blockTime"):
        raise SourceError("getTransaction: vacía o sin hora de bloque")
    return tx


def list_signatures(rpc, state: dict, now: int) -> tuple[list[dict], bool]:
    """Firmas nuevas, de la más antigua a la más reciente, y si quedó un hueco."""
    # Con cursor, "until" ya marca dónde parar. El corte por hora solo evita recorrer todo el
    # historial si el RPC no reconoce esa firma, y por eso lleva margen.
    if state["cursor_sig"]:
        since = (state["cursor_time"] or now) - CURSOR_MARGIN
    else:
        since = state["cursor_time"] or now - TARGET_AGE
    collected, before = [], None
    for _ in range(MAX_PAGES):
        options = {"limit": 1000, "commitment": "finalized"}
        if before:
            options["before"] = before
        if state["cursor_sig"]:
            options["until"] = state["cursor_sig"]
        page = rpc("getSignaturesForAddress", [MIGRATION_ACCOUNT, options]) or []
        fresh = [s for s in page if s.get("blockTime") is None or s["blockTime"] >= since]
        collected.extend(fresh)
        if len(page) < 1000 or len(fresh) < len(page):
            return collected[::-1], False
        before = page[-1]["signature"]
    return collected[::-1], True


def discover(rpc, store: Store, now: int, deadline: float) -> dict:
    state = store.state()
    known = {row["pool"] for row in store.read(store.pools_path)}
    signatures, gap = list_signatures(rpc, state, now)
    queue = [dict(item) for item in state["retry"]] + [
        {"sig": s["signature"], "attempts": 0} for s in signatures if not s.get("err")
    ]
    retry, new = [], 0
    for item in queue:
        if time.monotonic() > deadline:
            retry.append(item)
            continue
        try:
            tx = fetch_tx(rpc, item["sig"])
            migrations = parse_migrations(tx)
        except (SourceError, *BAD_DATA):
            item["attempts"] += 1
            if item["attempts"] >= MAX_SIG_ATTEMPTS:
                store.append(store.lost_path, {"sig": item["sig"], "at": now})
            else:
                retry.append(item)
            continue
        for migration in migrations:
            if migration["pool"] in known:
                continue
            known.add(migration["pool"])
            store.append(store.pools_path, {
                **migration, "created_at": tx["blockTime"], "discovered_at": now, "sig": item["sig"],
            })
            new += 1
    if signatures:
        state["cursor_sig"] = signatures[-1]["signature"]
        state["cursor_time"] = max((s["blockTime"] for s in signatures if s.get("blockTime")),
                                   default=state["cursor_time"] or now - TARGET_AGE)
    elif state["cursor_time"] is None:
        state["cursor_time"] = now - TARGET_AGE
    state["retry"] = retry
    store.save_state(state)          # se guarda al final: si algo se corta antes, se repite
    return {"signatures": len(signatures), "new_pools": new, "retry": len(retry), "gap": gap}


# ---------------------------------------------------------------- concentración de supply
def concentration(rpc, mint: str, pool: str) -> dict:
    """Top 10 por dueño, sin el pool. Agrupar wallets después solo puede subir estas cifras."""
    options = {"commitment": "confirmed"}
    held: dict[str, int] = defaultdict(int)
    try:
        largest = rpc("getTokenLargestAccounts", [mint, options])["value"]
        supply = int(rpc("getTokenSupply", [mint, options])["value"]["amount"])
        if not supply or not largest:
            raise SourceError("supply vacío")
        infos = rpc("getMultipleAccounts",
                    [[a["address"] for a in largest], {**options, "encoding": "jsonParsed"}])["value"]
        for account, info in zip(largest, infos):
            if info is not None:
                held[info["data"]["parsed"]["info"]["owner"]] += int(account["amount"])
    except BAD_DATA as error:
        raise SourceError(f"holders: {type(error).__name__}") from None
    pool_amount = held.pop(pool, 0)
    ranked = sorted(held.items(), key=lambda pair: -pair[1])
    wallets = [(owner, amount) for owner, amount in ranked if is_wallet(owner)]

    def pct(amount: int) -> float:
        return round(100 * amount / supply, 4)

    return {
        "top10_raw_pct": pct(sum(amount for _, amount in ranked[:10])),
        "top10_wallets_pct": pct(sum(amount for _, amount in wallets[:10])),
        "wallets_counted": min(len(wallets), 10),   # menos de 10: la cifra de wallets es un mínimo
        "pool_pct": pct(pool_amount),
        "holders": [[owner, pct(amount), int(is_wallet(owner))] for owner, amount in ranked],
    }


# ---------------------------------------------------------------- foto en T+6h
def quote_label(quote_mint: str, pair: dict) -> str:
    known = {WSOL: "SOL", PUMP_TOKEN: "PUMP"}
    return known.get(quote_mint) or (pair.get("quoteToken") or {}).get("symbol") or "?"


def fetch_pairs(dex, pools: list[str]) -> tuple[dict[str, dict], set[str]]:
    """Pares encontrados y pools consultados con éxito (los demás se reintentan luego).

    Si un lote falla, se consulta uno por uno. Dos fallos individuales seguidos significan
    que el servicio está caído, y no se insiste.
    """
    pairs, answered, failures = {}, set(), 0
    for start in range(0, len(pools), DEX_BATCH):
        chunk = pools[start:start + DEX_BATCH]
        if len(chunk) > 1:
            try:
                pairs.update(dex(chunk))
            except SourceError:
                pass                   # el bucle de abajo los pide uno por uno
        for pool in chunk:
            if pool in pairs:
                answered.add(pool)
                continue
            if failures >= 2:
                return pairs, answered
            try:
                pairs.update(dex([pool]))
                answered.add(pool)
                failures = 0
            except SourceError:
                failures += 1
    return pairs, answered


def observe(rpc, dex, store: Store, clock) -> dict:
    done = {row["pool"] for row in store.read(store.snaps_path)}
    pending = [row for row in store.read(store.pools_path) if row["pool"] not in done]
    counts = defaultdict(int)
    due = []
    for row in pending:
        age = clock() - row["created_at"]
        if age > TARGET_AGE + GRACE:
            store.append(store.snaps_path, {**_base(row, clock()), "status": "missed"})
            counts["missed"] += 1
        elif age >= TARGET_AGE:
            due.append(row)
    pairs, answered = fetch_pairs(dex, [row["pool"] for row in due])
    for row in due:
        if row["pool"] not in answered:
            counts["deferred"] += 1
            continue
        snap = _base(row, clock())
        pair = pairs.get(row["pool"])
        if pair is None:
            store.append(store.snaps_path, {**snap, "status": "no_pair"})
            counts["no_pair"] += 1
            continue
        liquidity = pair.get("liquidity") or {}
        trades = (pair.get("txns") or {}).get("h6") or {}
        snap.update({
            "status": "ok",
            "quote_token": quote_label(row["quote_mint"], pair),
            "liquidity_usd": liquidity.get("usd"),
            "reserve_base": liquidity.get("base"),
            "reserve_quote": liquidity.get("quote"),
            "volume_6h": (pair.get("volume") or {}).get("h6"),
            "price_change_6h": (pair.get("priceChange") or {}).get("h6"),
            "buys_6h": trades.get("buys"),
            "sells_6h": trades.get("sells"),
        })
        if (pair.get("baseToken") or {}).get("address") != row["mint"]:
            snap["mint_mismatch"] = True
        if (snap["liquidity_usd"] or 0) >= FLOOR_USD:
            try:
                snap.update(concentration(rpc, row["mint"], row["pool"]))
            except SourceError as error:
                if snap["age_seconds"] < TARGET_AGE + GRACE - 35 * 60:
                    counts["deferred"] += 1      # aún hay margen: se repite la foto completa
                    continue
                snap["holders_error"] = str(error)
        store.append(store.snaps_path, snap)
        counts["ok"] += 1
    return dict(counts)


def _base(row: dict, now: int) -> dict:
    return {"spec": SPEC, "pool": row["pool"], "mint": row["mint"], "quote_mint": row["quote_mint"],
            "pool_created_at": row["created_at"], "observed_at": now,
            "age_seconds": now - row["created_at"]}


# ---------------------------------------------------------------- reporte
def day_of(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d")


def _clean(snap: dict) -> bool:
    return snap.get("top10_wallets_pct", 101) <= CLEAN_PCT


def summarize(pools: list[dict], snaps: list[dict]) -> list[dict]:
    """Un resumen por día UTC de creación. Un día está completo si ya no le queda nada pendiente."""
    by_pool = {snap["pool"]: snap for snap in snaps}
    days = defaultdict(list)
    for row in pools:
        days[day_of(row["created_at"])].append(by_pool.get(row["pool"]))
    ordered = sorted(days)
    result = []
    for day in ordered:
        rows = days[day]
        ok = [s for s in rows if s and s["status"] == "ok"]
        seen = [s for s in rows if s and s["status"] in ("ok", "no_pair")]
        table = {}
        for floor in THRESHOLDS:
            alive = [s for s in ok if (s["liquidity_usd"] or 0) >= floor]
            table[floor] = {
                "vivos": len(alive),
                "SOL": sum(s["quote_token"] == "SOL" for s in alive),
                "PUMP": sum(s["quote_token"] == "PUMP" for s in alive),
                "max_limpios": sum(_clean(s) for s in alive),
                "limpios_SOL": sum(_clean(s) and s["quote_token"] == "SOL" for s in alive),
                "limpios_PUMP": sum(_clean(s) and s["quote_token"] == "PUMP" for s in alive),
                "estricto": sum(s.get("top10_raw_pct", 101) <= CLEAN_PCT for s in alive),
                "sin_dato": sum("top10_raw_pct" not in s for s in alive),
                "parciales": sum(s.get("wallets_counted", 10) < 10 for s in alive),
            }
        result.append({
            "dia": day,
            "graduados": len(rows),
            "captura": len(seen) / len(rows),
            "completo": day not in (ordered[0], ordered[-1]) and None not in rows,
            "umbrales": table,
        })
    return result


def render(days: list[dict]) -> str:
    full = [d for d in days if d["completo"]]
    lines = ["# Contador H1", "", f"Reglas {SPEC}. Solo conteos en T+6h, sin rendimientos.", ""]
    if full:
        size = len(full)
        lines += [f"## Media de {size} día(s) completo(s)", "",
                  "| Liquidez mínima | Vivos/día | SOL | PUMP | Máx. limpios/día | Estricto/día |",
                  "|---|---|---|---|---|---|"]
        for floor in THRESHOLDS:
            mean = {key: sum(d["umbrales"][floor][key] for d in full) / size
                    for key in ("vivos", "SOL", "PUMP", "max_limpios", "estricto")}
            lines.append(f"| ${floor:,} | " + " | ".join(f"{mean[k]:.1f}" for k in mean) + " |")
        best, sol, pump = (sum(d["umbrales"][H1_THRESHOLD][key] for d in full) / size
                           for key in ("max_limpios", "limpios_SOL", "limpios_PUMP"))
        capture = sum(d["captura"] for d in full) / size

        def verdict(value: float) -> str:
            return f"{value:.1f}/día, {'alcanza' if value >= TARGET_PER_DAY else 'NO alcanza'}"

        lines += ["", f"**H1 a ${H1_THRESHOLD:,}, máximo de limpios contra la meta de "
                      f"{TARGET_PER_DAY}/día:**", "",
                  f"- Solo pares en SOL: {verdict(sol)}", f"- Solo pares en PUMP: {verdict(pump)}",
                  f"- Todos los pares: {verdict(best)}", "",
                  f"**Captura:** {capture:.0%} de los pools fotografiados a tiempo."
                  + ("" if capture >= 0.9 else " Menos de 90%: el conteo no es fiable todavía."), ""]
    else:
        lines += ["Todavía no hay días completos. El primero y el último día nunca cuentan.", ""]
    lines += ["## Por día", "",
              f"| Día UTC | Graduados | Captura | ≥${H1_THRESHOLD:,} | Máx. limpios | Sin dato | Parciales | Completo |",
              "|---|---|---|---|---|---|---|---|"]
    for d in days:
        row = d["umbrales"][H1_THRESHOLD]
        lines.append(f"| {d['dia']} | {d['graduados']} | {d['captura']:.0%} | {row['vivos']} | "
                     f"{row['max_limpios']} | {row['sin_dato']} | {row['parciales']} | {'sí' if d['completo'] else 'no'} |")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- comandos
def command_run(rpc, dex, store: Store, clock=lambda: int(time.time())) -> int:
    started, failure = clock(), None
    try:
        found = discover(rpc, store, started, time.monotonic() + RUN_BUDGET)
    except SourceError as error:
        found, failure = {}, str(error)
    seen = observe(rpc, dex, store, clock)
    entry = {"at": started, "seconds": clock() - started, **found, **seen}
    if failure:
        entry["error"] = failure
    store.append(store.runs_path, entry)
    print(json.dumps(entry, ensure_ascii=False))
    return 1 if failure or found.get("gap") else 0


def command_report(store: Store, target: Path) -> int:
    text = render(summarize(store.read(store.pools_path), store.read(store.snaps_path)))
    target.write_text(text, "utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)
    print(text)
    return 0


def command_check(rpc, dex) -> int:
    """Prueba cada fuente con un lote real de migraciones. No escribe archivos."""
    failures = 0

    def step(name: str, action):
        nonlocal failures
        try:
            value, note = action()
            print(f"OK    {name}: {note}")
            return value
        except (SourceError, *BAD_DATA) as error:
            failures += 1
            print(f"FALLA {name}: {error if isinstance(error, SourceError) else type(error).__name__}")
            return None

    def signatures():
        page = rpc("getSignaturesForAddress",
                   [MIGRATION_ACCOUNT, {"limit": 1000, "commitment": "finalized"}])
        times = [s["blockTime"] for s in page if s.get("blockTime")]
        days = max(max(times) - min(times), 1) / 86400
        good = [s for s in page if not s.get("err")]
        monthly = round((len(good) / days + 48 + 300) * 30)      # lecturas + corridas + holders
        return good, (f"{len(good) / days:.0f} por día sin error; gasto estimado {monthly:,} "
                      f"créditos/mes ({100 * monthly / FREE_CREDITS:.1f}% del plan gratis)")

    def decode():
        newest = max(s["blockTime"] for s in good if s.get("blockTime"))
        found = []
        for entry in (s for s in good if (s.get("blockTime") or newest) < newest - 3600):
            found.extend(parse_migrations(fetch_tx(rpc, entry["signature"])))
            if len(found) >= DEX_BATCH:
                break
        kinds = {kind: sum(m["ix"] == kind for m in found) for kind in ("migrate", "migrate_v2")}
        if not found:
            raise SourceError("ninguna migración real")
        return found[:DEX_BATCH], f"{len(found)} migraciones reales {kinds}"

    def batch():
        pairs = dex([m["pool"] for m in found])
        if not pairs:
            raise SourceError("el lote volvió vacío")
        return pairs, f"lote de {len(found)} aceptado, {len(pairs)} pares"

    def identity():
        rows = [(m, pairs[m["pool"]]) for m in found if m["pool"] in pairs]
        wrong = [m["pool"] for m, pair in rows if pair["baseToken"]["address"] != m["mint"]
                 or pair["quoteToken"]["address"] != m["quote_mint"]]
        if wrong:
            raise SourceError(f"{len(wrong)} de {len(rows)} no coinciden, p. ej. {wrong[0]}")
        return rows, f"mint y par coinciden en {len(rows)} de {len(rows)}"

    def holders():
        migration, pair = max(rows, key=lambda r: (r[1].get("liquidity") or {}).get("usd") or 0)
        data = concentration(rpc, migration["mint"], migration["pool"])
        if data["pool_pct"] <= 0:
            raise SourceError("no aparece la bóveda del pool entre los mayores holders")
        return data, (f"pool {data['pool_pct']}%, top 10 bruto {data['top10_raw_pct']}%, "
                      f"wallets {data['top10_wallets_pct']}% ({data['wallets_counted']} contadas)")

    good = step("firmas de migración", signatures)
    found = step("lectura de migraciones", decode) if good else None
    pairs = step("DexScreener por lotes", batch) if found else None
    rows = step("identidad del token", identity) if pairs else None
    if rows:
        step("mayores holders", holders)
    ready = bool(rows) and not failures
    print("Todo listo." if ready else "Hay algo que arreglar antes de contar.")
    return 0 if ready else 1


def main(argv: list[str]) -> int:
    mode = argv[1] if len(argv) > 1 else "run"
    base = Path(__file__).resolve().parent
    store = Store(base / "data")
    if mode == "report":
        return command_report(store, base / "REPORT.md")
    if mode not in ("run", "check"):
        print(__doc__)
        return 2
    url = os.environ.get("SOLANA_RPC_URL", "").strip()
    if not url.startswith("https://"):
        print("Falta SOLANA_RPC_URL. Créala como secreto del repositorio (ver README).")
        return 2
    if mode == "check":
        return command_check(Rpc(url), Dex())
    return command_run(Rpc(url), Dex(), store)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
