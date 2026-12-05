"""slim_calc.py 的合成数据测试（标准库 unittest）。

python3 test_slim_calc.py -v
"""

import contextlib
import importlib.util
import io
import json
import math
import os
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "slim_calc.py")
sys.dont_write_bytecode = True  # 不在仓库目录里留 __pycache__
spec = importlib.util.spec_from_file_location("slim_calc", SCRIPT)
calc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(calc)


def reply(mid, read=0, write=0, fresh=0, out=0, minute=0, model="claude-opus-5-5",
          sidechain=False, ttl="1h"):
    """一条带用量的回复行。上下文 = fresh + write + read。"""
    usage = {"input_tokens": fresh, "cache_creation_input_tokens": write,
             "cache_read_input_tokens": read, "output_tokens": out}
    if write:
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": write if ttl == "5m" else 0,
                                   "ephemeral_1h_input_tokens": write if ttl == "1h" else 0}
    msg = {"role": "assistant", "model": model, "usage": usage}
    if mid is not None:
        msg["id"] = mid
    return {"type": "assistant", "isSidechain": sidechain, "message": msg,
            "timestamp": f"2026-12-01T{minute // 60:02d}:{minute % 60:02d}:00.000Z"}


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def write(self, rows, name="s.jsonl"):
        path = os.path.join(self.dir.name, name)
        with open(path, "w", encoding="utf-8") as f:
            for r in rows:
                f.write((r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)) + "\n")
        return path

    def run_main(self, argv, env=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.dict(os.environ, env or {}, clear=False):
            code = calc.main(argv)
        return code, out.getvalue(), err.getvalue()


class ReadSession(Case):
    def test_context_is_prefix_plus_this_turns_output(self):
        # 回复生成之后的窗口：输入前缀三项，加上这一轮的输出（下一个请求就要读它）
        path = self.write([reply("a", read=100_000, write=2_000, fresh=10, out=50_000)])
        st = calc.session_stats(path)
        self.assertEqual(st["context"], 152_010)

    def test_same_message_id_counts_once(self):
        path = self.write([
            reply("a", read=100_000, minute=1),
            reply("a", read=100_000, out=300, minute=1),   # 同一条回复的流式分片
            reply("b", read=103_000, minute=2),
        ])
        st = calc.session_stats(path)
        self.assertEqual(st["requests"], 2)
        self.assertEqual(st["growth"], 2_700)             # 100,300 → 103,000

    def test_streamed_rows_keep_the_largest_output(self):
        path = self.write([
            reply("a", read=100_000, out=0),
            reply("a", read=100_000, out=800),
            reply("a", read=100_000, out=200),             # 后到的更小，不往回掉
        ])
        st = calc.session_stats(path)
        self.assertEqual(st["requests"], 1)
        self.assertEqual(st["context"], 100_800)

    def test_rows_without_message_id_are_not_merged(self):
        path = self.write([reply(None, read=100_000, minute=1), reply(None, read=104_000, minute=2)])
        st = calc.session_stats(path)
        self.assertEqual(st["requests"], 2)
        self.assertEqual(st["context"], 104_000)

    def test_zero_usage_row_does_not_shadow_later_row_with_same_id(self):
        path = self.write([reply("a"), reply("a", read=90_000)])
        self.assertEqual(calc.session_stats(path)["context"], 90_000)

    def test_sidechain_rows_are_skipped(self):
        path = self.write([
            reply("a", read=200_000, minute=1),
            reply("sub", read=15_000, minute=2, sidechain=True),
        ])
        st = calc.session_stats(path)
        self.assertEqual(st["context"], 200_000)
        self.assertEqual(st["requests"], 1)

    def test_growth_only_counts_increases(self):
        # 中间掉了一次（压缩或 slim），那一步不算进涨速
        sizes = [100_000, 102_000, 104_000, 40_000, 43_000]
        path = self.write([reply(f"m{i}", read=s, minute=i) for i, s in enumerate(sizes)])
        st = calc.session_stats(path)
        self.assertAlmostEqual(st["growth"], (2_000 + 2_000 + 3_000) / 3)
        self.assertIsNone(st["growth_all"])  # 首尾是降的，全程平均没有意义

    def test_growth_uses_recent_window(self):
        sizes = [10_000 + 1_000 * i for i in range(11)] + [20_000 + 5_000 * i for i in range(1, 21)]
        path = self.write([reply(f"m{i}", read=s, minute=i) for i, s in enumerate(sizes)])
        st = calc.session_stats(path)
        self.assertEqual(st["growth"], 5_000)          # 最近 20 个正增量
        self.assertLess(st["growth_all"], 5_000)       # 全程平均被前面慢的那段拉低

    def test_ttl_detected_from_cache_creation_detail(self):
        one_hour = self.write([reply("a", read=1_000, write=500, ttl="1h")], "a.jsonl")
        five_min = self.write([reply("a", read=1_000, write=500, ttl="5m")], "b.jsonl")
        unknown = self.write([reply("a", read=1_000)], "c.jsonl")
        both = self.write([reply("a", read=1_000, write=500, ttl="1h"),
                           reply("b", read=2_000, write=10, ttl="5m")], "d.jsonl")
        self.assertEqual(calc.session_stats(one_hour)["ttl"], "1h")
        self.assertEqual(calc.session_stats(five_min)["ttl"], "5m")
        self.assertIsNone(calc.session_stats(unknown)["ttl"])
        self.assertEqual(calc.session_stats(both)["ttl"], "mixed")   # 两档都写过，不按多的那档猜

    def test_broken_lines_and_non_reply_rows_are_ignored(self):
        path = self.write(["{不是 json", {"type": "user", "message": {"role": "user", "content": "hi"}},
                           [1, 2, 3], reply("a", read=80_000)])
        self.assertEqual(calc.session_stats(path)["context"], 80_000)

    def test_no_usage_rows_is_an_error(self):
        path = self.write([{"type": "user", "message": {"role": "user", "content": "hi"}}])
        with self.assertRaises(calc.CalcError):
            calc.session_stats(path)

    def test_rate_needs_a_long_enough_span(self):
        short = self.write([reply(f"m{i}", read=1_000 + i, minute=i) for i in range(10)], "a.jsonl")
        long = self.write([reply(f"m{i}", read=1_000 + i, minute=i * 10) for i in range(13)], "b.jsonl")
        self.assertIsNone(calc.session_stats(short)["rate"])   # 九分钟，不报每小时速率
        self.assertAlmostEqual(calc.session_stats(long)["rate"], 6.0)

    def test_find_session_respects_config_dir(self):
        proj = os.path.join(self.dir.name, "projects", "-some-project")
        os.makedirs(proj)
        target = os.path.join(proj, "abc.jsonl")
        open(target, "w").close()
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.dir.name}):
            self.assertEqual(calc.find_session("abc"), target)
            with self.assertRaises(calc.CalcError):
                calc.find_session("nope")


