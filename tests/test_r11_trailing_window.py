import json
from urllib.parse import parse_qs, urlsplit

import pytest

from tools import run_r11_conditional as dvol


@pytest.mark.parametrize("missing_day", [2, dvol.TRAILING_DAYS])
def test_gate_backfills_missing_utc_day_before_computing_median(tmp_path, missing_day):
    now = 20_000 * dvol.DAY_MS
    missing = now - missing_day * dvol.DAY_MS
    history = tmp_path / "conditional_dvol_history.jsonl"
    # The full window has 126 lows and 126 highs. Day 253 would raise the median to 30.
    dvol.write_jsonl(
        history,
        [
            {"timestamp": now - i * dvol.DAY_MS, "iv": 10 if i <= 125 or i == 252 else 30}
            for i in range(300, 0, -1)
            if i != missing_day
        ],
    )
    requests = []

    def fetch(url):
        query = parse_qs(urlsplit(url).query)
        start, end = int(query["start_timestamp"][0]), int(query["end_timestamp"][0])
        requests.append((start, end))
        data = [[ts, 0, 0, 0, iv] for ts, iv in ((missing, 10), (now, 25)) if start <= ts <= end]
        return json.dumps({"result": {"data": data}}).encode()

    gate = dvol.live_entry_gate(now, tmp_path, fetcher=fetch)
    assert any(start <= missing <= end for start, end in requests)
    assert gate["trailing_252d_median"] == 20
    assert gate["decision"] == "enter"
    assert {"timestamp": missing, "iv": 10} in dvol.read_jsonl(history)

    requests.clear()
    dvol.live_entry_gate(now, tmp_path, fetcher=fetch)
    assert requests == [(now - dvol.DAY_MS, now)]
