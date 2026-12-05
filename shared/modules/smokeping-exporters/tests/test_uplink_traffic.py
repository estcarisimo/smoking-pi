"""The uplink meter: counter deltas, resets and the state file. No network."""

import pathlib
import sys

import pytest

MODULE_DIR = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE_DIR))

import uplink_traffic as ut  # noqa: E402

PROC_NET_DEV = """\
Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo:  123456     100    0    0    0     0          0         0   123456     100    0    0    0     0       0          0
 wlan0: 9000000    8000    0    0    0     0          0         0  4000000    3000    0    0    0     0       0          0
docker0:      0       0    0    0    0     0          0         0        0       0    0    0    0     0       0          0
"""


def test_read_counters(tmp_path):
    f = tmp_path / "dev"
    f.write_text(PROC_NET_DEV)
    assert ut.read_counters("wlan0", f) == (9_000_000, 4_000_000)
    assert ut.read_counters("eth0", f) is None
    assert ut.read_counters("wlan0", tmp_path / "missing") is None


def test_first_reading_is_only_a_baseline():
    state, interval = ut.step({"intervals": []}, "wlan0", (100, 50), 1000.0)
    assert interval is None
    assert state["last"] == {"t": 1000.0, "mono": None, "interface": "wlan0",
                             "rx": 100, "tx": 50, "carrier_changes": None,
                             "ifindex": None, "boot_id": None}


def test_next_reading_is_an_interval():
    state, _ = ut.step({"intervals": []}, "wlan0", (100, 50), 1000.0)
    state, interval = ut.step(state, "wlan0", (1100, 250), 1300.0)
    assert interval == {"t": 1300, "interface": "wlan0", "rx": 1000, "tx": 200, "seconds": 300.0}
    assert state["intervals"] == [interval]
    assert ut.mb_per_day(interval) == round(1200 / 300 * 86400 / 1e6, 3)


def test_a_counter_going_backwards_drops_the_interval():
    # The host rebooted: the counters start again from zero.
    state, _ = ut.step({"intervals": []}, "wlan0", (10_000, 10_000), 1000.0)
    state, interval = ut.step(state, "wlan0", (500, 500), 1300.0)
    assert interval is None
    assert state["last"]["rx"] == 500  # the new baseline


def test_a_changed_interface_or_a_long_gap_drops_the_interval():
    state, _ = ut.step({"intervals": []}, "wlan0", (100, 100), 1000.0)
    _, interval = ut.step(state, "eth0", (900, 900), 1300.0)
    assert interval is None
    _, interval = ut.step(state, "wlan0", (900, 900), 1000.0 + ut.MAX_GAP + 1)
    assert interval is None


def test_no_uplink_keeps_history_and_forgets_the_baseline():
    state, _ = ut.step({"intervals": []}, "wlan0", (100, 100), 1000.0)
    state, _ = ut.step(state, "wlan0", (200, 200), 1300.0)
    state, interval = ut.step(state, None, None, 1600.0)
    assert interval is None and state["last"] is None
    assert len(state["intervals"]) == 1


def test_intervals_older_than_a_day_are_pruned():
    old = {"t": 0, "interface": "wlan0", "rx": 1, "tx": 1, "seconds": 300}
    state, _ = ut.step({"intervals": [old]}, "wlan0", (1, 1), ut.KEEP_SECONDS + 1.0)
    assert state["intervals"] == []


def test_state_round_trip_and_a_broken_file(tmp_path):
    path = str(tmp_path / "state.json")
    assert ut.load_state(path) == {"intervals": []}
    state, _ = ut.step({"intervals": []}, "wlan0", (1, 2), 1000.0)
    ut.save_state(path, state)
    assert ut.load_state(path)["last"]["tx"] == 2
    (tmp_path / "state.json").write_text("{not json")
    assert ut.load_state(path) == {"intervals": []}


def test_point_is_stamped_at_the_interval_end():
    # Not the 5-minute slot: a short interval after a restart mid-slot
    # must not overwrite the full one already written for that slot.
    pt = ut.point_for({"t": 1301, "interface": "wlan0", "rx": 10, "tx": 20, "seconds": 300.0})
    line = pt.to_line_protocol()
    assert line.startswith("uplink_traffic,interface=wlan0 ")
    assert "rx_bytes=10i" in line and "tx_bytes=20i" in line
    assert line.endswith(" 1301")


