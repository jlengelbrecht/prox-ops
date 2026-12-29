"""Check the scanner's paired engine and digest pin with the repo's Renovate engine."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_spektr_renovate import renovate_module, shared_config

APP = "kubernetes/apps/siem/yara-x/app/"
ROOT = Path(__file__).resolve().parents[1]


class YaraUpdates(unittest.TestCase):
    def test_release(self):
        js = r"""
import fs from 'node:fs';
import {pathToFileURL} from 'node:url';
const load = p => import(pathToFileURL(`${process.argv[1]}/dist/${p}`).href);
const {extractPackageFile} = await load('modules/manager/custom/regex/index.js');
const {applyPackageRules} = await load('util/package-rules/index.js');
const {config, file, text} = JSON.parse(fs.readFileSync(process.argv[2],'utf8'));
const manager = config.customManagers.find(m => m.depNameTemplate === 'VirusTotal/yara-x');
const pattern = manager.managerFilePatterns[0];
if (!new RegExp(pattern.slice(1,-1)).test(file)) throw Error('file pattern');
const {deps} = extractPackageFile(text, file, manager);
const effective = await applyPackageRules({...config, ...deps[0], manager:'custom.regex',
  packageFile:file, packageName:deps[0].depName}, 'pre-lookup');
console.log(JSON.stringify({deps, automerge:effective.automerge}));
"""
        path = APP + "assets.py"
        text = (ROOT / path).read_text()
        data = json.dumps(dict(config=shared_config()["config"], file=path, text=text))
        with tempfile.NamedTemporaryFile(mode="w") as fixture:
            fixture.write(data)
            fixture.flush()
            output = subprocess.check_output(
                ["node", "--input-type=module", "-e", js, str(renovate_module()), fixture.name],
                text=True,
            )
        result = json.loads(output.strip().splitlines()[-1])
        dep, = result["deps"]
        self.assertEqual(dep["datasource"], "github-release-attachments")
        self.assertIn("VERSION = '" + dep["currentValue"] + "'", text)
        self.assertIn("ARCHIVE = '" + dep["currentDigest"] + "'", text)
        self.assertIs(result["automerge"], False)


if __name__ == "__main__":
    unittest.main()
