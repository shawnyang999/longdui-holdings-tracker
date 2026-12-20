#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
龙队持仓跟踪 · 沪深300ETF 穿透率 —— 数据更新器
================================================

追踪汇金与社保通过直接持股及 ETF 间接持有，在沪深300指数调整市值中的
占比变化（穿透率 θ）。

公式（与原版一致）：
    θ(t) = [ D0 × (P(t)/P0) + X0 × (B(t)/B0) ] ÷ [ DEN0 × (P(t)/P0) ] × 100%

    D0   锚点日直接持有（汇金+社保，亿元）
    X0   锚点日汇金经ETF间接持有（亿元）
    B0   锚点日7只核心宽基ETF规模合计（亿元）
    P0   锚点日沪深300收盘点位
    DEN0 锚点日沪深300调整市值（亿元）

数据源（免费、无需令牌、纯Python标准库、零依赖）：
    主源  东方财富 push2/push2his —— 指数/ETF日线 + ETF实时规模(f116)，
          口径与原版数据完全一致（已核对：2026-12-18 篮子 8923.15 亿元）
    备源  腾讯行情（东财被限流时自动降级）—— 日K收盘价与东财完全一致；
          ETF规模字段与东财存在 ≤1.5% 口径偏差，仅在降级日使用并在结果中警告

更新策略：
    - 新增交易日：最新日用实时快照（精确），更早的缺口日用
      「当前份额 × 当日收盘价」估算（长期未运行造成的缺口无法回溯份额变动，
      单点误差约 0.01~0.03pp，不影响趋势判断）
    - 同日重复运行：仅主源（东财）口径下刷新当日点，幂等
    - 网络失败：数据文件保持原样，安全退出并报错

用法：
    python update_data.py            # 更新并重新生成 data.js / snapshot.html
    python update_data.py --check    # 只检查不写文件
    python update_data.py --web-dir <目录>   # 指定 web 目录（默认脚本上级的 web/）

