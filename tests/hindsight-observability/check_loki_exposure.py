"""Evaluate the deployed PromQL using synthetic samples, with no external calls."""
import os
from pathlib import Path
import subprocess
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[2]
STACK = ROOT / 'kubernetes/apps/observability/kube-prometheus-stack/app'
SPEC = yaml.safe_load((ROOT / 'kubernetes/apps/observability/loki/app/exposure-alerts.yaml').read_text())['spec']
RULES = {r['alert']: r for r in SPEC['groups'][0]['rules']}
CREDENTIAL = 'LokiCredentialExposure'
METADATA = 'LokiVaultMetadataExposure'
MISSING = 'LokiExposureMonitorMissing'
BASE = 'namespace="observability",pod="alloy-abcde"'
SCAN = BASE + ',component_id="loki.process.exposure",scan="exposure"'
ONE = '1+0x25'


def series(name, labels, values=ONE):
    return {'series': f'{name}{{{labels}}}', 'values': values}


def metric(signal, values):
    return series(f'loki_process_custom_exposure_{signal}_total', SCAN, values)


def case(name, samples, *expectations):
    tests = []
    for minute, firing in expectations:
        for key, rule in RULES.items():
            expected = [{'exp_labels': rule['labels'], 'exp_annotations': rule['annotations']}]
            tests.append(dict(eval_time=f'{minute}m', alertname=key, exp_alerts=expected if key in firing else []))
    return dict(name=name, interval='30s', input_series=samples, alert_rule_test=tests)


def main():
    desired = series('kube_daemonset_status_desired_number_scheduled', 'namespace="observability",daemonset="alloy"')
    owner = series('kube_pod_owner', BASE + ',owner_kind="DaemonSet",owner_name="alloy"')
    healthy = [desired, owner, series('up', BASE), series('alloy_config_last_load_successful', BASE),
               metric('scanned', '1+5x25')]
    tests = [
        case('normal', healthy, (10, [])),
        case('first sample without prior zero', healthy + [metric('credential', '_ 1 stale')],
             (1, [CREDENTIAL]), (5, [CREDENTIAL]), (7, [])),
        case('two classes produce one page', healthy + [metric('credential', ONE), metric('parameter', ONE)],
             (2, [CREDENTIAL])),
        case('parameter', healthy + [metric('parameter', ONE)], (2, [CREDENTIAL])),
        case('vault', healthy + [metric('metadata', ONE)], (2, [METADATA])),
        case('no inventory', [], (4, []), (6, [MISSING])),
        case('missing pod', [desired], (6, [MISSING])),
        case('stalled', healthy[:-1] + [metric('scanned', ONE)], (6, [MISSING])),
        case('failed reload', healthy[:3] + [series('alloy_config_last_load_successful', BASE, '0+0x25'),
                                             healthy[-1]], (6, [MISSING])),
        case('missing scrape', healthy[:2] + healthy[3:], (6, [MISSING])),
        case('missing scanner', healthy[:-1], (6, [MISSING])),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        (path / 'rules.yml').write_text(yaml.safe_dump(SPEC))
        (path / 'test.yml').write_text(yaml.safe_dump(dict(rule_files=['rules.yml'], evaluation_interval='30s', tests=tests)))
        subprocess.run([os.environ.get('PROMTOOL_BIN', 'promtool'), 'test', 'rules', 'test.yml'], cwd=path, check=True)


if __name__ == '__main__':
    main()
