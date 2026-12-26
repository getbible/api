import React, {useEffect, useState} from 'react';
import {api, date} from './api.js';
import {Badge, Busy, Empty, Panel} from './components.jsx';
import {durations, sections, targetFor, targetName, upgradeId} from './scope.js';

const icons = {
    Overview: 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
    'API details': 'M4 3h16v7H4z M4 14h16v7H4z M7 6.5h2 M7 17.5h2',
    Traffic: 'M2 13h5l3-9 4 16 3-10 2 3h3',
    'MCP traffic': 'M8 12h8 M12 8V4 M4 8h16v11H4z M8 15h.1 M16 15h.1 M1 11v5 M23 11v5',
    Audience: 'M16 21v-2a5 5 0 00-5-5H8a5 5 0 00-5 5v2 M13 7a4 4 0 11-8 0 4 4 0 018 0 M17 4a4 4 0 010 7 M21 21v-2a5 5 0 00-3-4.5',
    Translations: 'M12 6Q8 3 2 4v15q6-1 10 2 4-3 10-2V4q-6-1-10 2v15',
    Manage: 'M3 6h4m4 0h10M3 12h10m4 0h4M3 18h4m4 0h10 M7 4h4v4H7z M13 10h4v4h-4z M7 16h4v4H7z',
    Resources: 'M5 5h14v14H5z M9 9h6v6H9z M9 2v3m6-3v3m4 4h3m-3 6h3M9 19v3m6-3v3M2 9h3m-3 6h3',
    Storage: 'M4 6a8 3 0 1016 0 8 3 0 10-16 0 M4 6v12c0 4 16 4 16 0V6 M4 12c0 4 16 4 16 0',
    Events: 'M5 17h14l-2-3V9a5 5 0 00-10 0v5z M10 20q2 2 4 0 M12 2v2',
    Sessions: 'M3 4h18v13H3z M9 21h6m-3-4v4',
    Audit: 'M3 4v5h5 M3 9a9 9 0 119 12 9 9 0 01-8-5 M12 7v5l4 2',
};

export function Navigation({page, visit, mobile = false}) {
    function button(item) {
        return <button key={item} type="button" className={page === item ? 'active' : ''}
            aria-current={page === item ? 'page' : undefined} onClick={() => visit(item)}>
            <svg width="18" height="18" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor"
                strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round"><path d={icons[item]}/></svg>
            {item}
        </button>;
    }
    if (mobile) return <nav className="quick-nav" aria-label="Quick navigation">{['Overview', 'API details', 'Traffic', 'Manage'].map(button)}</nav>;
    return <nav aria-label="Main navigation">{Object.entries(sections).map(([label, items]) =>
        <React.Fragment key={label}><span className="workspace-label">{label}</span>{items.map(button)}</React.Fragment>)}</nav>;
}

export function Toolbar({view, domains, selection, onTarget, change, loading}) {
    const {domain, endpoint} = selection;
    const {target, preset, custom} = view;
    return <div className="api-toolbar">
        <label>API domain
            <select className="form-select" aria-label="API domain" value={target?.domain || ''}
                onChange={e => onTarget(targetFor(domains.find(item => item.domain === e.target.value)))}>
                <option value="">All APIs</option>
                {target && !domain && <option value={target.domain} disabled>{target.domain} · {loading ? 'checking' : 'unavailable'}</option>}
                {domains.map(item => <option key={item.domain} value={item.domain}>{item.domain}{item.enabled === false ? ' · disabled' : !item.live ? ' · staged' : ''}</option>)}
            </select>
        </label>
        <label>Endpoint
            <select className="form-select" aria-label="API endpoint" disabled={!domain || domain.type === 'mcp' || !domain.endpoints.length}
                value={target?.label || ''} onChange={e => onTarget(targetFor(domain, e.target.value))}>
                {domain?.type === 'mcp' ? <option value="">MCP · /</option> : <>
                    {(!target?.label || domain?.endpoints.length !== 1) && <option value="">All endpoints</option>}
                    {target?.label && !endpoint && <option value={target.label} disabled>{target.label} · unavailable</option>}
                    {domain?.endpoints.map(item => <option key={item.label} value={item.label}>
                        {item.label === 'root' ? 'Root · /' : item.label}{item.enabled === false ? ' · disabled' : ''}
                    </option>)}
                </>}
            </select>
        </label>
        <label>Time range
            <select className="form-select" aria-label="Time range" value={preset}
                onChange={e => change({preset: e.target.value, now: Math.floor(Date.now() / 1000)})}>
                {[...Object.keys(durations), 'Custom'].map(value => <option key={value}>{value}</option>)}
            </select>
        </label>
        {preset === 'Custom' && <div className="custom-range">
            {['start', 'end'].map(key => <label key={key}>{key === 'start' ? 'From' : 'Until'}
                <input className="form-control" type="datetime-local" step="1" value={custom[key]}
                    onChange={e => change({custom: {...custom, [key]: e.target.value}}, true)}/>
            </label>)}
            <small>Browser local time</small>
        </div>}
    </div>;
}

