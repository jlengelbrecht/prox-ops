// Offline check with RENOVATE_ROOT pointing to an installed Renovate package.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';

const root = process.env.RENOVATE_ROOT;
assert.ok(root && path.isAbsolute(root), 'Set RENOVATE_ROOT to the absolute package directory');
const load = module => import(path.join(root, 'dist', module));
const json5 = createRequire(path.join(root, 'package.json'))('json5');
const { extractPackageFile } = await load('modules/manager/helm-values/extract.js');
const { applyPackageRules } = await load('util/package-rules/index.js');
const { get } = await load('modules/versioning/index.js');
const { matchRegexOrGlob } = await load('util/string-match.js');
const packageRules = ['renovate/autoMerge', 'renovate/groups', 'renovate'].flatMap(file =>
  json5.parse(fs.readFileSync(`.github/${file}.json5`, 'utf8')).packageRules);

async function rules(app, current, updateType = 'patch') {
  const namespace = ['qbittorrent', 'sabnzbd'].includes(app) ? 'downloads' : 'media';
  const packageFile = `kubernetes/apps/${namespace}/${app}/app/helmrelease.yaml`;
  const extracted = extractPackageFile(fs.readFileSync(packageFile, 'utf8'), packageFile, {registryAliases: {}});
  const dep = extracted.deps.find(d => d.depName === `lscr.io/linuxserver/${app}`);
  assert.ok(dep && !dep.skipReason, app);
  const value = current ?? dep.currentValue;
  const config = await applyPackageRules({
    ...dep, packageFile, packageRules, manager: 'helm-values', updateType,
    packageName: dep.depName, currentValue: value, currentVersion: value,
  }, 'media-regression');
  const api = get(config.versioning);
  assert.ok(api.isVersion(value), `${app} unrecognized tag ${value}`);
  return {config, api};
}

for (const app of ['plex', 'radarr', 'prowlarr', 'sonarr', 'sabnzbd', 'qbittorrent', 'tautulli']) {
  await rules(app);
}
for (const [app, from, to] of [
  ['tautulli', 'v2.19.2-ls257', 'v2.19.2-ls258'],
  ['sabnzbd', '5.2.0-ls287', '5.2.0-ls289'],
  ['qbittorrent', '5.1.4-r1-ls431', '5.3.2_v2.1.3-ls497'],
  ['qbittorrent', '5.3.2_v2.1.3-ls496', '5.3.2_v2.1.3-ls497'],
  ['sonarr', '4.0.20.3014-ls329', '4.0.20.3014-ls11'],
  ['sonarr', '4.0.20.3014-ls11', '4.0.20.3014-ls12'],
  ['plex', '1.43.6.11212-fa660d0cd-ls339', '1.43.6.11212-fa660d0cd-ls340'],
]) {
  const {api, config} = await rules(app, from, app === 'qbittorrent' && from.includes('-r1-') ? 'minor' : 'patch');
  assert.ok(api.isCompatible(to, from) && api.isGreaterThan(to, from), `${app} ${from} -> ${to}`);
  for (const invalid of ['latest', 'develop-' + to, 'nightly-' + to, 'libtorrentv1-' + to,
    '5.3.2_v1.2.20-ls152', 'unstable-5.2.1RC2-ls390']) {
    assert.equal(api.isVersion(invalid), false, `${app} accepted ${invalid}`);
  }
  if (['4.0.20.3014-ls329', '5.1.4-r1-ls431'].includes(from)) {
    assert.equal(config.dependencyDashboardApproval, true);
    assert.equal(config.automerge, false);
  } else {
    assert.equal(config.automerge, true);
    assert.equal(config.minimumReleaseAge, '1 day');
  }
  if (app === 'sonarr') {
    for (const suffix of [325, 326, 327, 328, 329]) {
      assert.equal(matchRegexOrGlob(`4.0.20.3014-ls${suffix}`, config.allowedVersions), false);
    }
    assert.equal(matchRegexOrGlob(to, config.allowedVersions), true);
    assert.equal(matchRegexOrGlob('4.0.21.3015-ls329', config.allowedVersions), true);
  }
}
console.log('PASS media image extraction, build ordering, channel exclusions and migration approvals');
