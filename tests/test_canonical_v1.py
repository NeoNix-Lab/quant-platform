#!/usr/bin/env python3
"""P01 byte parity and complete site inventory from the pre-migration baseline."""

from __future__ import annotations

import ast
from collections import Counter
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

import rfc8785


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_platform.canonical import canonical_bytes  # noqa: E402
from quant_platform.application.bybit_import import CANONICAL_FIELD_ORDER, encode_record  # noqa: E402


INVENTORY = json.loads((ROOT / "tests/fixtures/canonical_sites_v1.json").read_text())
CORPUS = (
    {"z": "é/東京/😀", "a": {"β": [True, None, "\\\"\n"]}},
    {"small": 1e-07, "whole": 2.0, "large": 1e16, "negative_zero": -0.0},
    {"decimal": str(Decimal("1.2300")), "nested": [{"b": 2, "a": [1, 3]}]},
    {}, [], None,
)


def old_bytes(value, site):
    """The exact pre-migration serialization expression, not the new helper."""
    if site["profile"] == "rfc8785-v1":
        return rfc8785.dumps(value)
    options = dict(site["options"])
    options["separators"] = tuple(options["separators"])
    result = json.dumps(value, **options).encode("utf-8")
    return result + b"\n" if site["profile"] == "ordered-compact-ascii-line-v1" else result


