#!/usr/bin/env python3
"""Q10 part 1: the collector unit, its environment, the runbooks and the soak evidence tool (ADR-0076 sections 8, 10).

The files are checked against what the code reads and against the live-ingest unit they are modeled on. Starting the
units on the server and the 24-hour soak are part 2, not this test.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from quant_platform.application.observation_collector import FAMILY_PROFILES  # noqa: E402
from quant_platform.application.observation_soak import (  # noqa: E402
    SAMPLE_SCHEMA, collector_processes, report, sample,
)
from quant_platform.observations import SourceStore, liquidation, perp_oi  # noqa: E402
from quant_platform.observations.reader import ObservationReader  # noqa: E402
from quant_platform.observations.store import FAMILIES  # noqa: E402
from test_deployment_units_v1 import HARDENING_DIRECTIVES, INTERPRETER_VARIABLES, MODEL, parse_environment, parse_unit  # noqa: E402

SYSTEMD = ROOT / "infra" / "systemd"
UNIT = SYSTEMD / "quant-platform-obs@.service"
ENV = SYSTEMD / "quant-platform-obs.env.example"
API_ENV = SYSTEMD / "quant-platform-api.env.example"
RUNBOOK = ROOT / "docs" / "engineering" / "OBSERVATION_TIER_RUNBOOK.md"
HANDOFF = ROOT / "docs" / "engineering" / "DECK_HANDOFF_RUNBOOK.md"
COLLECTOR = ROOT / "tools" / "observation_collector.py"
OBS_ROOT = "/srv/marketdata/observational"
T0 = 1_798_156_800_000  # 2026-12-25T00:00Z
HOUR, DAY = 3_600_000, 86_400_000


def single(section: dict[str, list[str]], key: str) -> str:
    values = section.get(key, [])
    if len(values) != 1:
        raise AssertionError(f"{key}: {values}")
    return values[0]


class UnitTests(unittest.TestCase):
    def setUp(self):
        self.unit = parse_unit(UNIT)
        self.service = self.unit["Service"]

    def test_it_runs_as_its_own_unprivileged_user_and_writes_only_the_root(self):
        self.assertEqual(single(self.service, "User"), "qp-obs")
        self.assertEqual(single(self.service, "Group"), "qp-obs")
        self.assertEqual(self.service["ReadWritePaths"], [OBS_ROOT])
        self.assertEqual(single(self.unit["Unit"], "RequiresMountsFor"), OBS_ROOT)
        self.assertEqual(single(self.service, "EnvironmentFile"), "/etc/quant-platform/observation-collector.env")
        self.assertEqual(single(self.service, "Restart"), "always")  # ADR-0076 section 8

    def test_it_keeps_every_hardening_directive_of_the_live_ingest_unit(self):
        model = parse_unit(MODEL)["Service"]
        for directive in HARDENING_DIRECTIVES:
            with self.subTest(directive=directive):
                self.assertEqual(self.service.get(directive), model.get(directive))

    def test_the_instances_it_accepts_are_the_families_the_code_serves(self):
        guard = single(self.service, "ExecStartPre")
        accepted = set(re.search(r'case "%i" in ([^)]*)\)', guard).group(1).split("|"))
        self.assertEqual(accepted, set(FAMILY_PROFILES))
        self.assertEqual(accepted, set(FAMILIES))

    def test_every_variable_of_the_command_is_in_the_example_and_every_flag_is_the_collectors(self):
        command = single(self.service, "ExecStart")
        used = set(re.findall(r"\$\{([A-Z0-9_]+)\}", command))
        environment = parse_environment(ENV)
        self.assertEqual(used, set(environment) - INTERPRETER_VARIABLES)
        flags = set(re.findall(r"(--[a-z-]+)", command))
        declared = set(re.findall(r'add_argument\(\s*"(--[a-z-]+)"', COLLECTOR.read_text(encoding="utf-8")))
        self.assertLessEqual(flags, declared)
        self.assertIn("--family %i", command)
        self.assertEqual(environment["QP_OBS_ROOT"], OBS_ROOT)

    def test_the_tier_stops_before_the_canonical_ingest_is_affected(self):
        # ADR-0076 Amendment 2: the root shares the volume of /srv with canonical data.
        obs = {k: int(v) for k, v in parse_environment(ENV).items() if k.endswith("AVAILABLE_BYTES")}
        live = parse_environment(SYSTEMD / "quant-platform-live-ingest.env.example")
        critical = obs["QP_OBS_PRESSURE_CRITICAL_AVAILABLE_BYTES"]
        exhausted = obs["QP_OBS_PRESSURE_EXHAUSTED_AVAILABLE_BYTES"]
        self.assertEqual((critical, exhausted), (40 * 1024**3, 30 * 1024**3))
        self.assertGreater(exhausted, int(live["QP_LIVE_INGEST_PRESSURE_CRITICAL_AVAILABLE_BYTES"]))
        self.assertGreaterEqual(obs["QP_OBS_PRESSURE_AVAILABLE_BYTES"], critical)

    def test_no_example_holds_a_secret_and_the_api_documents_the_root(self):
        for path in (ENV, API_ENV):
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?im)^[A-Z_]*(PASSWORD|SECRET|TOKEN|PRIVATE_KEY_VALUE)=\S")
        api = parse_environment(API_ENV)
        self.assertIn("QP_API_OBSERVATION_ROOT", api)
        self.assertIn("observations", API_ENV.read_text(encoding="utf-8"))
        self.assertIn("REPLACE_WITH_DEPLOYED_GIT_SHA", parse_environment(ENV)["QP_OBS_CODE_REF"])


class RunbookTests(unittest.TestCase):
    def setUp(self):
        self.text = RUNBOOK.read_text(encoding="utf-8")

    def test_the_promotion_declares_the_commit_before_it_restarts_the_collectors(self):
        handoff = HANDOFF.read_text(encoding="utf-8")
        promotion = handoff[handoff.index("## Promotion"):handoff.index("## A run, step by step")]
        for text in (promotion, self.text[self.text.index("## Promotion"):]):
            declare = text.index('QP_OBS_CODE_REF=${DEPLOYED_SHA}')
            restart = text.index("sudo systemctl restart 'quant-platform-obs@*.service'")
            self.assertLess(declare, restart)
        self.assertIn("QP_OBS_CODE_REF", promotion[promotion.index("Finish with one check"):])

    def test_the_install_gives_each_user_only_what_it_needs(self):
        install = self.text[self.text.index("## Install (once per host)"):self.text.index("## Start, stop and status")]
        self.assertIn("useradd --system --no-create-home --shell /usr/sbin/nologin qp-obs", install)
        self.assertIn("usermod -aG qp-obs qp-api", install)
        self.assertIn("install -d -m 2750 -o qp-obs -g qp-obs /srv/marketdata/observational", install)
        self.assertIn("install -m 0640 -o root -g qp-obs infra/systemd/quant-platform-obs.env.example", install)
        self.assertIn("sudo -u qp-obs test -w /srv/marketdata/observational", install)
        self.assertIn("sudo -u qp-api test -r /srv/marketdata/observational", install)
        self.assertNotIn("sudo mount", install)  # no dedicated disk is required (Amendment 2)

    def test_a_later_disk_is_copied_and_compared_before_it_hides_the_root(self):
        start = self.text.index("## Moving to a dedicated disk later")
        move = self.text[start:self.text.index("\n## Promotion\n")]
        steps = [move.index(s) for s in ("systemctl stop", "cp -a", "diff -r", "/etc/fstab", "sudo mount /srv")]
        self.assertEqual(steps, sorted(steps))
        self.assertIn("nofail", move)

    def test_the_soak_samples_are_outside_the_market_data_tree(self):
        paths = re.findall(r"--(?:out|samples) (\S+)", self.text[self.text.index("## Soak"):])
        self.assertEqual(len(paths), 2)
        self.assertEqual(set(paths), {"/var/tmp/obs-soak.jsonl"})

    def test_the_client_gets_the_read_scope_only_and_the_commands_exist(self):
        self.assertIn('"scopes": ["j02.observations.read"]', self.text)
        for tool in re.findall(r"tools/[a-z_]+\.py", self.text):
            self.assertTrue((ROOT / tool).is_file(), tool)
        for link in re.findall(r"\]\(([A-Za-z_./-]+\.(?:md|example))\)", self.text):
            self.assertTrue((RUNBOOK.parent / link).resolve().is_file(), link)

    def test_it_moves_code_only_through_git_and_deletes_nothing(self):
        for forbidden in ("git pull", "git reset", "git stash", "git clean", "rsync", "rm -", "shutil.rmtree"):
            self.assertNotIn(forbidden, self.text, forbidden)
        self.assertIn("Nothing is ever deleted", self.text)
        self.assertIn("The diary is never copied", self.text)


def fake_proc(base: Path, pid: int, argv: list[str], utime: int, stime: int, rss_kb: int) -> None:
    entry = base / str(pid)
    entry.mkdir(parents=True)
    (entry / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    fields = ["S"] + ["0"] * 10 + [str(utime), str(stime)] + ["0"] * 30
    (entry / "stat").write_text(f"{pid} (python (x)) " + " ".join(fields), encoding="ascii")
    (entry / "status").write_text(f"Name:\tpython\nVmRSS:\t   {rss_kb} kB\n", encoding="ascii")


class SoakTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "obs"
        self.root.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_the_collectors_are_found_in_proc_by_their_family(self):
        proc = self.base / "proc"
        python = "/opt/market-platform/.venv/bin/python"
        fake_proc(proc, 101, [python, "/opt/market-platform/tools/observation_collector.py", "--family", "liquidation",
                              "--root", "/x"], 250, 50, 51200)
        fake_proc(proc, 102, [python, "/opt/market-platform/tools/api_server.py"], 900, 9, 1)
        (proc / "self").mkdir()
        found = collector_processes(proc)
        self.assertEqual(set(found), {"liquidation"})
        self.assertEqual(found["liquidation"]["pid"], 101)
        self.assertEqual(found["liquidation"]["rss_bytes"], 51200 * 1024)
        self.assertGreater(found["liquidation"]["cpu_seconds"], 0)

    def test_a_sample_measures_the_root_per_family(self):
        (self.root / "perp-oi" / "bybit-linear").mkdir(parents=True)
        (self.root / "perp-oi" / "bybit-linear" / "x.jsonl").write_bytes(b"x" * 1000)
        (self.root / "_imports").mkdir()
        (self.root / "_imports" / "y").write_bytes(b"y" * 10)
        reading = sample(self.root, at_ms=T0, proc_root=self.base / "none")
        self.assertEqual(reading["schema"], SAMPLE_SCHEMA)
        self.assertEqual(reading["family_bytes"]["perp-oi"], 1000)
        self.assertEqual(reading["family_bytes"]["liquidation"], 0)
        self.assertEqual((reading["imports_bytes"], reading["processes"]), (10, {}))
        self.assertGreater(reading["total_bytes"], 0)

    def tier(self):
        clock = [T0]
        store = SourceStore(self.root, "liquidation", "bybit-linear", collector_commit="c", clock_ms=lambda: clock[0],
                            profile_version=liquidation.PROFILES["bybit-linear"].profile_version)
        store.open()
        store.start_session({"synchronized": True})
        clock[0] = T0 + 10 * HOUR
        store.end_session("disconnect")
        clock[0] = T0 + 11 * HOUR
        store.start_session({"synchronized": True})
        clock[0] = T0 + DAY + HOUR
        store.close()
        clock = [T0]
        polls = SourceStore(self.root, "perp-oi", "bybit-linear", collector_commit="c", clock_ms=lambda: clock[0],
                            profile_version=perp_oi.PROFILES["bybit-linear"].profile_version)
        polls.open()
        polls.start_session({"synchronized": True})
        clock[0] = T0 + 60_000
        polls.append({"request": {"kind": "latest", "requested_at": T0}, "status": 500, "error": "HTTP 500"})
        clock[0] = T0 + 2 * HOUR
        polls.close()

    def samples(self):
        def reading(at, liq_bytes, pid, cpu):
            return {"schema": SAMPLE_SCHEMA, "at": at, "free_bytes": 10 ** 12, "total_bytes": 2 * 10 ** 12,
                    "family_bytes": {"liquidation": liq_bytes}, "imports_bytes": 0,
                    "processes": {"liquidation": {"pid": pid, "cpu_seconds": cpu, "rss_bytes": 50 + cpu}}}
        return [reading(T0, 0, 7, 0.0), reading(T0 + 12 * HOUR, 500, 7, 432.0),
                reading(T0 + DAY - 60_000, 1000, 8, 1.0), {"schema": "other", "at": T0}]

    def test_the_report_states_disk_processes_and_coverage(self):
        self.tier()
        reader = ObservationReader(self.root, clock_ms=lambda: T0 + 2 * DAY)
        evidence = report(self.root, self.samples(), start=T0, end=T0 + DAY, reader=reader)
        self.assertEqual(evidence["samples"], 3)
        liq = evidence["disk"]["families"]["liquidation"]
        self.assertEqual((liq["bytes_first"], liq["bytes_last"]), (0, 1000))
        self.assertEqual(liq["bytes_per_day"], round(1000 * DAY / (DAY - 60_000)))
        self.assertEqual(evidence["disk"]["days_to_exhaust_free"], round(10 ** 12 / liq["bytes_per_day"], 1))
        process = evidence["processes"]["liquidation"]
        self.assertEqual((process["processes"], process["restarts"]), (2, 1))
        self.assertEqual(process["cpu_percent_mean"], 1.0)  # 432 s over 12 h; the pid change is not a rate
        (bybit,) = [s for s in evidence["coverage"]["liquidation"] if s["source"] == "bybit-linear"]
        self.assertEqual(bybit["sessions"], 2)
        self.assertEqual(bybit["end_reasons"], {"clean_stop": 1, "disconnect": 1})
        self.assertEqual((bybit["gaps"], bybit["gap_ms_total"]), (1, HOUR))
        (oi,) = [s for s in evidence["coverage"]["perp-oi"] if s["source"] == "bybit-linear"]
        self.assertEqual((oi["lines"], oi["failed_samples"], oi["sealed_hours"]), (1, 1, 1))

    def test_the_report_refuses_a_window_without_two_samples(self):
        with self.assertRaises(ValueError):
            report(self.root, self.samples()[:1], start=T0, end=T0 + DAY)

    def test_the_command_line_tool(self):
        self.tier()
        samples = self.base / "soak.jsonl"
        out = subprocess.run([sys.executable, str(ROOT / "tools" / "observation_soak.py"), "sample", "--root",
                              str(self.root), "--out", str(samples), "--interval", "0", "--duration", "0",
                              "--proc", str(self.base / "none")], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(samples.read_text(encoding="utf-8"))["schema"], SAMPLE_SCHEMA)
        samples.write_text("".join(json.dumps(s) + "\n" for s in self.samples()), encoding="utf-8")
        out = subprocess.run([sys.executable, str(ROOT / "tools" / "observation_soak.py"), "report", "--root",
                              str(self.root), "--samples", str(samples), "--from", "2026-12-25T00:00",
                              "--to", "2026-12-26T00:00"], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["schema"], "observation-soak-evidence-v1")


def coverage_counts_failures(failure_fn) -> bool:
    case = SoakTests("test_the_report_states_disk_processes_and_coverage")
    from unittest.mock import patch
    from quant_platform.observations import reader as reader_module
    patched = dict(reader_module.FAMILY_READERS)
    patched["perp-oi"] = reader_module.FamilyReader(perp_oi.PROFILES, perp_oi.decode, perp_oi.DECODER_VERSION,
                                                    "polling", failure_fn)
    with patch.dict(reader_module.FAMILY_READERS, patched):
        outcome = unittest.TestResult()
        case.run(outcome)
    return outcome.wasSuccessful()


class MutationChecks(unittest.TestCase):
    def test_the_check_holds_on_the_real_code(self):
        self.assertTrue(coverage_counts_failures(perp_oi.failure))

    def test_a_coverage_that_ignores_failed_samples_is_caught(self):
        self.assertFalse(coverage_counts_failures(lambda profile, line: None))


if __name__ == "__main__":
    unittest.main()
