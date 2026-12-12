export function normalizeGuideSettings(guide, _variant, settings = {}) {
    if (!settings || typeof settings !== 'object' || Array.isArray(settings)) throw new Error('Guide settings must be an object.');
    const supported = ['cacheCpuGiB', 'rdmaNicCount', 'routerValues', 'predictedLatencyMode'];
    if (Object.keys(settings).some(key => !supported.includes(key))) throw new Error('Unknown Guide setting.');
    const result = {};
    if (settings.predictedLatencyMode !== undefined) {
        if (guide !== 'predicted-latency-routing' || !['routing-only', 'slo-aware'].includes(settings.predictedLatencyMode)) throw new Error('Unsupported predicted latency routing mode for this Guide.');
        result.predictedLatencyMode = settings.predictedLatencyMode;
    }
    for (const field of ['cacheCpuGiB', 'rdmaNicCount']) {
        const raw = settings[field];
        if (raw == null || String(raw).trim() === '') continue;
        const value = Number(raw);
        if (!Number.isFinite(value) || value <= 0 || (field === 'rdmaNicCount' && !Number.isSafeInteger(value))) throw new Error(`${field} must be a positive ${field === 'rdmaNicCount' ? 'integer' : 'number'}.`);
        result[field] = value;
    }
    if (result.cacheCpuGiB != null && guide !== 'tiered-prefix-cache') throw new Error('CPU cache capacity requires a supported CPU offload variant.');
    if (result.rdmaNicCount != null && guide !== 'pd-disaggregation') throw new Error('NIC count requires the P/D RDMA variant.');
    if (settings.routerValues != null && typeof settings.routerValues !== 'string') throw new Error('Router values must be YAML text.');
    if (settings.routerValues?.trim()) result.routerValues = settings.routerValues.trim();
    return result;
}