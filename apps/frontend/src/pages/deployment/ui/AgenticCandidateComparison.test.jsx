import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { AgenticCandidateComparison } from './AgenticCandidateComparison.jsx';

const selected = {
    id: 'combined-cpu-cache',
    provider_ref: 'optimized-baseline',
    replicas: 1,
    tensor_parallel_size: 2,
    required_gpus: 2,
    native_cpu_cache_gib: 8,
    prefix_routing: true,
    score: 1,
    score_source: 'aisimulate',
};

const alternative = {
    ...selected,
    id: 'combined-no-offload',
    native_cpu_cache_gib: null,
    score: 0.97,
};

const sourceRejected = {
    ...selected,
    id: 'combined-router-without-affinity',
    prefix_routing: false,
    score: 0.94,
};

test('candidate comparison explains topology, optimizations and planner selection', () => {
    const html = renderToStaticMarkup(<AgenticCandidateComparison
        candidates={[selected, alternative, sourceRejected]}
        selectedCandidate={selected}
        decision={{
            candidate_id: selected.id,
            rationale: 'AISimulate ranked feasible joint candidates for throughput_per_gpu. llm-d deployment SLA is not verified.',
            fallback_candidate_ids: [alternative.id],
        }}
        sourceRejections={[{
            candidate_id: sourceRejected.id,
            reason: 'Enable prefix-cache affinity before enabling precise prefix-cache routing.',
        }]}
    />);

    assert.match(html, />Aggregated</);
    assert.match(html, /Topology<\/dt><dd class="text-theme-muted">1 replica, tensor parallelism 2 \(2 GPUs total\)/);
    assert.doesNotMatch(html, /prefill and decode together|Aggregated serving|Serving: 1 replica/i);
    assert.match(html, /CPU KV cache offload: 8 GiB per replica/);
    assert.match(html, /Stores key-value cache in host RAM as an additional tier/);
    assert.match(html, /Prefix-aware routing: Enabled/);
    assert.match(html, /Why selected:/);
    assert.match(html, /Why selected: <\/strong>AISimulate ranked feasible joint-search candidates by throughput per GPU/);
    assert.match(html, /AISimulate returned a ranking only; it did not provide predicted throughput, TTFT, or TPOT values for this plan/);
    assert.match(html, /Why not selected:/);
    assert.match(html, /AISimulate ranked it below the selected plan for the same objective/);
    assert.match(html, /Why unavailable:/);
    assert.match(html, /Not available for deployment because configuration was rejected\. Enable prefix-cache affinity/);
    assert.doesNotMatch(html, /AI rationale|Other AI proposals|AI suggests/);
    assert.doesNotMatch(html, /0\.970|1\.000/);
    assert.doesNotMatch(html, /Review plan/);
    assert.match(html, /type="checkbox"[^>]*disabled=""[^>]*aria-label="Plan 1 selected"[^>]*checked=""/);
    assert.match(html, /type="checkbox"[^>]*aria-label="Select plan 2"/);
    assert.match(html, /type="checkbox"[^>]*aria-label="Select plan 3"/);
    assert.match(html, /text-theme-muted/);
});

test('candidate comparison renders each structured AI reason on its own card', () => {
    const third = { ...sourceRejected, score: 0.92 };
    const html = renderToStaticMarkup(<AgenticCandidateComparison
        candidates={[selected, alternative, third]}
        selectedCandidate={selected}
        decision={{
            candidate_id: selected.id,
            rationale: 'Best fit for long-context traffic.',
            // Deliberately reverse the map order and keep AISimulate scores on the candidates.
            alternative_reasons: {
                [third.id]: 'No prefix-aware routing for repeated prompts.',
                [alternative.id]: 'Less cache headroom without offload.',
            },
        }}
    />);

    assert.deepEqual(
        [...html.matchAll(/<strong>(Why (?:not )?selected): <\/strong>([^<]*)/g)].map((match) => match.slice(1)),
        [
            ['Why selected', 'Best fit for long-context traffic.'],
            ['Why not selected', 'Less cache headroom without offload.'],
            ['Why not selected', 'No prefix-aware routing for repeated prompts.'],
        ],
    );
});
