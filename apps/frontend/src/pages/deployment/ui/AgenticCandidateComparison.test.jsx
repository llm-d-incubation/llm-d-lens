import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { displayedPlanCandidates } from '../api/agenticDeploymentBackend.js';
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
    assert.match(html, /type="checkbox"(?:(?! disabled="")[^>])*aria-label="Select plan 2"/);
    assert.match(html, /type="checkbox"[^>]*disabled=""[^>]*aria-label="Plan 3 unavailable"/);
    assert.match(html, /text-theme-muted/);
});

test('source-backed comparisons disable plans that do not have a reviewed resource bundle', () => {
    const render = reviewedSourceCandidates => renderToStaticMarkup(<AgenticCandidateComparison
        candidates={[selected, alternative]}
        selectedCandidate={selected}
        reviewedSourceCandidates={reviewedSourceCandidates}
    />);
    const unreviewed = render({ [selected.id]: {} });
    assert.match(unreviewed, /type="checkbox"[^>]*disabled=""[^>]*aria-label="Plan 2 unavailable"/);
    assert.match(unreviewed, /This plan has no reviewed source resources/);
    for (const html of [render({ [selected.id]: {}, [alternative.id]: {} }), render(undefined)]) {
        assert.match(html, /type="checkbox"(?:(?! disabled="")[^>])*aria-label="Select plan 2"/);
    }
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

test('candidate comparison shows source-specific AIC estimates under each reason and only renders the top three', () => {
    const estimatedSelection = {
        ...selected,
        evidence_ids: ['aic:dynamo-joint-search'],
        performance_estimate_source: 'aic_search',
        performance_estimate: {
            ttft_ms: 554.5458,
            tpot_ms: 21.4075,
            e2e_ms: 21940.6797,
            request_throughput_rps: 0.0461,
        },
    };
    const estimatedAlternative = {
        ...alternative,
        prefix_routing: true,
        performance_estimate_source: 'aic_estimate',
        performance_estimate: { ttft_ms: 600, tpot_ms: 24, throughput_tokens_per_sec: 900 },
    };
    const third = {
        ...sourceRejected,
        // A topology can retain joint recommendation evidence after its estimate is refreshed.
        evidence_ids: ['aic:dynamo-joint-search'],
        performance_estimate_source: 'aic_search',
        performance_estimate: { ttft_ms: 700, throughput_tokens_per_sec: 1000 },
    };
    const fourth = { ...sourceRejected, id: 'hidden-fourth-candidate' };
    const html = renderToStaticMarkup(<AgenticCandidateComparison
        candidates={displayedPlanCandidates([estimatedAlternative, third, fourth, estimatedSelection], estimatedSelection.id)}
        selectedCandidate={estimatedSelection}
        decision={{
            candidate_id: estimatedSelection.id,
            rationale: 'Fits the TTFT target in the AIC estimate.',
            alternative_reasons: { [estimatedAlternative.id]: 'Same topology, but a different source estimate.' },
        }}
    />);

    assert.match(html, /AISimulate simulation results/);
    assert.match(html, /P95 TTFT \(ms\): <\/dt><dd class="inline">554\.55/);
    assert.match(html, /AIC topology estimate \(not measured\)/);
    assert.match(html, /TTFT estimate \(ms\): <\/dt><dd class="inline">600\.00/);
    assert.match(html, /This topology estimate does not model prefix-routing behavior/);
    assert.match(html, /AIC search estimate \(not measured\)/);
    assert.match(html, /TTFT estimate \(ms\): <\/dt><dd class="inline">700\.00/);
    assert.match(html, /Throughput estimate \(tokens\/s\): <\/dt><dd class="inline">1000\.00/);
    assert.doesNotMatch(html, /Plan 4/);
});

test('candidate comparison explains missing estimates at the requested load', () => {
    const html = renderToStaticMarkup(<AgenticCandidateComparison
        candidates={[selected]}
        selectedCandidate={selected}
        hasLoadTarget
    />);

    assert.match(html, /No AIC estimate is available at the requested load/);
});
