"""Pruebas sin red. Ejecutar con: python -m pytest -q"""
import hashlib
import http.client
import json
import urllib.error

import pytest

import contador as c

T0 = 1_798_700_000
HOUR = 3600


# ---------------------------------------------------------------- utilidades
def b58encode(raw: bytes) -> str:
    number, text = int.from_bytes(raw, "big"), ""
    while number:
        number, rest = divmod(number, 58)
        text = c._B58[rest] + text
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + text


def key(name: str) -> str:
    return b58encode(hashlib.sha256(name.encode()).digest())


def wallet(name: str, on_curve: bool = True) -> str:
    index = 0
    while c.is_wallet(key(f"{name}/{index}")) is not on_curve:
        index += 1
    return key(f"{name}/{index}")


def pda(seeds: list[bytes], program: str) -> str:
    for bump in range(255, -1, -1):
        digest = hashlib.sha256(
            b"".join(seeds) + bytes([bump]) + c.b58decode(program) + b"ProgramDerivedAddress"
        ).digest()
        if not c.is_wallet(b58encode(digest)):
            return b58encode(digest)
    raise AssertionError


def migration_tx(mint, pool, when, quote=None, creates=True, err=None):
    if quote:
        data = c.MIGRATE_V2
        accounts = [key("g"), c.MIGRATION_ACCOUNT, mint, quote, key("bc"), key("a1"), key("a2"),
                    key("user"), key("sys"), c.PUMP_AMM, pool, key("auth")]
    else:
        data = c.MIGRATE
        accounts = [key("g"), c.MIGRATION_ACCOUNT, mint, key("bc"), key("a1"), key("user"),
                    key("sys"), key("tok"), c.PUMP_AMM, pool, key("auth")]
    nested = [{"programId": c.PUMP_AMM, "accounts": [pool, key("cfg")],
               "data": b58encode(c.CREATE_POOL + b"\1\2")}] if creates else []
    return {
        "blockTime": when,
        "meta": {"err": err, "innerInstructions": [{"index": 1, "instructions": nested}]},
        "transaction": {"message": {"instructions": [
            {"programId": key("compute"), "accounts": [], "data": "3"},
            {"programId": c.PUMP, "accounts": accounts, "data": b58encode(data)},
        ]}},
    }


class World:
    """Cadena y DexScreener simulados."""

    def __init__(self):
        self.now, self.txs, self.liquidity, self.holders = T0, [], {}, {}
        self.pairs, self.quotes = [], {}
        self.fail_methods, self.fail_sigs, self.dex_down, self.calls = set(), set(), False, []

    def add(self, name, when, usd=0.0, quote=None, creates=True, err=None, holders=None):
        mint, pool = key(f"mint-{name}"), wallet(f"pool-{name}", on_curve=False)
        self.pairs.append((mint, pool))
        self.quotes[pool] = quote or c.WSOL
        signature = f"sig-{len(self.txs)}"
        self.txs.append((when, signature, migration_tx(mint, pool, when, quote, creates, err), err))
        if usd is not None:
            self.liquidity[pool] = usd
        self.holders[mint] = holders or [(pool, 400), (wallet("w"), 50)]
        return mint, pool

    def clock(self):
        return self.now

    def rpc(self, method, params):
        self.calls.append(method)
        if method in self.fail_methods:
            raise c.SourceError(f"{method}: HTTP 429")
        if method == "getSignaturesForAddress":
            options = params[1]
            entries = [{"signature": s, "blockTime": w, "err": e}
                       for w, s, _, e in sorted(self.txs, key=lambda t: -t[0]) if w <= self.now]
            names = [e["signature"] for e in entries]
            start = names.index(options["before"]) + 1 if options.get("before") else 0
            stop = names.index(options["until"]) if options.get("until") in names else len(names)
            return entries[start:stop][: options["limit"]]
        if method == "getTransaction":
            if params[0] in self.fail_sigs:
                raise c.SourceError("getTransaction: HTTP 503")
            return next(tx for _, s, tx, _ in self.txs if s == params[0])
        rows = self.holders.get(params[0], []) if isinstance(params[0], str) else None
        if method == "getTokenLargestAccounts":
            self._last = rows
            return {"value": [{"address": f"{i}", "amount": str(a)} for i, (_, a) in enumerate(rows)]}
        if method == "getTokenSupply":
            return {"value": {"amount": "1000"}}
        if method == "getMultipleAccounts":
            return {"value": [{"data": {"parsed": {"info": {"owner": o}}}} for o, _ in self._last]}
        raise AssertionError(method)

    def dex(self, pools):
        if self.dex_down:
            raise c.SourceError("HTTP 503")
        mints = {wallet_pool: mint for mint, wallet_pool in self.pairs}
        return {p: {"pairAddress": p, "baseToken": {"address": mints[p]}, "liquidity": {"usd": self.liquidity[p], "base": 1, "quote": 2},
                    "quoteToken": {"symbol": "SOL", "address": self.quotes[p]}, "volume": {"h6": 9}, "priceChange": {"h6": 1.5},
                    "txns": {"h6": {"buys": 3, "sells": 2}}, "priceUsd": "0.1"}
                for p in pools if p in self.liquidity}


