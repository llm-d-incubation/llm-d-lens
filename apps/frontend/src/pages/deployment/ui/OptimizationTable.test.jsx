import assert from 'node:assert/strict';
import test from 'node:test';
import { renderToStaticMarkup } from 'react-dom/server';
import { OptimizationTable } from './OptimizationTable.jsx';
import { isPlanAutoscalingEnabled, optimizationRows } from '../model/deploymentPlan.js';
import { OPTIMIZATIONS } from '@repo/shared/inference/optimizations';

const choice = (capability_id, extra = {}) => ({ capability_id, label: capability_id, checked: true, auto: false, intended: true, reason: 'Planned.', ...extra });
const plan = {
    validation: { status: 'resources_checked' },
    requirements: { forbidden_features: ['chunked_prefill'] },
    optimization_choices: [
        choice('prefix_routing', { label: 'Prefix-aware routing' }),
        choice('prefix_cache'),
        choice('chunked_prefill', { label: 'Chunked prefill', checked: false, intended: false, reason: 'Turned off by you.' }),
        choice('external_kv_cache', { label: 'KV cache offload' }),
        choice('pd_disaggregation', { auto: true, intended: false, reason: 'AIC predicts aggregated serving is faster.' }),
    ],
    decisions: [
        { capability_id: 'prefix_routing', status: 'enabled', reason: 'Established by final manifest.' },
        { capability_id: 'prefix_cache', status: 'enabled', reason: 'Established.' },
        { capability_id: 'external_kv_cache', status: 'unknown', reason: 'No host-memory budget.' },
        { capability_id: 'flow-control', label: 'Admission / fair queuing', status: 'enabled', reason: 'Established.' },
        { capability_id: 'tracing', label: 'Distributed tracing', status: 'unknown', reason: 'Not configured.' },
    ],
};

test('rows separate enabled, turned off, Auto off and degraded optimizations', () => {
    const rows = Object.fromEntries(optimizationRows(plan, { replicas: 2, tensor_parallel_size: 1, prefix_routing: true }).map(row => [row.id, row]));
    assert.equal(rows.prefix_routing.state, 'Enabled');
    assert.deepEqual(rows.prefix_routing.parameters, [['Scorer', 'Prefix affinity + load']]);
    assert.equal(rows.chunked_prefill.state, 'Off');
    assert.equal(rows.pd_disaggregation.state, 'Auto: off');
    assert.equal(rows.pd_disaggregation.checked, false);
    assert.equal(rows.external_kv_cache.state, 'Degraded');
    assert.equal(rows.external_kv_cache.checked, false);
    assert.equal(rows.external_kv_cache.reason, 'No host-memory budget.');
    assert.equal(rows['flow-control'].selectable, false);
    assert.equal(rows.tracing, undefined);
});

test('P/D checkbox reflects whether the plan established the split topology', () => {
    const reason = 'Changes the prefill/decode topology.';
    const blockedPlan = {
        ...plan,
        optimization_choices: plan.optimization_choices.map(item => item.capability_id === 'pd_disaggregation'
            ? { ...item, auto: false, intended: true }
            : item),
        decisions: [...plan.decisions, { capability_id: 'pd_disaggregation', status: 'blocked', reason }],
    };
    const blocked = optimizationRows(blockedPlan, { prefill_replicas: 1, replicas: 1 }).find(row => row.id === 'pd_disaggregation');
    assert.equal(blocked.checked, false);
    assert.equal(blocked.state, 'Degraded');
    assert.equal(blocked.reason, reason);

    const appliedPlan = {
        ...blockedPlan,
        decisions: [...plan.decisions, { capability_id: 'pd_disaggregation', status: 'enabled', reason: 'Established by the plan.' }],
    };
    const applied = optimizationRows(appliedPlan, { prefill_replicas: 1, replicas: 1 }).find(row => row.id === 'pd_disaggregation');
    assert.equal(applied.checked, true);
    assert.equal(applied.state, 'Enabled');
});

test('unchecked plans report pending checks and Agentic reports unselected optimizations neutrally', () => {
    const pending = optimizationRows({ ...plan, validation: { status: 'planning_checked' } }, null);
    assert.equal(pending.find(row => row.id === 'external_kv_cache').state, 'Checks pending');
    const agenticPlan = { ...plan, decisions: [] };
    const agentic = optimizationRows(agenticPlan, null, 'agentic');
    for (const id of ['external_kv_cache', 'pd_disaggregation']) {
        const row = agentic.find(item => item.id === id);
        assert.equal(row.state, 'Not selected');
        assert.equal(row.checked, false);
    }
    const html = renderToStaticMarkup(<OptimizationTable plan={agenticPlan} mode="agentic" candidate={null} onOpen={() => {}} onToggle={async () => true} />);
    assert.match(html, /aria-label="Enable KV cache offload"/);
    assert.doesNotMatch(html, /aria-label="Disable KV cache offload"/);
});

