import assert from 'node:assert/strict';
import test from 'node:test';
import { normalizeGuideSettings } from './guideSettings.js';

test('predicted latency mode survives configuration normalization only on its own guide', () => {
    for (const predictedLatencyMode of ['routing-only', 'slo-aware']) {
        assert.deepEqual(normalizeGuideSettings('predicted-latency-routing', '.', { predictedLatencyMode }), { predictedLatencyMode });
    }
    assert.throws(() => normalizeGuideSettings('optimized-baseline', '.', { predictedLatencyMode: 'slo-aware' }));
});

test('guide options validate values while source manifests determine variant support', () => {
    assert.throws(() => normalizeGuideSettings('optimized-baseline', '', { cacheCpuGiB: 20 }));
    assert.deepEqual(normalizeGuideSettings('pd-disaggregation', 'custom/deep', { rdmaNicCount: 2 }), { rdmaNicCount: 2 });
    assert.deepEqual(normalizeGuideSettings('wide-ep', 'base', { rdmaNicCount: '2' }), { rdmaNicCount: 2 });
    assert.deepEqual(normalizeGuideSettings('wide-ep', 'base', { rdmaNicCount: '' }), {});
    assert.deepEqual(normalizeGuideSettings('wide-ep', 'base', { rdmaNicMtu: '9000' }), { rdmaNicMtu: 9000 });
    assert.throws(() => normalizeGuideSettings('pd-disaggregation', 'base', { rdmaNicMtu: 1500 }), /Wide-EP/);
    for (const rdmaNicCount of [0, -1, 1.5, true, 'abc', Number.MAX_SAFE_INTEGER + 1]) {
        assert.throws(() => normalizeGuideSettings('wide-ep', 'base', { rdmaNicCount }), /positive integer/);
        assert.throws(() => normalizeGuideSettings('wide-ep', 'base', { rdmaNicMtu: rdmaNicCount }), /positive integer/);
    }
    assert.throws(() => normalizeGuideSettings('optimized-baseline', '', { rdmaNicCount: 1 }), /RDMA/);
    assert.deepEqual(normalizeGuideSettings('tiered-prefix-cache', 'custom-cache', { cacheCpuGiB: 20 }), { cacheCpuGiB: 20 });
    assert.throws(() => normalizeGuideSettings('pd-disaggregation', 'vllm-rdma', { rdmaNicCount: 1.5 }));
    assert.deepEqual(normalizeGuideSettings('tiered-prefix-cache', 'native/cpu/base', { cacheCpuGiB: '20', routerValues: 'router: {}' }), { cacheCpuGiB: 20, routerValues: 'router: {}' });
    assert.deepEqual(normalizeGuideSettings('optimized-baseline', '', { cacheCpuGiB: '', rdmaNicCount: '' }), {});
});