@pytest.fixture
def world():
    return World()


@pytest.fixture
def store(tmp_path):
    return c.Store(tmp_path / "data")


def run(world, store):
    return c.command_run(world.rpc, world.dex, store, world.clock)


def snaps(store):
    return store.read(store.snaps_path)


# ---------------------------------------------------------------- criptografía y formatos
def test_discriminadores_coinciden_con_los_publicados():
    assert list(c.MIGRATE) == [155, 234, 231, 146, 236, 158, 162, 30]
    assert list(c.MIGRATE_V2) == [187, 203, 18, 31, 206, 237, 254, 41]


def test_curva_y_base58_reproducen_el_pool_real_de_pilly():
    mint = "5b5prUum7FHfEhbsAkv2Y5SLxNu8xsg9p6PNhJ2kpump"
    authority = pda([b"pool-authority", c.b58decode(mint)], c.PUMP)
    pool = pda([b"pool", b"\0\0", c.b58decode(authority), c.b58decode(mint),
                c.b58decode(c.PUMP_TOKEN)], c.PUMP_AMM)
    assert pool == "vYVCAUs1VBxVNJvsrLgVz6uH2RS2iQJTtZTLQwkgZ9D"


# ---------------------------------------------------------------- descubrimiento
def test_ignora_repetidas_y_fallidas():
    mint, pool = key("m"), key("p")
    assert c.parse_migrations(migration_tx(mint, pool, T0, creates=False)) == []
    assert c.parse_migrations(migration_tx(mint, pool, T0, err={"x": 1})) == []
    assert c.parse_migrations(None) == []


def test_lee_migrate_y_migrate_v2():
    mint, pool = key("m"), key("p")
    assert c.parse_migrations(migration_tx(mint, pool, T0))[0]["quote_mint"] == c.WSOL
    second = c.parse_migrations(migration_tx(mint, pool, T0, quote=c.PUMP_TOKEN))[0]
    assert (second["mint"], second["pool"], second["quote_mint"]) == (mint, pool, c.PUMP_TOKEN)


def test_no_pierde_pools_aunque_se_salten_corridas(world, store):
    run(world, store)
    for i in range(2500):                       # más de dos páginas de 1.000 firmas
        world.add(f"x{i}", T0 + 60 + i, usd=None)
    world.now = T0 + 5 * HOUR                   # diez corridas perdidas
    run(world, store)
    assert len(store.read(store.pools_path)) == 2500
    run(world, store)
    assert len(store.read(store.pools_path)) == 2500


def test_arranque_sin_firmas_no_mueve_el_inicio(world, store):
    run(world, store)
    world.add("a", T0 + 60, usd=60_000)
    world.now = T0 + 20 * HOUR                  # corte largo justo después de arrancar
    run(world, store)
    assert [s["status"] for s in snaps(store)] == ["missed"]


def test_firma_que_falla_se_reintenta(world, store):
    world.add("a", T0 - 60)
    world.fail_sigs = {"sig-0"}
    run(world, store)
    assert store.read(store.pools_path) == [] and len(store.state()["retry"]) == 1
    world.fail_sigs = set()
    run(world, store)
    assert len(store.read(store.pools_path)) == 1 and store.state()["retry"] == []


# ---------------------------------------------------------------- foto en T+6h
def test_no_fotografia_antes_de_6h_y_solo_una_vez(world, store):
    world.add("a", T0 - 60, usd=60_000)
    world.now = T0 - 60 + 6 * HOUR - 1
    run(world, store)
    assert snaps(store) == []
    world.now += 1
    run(world, store)
    world.now += 1800
    run(world, store)
    assert len(snaps(store)) == 1 and snaps(store)[0]["age_seconds"] == 6 * HOUR


@pytest.mark.parametrize("delay_min,status", [(35, "ok"), (89, "ok"), (91, "missed")])
def test_retraso_del_cron(world, store, delay_min, status):
    world.add("a", T0 - 60, usd=60_000)
    run(world, store)
    world.now = T0 - 60 + 6 * HOUR + delay_min * 60
    run(world, store)
    assert [s["status"] for s in snaps(store)] == [status]
    assert snaps(store)[0]["age_seconds"] == 6 * HOUR + delay_min * 60