跨电脑迁移：整个 skill 文件夹拷走即可，只需 Python 3.9+，无第三方依赖。
"""

import json
import re
import sys
import gzip
import time
import urllib.request
from pathlib import Path
from datetime import datetime

SKILL_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = SKILL_ROOT / "web"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


# ---------------------------------------------------------------- HTTP
def http_get(url, referer="https://quote.eastmoney.com/", timeout=20, retries=5):
    """带指数退避重试的 HTTP GET，自动解压 gzip，返回文本。"""
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Referer": referer,
                "Accept-Encoding": "gzip",
            })
            data = urllib.request.urlopen(req, timeout=timeout).read()
            try:
                data = gzip.decompress(data)
            except Exception:
                pass
            return data.decode("utf-8", errors="ignore")
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(1.0 + attempt)  # 东财偶发掐断连接，退避重试
    raise RuntimeError("请求失败 %s: %s" % (url[:90], last_err))


def secid_of(code):
    """sh510300 -> 1.510300；sz159919 -> 0.159919"""
    return ("1." if code.lower().startswith("sh") else "0.") + code[2:]


# ---------------------------------------------------------------- 主源：东方财富
def em_kline(secid, beg_date):
    """东财日K：[(date, close)] 升序。"""
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?"
           "secid=%s&fields1=f1,f2,f3&fields2=f51,f53&klt=101&fqt=0"
           "&beg=%s&end=20500101" % (secid, beg_date))
    d = json.loads(http_get(url))
    rows = []
    for line in ((d.get("data") or {}).get("klines") or []):
        parts = line.split(",")
        if len(parts) >= 2:
            rows.append((parts[0], float(parts[1])))
    return rows


def em_scale(secids):
    """东财实时规模快照：{secid: 亿元}。f116=流通市值(元)。"""
    out = {}
    for secid in secids:
        url = ("https://push2.eastmoney.com/api/qt/stock/get?"
               "secid=%s&fields=f12,f14,f116" % secid)
        d = json.loads(http_get(url))
        v = (d.get("data") or {}).get("f116")
        if v in (None, "-", 0):
            raise RuntimeError("东财快照缺失 %s" % secid)
        out[secid] = float(v) / 1e8
    return out


# ---------------------------------------------------------------- 备源：腾讯
def tx_kline(symbol, beg_date, days=260):
    """腾讯日K（不复权）：[(date, close)] 升序。收盘价与东财一致。"""
    url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?"
           "param=%s,day,,,%d," % (symbol, days))
    txt = http_get(url, referer="https://gu.qq.com/")
    d = json.loads(txt)
    node = d.get("data", {}).get(symbol) or {}
    rows = node.get("day") or node.get("qfqday") or []
    out = []
    for r in rows:
        if len(r) >= 3 and r[0] >= beg_date:
            out.append((r[0], float(r[2])))  # [date, open, close, high, low, vol]
    return out


def tx_scale(codes):
    """腾讯实时行情规模：{code: 亿元}。字段[45]≈总市值。"""
    url = "https://qt.gtimg.cn/q=" + ",".join(codes)
    txt = http_get(url, referer="https://gu.qq.com/")
    # 腾讯返回 GBK
    try:
        txt = txt.encode("latin-1", errors="ignore").decode("gbk", errors="ignore")
    except Exception:
        pass
    out = {}
    for line in txt.strip().split(";"):
        line = line.strip()
        if "=" not in line:
            continue
        var, content = line.split("=", 1)
        code = var.replace("v_", "").strip()
        fields = content.strip().strip('"').split("~")
        if len(fields) > 45:
            try:
                out[code] = float(fields[45])  # 总市值（亿元）
            except ValueError:
                pass
    if len(out) != len(codes):
        raise RuntimeError("腾讯快照缺失")
    return out


# ---------------------------------------------------------------- 数据文件
def load_data_js(web_dir):
    path = web_dir / "data" / "data.js"
    text = path.read_text(encoding="utf-8")
    m = re.search(r"window\.LONGTUAN_DATA\s*=\s*(\{.*\})\s*;?\s*$", text, re.S)
    if not m:
        raise RuntimeError("data.js 格式异常：未找到 window.LONGTUAN_DATA")
    return json.loads(m.group(1)), path


def save_data_js(path, payload):
    head = ("/* 自动生成，请勿手改；数据源：东方财富（主）/腾讯（备）\n"
            " * 由 scripts/update_data.py 维护；口径与原版一致（份额×价格≈份额×净值） */\n")
    body = "window.LONGTUAN_DATA = " + json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")) + ";\n"
    path.write_text(head + body, encoding="utf-8")


def save_snapshot_html(web_dir, payload):
    """生成单文件版页面（数据内联），任何浏览器直接打开即可。"""
    src = web_dir / "index.html"
    dst = web_dir / "snapshot.html"
    html = src.read_text(encoding="utf-8")
    tag = '<script src="data/data.js"></script>'
    if tag not in html:
        raise RuntimeError("index.html 中未找到 data.js 引用")
    inline = "<script>window.LONGTUAN_DATA = " + json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")) + ";</script>"
    dst.write_text(html.replace(tag, inline), encoding="utf-8")


# ---------------------------------------------------------------- 主流程
def main():
    check_only = "--check" in sys.argv
    web_dir = WEB_DIR
    if "--web-dir" in sys.argv:
        web_dir = Path(sys.argv[sys.argv.index("--web-dir") + 1])

    data, data_path = load_data_js(web_dir)
    meta, points = data["meta"], data["points"]
    last = points[-1]
    last_date = last["date"]
    today = datetime.now().strftime("%Y-%m-%d")

    warnings = []
    basket_source = None
    snap_by_code = {}      # {sh510300: 亿元}
    idx_map = {}           # {date: close}
    etf_maps = {}          # {code: {date: close}}

    # ---- 1. 数据源：先东财，失败降级腾讯 ----
    try:
        idx_rows = em_kline("1.000300", last_date.replace("-", ""))
        for code in meta["basket_codes"]:
            etf_maps[code] = dict(em_kline(secid_of(code),
                                           last_date.replace("-", "")))
        secids = [secid_of(c) for c in meta["basket_codes"]]
        em = em_scale(secids)
        for code in meta["basket_codes"]:
            snap_by_code[code] = em[secid_of(code)]
        basket_source = "eastmoney"
    except Exception as e1:
        warnings.append("东财不可用(%s)，降级腾讯" % str(e1)[:70])
        try:
            idx_rows = tx_kline("sh000300", last_date)
            for code in meta["basket_codes"]:
                etf_maps[code] = dict(tx_kline(code, last_date))
            snap_by_code = tx_scale(meta["basket_codes"])
            basket_source = "tencent"
        except Exception as e2:
            raise SystemExit("主源与备源均失败，数据未改动。\n东财: %s\n腾讯: %s"
                             % (str(e1)[:100], str(e2)[:100]))

    idx_map = dict(idx_rows)
    if not idx_map:
        raise SystemExit("指数K线为空，数据未改动")
    latest_trade_date = idx_rows[-1][0]
    basket_now = round(sum(snap_by_code[c] for c in meta["basket_codes"]), 2)

    # ---- 2. 需要新增/刷新的日期 ----
    # 只追加 last_date 之后的新交易日；仅当没有新交易日、且为主源口径时，
    # 才刷新当日点（幂等：主源快照与原口径一致）
    new_dates = [d for d, _ in idx_rows if d > last_date]
    refresh_only = False
    if not new_dates:
        if latest_trade_date == last_date and basket_source == "eastmoney":
            new_dates = [last_date]
            refresh_only = True
        else:
            if not check_only:
                # 数据无变化，但保持 snapshot.html 与 data.js 同步（首次运行时生成）
                save_snapshot_html(web_dir, data)
            report = {
                "status": "up_to_date",
                "latest_date": last_date,
                "latest_theta": last["theta"],
                "latest_basket": last["basket"],
                "latest_index": last["index"],
                "total_points": len(points),
                "basket_source": basket_source,
                "basket_now": basket_now,
                "warnings": warnings,
                "message": "数据已是最新（最近交易日 %s），无需更新" % last_date,
            }
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return

    P0, B0, D0, X0, DEN0 = (meta["P0"], meta["B0"], meta["D0"],
                            meta["X0"], meta["DEN0"])

    # 估算用：当前各ETF份额 = 规模 / 最新收盘价（亿份）
    shares_now = {}
    for code in meta["basket_codes"]:
        px = etf_maps[code].get(latest_trade_date)
        if px and snap_by_code.get(code):
            shares_now[code] = snap_by_code[code] / px

    def basket_estimate(d):
        if d == latest_trade_date:
            return basket_now  # 最新交易日：实时快照
        # 缺口日：当前份额 × 当日收盘价（估算）
        tot = 0.0
        for code in meta["basket_codes"]:
            px = etf_maps[code].get(d)
            if px is None:
                ks = sorted(etf_maps[code])
                px = etf_maps[code][ks[-1]] if ks else 0
            tot += shares_now.get(code, 0) * px
        return round(tot, 2)

    # ---- 3. 逐日计算 ----
    updated = [dict(p) for p in points]
    by_date = {p["date"]: p for p in updated}
    added, refreshed = 0, 0

    for d in new_dates:
        p_t = idx_map.get(d)
        if p_t is None:
            continue
        b_t = basket_estimate(d)
        theta = round((D0 * (p_t / P0) + X0 * (b_t / B0))
                      / (DEN0 * (p_t / P0)) * 100.0, 4)
        if d in by_date:
            by_date[d].update(index=p_t, basket=b_t, theta=theta)
            refreshed += 1
        else:
            by_date[d] = {"date": d, "index": p_t, "basket": b_t,
                          "theta": theta, "dTheta": 0.0}
            updated.append(by_date[d])
            added += 1

    updated.sort(key=lambda p: p["date"])
    for i, p in enumerate(updated):
        p["dTheta"] = 0.0 if i == 0 else round(
            p["theta"] - updated[i - 1]["theta"], 4)

    # ---- 4. 写文件 ----
    data["points"] = updated
    meta["end_date"] = updated[-1]["date"]
    meta["updated_at"] = datetime.now().strftime("%Y-%m-%d")
    meta["point_count"] = len(updated)
    meta["source"] = ("指数/ETF规模: 东方财富行情接口（主）/腾讯（备），"
                      "口径与原版一致；历史种子数据: 原作者 data.js "
                      "(2024-09-24 ~ %s)" % last_date)

    if not check_only:
        save_data_js(data_path, data)
        save_snapshot_html(web_dir, data)

    latest = updated[-1]
    prev = updated[-2] if len(updated) > 1 else None
    report = {
        "status": "updated" if not check_only else "check_only",
        "date": latest["date"],
        "theta_pct": latest["theta"],
        "dTheta_pp": latest["dTheta"],
        "index": latest["index"],
        "index_chg_pct": round((latest["index"] / prev["index"] - 1) * 100, 2) if prev else None,
        "basket_yi": latest["basket"],
        "added_points": added,
        "refreshed_points": refreshed,
        "refresh_only": refresh_only,
        "total_points": len(updated),
        "basket_source": basket_source,
        "basket_is_exact": (basket_source == "eastmoney"
                            and latest["date"] == latest_trade_date),
        "warnings": warnings,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
