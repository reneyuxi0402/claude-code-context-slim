#!/usr/bin/env python3
"""
slim_calc.py：算一算现在 slim 划不划算。

slim 不是白做的：新会话醒来要把系统提示、工具说明、记忆重新写进缓存一遍，旧窗口交接也要花几个请求。
换来的是之后每个请求少读一大截上下文。这个脚本回答三个问题：

  1. 现在 slim 一次要花多少（按 API 标价折算）
  2. slim 之后大约第几个请求回本
  3. 如果一直干下去，上下文涨到多大再 slim 最省

它会在本机逐行解析会话文件，但只用每条回复的 id、模型名、usage 数字和时间；对话内容和 thinking 不输出、不上传，
打印出来的只有数字。只用 Python 3.9+ 标准库。

用法：
  python3 slim_calc.py 会话.jsonl --boot 90000                 # 读会话文件
  python3 slim_calc.py --boot 90000                            # 在 Claude Code 里跑，用 CLAUDE_CODE_SESSION_ID 找当前会话
  python3 slim_calc.py 会话.jsonl --boot 90000 --next 150      # 接下来大概还要干 150 个请求，直接给结论
  python3 slim_calc.py --context 520000 --growth 2500 --model claude-opus-5-5 --boot 90000   # 全部手填

--boot 要自己量：新会话醒来、读完该读的东西之后，上下文有多大。它取决于你家的系统提示、工具和记忆有多大，
每家不一样，没有通用的默认值。量法：开一个新会话，照平时醒来的流程走完，再对那个会话不带 --boot 跑一次
  python3 slim_calc.py 那个会话.jsonl
印出来的「上下文」就是这个数。不带 --boot 时只报现状，不算账。

这里的钱是 API 标价，只当尺子。订阅套餐的额度怎么折算，我们不知道。
"""

import argparse
import glob
import json
import math
import os
import sys
from datetime import datetime

PRICES_CHECKED = "2026-12-05"
# 每百万 token 的美元价：基础输入、输出、读缓存。出处是 Anthropic 官方价格页，PRICES_CHECKED 那天对过。
# 写缓存按基础输入价乘倍数：5 分钟档 1.25 倍，1 小时档 2 倍。读缓存各模型倍数不一样，所以单列。
PRICES = {
    "claude-fable-5-2":  dict(input=8,  output=40, read=0.20),
    "claude-mythos-5-2": dict(input=8,  output=40, read=0.20),
    "claude-fable-5-1":  dict(input=10, output=50, read=0.25),
    "claude-mythos-5-1": dict(input=10, output=50, read=0.25),
    "claude-fable-5":    dict(input=10, output=50, read=1.00),
    "claude-mythos-5":   dict(input=10, output=50, read=1.00),
    "claude-opus-5-5":   dict(input=4,  output=20, read=0.20),
    "claude-opus-5":     dict(input=5,  output=25, read=0.50),
    "claude-opus-4-8":   dict(input=5,  output=25, read=0.50),
    "claude-opus-4-7":   dict(input=5,  output=25, read=0.50),
    "claude-opus-4-6":   dict(input=5,  output=25, read=0.50),
    "claude-opus-4-5":   dict(input=5,  output=25, read=0.50),
    "claude-sonnet-5-5": dict(input=2,  output=10, read=0.10),
    "claude-sonnet-5":   dict(input=2,  output=10, read=0.20),
    "claude-sonnet-4-6": dict(input=3,  output=15, read=0.30),
    "claude-haiku-4-5":  dict(input=1,  output=5,  read=0.10),
}
WRITE_MULTIPLIER = {"5m": 1.25, "1h": 2.0}

RECENT_N = 20  # 涨速取最近多少个正增量
# 回本预测有多准：作者自己用的那一版、按作者家的常数回放过 54 例，绝对误差中位 11.5 个请求，只有 3 例正好。
# 只用来提醒别把它当精确数；这份脚本没有单独回放过。
PAYBACK_ERR = 11.5
# 旧窗口交接的三项默认值：作者机器上干活窗口的中位，取整。每家流程不一样，可以用参数改。
HANDOFF_REQUESTS = 3
HANDOFF_WRITE = 7_000
HANDOFF_OUTPUT = 3_000