test('legacy plans without choices fall back to forbidden features', () => {
    const rows = optimizationRows({ requirements: { forbidden_features: ['pd_disaggregation'] }, decisions: [] }, null);
    assert.equal(rows.length, 5);
    assert.equal(rows.find(row => row.id === 'pd_disaggregation').state, 'Off');
});

test('P/D CPU offload remains selectable while source validation is pending', () => {
    const candidate = { provider_ref: 'pd-disaggregation', prefill_replicas: 1, replicas: 1, native_cpu_cache_gib: 8 };
    const pending = { ...plan, validation: { status: 'planning_checked' } };
    const row = optimizationRows(pending, candidate).find(item => item.id === 'external_kv_cache');
    assert.equal(row.checked, true);
    assert.equal(row.state, 'Checks pending');
    assert.equal(row.toggleable, true);
    assert.notEqual(row.configurable, false);
    assert.deepEqual(row.parameters, [['CPU cache', '8 GiB per replica']]);
    const html = renderToStaticMarkup(<OptimizationTable plan={pending} candidate={candidate} onOpen={() => {}} onToggle={async () => true} />);
    assert.match(html, /aria-label="Disable KV cache offload"/);
    assert.match(html, /aria-label="Adjust KV cache offload"/);
    assert.doesNotMatch(html, /automatically disabled for P\/D deployments/);
    assert.equal(optimizationRows(plan, { replicas: 1, native_cpu_cache_gib: 8 }).find(item => item.id === 'external_kv_cache').toggleable, true);
});

test('the table lists every optimization with a checkbox and explains the ones not applied inline', () => {
    const html = renderToStaticMarkup(<OptimizationTable plan={plan} candidate={{ replicas: 1, tensor_parallel_size: 1 }} onOpen={() => {}} onToggle={async () => true} />);
    const table = html.slice(html.indexOf('<table'), html.indexOf('</table>'));
    assert.match(table, /aria-label="Disable Prefix-aware routing"[^>]*checked=""|checked=""[^>]*aria-label="Disable Prefix-aware routing"/);
    assert.match(table, /aria-label="Enable Chunked prefill"/);
    assert.match(table, /aria-label="Adjust Prefix-aware routing"/);
    assert.match(table, /Admission \/ fair queuing/);
    assert.match(table, /aria-label="Disable Admission \/ fair queuing"/);
    assert.match(html, /3 of 6 optimizations enabled/);
    assert.match(table, /KV cache offload[\s\S]*Not applied[\s\S]*No host-memory budget\./);
    const cacheCheckbox = table.match(/<input[^>]*aria-label="Enable KV cache offload"[^>]*>/)?.[0];
    assert.ok(cacheCheckbox);
    assert.doesNotMatch(cacheCheckbox, /checked=""/);
    assert.match(table, /Not needed[\s\S]*AIC predicts aggregated serving is faster\./);
    assert.doesNotMatch(table, />Status<|>Why<|Turn on/);
    assert.doesNotMatch(html, /is not used in this plan|role="dialog"/);
});

test('the compact corner list shows only optimization names and settings', () => {
    const html = renderToStaticMarkup(<OptimizationTable compact plan={plan} candidate={null} onOpen={() => {}} onToggle={async () => true} onExpand={() => {}} />);
    assert.match(html, /aria-label="Adjust Prefix-aware routing"/);
    assert.match(html, /aria-label="Adjust Chunked prefill"/);
    assert.match(html, /Show optimizations in the center/);
    assert.doesNotMatch(html, /<table|type="checkbox"|Parameters/);
});

test('enabled KV transport counts separately until Prefill / Decode separation is enabled', () => {
    const transport = { capability_id: 'kv-transport', label: 'KV transport', status: 'enabled' };
    const parent = 'pd_disaggregation';
    for (const [state, selection] of [
        ['Off', { requirements: { forbidden_features: [parent] } }],
        ['Auto: off', { optimization_choices: [choice(parent, { auto: true, intended: false })] }],
        ['Degraded', {}],
    ]) {
        const standalone = { validation: plan.validation, ...selection, decisions: [transport] };
        const rows = optimizationRows(standalone, null);
        assert.equal(rows.find(row => row.id === parent).state, state);
        assert.equal(rows.find(row => row.id === transport.capability_id)?.state, 'Enabled');
        assert.match(renderToStaticMarkup(<OptimizationTable compact plan={standalone} />), />1\/6</);
    }

    const grouped = { validation: plan.validation, decisions: [{ capability_id: parent, status: 'enabled' }, transport] };
    const rows = optimizationRows(grouped, null);
    assert.deepEqual(rows.find(row => row.id === parent).children.map(row => row.id), ['kv-transport']);
    assert.match(renderToStaticMarkup(<OptimizationTable compact plan={grouped} />), />1\/5</);
    assert.match(renderToStaticMarkup(<OptimizationTable plan={grouped} />), /1 of 5 optimizations enabled/);
});

