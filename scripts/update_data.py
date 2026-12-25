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
    权威源  B站原版 Toy 的 data.js —— 份额 tushare fund_share × 净值 tushare
            fund_nav，指数东财日线。每次运行先同步，原版优先覆盖同日期点。
    本地源  份额 = 行情快照规模(东财f116/腾讯f45) ÷ 收盘价；
            净值 = 天天基金 fund_nav（与原版 tushare fund_nav 同口径）；
            指数 = 东财日线。仅在原版不可达或原版落后时用于补新交易日。
            实测 2026-12-21 独立复算 9112.52 亿，原版 9112.86 亿，
            差 0.34 亿（0.004%），θ 差 0.0001pp。
    备源    腾讯行情（东财被限流时自动降级）—— 日K收盘价与东财一致

更新策略：
    - 每次先同步原版 data.js，原版优先覆盖同日期点（含事后修正的历史点）
    - 本地补新交易日：份额 × 单位净值。净值 T+1 披露，取不晚于当日的最近值；
      缺口日份额按当前份额近似
    - 同日重复运行：已从原版同步时不再用行情快照覆盖，幂等
    - 网络失败：数据文件保持原样，安全退出并报错

用法：
    python update_data.py            # 同步原版 + 更新并重新生成 data.js / snapshot.html
    python update_data.py --check    # 只检查不写文件
    python update_data.py --no-sync  # 跳过原版同步，纯本地净值口径计算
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
from datetime import datetime, timedelta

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


def fund_navs(code, start_date, end_date):
    """天天基金历史单位净值 {date: nav}。免令牌，与原版 fund_nav 同口径。"""
    out = {}
    page, size = 1, 20  # 接口 pageSize>20 会返回空，必须分页
    while True:
        url = ("https://api.fund.eastmoney.com/f10/lsjz?fundCode=%s"
               "&pageIndex=%d&pageSize=%d&startDate=%s&endDate=%s"
               % (code, page, size, start_date, end_date))
        txt = http_get(url, referer="https://fundf10.eastmoney.com/",
                       timeout=15, retries=3)
        d = json.loads(txt)
        rows = (d.get("Data") or {}).get("LSJZList") or []
        for r in rows:
            v = r.get("DWJZ")
            if r.get("FSRQ") and v not in (None, "", "-"):
                out[r["FSRQ"]] = float(v)
        total = d.get("TotalCount") or 0
        if len(rows) < size or page * size >= total:
            break
        page += 1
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


# ---------------------------------------------------------------- 上游原版同步
UPSTREAM_ENTRY = "https://www.bilibili.com/toy/longdui-holdings/index.html"
UPSTREAM_TOY_RE = re.compile(
    r'https://www\.bilibilitoy\.com/toy/longdui-holdings/[^"\']+/index\.html')


def fetch_upstream():
    """拉取 B 站原版 Toy 的 data.js，返回 (points, meta, url)。"""
    entry = http_get(UPSTREAM_ENTRY, referer="https://www.bilibili.com/",
                     timeout=15, retries=2)
    m = UPSTREAM_TOY_RE.search(entry)
    if not m:
        raise RuntimeError("未解析到原版 Toy 资源地址")
    base = m.group(0).rsplit("/", 1)[0] + "/"
    url = base + "data/data.js"
    txt = http_get(url, referer=m.group(0), timeout=15, retries=2)
    mm = re.search(r"window\.LONGTUAN_DATA\s*=\s*(\{.*\})\s*;?\s*$", txt, re.S)
    if not mm:
        raise RuntimeError("原版 data.js 格式异常")
    d = json.loads(mm.group(1))
    return d.get("points", []), d.get("meta", {}), url


