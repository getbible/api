import {operationFields, operationId, supportsDomain} from './management.js';

export const durations = {'Live': 900, '24 hours': 86400, '7 days': 604800, '30 days': 2592000, '6 months': 15552000};
export const sections = {
    Observe: ['Overview', 'API details', 'Traffic', 'MCP traffic', 'Audience', 'Translations'],
    Operate: ['Manage', 'Resources', 'Storage', 'Events'],
    Account: ['Sessions', 'Audit'],
};
export const pages = Object.values(sections).flat();
export const reportPages = ['Overview', 'API details', 'Traffic', 'MCP traffic', 'Audience'];

export function initialView() {
    return {page: 'Overview', target: null, filters: {}, errors: false, section: '',
        preset: '24 hours', now: Math.floor(Date.now() / 1000), custom: {start: '', end: ''}};
}

// Save only the navigation context. No modal, job arguments, session secrets or
// request details belong to navigation state. Never encode identifiers in a URL.
export function restoredView(entry, session) {
    const view = entry?.getBible;
    if (!session || entry?.session !== session || !view || !pages.includes(view.page) ||
        !Object.hasOwn(durations, view.preset) && view.preset !== 'Custom') return null;
    return view;
}

export function period({preset, now, custom}) {
    if (preset !== 'Custom') return {start: now - durations[preset], end: now};
    const seconds = input => Math.floor(new Date(input).getTime() / 1000);
    return {start: seconds(custom.start), end: seconds(custom.end)};
}

export function targetFor(domain, label = '') {
    if (!domain) return null;
    if (domain.type === 'mcp') label = '';
    else if (!label && domain.endpoints.length === 1) label = domain.endpoints[0].label;
    return {domain: domain.domain, type: domain.type, kind: domain.kind || domain.type, label};
}

export function targetName(target) {
    if (!target) return 'All APIs';
    if (target.type === 'mcp' || target.label === 'root') return target.domain + '/';
    return target.domain + (target.label ? '/' + target.label + '/' : '');
}

export function resolveTarget(domains, target) {
    const domain = domains.find(item => item.domain === target?.domain && item.type === target.type &&
        (item.kind || item.type) === target.kind);
    const endpoint = domain?.endpoints.find(item => item.label === target.label);
    const available = !!domain && (!target.label || !!endpoint);
    return {domain, endpoint, available, exact: available && (!!endpoint || domain.type === 'mcp'),
        enabled: available && domain.enabled !== false && endpoint?.enabled !== false};
}

// A request version is evidence, not permission to infer a different endpoint.
// An unversioned root has a real management label; MCP has no endpoint argument.
export function requestTarget(domains, row) {
    const domain = domains.find(item => item.domain === row.endpoint);
    if (!domain || (row.endpoint_kind && row.endpoint_kind !== (domain.kind || domain.type))) return null;
    if (domain.type === 'mcp') return targetFor(domain);
    const endpoint = domain.endpoints.find(item => item.label === row.version || item.label === 'root');
    return endpoint ? targetFor(domain, endpoint.label) : null;
}

export function targetFilters(target) {
    if (!target) return {};
    const filters = {endpoint: target.domain};
    if (target.label && target.label !== 'root') filters.version = target.label;
    if (target.type === 'mcp') filters.endpoint_kind = 'mcp';
    return filters;
}

export function selectTarget(view, target, page = view.page) {
    // Remove derived ranking and service filters. Keep common constraints when
    // moving between versions of the same service, including an error search.
    const filters = {};
    for (const name of ['ip', 'status', 'auth', 'referrer', 'referrer_contains', 'user_agent', 'user_agent_contains']) {
        if (view.filters[name]) filters[name] = view.filters[name];
    }
    if (page === 'MCP traffic' && target?.type !== 'mcp') page = 'Overview';
    if (page === 'Translations' && target && target.type !== 'runtime') page = 'API details';
    return {target, page, filters, section: '', errors: page === 'Traffic' && view.errors};
}

export function requestFilters({filters, target, errors}) {
    const result = {...filters, ...targetFilters(target)};
    if (errors) {
        delete result.successful;
        delete result.usage;
        result.errors_only = 'true';
        result.origin_only = 'true';
    }
    return result;
}

export function upgradeId(target) {
    if (target.type === 'runtime') return target.label ? 'runtime/' + target.domain + '/' + target.label : null;
    return target.type + '/' + target.domain;
}

// Positive list of commands whose CLI implementations honor an exact endpoint.
// Domain-wide logs and deploy actions stay in the separate server menu.
const scopedIds = {
    static: ['endpoint.sync', 'endpoint.change_source', 'endpoint.deploy_key', 'endpoint.repo_access'],
    runtime: ['runtime.cache', 'runtime.set', 'runtime.update', 'runtime.rollback'],
    mcp: ['mcp.status', 'mcp.configure', 'mcp.update', 'mcp.rollback'],
};
export function targetOperations(catalogue, domain, endpoint) {
    if (!domain || (!endpoint && domain.type !== 'mcp')) return [];
    const ids = ['logs.view', ...(scopedIds[domain.type] || [])];
    return ids.flatMap(id => {
        const spec = catalogue.find(item => operationId(item) === id);
        if (!spec || !supportsDomain(spec, domain)) return [];
        const fields = operationFields(spec);
        if (!fields.some(field => field.name === 'domain') ||
            (endpoint && !fields.some(field => field.name === 'endpoint'))) return [];
        if (id !== 'logs.view') return [spec];
        if (!fields.some(field => field.name === 'kind' && field.choices?.includes('journal'))) return [];
        return [{...spec, title: 'View service journal', fields: fields.map(field =>
            field.name === 'kind' ? {...field, default: 'journal', choices: ['journal']} : field)}];
    });
}

export function exactArguments(target, operation, args) {
    if (!target || ![...(scopedIds[target.type] || []), 'logs.view'].includes(operation)) return false;
    if (operation === 'logs.view' && args.kind !== 'journal') return false;
    if (args.domain !== target.domain) return false;
    if (target.type === 'mcp') return !target.label && !Object.hasOwn(args, 'endpoint');
    return Boolean(target.label && args.endpoint === target.label);
}