test('recipe-controlled capabilities expose settings instead of enabled no-op checkboxes', () => {
    const recipes = OPTIMIZATIONS.filter(option => option.selection === 'recipe');
    assert.ok(recipes.length > 0);
    const recipePlan = { ...plan, decisions: recipes.map(option => ({ capability_id: option.id, label: option.label, status: 'enabled' })) };
    const rows = optimizationRows(recipePlan, null).filter(row => recipes.some(option => option.id === row.id));
    assert.ok(rows.every(row => row.toggleable === false));
    const html = renderToStaticMarkup(<OptimizationTable plan={recipePlan} onOpen={() => {}} onToggle={async () => true} />);
    const inputs = html.match(/<input[^>]*title="Controlled by source settings[^>]*>/g) || [];
    assert.equal(inputs.length, recipes.length);
    assert.ok(inputs.every(input => input.includes('disabled=""')));
});

test('automatic scaling is excluded from the optimizations table and tracked via plan state', () => {
    for (const autoscalingEnabled of [false, true]) {
        const scaledPlan = {
            ...plan,
            source_draft: { autoscalingEnabled },
            decisions: [
                ...plan.decisions,
                { capability_id: 'autoscaling', catalog_id: 'scaling', label: 'Workload autoscaling', status: autoscalingEnabled ? 'enabled' : 'unknown' },
                { capability_id: 'guide:workload-autoscaling/keda-epp', label: 'KEDA EPP', status: autoscalingEnabled ? 'enabled' : 'user_disabled' },
            ],
        };
        const ids = optimizationRows(scaledPlan, { replicas: 1, tensor_parallel_size: 1 }).map(row => row.id);
        assert.ok(!ids.includes('autoscaling') && !ids.includes('scaling') && !ids.some(id => id.startsWith('guide:workload-autoscaling/')));
        assert.equal(isPlanAutoscalingEnabled(scaledPlan), autoscalingEnabled);
    }
});

test('Agentic default draft aligns planned optimizations with candidate before resource checks', () => {
    const candidate = { id: 'draft-1', provider_ref: 'optimized-baseline', replicas: 1, tensor_parallel_size: 1, prefix_routing: true, native_cpu_cache_gib: 8 };
    const draftPlan = {
        validation: { status: 'planning_checked' },
        requirements: { forbidden_features: [] },
        decisions: [
            { capability_id: 'prefix_routing', status: 'enabled', reason: 'Included in the selected provider configuration.' },
            { capability_id: 'prefix_cache', status: 'unknown', reason: 'Pinned source runtime flags must be inspected during resource generation.' },
            { capability_id: 'chunked_prefill', status: 'unknown', reason: 'Pinned source runtime flags must be inspected during resource generation.' },
            { capability_id: 'external_kv_cache', status: 'unknown', reason: 'Planned within the discovered host-memory budget.' },
            { capability_id: 'pd_disaggregation', status: 'alternative', reason: 'Available in a candidate alternative.' },
        ],
    };
    const rows = Object.fromEntries(optimizationRows(draftPlan, candidate, 'agentic').map(row => [row.id, row]));
    assert.equal(rows.prefix_routing.checked, true);
    assert.equal(rows.prefix_routing.state, 'Enabled');
    assert.equal(rows.prefix_cache.checked, true);
    assert.equal(rows.prefix_cache.state, 'Checks pending');
    assert.equal(rows.chunked_prefill.checked, true);
    assert.equal(rows.chunked_prefill.state, 'Checks pending');
    assert.equal(rows.external_kv_cache.checked, true);
    assert.equal(rows.external_kv_cache.state, 'Checks pending');
    assert.deepEqual(rows.external_kv_cache.parameters, [['CPU cache', '8 GiB per replica']]);
    assert.equal(rows.pd_disaggregation.checked, false);
    assert.equal(rows.pd_disaggregation.state, 'Not selected');

    const html = renderToStaticMarkup(<OptimizationTable plan={draftPlan} candidate={candidate} mode="agentic" onOpen={() => {}} onToggle={async () => true} />);
    assert.match(html, /4 of 5 optimizations planned \(checks pending\)\./);
    assert.match(html, /aria-label="Disable KV cache offload"[^>]*checked=""|checked=""[^>]*aria-label="Disable KV cache offload"/);

    const forbiddenPlan = {
        ...draftPlan,
        requirements: { forbidden_features: ['prefix_cache'] },
        decisions: draftPlan.decisions.map(item => item.capability_id === 'prefix_cache' ? { ...item, status: 'user_disabled' } : item),
    };
    const forbiddenRow = optimizationRows(forbiddenPlan, candidate, 'agentic').find(row => row.id === 'prefix_cache');
    assert.equal(forbiddenRow.checked, false);
    assert.equal(forbiddenRow.state, 'Off');
});
