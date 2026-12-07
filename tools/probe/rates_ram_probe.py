"""Probe round 3: run the new modules (pipeline.rexp, pipeline.ram) for real, and check the insurance basket's members
as Yahoo serves them (unit jumps, bad ticks) against the cleaned TA-125 candles in the repo."""
from __future__ import annotations

import json
import shutil
import traceback
from pathlib import Path

import pandas as pd

OUT = Path("probe_out")
OUT.mkdir(exist_ok=True)


def save(name, text):
    (OUT / name).write_text(text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, indent=1), encoding="utf-8")


for name in ("rexp", "ram"):
    try:
        mod = __import__(f"pipeline.{name}", fromlist=["run"])
        out, msg = mod.run()
        save(f"{name}_msg.txt", msg)
        shutil.copy(mod.OUT, OUT / f"{name}.json")
    except Exception:
        save(f"{name}_ERROR.txt", traceback.format_exc())

for sid in ("us_effr", "us_rexp_1y", "us_rexp_chg", "il_rexp_1y", "il_rexp_chg", "ram_ddr5_16gb", "ram_ddr4_16gb", "ram_ddr4_8gb", "ram_ddr5_rdimm32",
            "ram_ddr5_udimm16", "ram_c_ddr5_so8", "ram_c_ddr4_16gb", "ram_retail_ddr5", "ram_retail_ddr4"):
    p = Path("data/series") / f"{sid}.csv"
    if p.exists():
        shutil.copy(p, OUT / f"series_{sid}.csv")
for p in (Path("data/prices/zq.csv"), Path("data/prices/makam.csv")):
    if p.exists():
        shutil.copy(p, OUT / p.name)

try:
    from pipeline import markets
    from pipeline.israel import drop_spikes, fix_units
    u = markets.load_universe()
    mem = [it for g in u["groups"] for it in g["items"] if it["sym"] == "B:TAINS"][0]["basket"]
    bars = markets.yf_ohlc(mem, "2013-01-01")
    lines = []
    raw = bars["close"].copy()
    fixed = fix_units({"close": raw.copy()})
    tmp = {"close": raw.copy()}
    fix_units(tmp)
    n_sp = drop_spikes(tmp)
    lines.append(f"members: {list(raw.columns)}; first: {[raw[c].first_valid_index() for c in raw.columns]}; last: {raw.index[-1]}")
    lines.append(f"unit fixes: {fixed}; spikes dropped: {n_sp}")
    il = pd.read_csv("data/prices/il_close.csv", index_col=0)
    il.index = il.index.astype(str)
    for c in raw.columns:
        if c in il.columns:
            j = pd.concat([tmp["close"][c], il[c]], axis=1, join="inner").dropna()
            rr = (j.iloc[:, 0] / j.iloc[:, 1])
            lines.append(f"{c}: vs il_close n={len(j)} ratio min={rr.min():.4f} max={rr.max():.4f} share|dev|>1%={float(((rr - 1).abs() > 0.01).mean()):.4f}")
    px = markets.read_prices()
    px = px.reindex(px.index.union(raw.index))
    for c in raw.columns:
        px[c] = raw[c]
    ohl = markets.read_ohl()
    for f in ("open", "high", "low"):
        ohl[f] = markets._merge_frame(ohl[f], bars[f])
    px2 = markets.with_baskets(px, u)
    b = px2["B:TAINS"].dropna()
    lines.append(f"basket n={len(b)} {b.index[0]}..{b.index[-1]} last={b.iloc[-1]:.2f}")
    for y in range(2014, 2027):
        x0 = b[b.index < f"{y}-01-01"]
        x1 = b[b.index < f"{y + 1}-01-01"]
        if len(x0) and len(x1):
            lines.append(f"  {y}: {(x1.iloc[-1] / x0.iloc[-1] - 1) * 100:+.1f}%")
    bk = markets.basket_ohl(px2, ohl, "B:TAINS", mem)
    df = pd.DataFrame({"o": bk["open"], "h": bk["high"], "l": bk["low"], "c": px2["B:TAINS"]}).dropna()
    lines.append(df.tail(8).round(2).to_string())
    pay = markets.ohlc_payloads(px2, u=u).get("B:TAINS")
    lines.append(f"ohlc payload: {len(pay['t']) if pay else 0} days, non-null opens {sum(1 for x in pay['o'] if x is not None) if pay else 0}")
    save("basket.txt", "\n".join(lines))
except Exception:
    save("basket_ERROR.txt", traceback.format_exc())
print("done:", sorted(p.name for p in OUT.iterdir()))