class CalcError(Exception):
    pass


# ---------- 读会话 ----------

def find_session(session_id):
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    paths = glob.glob(os.path.join(base, "projects", "*", f"{session_id}.jsonl"))
    if not paths:
        raise CalcError(f"在 {base}/projects/ 下找不到 {session_id}.jsonl。把会话文件路径写在命令里，"
                        "或者用 --context / --growth / --model 手填。")
    return paths[0]


def prefix_tokens(usage):
    """一个请求的输入前缀：未缓存输入、缓存写、缓存读三项相加。"""
    return (usage.get("input_tokens") or 0) + (usage.get("cache_creation_input_tokens") or 0) \
        + (usage.get("cache_read_input_tokens") or 0)


def context_after(usage):
    """这条回复生成之后窗口有多大：输入前缀加上这一轮的输出。这一轮的输出下一个请求就要读。"""
    return prefix_tokens(usage) + (usage.get("output_tokens") or 0)


def parse_time(ts):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def session_stats(path):
    """从会话文件里取：当前上下文、模型、每个请求涨多少、最近每小时多少请求、缓存写的是哪一档。"""
    seen, sizes, stamps, model = {}, [], [], None
    wrote = {"5m": 0, "1h": 0}
    try:
        f = open(path, encoding="utf-8")
    except OSError as e:
        raise CalcError(f"打不开 {path}：{e.strerror}")
    with f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("isSidechain") is True:
                continue  # 旁支（子代理）有自己的上下文，不是这个窗口的
            msg = row.get("message")
            if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
                continue
            mid = msg.get("id")
            usage = msg["usage"]
            if mid is not None and mid in seen:
                # 同一条回复会按流式分片记好几行：只算一次，输出取其中最大的那个数
                i = seen[mid]
                sizes[i] = max(sizes[i], context_after(usage))
                continue
            if not prefix_tokens(usage):
                continue
            if mid is not None:
                seen[mid] = len(sizes)
            sizes.append(context_after(usage))
            stamps.append(parse_time(row.get("timestamp")))
            model = msg.get("model") or model
            detail = usage.get("cache_creation")
            if isinstance(detail, dict):
                wrote["5m"] += detail.get("ephemeral_5m_input_tokens") or 0
                wrote["1h"] += detail.get("ephemeral_1h_input_tokens") or 0
    if not sizes:
        raise CalcError("会话文件里还没有带用量的回复。过一阵再算，或者用 --context / --growth / --model 手填。")

    st = dict(context=sizes[-1], model=model, requests=len(sizes), ttl=None, wrote=wrote,
              growth=None, growth_lo=None, growth_hi=None, growth_all=None, rate=None, rate_all=None)
    if wrote["5m"] and wrote["1h"]:
        st["ttl"] = "mixed"  # 两档都写过，不猜
    elif wrote["5m"] or wrote["1h"]:
        st["ttl"] = "1h" if wrote["1h"] else "5m"

    ups = [b - a for a, b in zip(sizes, sizes[1:]) if b > a]  # 只算涨的；压缩和 slim 造成的断崖不算
    recent = ups[-RECENT_N:]
    if recent:
        st["growth"] = sum(recent) / len(recent)
        q = sorted(recent)
        st["growth_lo"] = q[len(q) // 4]
        st["growth_hi"] = q[(len(q) * 3) // 4]
    if len(sizes) > 1 and sizes[-1] > sizes[0]:
        st["growth_all"] = (sizes[-1] - sizes[0]) / (len(sizes) - 1)

    def per_hour(i, j):
        if stamps[i] is None or stamps[j] is None:
            return None
        hours = (stamps[j] - stamps[i]).total_seconds() / 3600
        return (j - i) / hours if hours > 0.5 else None  # 跨度太短时每小时速率会虚高，不报

    if len(sizes) > 1:
        st["rate_all"] = per_hour(0, len(sizes) - 1)
        k = min(RECENT_N, len(sizes) - 1)
        st["rate"] = per_hour(len(sizes) - 1 - k, len(sizes) - 1) or st["rate_all"]
    return st


# ---------- 价格 ----------

def price_for(model):
    """模型名可能带日期后缀，按最长前缀找。"""
    if not model:
        return None
    hits = [k for k in PRICES if model == k or model.startswith(k + "-") or model.startswith(k + "[")]
    return PRICES[max(hits, key=len)] if hits else None


class Costs:
    """slim 这笔账里用到的单价和常数，都折成「每个 token 多少美元」。"""

    def __init__(self, read, write, output, boot, boot_write=None,
                 handoff_requests=HANDOFF_REQUESTS, handoff_write=HANDOFF_WRITE, handoff_output=HANDOFF_OUTPUT):
        self.read, self.write, self.output = read / 1e6, write / 1e6, output / 1e6
        self.boot = boot
        self.boot_write = boot if boot_write is None else boot_write
        self.handoff_requests = handoff_requests
        self.handoff_write = handoff_write
        self.handoff_output = handoff_output

    def slim_parts(self, context):
        """slim 一次花在哪：新会话醒来写缓存；旧窗口为交接多跑的几个请求；交接和醒来的输出。"""
        return {
            "新会话醒来写进缓存": self.boot_write * self.write,
            "旧窗口交接": self.handoff_requests * context * self.read + self.handoff_write * self.write,
            "交接和醒来的输出": self.handoff_output * self.output,
        }

    def slim_cost(self, context):
        return sum(self.slim_parts(context).values())

    def saving_per_request(self, context):
        """slim 之后每个请求少读多少钱。两边之后涨得一样快，所以这个差一直不变。"""
        return (context - self.boot) * self.read

    def payback(self, context):
        gain = self.saving_per_request(context)
        return math.ceil(self.slim_cost(context) / gain) if gain > 0 else None

    def best_point(self, growth, ceiling=None):
        """一直干下去、每涨到 C 就 slim 一次：平均每个请求花多少。返回最便宜的那个 C。"""
        top = ceiling or max(self.boot * 10, 1_000_000)
        start = min(self.boot + 20_000, top)
        grid = list(range(start, top + 1, 5_000))
        if grid[-1] != top:
            grid.append(top)  # 上限自己也是一个候选点

        def avg(c):
            n = (c - self.boot) / growth
            return (self.slim_cost(c) + self.read * n * (self.boot + c) / 2) / n
        return min(grid, key=avg)


# ---------- 输出 ----------

def wan(n):
    return f"{n / 10_000:.1f} 万"


def report(context, model, growth, costs, ttl, st=None, next_requests=None, ceiling=None, notes=()):
    st = st or {}
    out = []
    head = f"{model or '手填价格'} · 上下文 {wan(context)}"
    if growth:
        head += f" · 每个请求涨 {growth:,.0f}"
        if st.get("growth_all"):
            head += f"（最近 {RECENT_N} 个正增量的均值；全程平均 {st['growth_all']:,.0f}）"
    out.append(head)
    if st.get("rate"):
        out.append(f"最近大约每小时 {st['rate']:.0f} 个请求。")
    out.extend(notes)
    out.append("")

    parts = costs.slim_parts(context)
    cost = sum(parts.values())
    out.append("slim 一次：$%.2f（%s）" % (cost, "、".join(f"{k} ${v:.2f}" for k, v in parts.items())))
    out.append(f"  按醒来 {wan(costs.boot)}、写缓存 {ttl} 档算；旧窗口交接那一项用的是 "
               f"{costs.handoff_requests} 个请求、新写 {costs.handoff_write:,}、输出 {costs.handoff_output:,}，"
               "不合你家流程就用参数改。")

    payback = costs.payback(context)
    if payback is None:
        out.append(f"现在的上下文不比醒来时（{wan(costs.boot)}）大，slim 省不下东西。")
    else:
        out.append(f"slim 完每个请求少读 {wan(context - costs.boot)}，大约第 {payback} 个请求回本。")
        out.append(f"  这个数是估的：作者自己用的那一版、按作者家的常数回放过，绝对误差中位约 {PAYBACK_ERR} 个请求；"
                   "这份脚本没有单独回放过。")

    best = None
    if growth and growth > 0:
        best = costs.best_point(growth, ceiling)
        pts = [best]
        for g in (st.get("growth_lo"), st.get("growth_hi")):
            if g and g > 0:
                pts.append(costs.best_point(g, ceiling))
        if min(pts) != max(pts):
            out.append(f"一直干下去的话，最省的 slim 点在 {wan(min(pts))}～{wan(max(pts))}（按涨速均值算是 {wan(best)}）。")
        else:
            out.append(f"一直干下去的话，最省的 slim 点是 {wan(best)}。")
        if ceiling and best >= ceiling:
            out.append(f"  已经顶到你设的上限 {wan(ceiling)}：按钱算还可以更晚，但别越过上限。")
    else:
        out.append("涨速是 0 或者量不出（记录太短，或者没填 --growth），算不出最省的 slim 点。")

    if ceiling:
        if context >= ceiling:
            out.append(f"已经过了你设的上限 {wan(ceiling)}。")
        elif growth and growth > 0:
            out.append(f"按这个涨速，大约再 {math.ceil((ceiling - context) / growth)} 个请求到上限 {wan(ceiling)}。")

    out.append("")
    if ceiling and context >= ceiling:
        out.append("结论：现在就 slim。过了上限，别等自动压缩来替你决定。")
    elif payback is None:
        out.append("结论：不 slim。")
    elif next_requests is not None:
        diff = next_requests * costs.saving_per_request(context) - cost
        if diff > 0:
            out.append(f"结论：接下来按 {next_requests} 个请求算，slim 省 ${diff:.2f}。"
                       "手上的事告一段落再切：活干到一半切，重读材料和重新接上的代价这里没算。")
        else:
            out.append(f"结论：接下来按 {next_requests} 个请求算，slim 要多花 ${-diff:.2f}，不切。")
    elif best is not None and context < best:
        n = math.ceil((best - context) / growth)
        out.append(f"结论：还没到最省的点（{wan(best)}，大约再 {n} 个请求）。现在切，醒来那笔钱摊不开。")
    elif best is not None:
        out.append(f"结论：过了最省的点（{wan(best)}）。后面还要干 {payback} 个请求以上就值得切，"
                   "挑手上的事告一段落的时候。用 --next 填个数可以直接算差多少钱。")
    else:
        out.append(f"结论：后面还要干 {payback} 个请求以上就值得切。")
    out.append("这张账假设缓存一直是热的（两个请求的间隔不超过缓存档位）。隔久了回来，整窗要按写入价重写一遍，窗口越大越贵。")
    return "\n".join(out)


# ---------- 命令行 ----------

def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", nargs="?", help="会话文件 .jsonl（只读）；不写就用 --session")
    ap.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID"),
                    help="会话 id，默认取环境变量 CLAUDE_CODE_SESSION_ID")
    ap.add_argument("--boot", type=int,
                    help="新会话醒来、读完该读的东西之后的上下文 token 数。每家不一样，要自己量；不填只报现状")
    ap.add_argument("--boot-write", type=int,
                    help="醒来时新写进缓存的 token 数，默认等于 --boot（当作全部重写，偏保守）")
    ap.add_argument("--next", type=int, dest="next_requests", help="接下来大概还要干多少个请求；填了直接给结论")
    ap.add_argument("--ceiling", type=int, help="不想让上下文超过的 token 数，比如自动压缩触发之前的某个数")
    ap.add_argument("--context", type=int, help="手填当前上下文 token 数")
    ap.add_argument("--growth", type=float, help="手填每个请求涨多少 token")
    ap.add_argument("--model", help="手填模型名，用来查价格")
    ap.add_argument("--ttl", choices=("5m", "1h"), help="缓存档位；默认从会话记录里看最近写的是哪一档，看不出就按 1h")
    ap.add_argument("--price-input", type=float, help="手填价格：基础输入，美元每百万 token")
    ap.add_argument("--price-read", type=float, help="手填价格：读缓存，美元每百万 token")
    ap.add_argument("--price-output", type=float, help="手填价格：输出，美元每百万 token")
    ap.add_argument("--handoff-requests", type=int, default=HANDOFF_REQUESTS,
                    help=f"旧窗口为了交接多跑几个请求，默认 {HANDOFF_REQUESTS}")
    ap.add_argument("--handoff-write", type=int, default=HANDOFF_WRITE,
                    help=f"交接时新写进缓存的 token 数，默认 {HANDOFF_WRITE}")
    ap.add_argument("--handoff-output", type=int, default=HANDOFF_OUTPUT,
                    help=f"交接加上新会话醒来的输出 token 数，默认 {HANDOFF_OUTPUT}")
    return ap.parse_args(argv)


def run(args):
    for name in ("boot", "context", "ceiling"):
        v = getattr(args, name)
        if v is not None and v <= 0:
            raise CalcError(f"--{name} 要大于 0。")
    for name, flag in (("growth", "--growth"), ("next_requests", "--next"), ("boot_write", "--boot-write"),
                       ("handoff_requests", "--handoff-requests"), ("handoff_write", "--handoff-write"),
                       ("handoff_output", "--handoff-output"), ("price_input", "--price-input"),
                       ("price_read", "--price-read"), ("price_output", "--price-output")):
        v = getattr(args, name)
        if v is not None and v < 0:
            raise CalcError(f"{flag} 不能是负数。")
    if args.boot is not None and args.ceiling is not None and args.ceiling <= args.boot:
        raise CalcError(f"--ceiling（{args.ceiling:,}）不比 --boot（{args.boot:,}）大：slim 完一醒来就到上限了，这个上限守不住。")
    st = {}
    path = args.source
    if not path and args.session:
        try:
            path = find_session(args.session)
        except CalcError:
            if args.context is None:
                raise
    if path:
        st = session_stats(path)
    context = args.context if args.context is not None else st.get("context")
    growth = args.growth if args.growth is not None else st.get("growth")
    if args.growth is not None:
        # 涨速是手填的：会话里量出来的均值和分位不是这个数的出处，不拿来标注，也不拿来撑最省点的区间。
        st = {k: v for k, v in st.items() if k not in ("growth_lo", "growth_hi", "growth_all")}
    model = args.model or st.get("model")
    if context is None:
        raise CalcError("不知道当前上下文多大：给一个会话文件，或者用 --context 手填。")
    if args.boot is None:
        line = f"{model or '（没有模型名）'} · 上下文 {wan(context)}（{context:,} token）"
        if growth:
            line += f" · 每个请求涨 {growth:,.0f}"
        print(line)
        print("没填 --boot，只报现状。要算账：先量出你家新会话醒来后的上下文有多大，再带上 --boot 跑一次。")
        return 0

    manual = (args.price_input, args.price_read, args.price_output)
    if any(p is not None for p in manual):
        if any(p is None for p in manual):
            raise CalcError("手填价格要三个一起填：--price-input --price-read --price-output。")
        price = dict(input=args.price_input, read=args.price_read, output=args.price_output)
    else:
        price = price_for(model)
        if price is None:
            raise CalcError(f"价格表里没有 {model or '（没有模型名）'}。用 --model 指定一个表里有的，"
                            "或者用 --price-input --price-read --price-output 手填。")

    notes = []
    ttl = args.ttl or st.get("ttl")
    if ttl == "mixed":
        w = st["wrote"]
        raise CalcError(f"这个会话两档缓存都写过（5m {w['5m']:,} token，1h {w['1h']:,} token），"
                        "脚本不猜按哪一档算。用 --ttl 5m 或 --ttl 1h 指定。")
    if ttl is None:
        ttl = "1h"
        notes.append("会话记录里看不出缓存写的是哪一档，按 1h 算；不对就加 --ttl 5m。")
    costs = Costs(read=price["read"], write=price["input"] * WRITE_MULTIPLIER[ttl], output=price["output"],
                  boot=args.boot, boot_write=args.boot_write, handoff_requests=args.handoff_requests,
                  handoff_write=args.handoff_write, handoff_output=args.handoff_output)
    if not any(p is not None for p in manual):
        notes.append(f"价格是 {PRICES_CHECKED} 对过的 API 标价，只当尺子。")
    print(report(context, model, growth, costs, ttl, st=st, next_requests=args.next_requests,
                 ceiling=args.ceiling, notes=notes))
    return 0


def main(argv=None):
    args = parse_args(argv)
    try:
        return run(args)
    except CalcError as e:
        print(str(e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