class Prices(unittest.TestCase):
    def test_exact_and_suffixed_names(self):
        self.assertEqual(calc.price_for("claude-opus-5-5")["input"], 4)
        self.assertEqual(calc.price_for("claude-haiku-4-5-20251001")["input"], 1)
        self.assertEqual(calc.price_for("claude-fable-5-2[1m]")["read"], 0.20)

    def test_longest_prefix_wins(self):
        # claude-opus-5 也是 claude-opus-5-5 的前缀，不能认错
        self.assertEqual(calc.price_for("claude-opus-5-5")["read"], 0.20)
        self.assertEqual(calc.price_for("claude-opus-5")["read"], 0.50)
        self.assertEqual(calc.price_for("claude-sonnet-5-5")["read"], 0.10)
        self.assertEqual(calc.price_for("claude-sonnet-5")["read"], 0.20)

    def test_unknown_model(self):
        self.assertIsNone(calc.price_for("some-other-model"))
        self.assertIsNone(calc.price_for(None))
        self.assertIsNone(calc.price_for("claude-opus-50"))


class Money(unittest.TestCase):
    def costs(self, **kw):
        base = dict(read=0.20, write=8, output=20, boot=100_000,
                    handoff_requests=3, handoff_write=7_000, handoff_output=3_000)
        base.update(kw)
        return calc.Costs(**base)

    def test_slim_cost_by_hand(self):
        c = self.costs()
        parts = c.slim_parts(500_000)
        self.assertAlmostEqual(parts["新会话醒来写进缓存"], 100_000 * 8 / 1e6)                       # 0.80
        self.assertAlmostEqual(parts["旧窗口交接"], 3 * 500_000 * 0.20 / 1e6 + 7_000 * 8 / 1e6)      # 0.356
        self.assertAlmostEqual(parts["交接和醒来的输出"], 3_000 * 20 / 1e6)                          # 0.06
        self.assertAlmostEqual(c.slim_cost(500_000), 1.216)

    def test_payback_by_hand(self):
        c = self.costs()
        self.assertAlmostEqual(c.saving_per_request(500_000), 400_000 * 0.20 / 1e6)   # 每个请求省 0.08
        self.assertEqual(c.payback(500_000), math.ceil(1.216 / 0.08))                 # 16

    def test_boot_write_defaults_to_boot_and_can_be_lower(self):
        full = self.costs()
        partial = self.costs(boot_write=60_000)
        self.assertEqual(full.boot_write, 100_000)
        self.assertLess(partial.slim_cost(500_000), full.slim_cost(500_000))

    def test_no_payback_when_context_not_above_boot(self):
        c = self.costs()
        self.assertIsNone(c.payback(100_000))
        self.assertIsNone(c.payback(80_000))

    def test_best_point_is_the_grid_minimum(self):
        c = self.costs()
        growth = 2_500
        best = c.best_point(growth, ceiling=900_000)

        def avg(point):
            n = (point - c.boot) / growth
            return (c.slim_cost(point) + c.read * n * (c.boot + point) / 2) / n
        for other in (best - 5_000, best + 5_000):
            self.assertLessEqual(avg(best), avg(other))

    def test_faster_growth_moves_best_point_later(self):
        c = self.costs()
        self.assertLess(c.best_point(1_000), c.best_point(8_000))

    def test_best_point_stays_under_ceiling(self):
        c = self.costs()
        self.assertLessEqual(c.best_point(50_000, ceiling=300_000), 300_000)

    def test_best_point_under_a_narrow_ceiling(self):
        c = self.costs()                                   # boot 100,000，网格平时从 120,000 起
        self.assertEqual(c.best_point(2_500, ceiling=107_000), 107_000)
        self.assertLessEqual(c.best_point(2_500, ceiling=123_000), 123_000)
        self.assertEqual(c.best_point(50_000, ceiling=123_000), 123_000)   # 上限不在 5,000 的格点上，也是候选