def merge_points(local, upstream):
    """原版优先；本地独有日期保留；dTheta 按合并后序列统一重算。"""
    by_date = {p["date"]: p for p in local}
    for p in upstream:
        by_date[p["date"]] = p
    out = [by_date[d] for d in sorted(by_date)]
    for i, p in enumerate(out):
        p["dTheta"] = 0.0 if i == 0 else round(
            p["theta"] - out[i - 1]["theta"], 4)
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
    head = ("/* 自动生成，请勿手改；权威源：B站原版 Toy（份额×净值）\n"
            " * 本地补源：东方财富（份额×价格）/腾讯；由 scripts/update_data.py 维护 */\n")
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
    no_sync = "--no-sync" in sys.argv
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

    # ---- 0. 先同步原版权威数据（份额×净值口径），失败则退回本地口径 ----
    upstream_synced = False
    upstream_url = None
    upstream_end = None
    upstream_dates = set()
    try:
        if no_sync:
            raise RuntimeError("已指定 --no-sync")
        up_points, up_meta, upstream_url = fetch_upstream()
        if up_points:
            upstream_synced = True
            upstream_end = up_points[-1]["date"]
            upstream_dates = {p["date"] for p in up_points}
            merged = merge_points(points, up_points)
            if merged != points:
                data["points"] = merged
                points = merged
                last = points[-1]
                last_date = last["date"]
            meta["source"] = (up_meta.get("source", meta["source"]) +
                              "；本地脚本自动同步原版 Toy 数据")
    except Exception as e:
        warnings.append("原版同步失败(%s)，沿用本地口径" % str(e)[:60])

    # ---- 1. 数据源：先东财，失败降级腾讯 ----
    # K线从 last_date 往前多取 15 个自然日，保证「最新交易日的前一交易日」
    # 也在 idx_rows 里（份额修正、held_back 判断都要用到）。
    _beg15 = (datetime.strptime(last_date, "%Y-%m-%d")
              - timedelta(days=15)).strftime("%Y-%m-%d")
    try:
        idx_rows = em_kline("1.000300", _beg15.replace("-", ""))
        for code in meta["basket_codes"]:
            etf_maps[code] = dict(em_kline(secid_of(code),
                                           _beg15.replace("-", "")))
        secids = [secid_of(c) for c in meta["basket_codes"]]
        em = em_scale(secids)
        for code in meta["basket_codes"]:
            snap_by_code[code] = em[secid_of(code)]
        basket_source = "eastmoney"
    except Exception as e1:
        warnings.append("东财不可用(%s)，降级腾讯" % str(e1)[:70])
        try:
            idx_rows = tx_kline("sh000300", _beg15)
            for code in meta["basket_codes"]:
                etf_maps[code] = dict(tx_kline(code, _beg15))
            snap_by_code = tx_scale(meta["basket_codes"])
            basket_source = "tencent"
        except Exception as e2:
            raise SystemExit("主源与备源均失败，数据未改动。\n东财: %s\n腾讯: %s"
                             % (str(e1)[:100], str(e2)[:100]))

    idx_map = dict(idx_rows)
    if not idx_map:
        raise SystemExit("指数K线为空，数据未改动")
    latest_trade_date = idx_rows[-1][0]
    basket_price_basis = round(
        sum(snap_by_code[c] for c in meta["basket_codes"]), 2)

    # 份额 = 规模快照 / 最新收盘价（亿份）。快照主源东财 f116、备源腾讯 f45，
    # 两者均为份额×二级市场价格；除以价格还原份额，再乘净值得到原版口径。
    # 注意：行情快照的份额字段比交易日慢一天，D 日晚抓到的是 D-1 日的登记数。
    by_date_ref = {p["date"]: p for p in points}
    shares_now = {}
    for code in meta["basket_codes"]:
        px = etf_maps[code].get(latest_trade_date)
        if px and snap_by_code.get(code):
            shares_now[code] = snap_by_code[code] / px

    # ---- 1.5 净值：原版口径 B(t) = 份额 × 单位净值 ----
    # 起点往前推 15 天，自愈/份额修正要核上一交易日（T-1）的净值。
    nav_maps = {}
    nav_end = datetime.now().strftime("%Y-%m-%d")
    for code in meta["basket_codes"]:
        try:
            nav_maps[code] = fund_navs(code[2:], _beg15, nav_end)
        except Exception as e:
            warnings.append("净值缺失 %s: %s" % (code, str(e)[:40]))

    # ---- 2. 需要新增/刷新的日期 ----
    # 规则：T 日净值 T 日 20:00 后才披露。净值未披露的交易日不算「最新完整日」，
    # 不新增点——否则会用隔夜已变的份额去算前一天，必错。
    # 1) 新增：last_date 之后、且净值已披露的交易日
    # 2) 刷新：本地带 est 标记的点（当时净值未披露按价格外推），现净值已披露
    # 3) 自愈：带 shares 记录但篮子与「份额×净值」不符的点
    def nav_ready(dd):
        return all(dd in nav_maps.get(c, {}) for c in meta["basket_codes"])

    new_dates = [d for d, _ in idx_rows
                 if d > last_date and nav_ready(d)]
    held_back = [d for d, _ in idx_rows
                 if d > last_date and not nav_ready(d)]
    refresh_only = False
    refreshed_dates = []
    for p in points:
        if p.get("est"):
            dd = p["date"]
            if nav_ready(dd):
                refreshed_dates.append(dd)
    for p in points:
        dd = p["date"]
        sh = p.get("shares")
        if not sh or dd in refreshed_dates or dd in upstream_dates:
            continue
        if not nav_ready(dd):
            continue
        b_calc = round(sum(sh.get(c, 0) * nav_maps[c][dd]
                           for c in meta["basket_codes"]), 2)
        if abs(b_calc - p.get("basket", 0)) > 0.01:
            refreshed_dates.append(dd)
    # ---- 份额回填：T 日 22:30 抓到的快照份额 = T-1 日的登记份额 ----
    # 实测：12-24 22:30 快照份额 × 12-23 净值 = 9214.64，与原版 12-23 的 9214.65
    # 吻合；而 12-23 22:30 抓的份额 × 12-23 净值 = 9060.13（差 154 亿，因 510310
    # 当日 +37 亿份申购没体现）。说明快照份额落后一天，且 T 日份额要到 T 日深夜
    # 才陆陆续续进快照（实测 23:15 起部分基金才变，各只时间不一）。
    # 所以：22:00~23:00 跑 → 用快照回填上一交易日的 shares 并重算该日。
    # 该窗口外（快照已是混合状态）不动份额，避免写脏。
    shares_fixed = None
    _hhmm = datetime.now().strftime("%H%M")
    if "2200" <= _hhmm <= "2300":
        prev_dates = [d for d, _ in idx_rows if d < latest_trade_date]
        if prev_dates:
            target = prev_dates[-1]
            rec = by_date_ref.get(target)
            new_sh = {c: round(shares_now.get(c, 0), 4)
                      for c in meta["basket_codes"] if shares_now.get(c)}
            if (rec is not None
                    and len(new_sh) == len(meta["basket_codes"])
                    and target not in upstream_dates and nav_ready(target)):
                rec["shares"] = new_sh
                rec.pop("shares_provisional", None)
                shares_fixed = target
                if target not in refreshed_dates and target not in new_dates:
                    refreshed_dates.append(target)

    for dd in refreshed_dates:
        if dd not in new_dates:
            new_dates.append(dd)
    new_dates.sort()
    if held_back:
        warnings.append("%s 净值尚未披露（T日20:00后披露），本次不生成新点"
                        % ", ".join(held_back))
    if not new_dates:
        if refreshed_dates:
            new_dates = refreshed_dates
            refresh_only = True
        elif (latest_trade_date == last_date and basket_source == "eastmoney"
                and not upstream_synced):
            new_dates = [last_date]
            refresh_only = True
        else:
            if not check_only:
                if upstream_synced:
                    meta["end_date"] = points[-1]["date"]
                    meta["updated_at"] = datetime.now().strftime("%Y-%m-%d")
                    meta["point_count"] = len(points)
                    save_data_js(data_path, data)
                # 数据无变化，但保持 snapshot.html 与 data.js 同步（首次运行时生成）
                save_snapshot_html(web_dir, data)
            report = {
                "status": "synced" if upstream_synced and upstream_end == last_date
                          else "up_to_date",
                "latest_date": last_date,
                "latest_theta": last["theta"],
                "latest_basket": last["basket"],
                "latest_index": last["index"],
                "total_points": len(points),
                "basket_source": basket_source,
                "basket_price_basis": basket_price_basis,
                "nav_source": "天天基金 fund_nav（原版同口径）",
                "upstream_url": upstream_url,
                "upstream_end": upstream_end,
                "warnings": warnings,
                "message": ("已与原版对齐（最近交易日 %s）" % last_date
                            if upstream_synced and upstream_end == last_date
                            else "数据已是最新（最近交易日 %s），无需更新" % last_date),
            }
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return

    P0, B0, D0, X0, DEN0 = (meta["P0"], meta["B0"], meta["D0"],
                            meta["X0"], meta["DEN0"])

    by_date_ref = {p["date"]: p for p in points}

    # 份额 = 规模快照 / 最新收盘价（亿份）。快照主源东财 f116、备源腾讯 f45，
    # 两者均为份额×二级市场价格；除以价格还原份额，再乘净值得到原版口径。
    # 关键：份额是「最新交易日」的。重算历史日期时不能用它——ETF 份额每天
    # 都在变，拿今天的份额算昨天会系统性偏高/偏低。
    shares_now = {}
    for code in meta["basket_codes"]:
        px = etf_maps[code].get(latest_trade_date)
        if px and snap_by_code.get(code):
            shares_now[code] = snap_by_code[code] / px

    # 历史日份额：优先用写入当日保存的 shares（当时快照份额，最准）；
    # 其次用该日 basket/nav 反推（该日 basket 已可信时成立）。
    # 最后才退回今日份额——那会引入份额隔夜漂移误差，属兜底。
    # 若该日 basket 是 est（净值未披露时按价格外推），反推份额 = 价基份额，
    # 与当日收盘份额接近，也可接受。
    def shares_of(code, d):
        if d == latest_trade_date:
            return shares_now.get(code, 0)
        rec = by_date_ref.get(d)
        if rec:
            sh = rec.get("shares")
            if sh and sh.get(code):
                return sh[code]
            if rec.get("basket"):
                m = nav_maps.get(code, {})
                nav = m.get(d)
                if nav is None:
                    ks = sorted(k for k in m if k <= d)
                    nav = m[ks[-1]] if ks else None
                if nav:
                    return rec["basket"] / nav
        # 兜底：拿今日快照份额算历史日，会因隔夜申赎产生偏差
        warnings.append("%s 缺少当日份额记录，借用最新份额估算（可能有漂移）" % d)
        return shares_now.get(code, 0)

    def nav_of(code, d):
        m = nav_maps.get(code, {})
        if d in m:
            return m[d]
        ks = sorted(k for k in m if k <= d)  # 净值 T+1：取不晚于当日的最近值
        return m[ks[-1]] if ks else None

    def nav_est(code, d):
        """当日单位净值。未披露（T+1）时按价格比例外推：nav(T-1)×P(d)/P(T-1)。
        不能用旧净值原样相乘——那等于把篮子规模冻结在昨日，行情涨跌被抹掉。"""
        m = nav_maps.get(code, {})
        if d in m:
            return m[d], False
        ks = sorted(k for k in m if k <= d)
        if not ks:
            return None, True
        base_d, base_nav = ks[-1], m[ks[-1]]
        p_d = etf_maps[code].get(d)
        p_b = etf_maps[code].get(base_d)
        if p_d and p_b:
            return base_nav * p_d / p_b, True
        return base_nav, True

    def basket_estimate(d):
        """与原版一致：份额 × 单位净值。净值全缺时退回份额×价格。"""
        tot, got, est = 0.0, 0, 0
        for code in meta["basket_codes"]:
            nav, is_est = nav_est(code, d)
            if nav is None:
                continue
            if is_est:
                est += 1
            tot += shares_of(code, d) * nav
            got += 1
        if got == 0:
            return basket_price_basis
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
        # 当日净值是否全部披露；未披露则打 est 标记，次日重跑自动覆盖
        nav_ok = all(d in nav_maps.get(c, {}) for c in meta["basket_codes"])
        # 当日快照份额是「当晚抓的」，登记口径滞后一天（见上方份额回填）。
        # 先存进该点当暂定值供画图用，次日 22:00~23:00 跑时会被回填成真值。
        sh_snap = {c: round(shares_now.get(c, 0), 4)
                   for c in meta["basket_codes"]} if d == latest_trade_date else None
        if d in by_date:
            by_date[d].update(index=p_t, basket=b_t, theta=theta)
            if nav_ok:
                by_date[d].pop("est", None)
            else:
                by_date[d]["est"] = True
            if sh_snap and d == latest_trade_date:
                by_date[d]["shares"] = sh_snap
                by_date[d]["shares_provisional"] = True
            refreshed += 1
        else:
            rec = {"date": d, "index": p_t, "basket": b_t,
                   "theta": theta, "dTheta": 0.0}
            if not nav_ok:
                rec["est"] = True
            if sh_snap:
                rec["shares"] = sh_snap
                rec["shares_provisional"] = True
            by_date[d] = rec
            updated.append(by_date[d])
            added += 1

    # 净值未披露日：在报告里显式标注，避免把估算值当权威值
    nav_missing = []
    for d in new_dates:
        miss = [c for c in meta["basket_codes"]
                if d not in nav_maps.get(c, {})]
        if miss:
            nav_missing.append(d)
            warnings.append("%s 净值尚未披露，按价格比例外推估算篮子规模"
                            "（明日净值披露后重跑可覆盖为精确值）" % d)

    updated.sort(key=lambda p: p["date"])
    for i, p in enumerate(updated):
        p["dTheta"] = 0.0 if i == 0 else round(
            p["theta"] - updated[i - 1]["theta"], 4)

    # ---- 4. 写文件 ----
    data["points"] = updated
    meta["end_date"] = updated[-1]["date"]
    meta["updated_at"] = datetime.now().strftime("%Y-%m-%d")
    meta["point_count"] = len(updated)
    if not upstream_synced:
        meta["source"] = ("份额: 行情快照规模÷收盘价（东财f116/腾讯f45）｜"
                          "净值: 天天基金 fund_nav｜指数: 东财日线；"
                          "历史种子数据: 原作者 data.js (2024-09-24 ~ %s)"
                          % last_date)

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
        "basket_price_basis": basket_price_basis,
        "nav_source": "天天基金 fund_nav（原版同口径）",
        "basket_is_nav_basis": all(nav_of(c, latest["date"]) for c in
                                   meta["basket_codes"]),
        "basket_is_exact_nav": not nav_missing,
        "warnings": warnings,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
