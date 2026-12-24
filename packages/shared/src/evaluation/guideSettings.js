export function normalizeGuideSettings(guide, _variant, settings = {}) {
    if (!settings || typeof settings !== 'object' || Array.isArray(settings)) throw new Error('Guide settings must be an object.');
    const supported = ['cacheCpuGiB', 'rdmaNicCount', 'rdmaNicMtu', 'routerValues', 'predictedLatencyMode'];
    if (Object.keys(settings).some(key => !supported.includes(key))) throw new Error('Unknown Guide setting.');
    const result = {};
    if (settings.predictedLatencyMode !== undefined) {
        if (guide !== 'predicted-latency-routing' || !['routing-only', 'slo-aware'].includes(settings.predictedLatencyMode)) throw new Error('Unsupported predicted latency routing mode for this Guide.');
        result.predictedLatencyMode = settings.predictedLatencyMode;
    }
    for (const field of ['cacheCpuGiB', 'rdmaNicCount', 'rdmaNicMtu']) {
        const raw = settings[field];
        if (raw == null || String(raw).trim() === '') continue;
        const integer = field !== 'cacheCpuGiB';
        if (integer && !['string', 'number'].includes(typeof raw)) throw new Error(`${field} must be a positive integer.`);
        const value = Number(raw);
        if (!Number.isFinite(value) || value <= 0 || (integer && !Number.isSafeInteger(value))) throw new Error(`${field} must be a positive ${integer ? 'integer' : 'number'}.`);
        result[field] = value;
    }
    if (result.cacheCpuGiB != null && guide !== 'tiered-prefix-cache') throw new Error('CPU cache capacity requires a supported CPU offload variant.');
    if (result.rdmaNicCount != null && !['pd-disaggregation', 'wide-ep'].includes(guide)) throw new Error('NIC count requires a P/D or Wide-EP source with RDMA NIC requests.');
    if (result.rdmaNicMtu != null && guide !== 'wide-ep') throw new Error('RDMA NIC MTU requires Wide-EP.');
    if (settings.routerValues != null && typeof settings.routerValues !== 'string') throw new Error('Router values must be YAML text.');
    if (settings.routerValues?.trim()) result.routerValues = settings.routerValues.trim();
    return result;
}
