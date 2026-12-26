import React, {useEffect, useState} from 'react';
import {api} from './api.js';

const unknown = 'unavailable';
const modes = {docker: 'Docker image', apt: 'APT manager', git: 'Git manager'};

export default function ReleaseStatus({refresh, reporting, onManage, onError}) {
    const [data, setData] = useState(null);
    useEffect(() => {
        const controller = new AbortController();
        let timer;
        async function inspect() {
            try {
                const value = await api('dashboard/release', {signal: controller.signal});
                if (!controller.signal.aborted) setData(value);
            } catch (error) {
                if (controller.signal.aborted) return;
                if (error.status === 401) onError(error);
                setData({});
            }
            if (!controller.signal.aborted) timer = setTimeout(inspect, 15000);
        }
        inspect();
        return () => {controller.abort(); clearTimeout(timer);};
    }, [refresh, onError]);

    if (!data) return <small className="release-status">Checking getBible release…</small>;
    const {manager_release: manager, installed_release: installed, serving_release: serving, image, mode} = data;
    const mismatch = (manager && installed && manager.version !== installed.version) ||
        (installed && serving && (installed.version !== serving.version ||
            (installed.fingerprint && serving.fingerprint && installed.fingerprint !== serving.fingerprint)));
    const pending = mismatch || (image && (image.version !== image.applied_version || image.status !== 'current'));
    const management = data.management || unknown;
    return <details className="release-status">
        <summary>
            <strong>getBible dashboard {serving?.version || unknown}</strong>
            <span>{modes[mode] || 'Manager'} {manager?.version || unknown}</span>
            {image && <span>Last applied {image.applied_version || unknown} · {image.status || unknown}</span>}
            {pending && <strong className="text-warning-emphasis">Review pending changes</strong>}
            <span className={management !== 'available' ? 'text-warning-emphasis' : ''}>Management {management}</span>
        </summary>
        <div className="release-details">
            <span>Installed dashboard {installed?.version || unknown}</span>
            <span>Reporting {reporting}</span>
            <span>Public APIs · verify each live domain separately</span>
            {image && <span>Replace the image on the Docker host. Upgrade targets applies installed software only.</span>}
            {management === 'unavailable' ? <span>Check getbible-admin.service and its journal, then refresh. Check operation history before resubmitting.</span> :
                <>
                    <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => onManage('domains')}>Inspect domain checks</button>
                    <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => onManage('update')}>Check pending targets</button>
                </>}
        </div>
    </details>;
}