def test_dexscreener_caido_se_reintenta(world, store):
    world.add("a", T0 - 60, usd=60_000)
    run(world, store)
    world.now, world.dex_down = T0 + 6 * HOUR, True
    run(world, store)
    assert snaps(store) == []
    world.now, world.dex_down = world.now + 1800, False
    run(world, store)
    assert snaps(store)[0]["status"] == "ok"


def test_guarda_todos_pero_mide_holders_desde_el_piso(world, store):
    world.add("chico", T0 - 60, usd=9_999)
    world.add("grande", T0 - 50, usd=10_000)
    world.add("fantasma", T0 - 40, usd=None)
    run(world, store)
    world.now = T0 + 6 * HOUR
    run(world, store)
    rows = {s.get("liquidity_usd"): s for s in snaps(store)}
    assert "top10_raw_pct" not in rows[9_999] and "top10_raw_pct" in rows[10_000]
    assert rows[None]["status"] == "no_pair"
    assert world.calls.count("getTokenLargestAccounts") == 1


def test_no_guarda_precios(world, store):
    world.add("a", T0 - 60, usd=60_000)
    run(world, store)
    world.now = T0 + 6 * HOUR
    run(world, store)
    text = json.dumps(snaps(store))
    assert "priceUsd" not in text and "price_usd" not in text and "fdv" not in text


def test_fallo_de_holders_se_repite_y_al_final_queda_marcado(world, store):
    world.add("a", T0, usd=60_000)
    run(world, store)
    world.fail_methods = {"getTokenLargestAccounts"}
    world.now = T0 + 6 * HOUR
    run(world, store)
    assert snaps(store) == []
    world.now = T0 + 6 * HOUR + 80 * 60
    run(world, store)
    assert "holders_error" in snaps(store)[0] and "top10_raw_pct" not in snaps(store)[0]


# ---------------------------------------------------------------- concentración
def test_concentracion_excluye_pool_une_cuentas_y_separa_programas(world):
    pool, whale, locker = wallet("pool", False), wallet("whale"), wallet("locker", False)
    small = [(wallet(f"s{i}"), 5) for i in range(12)]
    world.holders["m"] = [(pool, 400), (whale, 60), (whale, 40), (locker, 150), *small]
    data = c.concentration(world.rpc, "m", pool)
    assert data["pool_pct"] == 40.0
    assert data["top10_raw_pct"] == pytest.approx(10 + 15 + 8 * 0.5)
    assert data["top10_wallets_pct"] == pytest.approx(10 + 9 * 0.5)


def test_marca_cuando_hay_menos_de_10_wallets(world):
    pool = wallet("pool", False)
    world.holders["m"] = [(pool, 400)] + [(wallet(f"l{i}", False), 9) for i in range(15)] + [(wallet("w"), 8)]
    data = c.concentration(world.rpc, "m", pool)
    assert data["wallets_counted"] == 1 and data["top10_wallets_pct"] == 0.8


# ---------------------------------------------------------------- fallos señalados en la auditoría
def test_si_falla_el_lote_consulta_uno_por_uno(world, store):
    world.add("a", T0 - 60, usd=60_000)
    world.add("b", T0 - 50, usd=60_000)
    run(world, store)
    real = world.dex

    def no_batches(pools):
        if len(pools) > 1:
            raise c.SourceError("HTTP 400")
        return real(pools)

    world.dex, world.now = no_batches, T0 + 6 * HOUR
    run(world, store)
    assert [s["status"] for s in snaps(store)] == ["ok", "ok"]


def test_servicio_caido_no_insiste_pool_por_pool():
    calls = []

    def down(pools):
        calls.append(len(pools))
        raise c.SourceError("HTTP 503")

    assert c.fetch_pairs(down, [str(i) for i in range(90)]) == ({}, set())
    assert calls == [30, 1, 1]


def test_cursor_sin_hora_de_bloque_no_deja_hueco(world, store):
    world.add("a", T0 - 60)
    real = world.rpc

    def without_time(method, params):
        answer = real(method, params)
        if method == "getSignaturesForAddress" and world.now == T0:
            return [{**entry, "blockTime": None} for entry in answer]
        return answer

    world.rpc = without_time
    run(world, store)
    world.now = T0 + 1800
    world.add("tardia", T0 - 5)
    run(world, store)
    assert len(store.read(store.pools_path)) == 2


