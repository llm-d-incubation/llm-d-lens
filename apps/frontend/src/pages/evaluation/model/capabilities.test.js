import test from "node:test";
import assert from "node:assert/strict";

import { applyRecommendedWorkload, benchmarkWorkloadMode, configurationSummary, defaultGuideVariant, requiredBaselineTypes, wideEpSelection } from "./capabilities.js";

test('Wide-EP combinations keep their meaning in either order and explain incompatible sources', () => {
    const info = { splitRoles: false, blocked: { 'pd-disaggregation': 'Single pool' } };
    const ids = ['wide-ep', 'tiered-prefix-cache', 'precise-prefix-cache-routing'];
    const expected = { error: '', nativeCpuCacheEnabled: true, precisePrefixRouting: true };
    for (const first of ids) {
        assert.deepEqual(wideEpSelection([first, ...ids.filter(id => id !== first)], info), expected);
    }
    assert.equal(wideEpSelection(['wide-ep', 'pd-disaggregation'], info).error, 'Single pool');
    assert.equal(wideEpSelection(['pd-disaggregation', 'wide-ep'], { splitRoles: true, blocked: {} }).error, '');
    assert.match(wideEpSelection(['wide-ep', 'optimized-baseline'], info).error, /separate/);
    assert.ok(wideEpSelection(ids, null).error);
    const artifact = { deployable_configuration: { provider_ref: 'wide-ep', content: {
        guideComposition: { precisePrefixRouting: true, nativeCpuCacheGiB: 16 },
    } } };
    assert.equal(configurationSummary(artifact).guide, 'wide-ep + Precise prefix-cache routing + CPU KV cache (16 GiB/pod)');
});

test('one saved P/D configuration identifies both composed optimizations', () => {
    const artifact = { deployable_configuration: { provider_ref: 'pd-disaggregation', content: {
        guideComposition: { precisePrefixRouting: true, nativeCpuCacheGiB: 8 },
    } } };
    assert.equal(configurationSummary(artifact).guide, 'pd-disaggregation + Precise prefix-cache routing + CPU KV cache (8 GiB/replica)');
});

test('SLO recommendations carry budgets and switching guides clears them', () => {
    const headers = { 'x-llm-d-slo-tpot-ms': '73' };
    const slo = applyRecommendedWorkload({}, { evaluation: { recommended_workload: { kind: 'matrix', headers } } });
    assert.deepEqual(slo.headers, headers);
    assert.equal(applyRecommendedWorkload(slo, {}).headers, null);
});

test("saved aggregated Wide-EP summaries distinguish replicas from DP ranks", () => {
    const configuration = {
        provider_ref: "wide-ep",
        content: { decode: { replicaCount: 1, tensorParallelSize: 8 } },
        provenance: { data_parallel_size_by_role: { decode: 2 } },
    };
    assert.equal(configurationSummary({ deployable_configuration: configuration }).topology, "1 replica · TP8 · DP2");
    delete configuration.provenance;
    assert.equal(configurationSummary({ deployable_configuration: configuration }).topology, "1 replica · TP8");
});

test("guide defaults are read from capability metadata", () => {
    const provider = {
        variants: ["base", "cpu"],
        evaluation: {
            default_variant: "cpu",
            required_baselines: ["direct-vllm", "direct-vllm"],
            recommended_workload: { kind: "shared-prefix", shared_prefix: { num_groups: 4 } },
        },
    };
    assert.equal(defaultGuideVariant(provider), "cpu");
    assert.deepEqual(requiredBaselineTypes(provider), ["direct-vllm"]);
    assert.deepEqual(applyRecommendedWorkload({ matrix: [{ isl: 1, osl: 1 }] }, provider), {
        matrix: [], concurrency_stages: [], shared_prefix: { num_groups: 4 }, workload_yaml: null,
    });
});

test("unknown guides retain safe generic defaults", () => {
    assert.equal(defaultGuideVariant({ variants: ["base"] }), "base");
    assert.deepEqual(requiredBaselineTypes({}), []);
});

test("benchmark helpers tolerate an unset benchmark during configuration changes", () => {
    assert.equal(benchmarkWorkloadMode(null), "profile");
    assert.equal(benchmarkWorkloadMode({ shared_prefix: {} }), "shared-prefix");
    assert.equal(benchmarkWorkloadMode({ matrix: [{ isl: 1, osl: 1 }] }), "matrix");
    assert.equal(benchmarkWorkloadMode({ workload_yaml: "load: {}" }), "yaml");
    assert.deepEqual(applyRecommendedWorkload(null, null), {
        matrix: [], concurrency_stages: [], shared_prefix: null, workload_yaml: null,
    });
});

test('source runtime variants retain selection and use readable root labels', async () => {
    const { guideVariantOptions, selectedGuideVariant } = await import('./capabilities.js');
    const options = guideVariantOptions([
        { id: 'vllm', variants: ['.'] },
        { id: 'vllm-rdma', variants: ['.'] },
        { id: 'vllm-special', variants: ['new/deep'] },
    ], 'vllm');
    assert.deepEqual(options.map(option => option.value), ['.', 'vllm-rdma', 'vllm-special/new/deep']);
    assert.equal(options[0].label, 'Default (vllm)');
    assert.equal(selectedGuideVariant(options, 'vllm-rdma'), 'vllm-rdma');
    assert.equal(selectedGuideVariant(options, 'vllm-special/new/deep'), 'vllm-special/new/deep');
    assert.equal(selectedGuideVariant([{value: 'custom/path'}], 'removed'), 'custom/path');
});


test('RDMA preference uses discovered variants and keeps explicit or unsupported selections', async () => {
    const { selectedGuideVariant } = await import('./capabilities.js');
    const options = [{ value: '.' }, { value: 'vllm-rdma' }];
    assert.equal(selectedGuideVariant(options, '.', { preferRdma: true }), 'vllm-rdma');
    assert.equal(selectedGuideVariant(options, '.', { preferRdma: false }), '.');
    assert.equal(selectedGuideVariant(options, 'vllm-rdma'), 'vllm-rdma');
    assert.equal(selectedGuideVariant([{ value: 'base' }], '', { preferRdma: true }), 'base');
});