def test_elapsed_time_comes_from_the_monotonic_clock():
    state, _ = ut.step({"intervals": []}, "wlan0", (0, 0), 1000.0, mono=50.0)
    # NTP stepped the wall clock forward ten minutes in between.
    _, interval = ut.step(state, "wlan0", (300, 0), 1900.0, mono=350.0)
    assert interval["seconds"] == 300.0 and interval["t"] == 1900


def test_rows_stamped_in_the_future_are_dropped():
    future = {"t": 10_000, "interface": "wlan0", "rx": 1, "tx": 1, "seconds": 300}
    state, _ = ut.step({"intervals": [future]}, "wlan0", (1, 1), 1000.0)
    assert state["intervals"] == []


@pytest.fixture
def chicago(monkeypatch):
    monkeypatch.setenv("TZ", "America/Chicago")
    ut.time.tzset()
    yield
    monkeypatch.undo()
    ut.time.tzset()


def test_the_ledger_adds_each_interval_to_its_local_date(chicago):
    # 2026-10-02 04:55 and 05:00 UTC: 23:55 on the 1st and midnight on the 2nd
    # in Chicago. An interval counts for the day it ends in.
    t1, t2 = 1790916900.0, 1790917200.0
    state, _ = ut.step({"intervals": []}, "wlan0", (0, 0), t1 - 300)
    state, _ = ut.step(state, "wlan0", (1000, 100), t1)
    state, _ = ut.step(state, "wlan0", (3000, 400), t2)
    assert state["days"] == {
        "2026-10-01": {"rx": 1000, "tx": 100, "seconds": 300.0, "interfaces": ["wlan0"]},
        "2026-10-02": {"rx": 2000, "tx": 300, "seconds": 300.0, "interfaces": ["wlan0"]},
    }


def test_the_ledger_survives_a_dropped_interval_and_keeps_the_newest_days():
    days = {}
    for n in range(5):
        days = ut.add_to_ledger(days, {"t": 1_790_000_000 + n * 86_400, "rx": 1, "tx": 1,
                                       "seconds": 300, "interface": "wlan0"}, keep=3)
    assert len(days) == 3 and min(days) == ut.local_day(1_790_000_000 + 2 * 86_400)
    # A reboot drops an interval, never the ledger.
    state = {"intervals": [], "days": days, "last": {"t": 1.0, "interface": "wlan0",
                                                      "rx": 10**9, "tx": 10**9}}
    state, interval = ut.step(state, "wlan0", (5, 5), 2.0)
    assert interval is None and state["days"] == days


def test_two_interfaces_in_one_day_are_both_named():
    days = ut.add_to_ledger({}, {"t": 1_790_000_000, "rx": 1, "tx": 1, "seconds": 300,
                                 "interface": "wlan0"})
    days = ut.add_to_ledger(days, {"t": 1_790_000_300, "rx": 1, "tx": 1, "seconds": 300,
                                   "interface": "eth0"})
    assert days[ut.local_day(1_790_000_000)]["interfaces"] == ["eth0", "wlan0"]


def test_a_damaged_state_file_falls_back_to_the_previous_copy(tmp_path):
    path = str(tmp_path / "uplink_traffic.json")
    good = {"intervals": [], "days": {"2026-10-01": {"rx": 1, "tx": 2, "seconds": 300.0}}}
    ut.save_state(path, good)
    ut.save_state(path, dict(good, updated=1))  # the first is now the .bak
    (tmp_path / "uplink_traffic.json").write_text('{"intervals": [')  # a torn write
    state = ut.load_state(path)
    assert state["days"] == good["days"]
    # The damaged file is kept for a look, not overwritten by the next save.
    assert (tmp_path / "uplink_traffic.json.corrupt").read_text() == '{"intervals": ['
    # A crash between save_state's two renames leaves only the .bak.
    (tmp_path / "uplink_traffic.json").unlink(missing_ok=True)
    assert ut.load_state(path)["days"] == good["days"]
    assert ut.load_state(str(tmp_path / "none.json")) == {"intervals": []}


