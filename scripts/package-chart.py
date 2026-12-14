"""Package an isolated copy of the Helm chart pinned to a registry digest."""

import argparse
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('version', help='chart version without leading v')
parser.add_argument('image', help='registry/path@sha256:...')
parser.add_argument('destination', type=Path)
args = parser.parse_args()
if not re.fullmatch(r'\d+\.\d+\.\d+(?:-[a-z0-9.-]+)?', args.version):
    parser.error('expected a release version, e.g. 0.1.0-alpha.1')
if not re.fullmatch(r'[a-z0-9.-]+(?::[0-9]+)?/[a-z0-9._/-]+@sha256:[0-9a-f]{64}', args.image):
    parser.error('expected a digest-pinned image reference')

archive = args.destination / f'azure-gpu-topology-{args.version}.tgz'
if archive.exists():
    parser.error(f'refusing to replace {archive}')
args.destination.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory() as tmp:
    chart = shutil.copytree(Path(__file__).resolve().parents[1] / 'chart', Path(tmp) / 'chart')
    shutil.copyfile(Path(__file__).resolve().parents[1] / 'LICENSE', chart / 'LICENSE')
    values = chart / 'values.yaml'
    updated, count = re.subn(r'^image: ""$', f'image: "{args.image}"',
                             values.read_text(encoding='utf-8'), flags=re.M)
    if count != 1:
        parser.error('expected one empty image default in source chart')
    values.write_text(updated, encoding='utf-8')
    subprocess.run(['helm', 'lint', chart], check=True)
    subprocess.run(['helm', 'package', chart, '--version', args.version, '--app-version',
                    args.version, '--destination', tmp], check=True)
    staged = Path(tmp) / archive.name
    manifest = subprocess.check_output(['helm', 'template', 'agco', staged], text=True)
    if (re.findall(r'^kind: (.+)$', manifest, re.M) != ['DaemonSet'] or
            re.findall(r'^ +image: (.+)$', manifest, re.M) != [f'"{args.image}"']):
        parser.error('packaged defaults must render just the digest-pinned DaemonSet')
    shutil.copyfile(staged, archive)
print(archive)
