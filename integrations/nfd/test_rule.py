"""Offline contract checks for the YAML and its documented Topograph inputs."""

import re
import unittest
from pathlib import Path

import yaml


HERE = Path(__file__).parent
RULE = yaml.safe_load((HERE / "nodefeaturerule.yaml").read_text(encoding="utf-8"))
README = (HERE / "README.md").read_text(encoding="utf-8")
HINT = "feature.node.kubernetes.io/ib-switch-group"


class SwitchHint(unittest.TestCase):
    def test_only_tier_zero_can_produce_a_single_hint(self):
        self.assertEqual(RULE["apiVersion"], "nfd.k8s-sigs.io/v1alpha1")
        self.assertEqual(RULE["kind"], "NodeFeatureRule")
        self.assertNotIn("namespace", RULE["metadata"])
        rule, = RULE["spec"]["rules"]
        self.assertEqual(set(rule), {"name", "matchFeatures", "labelsTemplate"})
        term, = rule["matchFeatures"]
        self.assertEqual(set(term), {"feature", "matchExpressions"})
        self.assertEqual(term["feature"], "topograph.network")
        self.assertEqual(list(term["matchExpressions"]), ["fabric-tier-0"])
        match = term["matchExpressions"]["fabric-tier-0"]
        self.assertEqual(match["op"], "InRegexp")
        pattern, = match["value"]
        self.assertTrue(pattern.startswith("^") and pattern.endswith("$"))

        # Pin the template shape; exercise its two regexes, not a mock NFD server.
        lines = rule["labelsTemplate"].splitlines()
        self.assertEqual(lines[0], "{{ range .topograph.network }}")
        guard = re.fullmatch(r'{{ if not \(regexMatch "([^"]+)" \.Value\) }}', lines[1])
        self.assertIsNotNone(guard)
        self.assertEqual(lines[2:], [HINT + "={{ .Value }}", "{{ end }}", "{{ end }}"])
        for value in ("leaf-12", "A", "rack_2.Sw-1", "x" * 63):
            self.assertRegex(value, pattern)
            self.assertNotRegex(value, guard[1])
        for value in ("", "-a", "a.", "x" * 64, "a/b", "a\nother=true", "{{ .Name }}"):
            self.assertNotRegex(value, pattern)
        for value in ("Unknown", "UNKNOWN", "no-topology", "none", "null", "unset", "unavailable"):
            self.assertRegex(value, guard[1])

    def test_source_scope_and_separate_domain(self):
        values = yaml.safe_load(README.split("```yaml\n")[1].split("```")[0])
        provider, engine = values["provider"], values["engine"]
        trigger = values["nodeObserver"]["topograph"]["trigger"]
        self.assertEqual((provider["name"], engine["name"]), ("k8s-node-labels", "nfd"))
        for params in (provider["params"], engine["params"], trigger):
            self.assertEqual(params["nodeSelector"], {
                "kubernetes.io/os": "linux",
                "nvidia.com/gpu.present": "true",
                "ib/nvidia-pool": "cluster-a",
            })
        self.assertEqual(provider["params"]["topologyLabels"], ["ib/leaf"])
        self.assertEqual(trigger["nodeLabels"], provider["params"]["topologyLabels"])
        self.assertIs(engine["params"]["cleanup"], True)
        self.assertIn("--domain-key ib/fabric --domain fabric-a --tier-key " + HINT, README)


if __name__ == "__main__":
    unittest.main()
