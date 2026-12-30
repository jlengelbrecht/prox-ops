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
const { filterVersions } = await load('workers/repository/process/lookup/filter.js');
const { classifyRelease } = await load('workers/repository/process/lookup/update-type.js');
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
  const {config} = await rules(app);
  if (['sonarr', 'qbittorrent'].includes(app)) {
    assert.equal(config.automerge, true, app);
    assert.equal(config.dependencyDashboardApproval ?? false, false, app);
  }
}
for (const [app, from, rebuild, patch, minor, major] of [
  ['tautulli', 'v2.19.2-ls257', 'v2.19.2-ls258'],
  ['sabnzbd', '5.2.0-ls287', '5.2.0-ls289'],
  ['qbittorrent', '5.3.2_v2.1.3-ls497', '5.3.2_v2.1.3-ls498',
    '5.3.3_v2.1.4-ls501', '5.4.0_v2.1.4-ls510', '6.0.0_v2.1.4-ls550'],
  ['sonarr', '4.0.20.3014-ls11', '4.0.20.3014-ls12', '4.0.21.3100-ls1', '4.1.0.3200-ls1', '5.0.0.4000-ls1'],
  ['plex', '1.43.6.11212-fa660d0cd-ls339', '1.43.6.11212-fa660d0cd-ls340'],
]) {
  const {api, config} = await rules(app, from);
  assert.ok(api.isCompatible(rebuild, from) && api.isGreaterThan(rebuild, from), `${app} ${from} -> ${rebuild}`);
  for (const invalid of ['latest', 'develop-' + rebuild, 'nightly-' + rebuild, 'libtorrentv1-' + rebuild,
    '5.3.2_v1.2.20-ls152', 'unstable-5.2.1RC2-ls390']) {
    assert.equal(api.isVersion(invalid), false, `${app} accepted ${invalid}`);
  }
  assert.equal(config.automerge, true);
  assert.equal(config.minimumReleaseAge, '1 day');
  if (app === 'sonarr') {
    for (const suffix of [325, 326, 327, 328, 329]) {
      assert.equal(matchRegexOrGlob(`4.0.20.3014-ls${suffix}`, config.allowedVersions), false);
    }
    assert.equal(matchRegexOrGlob(rebuild, config.allowedVersions), true);
    assert.equal(matchRegexOrGlob('4.0.21.3015-ls329', config.allowedVersions), true);
  }
  if (!patch) continue;

  // Check the release filter and update policy for rebuilds and new app versions.
  const candidates = [from, rebuild, patch, minor, major];
  if (app === 'sonarr') candidates.push('4.0.20.3014-ls329');
  const releases = filterVersions(config, from, null, candidates.map(version => ({version})), api);
  assert.deepEqual(releases.map(r => r.version), [rebuild, patch, minor, major], app);
  for (const [target, kind] of [[rebuild, 'patch'], [patch, 'patch'], [minor, 'minor'], [major, 'major']]) {
    assert.equal(classifyRelease(api, from, target), kind, target);
    const {config: update} = await rules(app, from, kind);
    assert.equal(update.automerge, kind !== 'major', target);
    assert.equal(update.dependencyDashboardApproval ?? false, kind === 'major', target);
    if (kind !== 'major') {
      assert.equal(update.automergeType, 'pr', target);
      assert.equal(update.minimumReleaseAge, kind === 'patch' ? '1 day' : '3 days', target);
    }
  }
}
console.log('PASS media image extraction, stable build ordering, release filtering and update approvals');