function publication(domain, endpoint) {
    if (domain.enabled === false || endpoint?.enabled === false) return <Badge>Disabled</Badge>;
    return domain.live ? <Badge tone="success">Live</Badge> : <Badge tone="info">Staged</Badge>;
}

export function Inventory({domains, onTarget, loading}) {
    const rows = domains.flatMap(domain => (domain.endpoints.length ? domain.endpoints : [null]).map(endpoint => {
        const target = targetFor(domain, endpoint?.label);
        return <button className="api-row" key={targetName(target)} onClick={() => onTarget(target)}>
            <strong>{targetName(target)}</strong>
            <span>{target.kind === 'mcp' ? 'MCP' : target.kind}</span>
            {publication(domain, endpoint)}
            <span>{endpoint?.last_sync ? 'Synced ' + date(endpoint.last_sync) :
                domain.live ? 'Go-live check ' + (domain.go_live_verification || 'unknown') : 'Awaiting publication'}</span>
        </button>;
    }));
    return <Panel title="Configured APIs" detail="All registered services, including those with no recorded traffic"
        actions={<Badge tone="info">{rows.length} listed</Badge>}>
        {loading ? <Busy/> : rows.length ? rows : <Empty>No configured APIs are available.</Empty>}
    </Panel>;
}

export function Serving({selection, target, refresh, review, visit}) {
    const [state, setState] = useState({});
    const {domain, endpoint, exact} = selection;
    const id = exact ? upgradeId(target) : null;
    useEffect(() => {
        if (!id) return;
        const controller = new AbortController();
        setState({loading: true});
        api('upgrades', {signal: controller.signal}).then(plan => {
            if (!controller.signal.aborted) setState({row: plan.targets?.find(item => item.id === id), version: plan.version});
        }).catch(error => {if (!controller.signal.aborted) setState({error});});
        return () => controller.abort();
    }, [id, refresh]);
    const {row, loading, error} = state;
    const facts = [
        ['Publication', publication(domain, endpoint)],
        ['Access', domain.settings?.ACCESS_MODE || 'Unknown'],
        ['Go-live check', domain.go_live_verification || 'Not recorded'],
    ];
    if (target.type === 'static') facts.push(['Last successful sync', date(endpoint.last_sync)], ['Source branch', endpoint.branch || 'Unknown'],
        ['Source folder', endpoint.endpoint_settings?.SOURCE_PATH || 'Unknown']);
    if (target.type === 'runtime') facts.push(['API version', endpoint.endpoint_settings?.APP_VERSION || target.label],
        ['Configured workers', endpoint.endpoint_settings?.WORKERS || 'Automatic']);
    return <div className="resource-grid">
        <Panel title="API details" detail={targetName(target)} actions={<Badge tone="info">{target.kind.toUpperCase()}</Badge>}>
            <div className="fact-list">{facts.map(([label, value]) => <div key={label}><span>{label}</span><strong>{value}</strong></div>)}</div>
            {endpoint?.last_error && <p className="panel-note text-warning-emphasis">{endpoint.last_error}</p>}
        </Panel>
        <Panel title="Serving state" detail={target.type === 'static' ? 'Software checks cover this static domain' : 'Local service checks from the upgrade plan'}
            actions={<button className="btn btn-sm btn-outline-secondary" onClick={review}>Review upgrade plan</button>}>
            {loading ? <Busy>Checking local services…</Busy> : row ? <>
                <div className="fact-list">
                    <div><span>Readiness</span><Badge tone={row.serving === 'ready' ? 'success' : 'warning'}>{row.serving || 'Unknown'}</Badge></div>
                    <div><span>Target release {state.version}</span><strong>{row.status}</strong></div>
                    <div><span>Last successful apply</span><strong>{date(row.last_success)}</strong></div>
                    <div><span>Last attempt</span><strong>{row.outcome} · {date(row.last_attempt)}</strong></div>
                </div>
                <p className="panel-note">{row.last_error || row.reason}</p>
            </> : <Empty>{error?.message || 'No readiness observation for this target.'}</Empty>}
            <div className="scope-links">
                <button className="btn btn-sm btn-outline-secondary" onClick={() => visit('Events')}>Domain events</button>
                {target.type === 'runtime' && <button className="btn btn-sm btn-outline-secondary" onClick={() => visit('Translations')}>Translation memory</button>}
                {target.type === 'mcp' && <button className="btn btn-sm btn-outline-secondary" onClick={() => visit('MCP traffic')}>Protocol outcomes</button>}
            </div>
        </Panel>
    </div>;
}