def migrated_sites(sources):
    sites, raw = [], []
    for path, source in sorted(sources.items()):
        tree = ast.parse(source)
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        aliases = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                aliases.update((alias.asname or alias.name, alias.name) for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                aliases.update((alias.asname or alias.name, f"{node.module}.{alias.name}") for alias in node.names)
        ordinal = 0
        for node in sorted(ast.walk(tree), key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0))):
            if not isinstance(node, ast.Call):
                continue
            name = ""
            if isinstance(node.func, ast.Name):
                name = aliases.get(node.func.id, node.func.id)
            elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                name = f"{aliases.get(node.func.value.id, node.func.value.id)}.{node.func.attr}"
            if name in ("json.dumps", "rfc8785.dumps"):
                raw.append([path, ast.dump(node, include_attributes=False)])
            if name != "quant_platform.canonical.canonical_bytes":
                continue
            scope = []
            ancestor = parents.get(node)
            while ancestor:
                if isinstance(ancestor, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    scope.insert(0, ancestor.name)
                ancestor = parents.get(ancestor)
            ordinal += 1
            options = {k.arg: ast.literal_eval(k.value) for k in node.keywords}
            sites.append({"path": path, "ordinal": ordinal, "scope": ".".join(scope),
                          "argument_ast": ast.dump(node.args[0], include_attributes=False),
                          "parameters": options})
    return sites, raw


class CanonicalV1Tests(unittest.TestCase):
    def test_each_migrated_site_preserves_its_argument_profile_and_nan_policy(self):
        sources = {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8")
                   for p in (ROOT / "src/quant_platform").rglob("*.py") if p.name != "canonical.py"}
        sites, raw = migrated_sites(sources)
        expected = []
        for site in INVENTORY["sites"]:
            parameters = {"profile": site["profile"]}
            if site["profile"] != "rfc8785-v1":
                parameters["allow_nan"] = site["options"].get("allow_nan", True)
            # Parse both sides with this interpreter: ast.dump's default
            # empty-field formatting differs between Python 3.11 and 3.14.
            argument = ast.parse(site["argument_expression"], mode="eval").body
            expected.append({k: site[k] for k in ("path", "ordinal", "scope")}
                            | {"argument_ast": ast.dump(argument, include_attributes=False),
                               "parameters": parameters})
        # P01's pre-migration fixture is immutable historical evidence. New
        # domain/application codecs declare additional usage explicitly rather
        # than weakening the complete source inventory or altering that fixture.
        additional = [{
            "path": "src/quant_platform/application/l2_market_data.py",
            "ordinal": 1, "scope": "_event_bytes",
            "argument_ast": ast.dump(ast.parse("event.stable_dict()", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-ascii-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/application/validation_transport.py",
            "ordinal": 1, "scope": "_bytes",
            "argument_ast": ast.dump(ast.parse("value", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-ascii-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/application/feature_provider_identity.py",
            "ordinal": 1, "scope": "_canonical",
            "argument_ast": ast.dump(ast.parse("value", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-ascii-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/application/result_import_transport.py",
            "ordinal": 1, "scope": "_canonical",
            "argument_ast": ast.dump(ast.parse("value", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-ascii-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/application/training_transport.py",
            "ordinal": 1, "scope": "encode_train_evaluate_message",
            "argument_ast": ast.dump(ast.parse("message", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-ascii-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/application/admitted_input_authority.py",
            "ordinal": 1, "scope": "partition_identity_text",
            "argument_ast": ast.dump(ast.parse("identity.stable_dict()", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-ascii-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/application/bybit_legacy_day_rebuild.py",
            "ordinal": 1, "scope": "_digest",
            "argument_ast": ast.dump(ast.parse("body", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-ascii-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/application/observation_normalize.py",
            "ordinal": 1, "scope": "_detail_text",
            "argument_ast": ast.dump(ast.parse("value", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-ascii-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/application/observation_read_transport.py",
            "ordinal": 1, "scope": "_identity",
            "argument_ast": ast.dump(ast.parse("material", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-ascii-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/application/observation_read_transport.py",
            "ordinal": 2, "scope": "execute_obs_read",
            "argument_ast": ast.dump(ast.parse("result", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-ascii-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/observations/desktop_import.py",
            "ordinal": 1, "scope": "run_import",
            "argument_ast": ast.dump(ast.parse("ledger", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-ascii-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/observations/store.py",
            "ordinal": 1, "scope": "_json_line",
            "argument_ast": ast.dump(ast.parse("record", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "ordered-compact-ascii-line-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/observations/store.py",
            "ordinal": 2, "scope": "write_sealed_file",
            "argument_ast": ast.dump(ast.parse("manifest", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-ascii-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/observations/store.py",
            "ordinal": 3, "scope": "SourceStore._seal",
            "argument_ast": ast.dump(ast.parse("manifest", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-ascii-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/representation/bar_flow.py",
            "ordinal": 1, "scope": "BarFlowDefinitionV1.canonical_utf8_serialization",
            "argument_ast": ast.dump(ast.parse("self.canonical_payload", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-utf8-v1", "allow_nan": False},
        }, {
            "path": "src/quant_platform/representation/bar_flow.py",
            "ordinal": 2, "scope": "HistoricalBarFlowResult.result_identity",
            "argument_ast": ast.dump(ast.parse("payload", mode="eval").body, include_attributes=False),
            "parameters": {"profile": "sorted-compact-ascii-v1", "allow_nan": False},
        }]  # #338: existing J12 canonical identities, unchanged byte profile; #339: the J13 wire message; #391: the natural partition identity text;
        # #520 / R02: the digest of a legacy-day rebuild plan.
        # #461 / ADR-0073: additive bar-flow definition and result domains;
        # all historical sites and the pre-migration fixture remain unchanged.
        # #342: the feature-provider identity (ADR-0069 s7, the ADR-0068
        # sorted-compact-ascii-v1 profile) and the size bound of a bundle's JSON
        # documents; each is one declared call site, no new profile.
        # #548 / ADR-0076 Q01: the observational raw line (ordered, one JSON line) and the sealed-file manifest.
        # #550 / Q02: the venue detail column of a normalized liquidation row.
        # #552 / Q07: the obs-read-v1 result identity material and the inline-size test.
        # #564 / Q09: the desktop import ledger and the manifest of a file sealed whole by the import (same profile).
        # A14e adds the L2 event-size encoding with the same declared profile;
        # it is a byte-size estimate, not an identity or a fixture change.
        self.assertEqual(sorted(expected + additional, key=lambda site: (site["path"], site["ordinal"])), sites)
        # T02 part 2 (#495, ADR-0074): the live subscription names the topic of the session's own instrument instead of the
        # BTCUSDT constant. The fixture stays untouched; the one changed expression is declared here.
        declared_raw_changes = {
            ("src/quant_platform/application/bybit_live.py", 'json.dumps({"op": "subscribe", "args": [SUPPORTED_TOPIC]})'):
                'json.dumps({"op": "subscribe", "args": [topic]})',
        }
        expected_raw = [[path, ast.dump(ast.parse(declared_raw_changes.get((path, expression), expression), mode="eval").body,
                                       include_attributes=False)]
                        for path, expression in INVENTORY["raw_exceptions"]]
        self.assertEqual(expected_raw, raw)
        self.assertEqual(Counter({"sorted-compact-ascii-v1": 56, "sorted-compact-utf8-v1": 3,
                                  "ordered-compact-ascii-line-v1": 1, "rfc8785-v1": 2})
                         + Counter(site["parameters"]["profile"] for site in additional),
                         Counter(s["parameters"]["profile"] for s in sites))

    def test_old_and_new_bytes_match_at_every_site_on_adversarial_corpus(self):
        for site in INVENTORY["sites"]:
            parameters = {"profile": site["profile"]}
            if site["profile"] != "rfc8785-v1":
                parameters["allow_nan"] = site["options"].get("allow_nan", True)
            for value in CORPUS:
                with self.subTest(path=site["path"], scope=site["scope"], value=value):
                    self.assertEqual(old_bytes(value, site), canonical_bytes(value, **parameters))
            # Decimal normalization remains domain-owned: a raw Decimal still
            # fails with precisely the old serializer's exception type.
            for value in (Decimal("1.2300"), {"x": float("nan")}, {"x": float("inf")}):
                with self.subTest(path=site["path"], scope=site["scope"], value=value):
                    try:
                        expected = old_bytes(value, site)
                    except Exception as error:
                        with self.assertRaises(type(error)):
                            canonical_bytes(value, **parameters)
                    else:
                        self.assertEqual(expected, canonical_bytes(value, **parameters))

    def test_ordered_trade_line_retains_declared_field_order_and_one_lf(self):
        record = {"sequence": None, "price": "1.2300", "venue": "é", "trade_id": "東京"}
        ordered = {key: record[key] for key in CANONICAL_FIELD_ORDER if key in record}
        expected = json.dumps(ordered, ensure_ascii=True, separators=(",", ":")).encode() + b"\n"
        self.assertEqual(expected, encode_record(record))
        self.assertFalse(expected.endswith(b"\r\n"))

    def test_guard_detects_new_raw_calls_and_aliases(self):
        for source in ("import json\njson.dumps({})", "import json as j\nj.dumps({})",
                       "from json import dumps as encode\nencode({})",
                       "import rfc8785 as j\nj.dumps({})"):
            with self.subTest(source=source):
                _, raw = migrated_sites({"injected.py": source})
                self.assertEqual(1, len(raw))

    def test_only_j14_declares_the_rfc8785_profile(self):
        sources = {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8")
                   for p in (ROOT / "src/quant_platform").rglob("*.py") if p.name != "canonical.py"}
        sites, _ = migrated_sites(sources)
        uses = [s["path"] for s in sites if s["parameters"]["profile"] == "rfc8785-v1"]
        self.assertEqual(["src/quant_platform/application/framed_result_transport.py"] * 2, uses)

    def test_profile_identities_are_identical_in_two_hashseed_processes(self):
        representatives = {s["profile"]: s for s in INVENTORY["sites"]}
        value = CORPUS[0] | CORPUS[1] | CORPUS[2]
        expected = {profile: hashlib.sha256(old_bytes(value, site)).hexdigest()
                    for profile, site in representatives.items()}
        script = (
            "import hashlib,json,sys\n"
            f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
            "from quant_platform.canonical import canonical_bytes\n"
            f"value = {value!r}\n"
            f"profiles = {list(representatives)!r}\n"
            "print(json.dumps({p: hashlib.sha256(canonical_bytes(value, profile=p)).hexdigest() "
            "for p in profiles}, sort_keys=True))\n"
        )
        outputs = []
        for seed in ("17", "891"):
            result = subprocess.run([sys.executable, "-B", "-c", script],
                                    env=dict(os.environ, PYTHONHASHSEED=seed),
                                    capture_output=True, text=True, check=True)
            self.assertEqual(expected, json.loads(result.stdout))
            outputs.append(result.stdout)
        self.assertEqual(outputs[0], outputs[1])

    def test_unknown_profile_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "unknown canonical byte profile"):
            canonical_bytes({}, profile="sorted-compact-ascii-v2")


if __name__ == "__main__":
    unittest.main()