class CommandLine(Case):
    def session(self, last=500_000, step=2_500, n=30):
        sizes = [last - step * (n - 1 - i) for i in range(n)]
        return self.write([reply(f"m{i}", read=s, write=step, minute=i * 3) for i, s in enumerate(sizes)])

    def test_without_boot_only_reports_state(self):
        code, out, _ = self.run_main([self.session()])
        self.assertEqual(code, 0)
        self.assertIn("上下文 50.2 万（502,500 token）", out)
        self.assertIn("没填 --boot", out)
        self.assertNotIn("回本", out)

    def test_full_report(self):
        code, out, _ = self.run_main([self.session(), "--boot", "100000"])
        self.assertEqual(code, 0)
        self.assertIn("claude-opus-5-5 · 上下文 50.2 万 · 每个请求涨 2,500", out)
        self.assertIn("写缓存 1h 档", out)
        self.assertIn("个请求回本", out)
        self.assertIn("最省的 slim 点", out)
        self.assertIn("结论：", out)

    def test_next_decides(self):
        path = self.session()
        _, few, _ = self.run_main([path, "--boot", "100000", "--next", "3"])
        _, many, _ = self.run_main([path, "--boot", "100000", "--next", "200"])
        self.assertIn("要多花", few)
        self.assertIn("不切", few)
        self.assertIn("slim 省 $", many)

    def test_ceiling_forces_slim(self):
        _, out, _ = self.run_main([self.session(), "--boot", "100000", "--ceiling", "400000"])
        self.assertIn("已经过了你设的上限 40.0 万", out)
        self.assertIn("结论：现在就 slim", out)

    def test_ceiling_reports_requests_left(self):
        _, out, _ = self.run_main([self.session(), "--boot", "100000", "--ceiling", "602500"])
        self.assertIn("大约再 40 个请求到上限", out)

    def test_ttl_flag_changes_write_price(self):
        path = self.session()
        _, hour, _ = self.run_main([path, "--boot", "100000", "--ttl", "1h"])
        _, five, _ = self.run_main([path, "--boot", "100000", "--ttl", "5m"])
        self.assertIn("新会话醒来写进缓存 $0.80", hour)    # 100,000 × $4 × 2
        self.assertIn("新会话醒来写进缓存 $0.50", five)    # 100,000 × $4 × 1.25

    def test_manual_everything_without_a_file(self):
        code, out, _ = self.run_main(["--context", "520000", "--growth", "2500", "--model", "claude-opus-5-5",
                                      "--boot", "90000"], env={"CLAUDE_CODE_SESSION_ID": ""})
        self.assertEqual(code, 0)
        self.assertIn("上下文 52.0 万", out)
        self.assertIn("看不出缓存写的是哪一档，按 1h 算", out)

    def test_manual_context_survives_missing_session_file(self):
        code, out, _ = self.run_main(
            ["--context", "520000", "--growth", "2500", "--model", "claude-opus-5-5", "--boot", "90000"],
            env={"CLAUDE_CODE_SESSION_ID": "no-such-session", "CLAUDE_CONFIG_DIR": self.dir.name})
        self.assertEqual(code, 0)
        self.assertIn("上下文 52.0 万", out)

    def test_unknown_model_asks_for_prices(self):
        path = self.write([reply("a", read=300_000, model="some-other-model")])
        code, _, err = self.run_main([path, "--boot", "100000"])
        self.assertEqual(code, 1)
        self.assertIn("价格表里没有 some-other-model", err)
        code, out, _ = self.run_main([path, "--boot", "100000", "--price-input", "3",
                                      "--price-read", "0.3", "--price-output", "15"])
        self.assertEqual(code, 0)
        self.assertNotIn("对过的 API 标价", out)

    def test_partial_manual_prices_rejected(self):
        code, _, err = self.run_main([self.session(), "--boot", "100000", "--price-read", "0.3"])
        self.assertEqual(code, 1)
        self.assertIn("三个一起填", err)

    def test_context_not_above_boot(self):
        _, out, _ = self.run_main([self.session(last=90_000, step=1_000), "--boot", "100000"])
        self.assertIn("slim 省不下东西", out)
        self.assertIn("结论：不 slim。", out)

    def test_no_session_and_no_context(self):
        code, _, err = self.run_main(["--boot", "100000"], env={"CLAUDE_CODE_SESSION_ID": ""})
        self.assertEqual(code, 1)
        self.assertIn("不知道当前上下文多大", err)

    def test_bad_boot(self):
        code, _, err = self.run_main([self.session(), "--boot", "0"])
        self.assertEqual(code, 1)
        self.assertIn("--boot 要大于 0", err)

    def test_growth_zero_overrides_the_measured_value(self):
        code, out, _ = self.run_main([self.session(), "--boot", "100000", "--growth", "0"])
        self.assertEqual(code, 0)
        self.assertNotIn("每个请求涨", out)
        self.assertIn("算不出最省的 slim 点", out)

    def test_manual_growth_is_not_labelled_as_measured(self):
        # 会话里量得出涨速（而且忽快忽慢），但这次涨速是手填的：
        # 头一行不能把它说成「最近 N 个正增量的均值」，最省点也不能拿会话的分位去撑一个区间。
        size, rows = 200_000, []
        for i in range(30):
            size += 1_000 if i % 2 else 6_000
            rows.append(reply(f"m{i}", read=size, minute=i * 3))
        path = self.write(rows)
        _, measured, _ = self.run_main([path, "--boot", "100000"])
        self.assertIn("个正增量的均值", measured)
        self.assertIn("最省的 slim 点在", measured)        # 实测涨速有快有慢，报的是区间
        code, out, _ = self.run_main([path, "--boot", "100000", "--growth", "2500"])
        self.assertEqual(code, 0)
        self.assertIn("每个请求涨 2,500", out)
        self.assertNotIn("正增量的均值", out)
        self.assertNotIn("全程平均", out)
        self.assertIn("最省的 slim 点是", out)
        self.assertNotIn("最省的 slim 点在", out)

    def test_manual_context_overrides_the_measured_value(self):
        _, out, _ = self.run_main([self.session(), "--boot", "100000", "--context", "300000"])
        self.assertIn("上下文 30.0 万", out)

    def test_impossible_numbers_are_rejected(self):
        path = self.session()
        for extra in (["--context", "-1"], ["--context", "0"], ["--growth", "-1"], ["--next", "-5"],
                      ["--ceiling", "0"], ["--boot-write", "-1"], ["--handoff-requests", "-1"],
                      ["--handoff-write", "-1"], ["--handoff-output", "-1"],
                      ["--price-input", "-1", "--price-read", "0.3", "--price-output", "15"]):
            code, out, err = self.run_main([path, "--boot", "100000"] + extra)
            self.assertEqual(code, 1, extra)
            self.assertEqual(out, "", extra)
            self.assertTrue(err.strip(), extra)

    def test_ceiling_at_or_below_boot_is_rejected(self):
        code, out, err = self.run_main(["--context", "520000", "--growth", "2500", "--model", "claude-opus-5-5",
                                        "--boot", "90000", "--ceiling", "50000"],
                                       env={"CLAUDE_CODE_SESSION_ID": ""})
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("守不住", err)

    def test_narrow_ceiling_is_never_exceeded(self):
        code, out, _ = self.run_main(["--context", "95000", "--growth", "2500", "--model", "claude-opus-5-5",
                                      "--boot", "90000", "--ceiling", "100000"],
                                     env={"CLAUDE_CODE_SESSION_ID": ""})
        self.assertEqual(code, 0)
        self.assertIn("最省的 slim 点是 10.0 万", out)
        self.assertNotIn("11.0 万", out)

    def test_mixed_cache_ttl_needs_the_flag(self):
        rows = [reply(f"m{i}", read=300_000 + 2_000 * i, write=2_000, minute=i, ttl="1h") for i in range(5)]
        rows.append(reply("last", read=310_000, write=500, minute=6, ttl="5m"))
        path = self.write(rows)
        code, out, err = self.run_main([path, "--boot", "100000"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("--ttl", err)
        code, out, _ = self.run_main([path, "--boot", "100000", "--ttl", "1h"])
        self.assertEqual(code, 0)
        self.assertIn("写缓存 1h 档", out)

    def test_output_never_contains_message_text(self):
        row = reply("a", read=300_000)
        row["message"]["content"] = [{"type": "thinking", "thinking": "不该出现的内心话"},
                                     {"type": "text", "text": "不该出现的回复"}]
        _, out, err = self.run_main([self.write([row]), "--boot", "100000"])
        self.assertNotIn("不该出现", out + err)


if __name__ == "__main__":
    unittest.main()
