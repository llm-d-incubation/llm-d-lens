import test from 'node:test';
import assert from 'node:assert/strict';
import { applyBenchmarkPreset, applyScenarioArchetype, benchmarkIssues, benchmarkSummary, benchmarkScenario, configurationContextLimit, fitRecommendedLengths, sliceSweepIssues } from './benchmarkSettings.js';

test('Slice sweeps require request-rate stages and a latency SLO', () => {
 const sweep = [{ deployable_configuration: { provenance: { slice_sweep: { group: 'g', slices: 2 } } } }];
 const rates = { shared_prefix: { stages: [{ rate: 1, duration: 30 }, { rate: 4, duration: 30 }] } };
 assert.deepEqual(sliceSweepIssues([{ deployable_configuration: {} }], {}, {}), []);
 assert.equal(sliceSweepIssues(sweep, { matrix: [{ isl: 1, osl: 1 }] }, { ttft_ms: 500 }).length, 1);
 assert.match(sliceSweepIssues(sweep, rates, {})[0], /TTFT or TPOT/);
 assert.deepEqual(sliceSweepIssues(sweep, rates, { tpot_ms: 50 }), []);
});

test('preset values remain editable and execution options survive preset changes', () => {
 const benchmark = applyBenchmarkPreset('throughput', {parallelism:2, wait_timeout_seconds:321});
 benchmark.matrix[0].isl = 2048;
 benchmark.concurrency_stages[0].num_requests = 123;
 const scenario = benchmarkScenario(benchmark, {success_rate_min_percent:98,ttft_ms:500,ttft_percentile:'p95'});
 assert.equal(scenario.benchmark.matrix[0].isl,2048);
 assert.equal(scenario.benchmark.concurrency_stages[0].num_requests,123);
 assert.equal(scenario.benchmark.wait_timeout_seconds,321);
 assert.equal(scenario.sla_targets.ttft_ms,500);
 assert.equal(scenario.benchmark.parallelism,2);
});
test('long input preset changes geometry while keeping load identical', () => {
 const b = applyBenchmarkPreset('long', {});
 assert.equal(b.matrix.length,3);
 assert.equal(b.concurrency_stages.length,1);
 assert.equal(benchmarkSummary(b,2).measurements,6);
});
test('invalid stages, context overflow and invalid SLO block continuation', () => {
 const b = applyBenchmarkPreset('quick', {});
 assert.deepEqual(benchmarkIssues(b,{},1024),[]);
 b.matrix[0].isl=1024;
 assert.match(benchmarkIssues(b,{},1024).join(' '),/context/i);
 b.concurrency_stages=[];
 assert.match(benchmarkIssues(b,{ttft_ms:-1},0).join(' '),/stage/i);
 assert.match(benchmarkIssues(b,{ttft_ms:-1},0).join(' '),/TTFT/);
});
test('rate duration summary counts every target, without counting dataset size as sent requests', () => {
 const b = {workload:'sanity_random.yaml',harness:'inference-perf',parallelism:1,wait_timeout_seconds:7200,shared_prefix:{num_groups:2,num_prompts_per_group:4,system_prompt_len:128,question_len:32,output_len:32,stages:[{rate:1,duration:30},{rate:2,duration:60}]}};
 assert.deepEqual(benchmarkIssues(b,{},1024),[]);
 assert.equal(benchmarkSummary(b,2).durationSeconds,180);
 assert.equal(benchmarkSummary({...b,parallelism:2},2).requests,600);
});

test('automatic timeout is the default while explicit invalid timeouts are rejected', () => {
 const benchmark = applyBenchmarkPreset('quick');
 assert.equal(benchmark.wait_timeout_seconds, null);
 assert.deepEqual(benchmarkIssues(benchmark), []);
 assert.ok(benchmarkIssues({...benchmark, wait_timeout_seconds:0}).some(issue=>issue.includes('Timeout')));
});

test('validates serialized fields even when their editor mode is inactive', () => {
 const b=applyBenchmarkPreset('quick',{}); b.workload='invalid/path.yaml';
 assert.match(benchmarkIssues(b,{}).join(' '),/filename/);
 b.matrix=[]; b.workload='valid.yaml'; b.warmup_requests=-1;
 assert.match(benchmarkIssues(b,{}).join(' '),/Warm-up/);
});

test('prefill overrides do not override the decode context limit', () => {
 assert.equal(configurationContextLimit([{deployable_configuration:{content:{decode:{maxModelLen:4096},prefill:{maxModelLen:4096},customParameters:[{name:'max-model-len',target:'prefill',value:'8192'}]}}}]),4096);
});

