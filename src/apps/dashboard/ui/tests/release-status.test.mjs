import test from 'node:test';
import assert from 'node:assert/strict';
import {releaseState} from '../src/release-status.js';

const content = {version: '3.7.6', fingerprint: 'a'.repeat(64)};
const current = {
    mode: 'docker',
    manager_release: {version: '3.7.7'},
    installed_release: content, serving_release: content,
    image: {version: '3.7.7', applied_version: '3.7.7', status: 'current'},
};

test('a newer manager can reuse identical dashboard content', () => {
    assert.equal(releaseState(current), 'matched');
    assert.equal(releaseState({...current, installed_release: {...content, version: '3.7.7'}}), 'matched');
    assert.equal(releaseState({...current, mode: 'apt', image: null}), 'matched');
});

test('an actual content change, unapplied image or failed update needs review', () => {
    assert.equal(releaseState({...current, serving_release: {...content, fingerprint: 'b'.repeat(64)}}), 'pending');
    assert.equal(releaseState({...current, image: {...current.image, applied_version: '3.7.6'}}), 'pending');
    for (const status of ['updating', 'partial', 'pending', 'failed']) {
        assert.equal(releaseState({...current, image: {status}}), 'pending');
    }
});

test('an unavailable broker, legacy marker or incomplete image record is inconclusive', () => {
    for (const data of [{}, {...current, installed_release: {version: '3.7.5'}}, {...current, image: null},
        {...current, image: {status: 'current'}}, {...current, image: {...current.image, status: null}}]) {
        assert.equal(releaseState(data), 'unknown');
    }
});