def test_a_clock_before_2020_stays_out_of_the_ledger():
    # A Pi without a real-time clock, before NTP: the bytes are real, the date is not.
    days = ut.add_to_ledger({}, {"t": 300, "rx": 1, "tx": 1, "seconds": 300,
                                 "interface": "wlan0"})
    assert days == {}


def test_a_failed_write_is_sent_again_with_the_next_interval_once():
    """Before, a failed write lost the interval from InfluxDB (the ledger
    kept it); the netmeter retried its own. Now both hold one and retry."""
    sent, fail = [], [True]

    def write(points):
        if fail[0]:
            raise ConnectionError("influxdb down")
        sent.append(list(points))

    w = ut.HeldWriter(write)
    assert w(["a"]) is False and w.held == ["a"]
    fail[0] = False
    assert w(["b"]) is True and sent == [["a", "b"]] and w.held == []
    # Down twice in a row: the older point is dropped, the newer one held.
    fail[0] = True
    w(["c"])
    w(["d"])
    assert w.held == ["d"]


# -- 32-bit counters ---------------------------------------------------------------

G = 10 ** 9
T0 = 1_780_000_000.0  # 2026, so the ledger takes the intervals


def _run(readings, carrier=7):
    """Feed (rx, tx) readings five minutes apart; the intervals and the state."""
    state, out = {"intervals": []}, []
    for i, counters in enumerate(readings):
        c = carrier(i) if callable(carrier) else carrier
        state, interval = ut.step(state, "eth0", counters, T0 + 300 * i,
                                  mono=50.0 + 300 * i, carrier=c)
        out.append(interval)
    return state, out


def test_a_32_bit_wrap_with_no_link_event_is_counted_once():
    """A NIC driver that exposes 32-bit counters: 1 GB in from 3.8 GB wraps."""
    state, (_, interval) = _run([(int(3.8 * G), 1000), (int(4.8 * G) - ut.WRAP, 2000)])
    assert interval["rx"] == G and interval["tx"] == 1000
    assert interval["wraps"] == 1 and interval["lower_bound"] is True
    flag = state["counters_32bit"]
    assert flag["interface"] == "eth0" and flag["wraps"] == 1
    day = next(iter(state["days"].values()))
    assert day["lower_bound"] is True and day["rx"] == G


def test_once_seen_every_later_interval_is_a_lower_bound():
    state, out = _run([(4_000_000_000, 0), (100, 10), (200, 20), (300, 30)])
    assert [i.get("lower_bound") for i in out[1:]] == [True, True, True]
    assert [i.get("wraps") for i in out[1:]] == [1, None, None]
    assert state["counters_32bit"]["wraps"] == 1


def test_a_link_event_makes_a_backwards_step_a_reset_not_a_wrap():
    state, (_, interval) = _run([(3_000_000_000, 0), (5_000, 0)],
                                carrier=lambda i: 7 + i)
    assert interval is None and "counters_32bit" not in state


def test_without_carrier_changes_only_a_step_from_the_upper_half_is_a_wrap():
    _, (_, low) = _run([(1_000_000_000, 0), (5_000, 0)], carrier=None)
    assert low is None
    _, (_, high) = _run([(4_000_000_000, 0), (5_000, 0)], carrier=None)
    assert high["rx"] == ut.WRAP - 4_000_000_000 + 5_000


def test_a_64_bit_counter_going_backwards_is_still_dropped():
    state, (_, interval) = _run([(9 * G, 0), (5 * G, 0)])
    assert interval is None and "counters_32bit" not in state


def test_a_reading_above_2_32_proves_the_counters_64_bit_and_clears_the_flag():
    state, out = _run([(4_000_000_000, 0), (100, 0)])
    assert state["counters_32bit"]
    state, interval = ut.step(state, "eth0", (5 * G, 0), T0 + 600, mono=650.0, carrier=7)
    assert "counters_32bit" not in state and interval and "lower_bound" not in interval


