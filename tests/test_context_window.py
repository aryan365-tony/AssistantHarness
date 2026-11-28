import json
import os
import unittest

from harness.context import (build_ledger, manage_context, plan_window, total_chars, windowed_view)


def call(name, args, ident):
    return {"id": ident, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def session(rounds, size=3000, per_round=2):
    msgs = [{"role": "system", "content": "s" * 1500}, {"role": "user", "content": "do the task"}]
    n = 0
    for r in range(rounds):
        calls = [call("read_file", {"path": f"f{r}_{k}.py"}, f"c{n + k}") for k in range(per_round)]
        msgs.append({"role": "assistant", "content": "looking", "tool_calls": calls})
        msgs += [{"role": "tool", "tool_call_id": c["id"], "content": f"{k}: " + "x" * size} for k, c in enumerate(calls)]
        n += per_round
    return msgs


def prefix_len(a, b):
    i = 0
    for x, y in zip(a, b):
        if x != y:
            break
        i += 1
    return i


class WindowTests(unittest.TestCase):
    def test_under_budget_keeps_everything(self):
        msgs = session(2, size=100)
        self.assertEqual(plan_window(msgs, 0, 32000, 6000), 0)
        self.assertEqual(len(windowed_view(msgs, 0, 6000)), len(msgs))
        self.assertEqual(build_ledger(msgs, 0), "")

    def test_advance_keeps_groups_and_pinned_messages(self):
        msgs = session(20)
        start = plan_window(msgs, 0, 32000, 6000)
        self.assertGreater(start, 2)
        self.assertNotEqual(msgs[start]["role"], "tool")
        view = windowed_view(msgs, start, 6000)
        self.assertLessEqual(total_chars(view), 32000)
        self.assertEqual(view[0]["role"], "system")
        self.assertEqual(view[1]["content"], "do the task")
        ids = {t["id"] for m in view for t in m.get("tool_calls", []) or []}
        self.assertTrue(all(m["tool_call_id"] in ids for m in view if m["role"] == "tool"))

    def test_start_never_moves_back_and_is_stable_until_over_budget(self):
        msgs = session(20)
        start = plan_window(msgs, 0, 32000, 6000)
        self.assertEqual(plan_window(msgs, start, 32000, 6000), start)
        self.assertGreaterEqual(plan_window(msgs, start + 5, 32000, 6000), start + 5)

    def test_ledger_names_what_was_cut(self):
        msgs = session(20)
        start = plan_window(msgs, 0, 32000, 6000)
        ledger = build_ledger(msgs, start)
        r0 = (start - 2) // 3                    # first round still inside the window
        self.assertIn(f"f{r0 - 1}_1.py", ledger)  # newest cut call is listed
        self.assertNotIn(f"f{r0}_0.py", ledger)   # still visible, so not listed
        self.assertIn("older entries not listed", ledger)
        self.assertIn("read_file", ledger)
        self.assertIn("NOT visible", ledger)
        self.assertLessEqual(len(ledger), 3900)

    def test_prefix_cache_cost_beats_per_turn_sliding(self):
        """Chars a prefix-caching server must re-process per turn: everything after the first changed message."""
        full = session(60)
        cost = {"sliding": 0, "stable": 0}
        breaks = {"sliding": 0, "stable": 0}
        prev = {"sliding": None, "stable": None}
        start = 0
        for end in range(2, len(full) + 1):
            if full[end - 1]["role"] == "tool" and end < len(full) and full[end]["role"] == "tool":
                continue                                   # only look at points where a round is complete
            msgs = full[:end]
            start = plan_window(msgs, start, 32000, 6000)
            new = [json.dumps(m) for m in windowed_view(msgs, start, 6000)]
            led = build_ledger(msgs, start)
            views = {"sliding": [json.dumps(m) for m in manage_context(msgs, 32000, 6000)],
                     "stable": [new[0] + led] + new[1:] if led else new}
            for k, v in views.items():
                p = prev[k]
                common = prefix_len(p, v) if p is not None else 0
                cost[k] += sum(len(x) for x in v[common:])
                breaks[k] += p is not None and common < len(p)
                prev[k] = v
        print(f"\n60-round session: prefix breaks {breaks}; chars re-processed {cost}")
        self.assertLess(breaks["stable"] * 2, breaks["sliding"])
        self.assertLess(cost["stable"] * 2, cost["sliding"])


if __name__ == "__main__":
    unittest.main()