def test_transacciones_raras_no_traban_el_contador(world, store):
    world.add("sin-hora", T0 - 60)
    world.add("cortada", T0 - 50)
    world.add("buena", T0 - 40)
    world.txs[0][2]["blockTime"] = None
    instruction = world.txs[1][2]["transaction"]["message"]["instructions"][1]
    instruction["accounts"] = instruction["accounts"][:9]        # PUMP_AMM queda de última
    run(world, store)
    world.now = T0 + 6 * HOUR
    run(world, store)
    assert len(store.read(store.pools_path)) == 1 and len(snaps(store)) == 1
    assert len(store.state()["retry"]) == 2


def test_conexion_cortada_a_mitad_de_respuesta(monkeypatch):
    def cut(request, timeout):
        raise http.client.IncompleteRead(b"")

    monkeypatch.setattr(c.urllib.request, "urlopen", cut)
    monkeypatch.setattr(c.time, "sleep", lambda _: None)
    with pytest.raises(c.SourceError):
        c.http_json("https://x")


def test_holders_malformados_no_tumban_la_corrida(world, store):
    world.add("a", T0 - 60, usd=60_000)
    run(world, store)
    real = world.rpc
    world.rpc = lambda method, params: None if method == "getTokenSupply" else real(method, params)
    world.now = T0 + 6 * HOUR
    assert run(world, store) == 0
    assert snaps(store) == []


# ---------------------------------------------------------------- modo check
def fill(world, size=45):
    for i in range(size):
        world.add(f"k{i}", T0 - 2 * HOUR - i * 60, usd=1_000 + i, quote=c.PUMP_TOKEN if i % 2 else None)
        world.add(f"r{i}", T0 - 2 * HOUR - i * 60, creates=False)
    world.add("nueva", T0 - 5)


def test_check_prueba_un_lote_completo(world, store, capsys):
    fill(world)
    assert c.command_check(world.rpc, world.dex) == 0
    out = capsys.readouterr().out
    assert "lote de 30 aceptado, 30 pares" in out and "coinciden en 30 de 30" in out
    assert "Todo listo." in out and not store.root.exists()


def test_check_detecta_token_cruzado_y_boveda_ausente(world, capsys):
    fill(world)
    world.quotes = {pool: c.WSOL for pool in world.quotes}
    assert c.command_check(world.rpc, world.dex) == 1
    assert "no coinciden" in capsys.readouterr().out
    other = World()
    fill(other)
    other.holders = {mint: [(wallet("w"), 50)] for mint in other.holders}
    assert c.command_check(other.rpc, other.dex) == 1
    assert "bóveda" in capsys.readouterr().out


# ---------------------------------------------------------------- errores y secretos
def test_la_clave_nunca_aparece_en_los_errores(monkeypatch, store, world, capsys):
    secret = "https://rpc.example/?api-key=CLAVE-SECRETA"

    def boom(request, timeout):
        raise urllib.error.URLError(f"no route to {request.full_url}")

    monkeypatch.setattr(c.urllib.request, "urlopen", boom)
    monkeypatch.setattr(c.time, "sleep", lambda _: None)
    assert c.command_run(c.Rpc(secret), world.dex, store, world.clock) == 1
    assert c.command_check(c.Rpc(secret), world.dex) == 1
    written = "".join(p.read_text() for p in store.root.iterdir())
    assert "CLAVE" not in capsys.readouterr().out + written


# ---------------------------------------------------------------- reporte
def test_reporte_cuenta_solo_dias_completos(world, store):
    clean = [(wallet(f"c{i}"), 10) for i in range(10)]           # 10%
    dirty = [(wallet(f"d{i}"), 30) for i in range(10)]           # 30%
    start = 1_798_675_200                                        # 31 dic 2026 00:00 UTC
    world.now = start - 60
    run(world, store)
    for day in range(3):
        for i in range(4):
            world.add(f"{day}-{i}", start + day * 86400 + i * HOUR, usd=60_000 if i < 3 else 500,
                      quote=c.PUMP_TOKEN if i == 0 else None, holders=clean if i < 2 else dirty)
    while world.now < start + 3 * 86400 + 12 * HOUR:
        world.now += 1800
        run(world, store)
    days = c.summarize(store.read(store.pools_path), snaps(store))
    assert [d["completo"] for d in days] == [False, True, False]
    row = days[1]["umbrales"][50_000]
    assert (row["vivos"], row["SOL"], row["PUMP"], row["max_limpios"]) == (3, 2, 1, 2)
    text = c.render(days)
    assert "Media de 1 día(s)" in text and "Solo pares en SOL: 1.0/día, NO alcanza" in text
    assert "Solo pares en PUMP: 1.0/día" in text and "Todos los pares: 2.0/día" in text


def test_reporte_vacio():
    assert "Todavía no hay días completos" in c.render(c.summarize([], []))
