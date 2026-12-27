import test from 'node:test';
import assert from 'node:assert/strict';
import {operationDefaults, submittedArguments} from '../src/management.js';
import {durations, exactArguments, initialView, period, requestFilters, requestTarget, resolveTarget,
    restoredView, selectTarget, targetFilters, targetFor, targetName, targetOperations, upgradeId} from '../src/scope.js';

const runtime = {domain: 'query.example.test', type: 'runtime', kind: 'query',
    endpoints: [{label: 'v2'}, {label: 'v3'}]};
const root = {domain: 'files.example.test', type: 'static', endpoints: [{label: 'root'}]};
const mcp = {domain: 'mcp.example.test', type: 'mcp', endpoints: []};
const domains = [runtime, root, mcp];
const selected = targetFor(runtime, 'v3');

test('history restores a fixed interval, target and filters only within the originating session', () => {
    const getBible = {...initialView(), page: 'Manage', now: 1743000000, preset: '7 days', target: selected,
        filters: {ip: '192.0.2.10'}};
    const record = {getBible, session: 'first'};
    assert.equal(restoredView(record, null), null);
    assert.equal(restoredView(record, 'second'), null);
    assert.equal(restoredView(null, 'first'), null);
    assert.deepEqual(restoredView(record, 'first'), getBible);
    assert.deepEqual(period(getBible), {start: 1742395200, end: 1743000000});
    for (const [preset, seconds] of Object.entries(durations)) {
        const {start, end} = period({...getBible, preset});
        assert.equal(end - start, seconds);
    }
    assert.deepEqual(period({preset: 'Custom', custom: {start: '2025-01-01T00:00:00Z', end: '2025-01-01T00:30:00Z'}}),
        {start: 1735689600, end: 1735691400});
});

test('drill-down uses the same origin error population while dropping incompatible ranking constraints', () => {
    const view = {...initialView(), page: 'Traffic', target: selected, errors: true,
        filters: {ip: '192.0.2.10', successful: 'true', usage: 'references'}};
    assert.deepEqual(requestFilters(view), {ip: '192.0.2.10', endpoint: runtime.domain, version: 'v3',
        errors_only: 'true', origin_only: 'true'});
    assert.deepEqual(selectTarget(view, targetFor(mcp)), {target: targetFor(mcp), page: 'Traffic',
        filters: {ip: '192.0.2.10'}, section: '', errors: true});
    assert.deepEqual(targetFilters(targetFor(runtime)), {endpoint: runtime.domain});
    assert.deepEqual(targetFilters(null), {});
});

test('traffic versions identify exact registered endpoints, never a sibling or an unknown service', () => {
    const row = {endpoint: runtime.domain, endpoint_kind: 'query', version: 'v3'};
    assert.deepEqual(requestTarget(domains, row), selected);
    for (const patch of [{endpoint_kind: 'search'}, {version: 'v4'}, {version: ''}, {endpoint: 'old.example.test'}]) {
        assert.equal(requestTarget(domains, {...row, ...patch}), null);
    }
    assert.equal(targetName(selected), 'query.example.test/v3/');
    assert.equal(upgradeId(selected), 'runtime/query.example.test/v3');
    assert.equal(upgradeId(targetFor(runtime)), null);
    assert.equal(resolveTarget(domains, targetFor(runtime)).exact, false);
    assert.equal(resolveTarget(domains, targetFor(runtime, 'v4')).available, false);
    assert.equal(resolveTarget([{...runtime, enabled: false}], selected).enabled, false);
    assert.equal(resolveTarget([{...runtime, endpoints: [{label: 'v3', enabled: false}]}], selected).enabled, false);
});

test('static root and MCP match the domain without inventing a telemetry version', () => {
    for (const service of [root, mcp]) {
        const target = targetFor(service);
        assert.equal(targetName(target), service.domain + '/');
        assert.deepEqual(requestTarget(domains, {endpoint: service.domain, version: ''}), target);
        assert.equal(upgradeId(target), service.type + '/' + service.domain);
        assert.equal(resolveTarget(domains, target).exact, true);
        assert.equal(targetFilters(target).version, undefined);
    }
    assert.equal(targetFilters(targetFor(mcp)).endpoint_kind, 'mcp');
    assert.equal(exactArguments(targetFor(mcp), 'mcp.update', {domain: mcp.domain}), true);
    assert.equal(exactArguments(targetFor(mcp), 'mcp.update', {domain: mcp.domain, endpoint: 'root'}), false);
    assert.equal(exactArguments(targetFor(root), 'endpoint.sync', {domain: root.domain, endpoint: 'root'}), true);
    assert.equal(exactArguments(targetFor(root), 'endpoint.sync', {domain: root.domain}), false);
});

test('target operations require an exact broker contract and restrict logs to the service journal', () => {
    const fields = [{name: 'domain'}, {name: 'endpoint'}];
    const catalogue = [
        {id: 'runtime.update', fields}, {id: 'runtime.rollback', fields: [{name: 'domain'}]},
        {id: 'runtime.restart', fields}, {id: 'endpoint.sync', fields}, {id: 'domain.remove', fields},
        {id: 'logs.view', fields: [...fields, {name: 'kind', choices: ['access', 'journal']}]},
    ];
    const {domain, endpoint} = resolveTarget(domains, selected);
    assert.deepEqual(targetOperations(catalogue, domain), []);
    const operations = targetOperations(catalogue, domain, endpoint);
    assert.deepEqual(operations.map(spec => spec.id), ['logs.view', 'runtime.update']);
    for (const spec of operations) {
        const args = submittedArguments(spec, operationDefaults(spec, {domain, endpoint}));
        assert.equal(exactArguments(selected, spec.id, args), true);
        for (const patch of [{domain: root.domain}, {endpoint: 'v2'}, {endpoint: ''}]) {
            assert.equal(exactArguments(selected, spec.id, {...args, ...patch}), false);
        }
        assert.equal(exactArguments(selected, 'logs.view', {...args, kind: 'access'}), false);
        assert.equal(exactArguments(selected, 'domain.remove', args), false);
    }
});