def test_the_flag_survives_the_state_file_and_another_interface_is_not_marked(tmp_path):
    state, _ = _run([(4_000_000_000, 0), (100, 0)])
    path = str(tmp_path / "s.json")
    ut.save_state(path, state)
    state = ut.load_state(path)
    state, interval = ut.step(state, "eth0", (400, 0), T0 + 600, mono=650.0, carrier=7)
    assert interval["lower_bound"] is True
    state, _ = ut.step(state, "wlan0", (0, 0), T0 + 900, mono=950.0, carrier=1)
    _, interval = ut.step(state, "wlan0", (500, 0), T0 + 1200, mono=1250.0, carrier=1)
    assert interval and "lower_bound" not in interval


def test_the_point_says_whether_it_is_a_lower_bound():
    base = {"t": 1301, "interface": "eth0", "rx": 10, "tx": 20, "seconds": 300.0}
    assert "lower_bound=false" in ut.point_for(base).to_line_protocol()
    assert "lower_bound=true" in ut.point_for(
        dict(base, lower_bound=True)).to_line_protocol()


def test_the_link_is_read_from_sysfs_and_the_boot_id(tmp_path):
    eth = tmp_path / "eth0"
    eth.mkdir()
    (eth / "carrier_changes").write_text("4\n")
    (eth / "ifindex").write_text("2\n")
    (eth / "speed").write_text("1000\n")
    boot = tmp_path / "boot_id"
    boot.write_text("1b2c\n")
    assert ut.read_link("eth0", tmp_path, boot) == {
        "carrier_changes": 4, "ifindex": 2, "speed": 1000, "boot_id": "1b2c"}
    # Wi-Fi reports no speed (-1, or EINVAL); a missing file is None.
    (eth / "speed").write_text("-1\n")
    assert ut.read_link("eth0", tmp_path, boot)["speed"] is None
    assert ut.read_link("wlan0", tmp_path, tmp_path / "none") == {
        "carrier_changes": None, "ifindex": None, "speed": None, "boot_id": None}


LINK = {"carrier_changes": 3, "ifindex": 2, "speed": 1000, "boot_id": "a"}


def _pair(first, second, link1=LINK, link2=LINK, elapsed=300.0):
    state, _ = ut.step({"intervals": []}, "eth0", first, T0, mono=60.0, link=link1)
    return ut.step(state, "eth0", second, T0 + elapsed, mono=60.0 + elapsed, link=link2)


def test_a_wrap_on_a_gigabit_link_is_counted():
    state, interval = _pair((int(3.9 * G), 0), (int(0.5 * G), 0))
    assert interval["rx"] == ut.WRAP - int(3.9 * G) + int(0.5 * G)
    assert state["counters_32bit"]["wraps"] == 1


def test_a_reboot_soon_after_the_last_reading_is_a_reset_even_with_equal_carrier():
    """A watchdog reboot: the monotonic clock reads a little further on, the
    fresh interface has the same carrier count; only the boot id says."""
    state, interval = _pair((3_000_000_000, 10), (5_000, 10), link2=dict(LINK, boot_id="b"),
                            elapsed=30.0)
    assert interval is None and "counters_32bit" not in state


def test_a_re_created_interface_is_a_reset():
    state, interval = _pair((3_000_000_000, 10), (5_000, 10), link2=dict(LINK, ifindex=7))
    assert interval is None and "counters_32bit" not in state


def test_a_wrap_the_link_could_not_carry_is_a_reset():
    """4.29 GB in 10 s is more than 100 Mbit/s carries: not a wrap."""
    slow = dict(LINK, speed=100)
    state, interval = _pair((3_000_000_000, 10), (5_000, 20), slow, slow, elapsed=10.0)
    assert interval is None and "counters_32bit" not in state
    # Without a speed, the generous cap still refuses it in one second.
    nospeed = dict(LINK, speed=None)
    _, interval = _pair((3_000_000_000, 10), (5_000, 20), nospeed, nospeed, elapsed=1.0)
    assert interval is None


def test_a_wrap_beside_a_real_reset_marks_nothing():
    """rx wrapped, tx went back for real: the interval is dropped, and the
    host is not called 32-bit for it."""
    state, interval = _pair((4_000_000_000, 9 * G), (100, 5))
    assert interval is None and "counters_32bit" not in state