test('Wide-EP resolves the two LeaderWorkerSet context limits and keeps explicit overrides', () => {
 const workload = (role, value) => `kind: LeaderWorkerSet
metadata:
  labels: {llm-d.ai/role: ${role}}
spec:
  leaderWorkerTemplate:
    workerTemplate:
      spec:
        containers:
          - name: vllm
            args: ['vllm serve model --max-model-len \${MAX_MODEL_LEN}']
            env: [{name: MAX_MODEL_LEN, value: "${value}"}]
`;
 const content = { prefill: {}, decode: {}, officialGuide: {
  renderedManifest: workload('prefill', 2048) + '---\n' + workload('decode', 512),
 } };
 const artifacts = [{ deployable_configuration: { provider_ref: 'wide-ep', content } }];
 assert.equal(configurationContextLimit(artifacts), 512);
 content.customParameters = [{ name: 'max-model-len', target: 'decode', value: '4096' }];
 assert.equal(configurationContextLimit(artifacts), 2048);
 content.officialGuide.renderedManifest = 'leaderWorkerTemplate: [--max-model-len';
 assert.equal(configurationContextLimit(artifacts), 4096);
});

test('a short context changes only the initial length recommendation and still rejects oversized edits', () => {
 const guide = { ...applyBenchmarkPreset('throughput'), matrix: [{ isl: 1024, osl: 256 }] };
 const recommended = fitRecommendedLengths(guide, 512);
 assert.deepEqual(recommended.matrix, applyBenchmarkPreset('quick').matrix);
 assert.deepEqual(recommended.concurrency_stages, guide.concurrency_stages);
 assert.deepEqual(benchmarkIssues(recommended, {}, 512), []);
 assert.match(benchmarkIssues(guide, {}, 512).join(' '), /512 tokens/);
 for (const limit of [0, 64, 1280]) assert.equal(fitRecommendedLengths(guide, limit), guide);
 const sweep = applyBenchmarkPreset('long');
 assert.equal(fitRecommendedLengths(sweep, 512), sweep);
});


test('load generator memory survives preset changes and is validated', () => {
 const initial = applyBenchmarkPreset('quick');
 assert.equal(initial.harness_memory_gib, 8);
 const changed = applyBenchmarkPreset('long', {...initial, harness_memory_gib:64});
 assert.equal(benchmarkScenario(changed, {}).benchmark.harness_memory_gib, 64);
 assert.deepEqual(benchmarkIssues(changed), []);
 for (const value of [0, 513, 1.5, '']) {
  assert.ok(benchmarkIssues({...changed, harness_memory_gib:value}).some(issue => issue.includes('Load generator memory')));
 }
});

test('ShareGPT counts concurrent requests, checks chat context and preserves duration mode', () => {
 const dataset = { kind: 'sharegpt', concurrency: 4, duration_seconds: 60, max_input_tokens: 256, max_output_tokens: 128 };
 const bench = { ...applyBenchmarkPreset('quick'), harness: 'inference-perf', matrix: [], dataset_source: dataset };
 assert.equal(benchmarkSummary(bench, 1).requests, 32);
 assert.equal(benchmarkSummary(bench, 1).durationSeconds, null);
 assert.deepEqual(benchmarkIssues(bench, {}, 384), []);
 assert.ok(benchmarkIssues(bench, {}, 383).some(issue => issue.includes('context limit')));
 dataset.num_requests = 11;
 assert.equal(benchmarkSummary(bench, 2).requests, 22);
 dataset.concurrency = null;
 assert.equal(benchmarkSummary(bench, 1).durationSeconds, 60);
 assert.equal(benchmarkSummary(bench, 1).requests, null);
});

test('scenario archetypes prefill distributions and SLOs while validating auto-tune and real datasets', () => {
 const coding = applyScenarioArchetype('coding', { harness_memory_gib: 16 }, {});
 assert.equal(coding.workloadMode, 'matrix');
 assert.equal(coding.benchmark.api_type, 'chat');
 assert.equal(coding.benchmark.ignore_eos, false);
 assert.equal(coding.benchmark.matrix[0].isl, 4096);
 assert.equal(coding.benchmark.matrix[0].isl_stdev, 1024);
 assert.equal(coding.slaTargets.ttft_ms, 1000);
 assert.deepEqual(benchmarkIssues(coding.benchmark, coding.slaTargets, 16384), []);

 const autoTuned = { ...coding.benchmark, concurrency_stages: [], auto_tune: { enabled: true, axis: 'concurrency', lower_bound: 4, upper_bound: 256, max_points: 12, max_total_seconds: 1800 } };
 assert.deepEqual(benchmarkIssues(autoTuned, coding.slaTargets, 16384), []);
 assert.equal(benchmarkSummary(autoTuned, 2).autoTune, true);
 assert.equal(benchmarkSummary(autoTuned, 2).measurements, 24);

 const traceBench = { ...coding.benchmark, matrix: [], dataset_source: { kind: 'registered_trace', dataset_name: 'bailian-coder', duration_seconds: 60 } };
 assert.ok(benchmarkIssues({ ...traceBench, harness: 'inference-perf' }, {}).some(i => i.includes('AIPerf')));
 assert.deepEqual(benchmarkIssues({ ...traceBench, harness: 'aiperf' }, {}), []);
});
